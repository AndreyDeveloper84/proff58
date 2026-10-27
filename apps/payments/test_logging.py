"""Журнал оплаты: записи модулей ``apps.payments.*`` должны доходить до ``logs/payments.log``.

До 27.10.2026 логгер в настройках назывался ``payments``, а модули пишут через
``getLogger(__name__)`` — журнал простоял пустым с июня, а ошибки уходили в stderr
без времени.
"""

import logging

from django.conf import settings


def test_журнал_оплаты_подключён_к_пакету():
    loggers = settings.LOGGING["loggers"]

    assert "payments" not in loggers, "мёртвый ключ: модули пишут как apps.payments.*"
    assert "payments_file" in loggers["apps.payments"]["handlers"]


def test_запись_модуля_оплаты_доходит_до_файла():
    """У логгера модуля своих обработчиков нет — они у предка ``apps.payments``."""
    logger = logging.getLogger("apps.payments.atolpay.service")
    handlers, node = [], logger
    while node is not None:
        handlers.extend(node.handlers)
        if not node.propagate:
            break
        node = node.parent

    files = [getattr(h, "baseFilename", "") for h in handlers]
    assert any(name.endswith("payments.log") for name in files), files
    assert logger.isEnabledFor(logging.INFO)
