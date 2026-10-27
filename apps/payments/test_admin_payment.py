"""Админка платежей: платёж — след движения денег, его не удаляют.

22.09.2026 через админку удалили три платежа: заказы остались «оплачен» без платежа,
а оплата по удалённому ожидающему платежу пришла бы как «неизвестный платёж» без
строки в учёте. Ненужный платёж закрывают возвратом.
"""

from decimal import Decimal

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.test import Client

from apps.orders.models import Order

from .admin import PaymentAdmin
from .models import Payment, PaymentProvider, PaymentStatus

pytestmark = pytest.mark.django_db


@pytest.fixture
def payment():
    order = Order.objects.create(
        order_number="П-ADM-001",
        total=Decimal("100.00"),
        currency="RUB",
        customer_phone="+79001234567",
        payment_method="online",
    )
    return Payment.objects.create(
        order=order,
        provider=PaymentProvider.ATOLPAY,
        provider_order_id="P-ADM-001",
        provider_payment_id="P-ADM-001",
        status=PaymentStatus.PENDING,
        amount=order.total,
        currency="RUB",
        idempotency_key="atolpay-P-ADM-001",
    )


@pytest.fixture
def superuser():
    return get_user_model().objects.create_superuser(phone="+79005550777", password="pass12345")


def test_платёж_нельзя_удалить_даже_суперпользователю(payment, superuser, rf):
    admin_obj = PaymentAdmin(Payment, AdminSite())
    request = rf.get("/")
    request.user = superuser

    assert admin_obj.has_delete_permission(request) is False
    assert admin_obj.has_delete_permission(request, payment) is False
    # Поле без readonly отрисовалось бы редактируемым: у платежа руками не правят ничего.
    assert "webhook_payload_at" in admin_obj.get_readonly_fields(request, payment)


def test_удаление_через_админку_отвечает_403(payment, superuser):
    client = Client()
    client.force_login(superuser)

    resp = client.post(f"/admin/payments/payment/{payment.pk}/delete/", {"post": "yes"})

    assert resp.status_code == 403
    assert Payment.objects.filter(pk=payment.pk).exists()
