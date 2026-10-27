"""Сервисный слой оплаты — создание платежа, обработка webhook (#8, #311).

Контракт из ARCHITECTURE.md:
    create_payment(order) -> Payment  (с confirmation_url для редиректа)
    handle_webhook(payload) -> None   (идемпотентно)
    refund(payment, amount=None) -> Refund  (частичные возвраты, ledger)

Безопасность (#311):
- Webhook верифицируется перезапросом GET /payments/{id} к API ЮKassa
- Сумма/валюта сверяются перед пометкой PAID
- Idempotence-Key детерминирован по order_number (без uuid-суффикса)
- Ошибка обработки → 5xx (ЮKassa сделает retry)
"""

from __future__ import annotations

import base64
import json
import logging
import urllib.request
import uuid
from decimal import Decimal
from urllib.error import HTTPError

from django.conf import settings
from django.db import transaction

from apps.core import events
from apps.orders.models import Order

from . import transitions
from .atolpay import service as atolpay
from .models import (
    Payment,
    PaymentMethod,
    PaymentProvider,
    PaymentStatus,
    Refund,
    RefundStatus,
)

logger = logging.getLogger(__name__)

YOOKASSA_API = "https://api.yookassa.ru/v3"


def yookassa_configured() -> bool:
    """Есть ли ключи ЮKassa. Без них ни создать платёж, ни проверить уведомление нельзя."""
    return bool(
        getattr(settings, "YOOKASSA_SHOP_ID", "") and getattr(settings, "YOOKASSA_SECRET_KEY", "")
    )


def _yookassa_request(
    method: str, path: str, body: dict | None = None, idempotence_key: str = ""
) -> dict:
    shop_id = getattr(settings, "YOOKASSA_SHOP_ID", "")
    secret = getattr(settings, "YOOKASSA_SECRET_KEY", "")
    if not shop_id or not secret:
        raise RuntimeError("YOOKASSA_SHOP_ID/YOOKASSA_SECRET_KEY не настроены")

    auth = base64.b64encode(f"{shop_id}:{secret}".encode()).decode()
    headers = {
        "Authorization": f"Basic {auth}",
        "Content-Type": "application/json",
    }
    if idempotence_key:
        headers["Idempotence-Key"] = idempotence_key

    data = json.dumps(body).encode() if body else None
    req = urllib.request.Request(
        f"{YOOKASSA_API}/{path}", data=data, headers=headers, method=method
    )

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode())
    except HTTPError as exc:
        exc.read()
        logger.error("YooKassa API error: %s %s -> %s", method, path, exc.code)
        raise RuntimeError(f"YooKassa API error {exc.code}") from exc


def create_payment(order: Order, return_url: str = "") -> Payment:
    """Создать платёж в действующей кассе (``settings.PAYMENT_PROVIDER``).

    Витрина про кассу не знает: и checkout, и кнопка «Оплатить» зовут эту функцию,
    а какая касса принимает деньги — вопрос настройки. Идемпотентность на совести
    провайдерного модуля: повторный вызов возвращает уже начатый платёж, а не
    заводит второй.
    """
    if order.delivery_calc_status == "manual_required":
        # Дублирует проверку в API: любой другой вызывающий тоже не должен
        # регистрировать платёж на предварительный итог (DRF-2299).
        raise ValueError(
            f"Заказ {order.order_number}: стоимость доставки не рассчитана, платёж на "
            "предварительный итог не регистрируем"
        )
    if getattr(settings, "PAYMENT_PROVIDER", "atolpay") == PaymentProvider.YOOKASSA:
        return create_yookassa_payment(order, return_url)
    return atolpay.create_payment(order, return_url)


def create_yookassa_payment(order: Order, return_url: str = "") -> Payment:
    """Создать платёж в ЮKassa. Idempotence-Key детерминирован по order_number."""
    idempotency_key = f"order-{order.order_number}"

    existing = Payment.objects.filter(idempotency_key=idempotency_key).first()
    if existing:
        return existing

    if not return_url:
        site_url = getattr(settings, "SITE_URL", _site_url())
        return_url = f"{site_url}/order/{order.order_number}/thanks"

    body = {
        "amount": {"value": str(order.total), "currency": order.currency},
        "confirmation": {"type": "redirect", "return_url": return_url},
        "capture": True,
        "description": f"Заказ {order.order_number}",
        "metadata": {"order_number": order.order_number, "order_id": order.id},
    }

    result = _yookassa_request("POST", "payments", body, idempotence_key=idempotency_key)

    payment = Payment.objects.create(
        order=order,
        provider=PaymentProvider.YOOKASSA,
        provider_payment_id=result.get("id"),
        method=PaymentMethod.YOOKASSA,
        status=PaymentStatus.PENDING,
        amount=order.total,
        currency=order.currency,
        confirmation_url=result.get("confirmation", {}).get("confirmation_url", ""),
        idempotency_key=idempotency_key,
    )

    logger.info("Payment created: %s for order %s", payment.provider_payment_id, order.order_number)
    return payment


def verify_webhook(payment_data: dict) -> dict | None:
    """Верифицировать webhook перезапросом к API ЮKassa.

    Возвращает данные платежа из API или None при ошибке.
    """
    yookassa_id = payment_data.get("id")
    if not yookassa_id:
        return None
    try:
        return _yookassa_request("GET", f"payments/{yookassa_id}")
    except Exception:
        logger.exception("Failed to verify payment %s via API", yookassa_id)
        return None


# #422 (B-02): статус ЮKassa (проверенный объект) → локальный статус платежа.
# Переход строится ТОЛЬКО по этому объекту, не по event из тела webhook.
_PROVIDER_STATUS_MAP = {
    "succeeded": PaymentStatus.SUCCEEDED,
    "canceled": PaymentStatus.CANCELED,
    "waiting_for_capture": PaymentStatus.WAITING_CAPTURE,
    "pending": PaymentStatus.PENDING,
}


@transaction.atomic
def handle_webhook(payload: dict, *, verify: bool = True) -> None:
    """Обработать webhook от ЮKassa.

    #422 (B-02): переход состояния строится ИСКЛЮЧИТЕЛЬНО по проверенному объекту
    провайдера (``status``/``paid``/``amount``/``metadata``), а не по ``event`` из
    тела webhook — иначе поддельный ``payment.succeeded`` мог бы пометить заказ
    оплаченным. Входящий ``event`` используется только для аудита. Дополнительно
    проверяются принадлежность платежа заказу (metadata.order_id) и допустимость
    перехода. При verify=True (default) объект перезапрашивается из API ЮKassa.
    Ошибка обработки пробрасывается (→ 5xx, ЮKassa сделает retry).
    """
    event_type = payload.get("event")
    payment_data = payload.get("object", {})
    yookassa_id = payment_data.get("id")

    if not yookassa_id:
        logger.warning("YooKassa webhook: no payment id in payload")
        return

    try:
        # Только платежи ЮKassa: у АТОЛ provider_payment_id равен нашему orderId, и
        # без фильтра чужое уведомление блокировало бы строку АТОЛ-платежа, а ответ
        # выдавал бы, есть ли такой платёж.
        payment = Payment.objects.select_for_update().get(
            provider=PaymentProvider.YOOKASSA, provider_payment_id=yookassa_id
        )
    except Payment.DoesNotExist:
        logger.warning("YooKassa webhook: unknown payment %s", yookassa_id)
        return

    if verify:
        verified = verify_webhook(payment_data)
        if verified:
            payment_data = verified
        else:
            raise RuntimeError(f"Cannot verify payment {yookassa_id} via API")

    payment.webhook_payload = payment_data

    # Переход определяется проверенным статусом провайдера, event — только аудит.
    verified_status = payment_data.get("status", "")
    target = _PROVIDER_STATUS_MAP.get(verified_status)
    if target is None:
        logger.info(
            "YooKassa webhook: unhandled status %r (event=%r) for %s",
            verified_status,
            event_type,
            yookassa_id,
        )
        payment.save(update_fields=["webhook_payload", "updated_at"])
        return

    # Идемпотентность: целевой статус уже установлен.
    if payment.status == target:
        payment.save(update_fields=["webhook_payload", "updated_at"])
        return

    # Принадлежность: metadata.order_id проверенного объекта должен совпадать с заказом.
    meta_order_id = (payment_data.get("metadata") or {}).get("order_id")
    if meta_order_id is not None and str(meta_order_id) != str(payment.order_id):
        logger.error(
            "YooKassa webhook: metadata order_id %s != payment.order_id %s for %s",
            meta_order_id,
            payment.order_id,
            yookassa_id,
        )
        raise ValueError("Payment metadata order mismatch")

    # Допустимость перехода (никакого downgrade терминальных статусов).
    if not transitions.is_allowed(payment.status, target):
        logger.warning(
            "YooKassa webhook: forbidden transition %s -> %s for %s (ignored)",
            payment.status,
            target,
            yookassa_id,
        )
        payment.save(update_fields=["webhook_payload", "updated_at"])
        return

    if target == PaymentStatus.SUCCEEDED:
        # Проверенный объект действительно оплачен.
        if not payment_data.get("paid", False):
            logger.error(
                "YooKassa webhook: status succeeded but paid is not true for %s", yookassa_id
            )
            raise ValueError("Payment not paid")

        webhook_amount = Decimal(str(payment_data.get("amount", {}).get("value", "0")))
        webhook_currency = payment_data.get("amount", {}).get("currency", "")
        if webhook_amount != payment.amount or webhook_currency != payment.currency:
            logger.error(
                "YooKassa amount mismatch: expected %s %s, got %s %s for %s",
                payment.amount,
                payment.currency,
                webhook_amount,
                webhook_currency,
                yookassa_id,
            )
            raise ValueError("Payment amount/currency mismatch")

        transitions.apply_succeeded(
            payment, reference=yookassa_id, extra_fields=["webhook_payload"]
        )

    elif target == PaymentStatus.CANCELED:
        reason = payment_data.get("cancellation_details", {}).get("reason", "unknown")
        transitions.apply_canceled(
            payment, reason=reason, reference=yookassa_id, extra_fields=["webhook_payload"]
        )

    elif target == PaymentStatus.WAITING_CAPTURE:
        transitions.apply_waiting_capture(payment, extra_fields=["webhook_payload"])


def refund(payment: Payment, amount: Decimal | None = None) -> Refund:
    """Создать (частичный) возврат в кассе платежа. Возвращает строку ledger Refund.

    #437 (m-01/m-02):
    - поддержка нескольких частичных возвратов; статус платежа/заказа —
      производное от суммы успешных возвратов (partial vs full);
    - валидация ``0 < amount <= remaining`` (оплачено − уже возвращено);
    - сетевой вызов ЮKassa выполняется ВНЕ DB-транзакции (claim строки Refund в
      короткой транзакции, затем внешний вызов, затем финализация) — сеть не
      держит блокировку строки платежа.
    """
    if payment.status not in (PaymentStatus.SUCCEEDED, PaymentStatus.PARTIALLY_REFUNDED):
        raise ValueError("Возврат возможен только для оплаченного платежа")

    remaining = payment.amount - transitions.refunded_total(payment.pk)
    # None — «всё, что осталось». Раньше бралась вся сумма платежа: после частичного
    # возврата кнопка «вернуть всё» упиралась в «сумма превышает остаток» (DRF-2736).
    refund_amount = remaining if amount is None else Decimal(amount)
    if refund_amount <= 0:
        raise ValueError("Сумма возврата должна быть положительной")
    if refund_amount > remaining:
        raise ValueError(f"Сумма возврата {refund_amount} превышает остаток {remaining}")

    # Claim: строка Refund (pending) в короткой транзакции; уникальный ключ на строку.
    with transaction.atomic():
        rec = Refund.objects.create(
            payment=payment,
            amount=refund_amount,
            currency=payment.currency,
            status=RefundStatus.PENDING,
            idempotency_key=f"refund-{payment.provider_payment_id}-{uuid.uuid4().hex[:12]}",
        )

    # Внешний вызов — ВНЕ транзакции.
    try:
        if payment.provider == PaymentProvider.ATOLPAY:
            # У АТОЛ отмена и возврат — одна ручка: что именно произошло (отмена
            # без комиссии в день оплаты или возврат позже), решает касса.
            result = atolpay.cancel_or_refund(payment, refund_amount)
        else:
            result = _yookassa_request(
                "POST",
                "refunds",
                {
                    "amount": {"value": str(refund_amount), "currency": payment.currency},
                    "payment_id": payment.provider_payment_id,
                },
                idempotence_key=rec.idempotency_key,
            )
    except Exception as exc:
        Refund.objects.filter(pk=rec.pk).update(
            status=RefundStatus.FAILED, error_message=str(exc)[:500]
        )
        logger.exception("Refund failed for payment %s", payment.provider_payment_id)
        raise

    # Финализация: успех возврата + производный статус платежа/заказа.
    with transaction.atomic():
        Refund.objects.filter(pk=rec.pk).update(
            status=RefundStatus.SUCCEEDED,
            # У АТОЛ своего id возврата нет — ссылаемся на номер платежа в кассе.
            provider_refund_id=result.get("id") or payment.provider_order_id or "",
        )
        locked = Payment.objects.select_for_update().get(pk=payment.pk)
        total_refunded = transitions.refunded_total(locked.pk)
        is_full = total_refunded >= locked.amount
        locked.status = PaymentStatus.REFUNDED if is_full else PaymentStatus.PARTIALLY_REFUNDED
        locked.save(update_fields=["status", "updated_at"])
        order_status = transitions.order_status_after_refund(
            locked.order_id, payment_id=locked.pk, full=is_full
        )
        Order.objects.filter(pk=locked.order_id).update(payment_status=order_status)

        # ADR-0009 (#516): раньше refund() не публиковал ничего — MAX/аналитика
        # не могли узнать о возврате без прямой связки payments → notifications.
        refund_id = rec.pk
        order_id = locked.order_id
        payment_id = locked.pk
        transaction.on_commit(
            lambda: events.payment_refunded.send(
                sender=Refund,
                payment_id=payment_id,
                order_id=order_id,
                refund_id=refund_id,
                amount=str(refund_amount),
                is_full=is_full,
            )
        )

    rec.refresh_from_db()
    logger.info(
        "Refund %s for payment %s, amount %s", rec.pk, payment.provider_payment_id, refund_amount
    )
    return rec


def _site_url() -> str:
    allowed = getattr(settings, "ALLOWED_HOSTS", ["localhost"])
    host = next((h for h in allowed if h not in ("*", "localhost", "127.0.0.1")), "localhost")
    return f"https://{host}"
