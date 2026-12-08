from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api.routes import payments
from app.core.config import Settings
from app.db.models import Entitlement, EntitlementStatus


@pytest.mark.parametrize("status, expiry_offset, expected", [
    (EntitlementStatus.active, -1, "false"),
    (EntitlementStatus.active, 0, "false"),
    (EntitlementStatus.active, 30, "true"),
    (EntitlementStatus.active, None, "true"),
    (EntitlementStatus.inactive, 30, "false"),
    (EntitlementStatus.canceled, 30, "false"),
])
async def test_check_uses_validity_not_stale_raw_status(status, expiry_offset, expected):
    now = datetime.now(timezone.utc)
    ent = Entitlement(status=status, active_until=(
        now+timedelta(days=expiry_offset) if expiry_offset is not None else None
    ))
    service = SimpleNamespace(get_for_telegram_user=AsyncMock(return_value=ent))
    response = await payments.check_payment(
        payments.CheckPaymentRequest(telegram_user_id=123), service, object(), Settings.model_construct(),
    )
    assert response.paid == expected


@pytest.mark.parametrize("paid, owner, offer, expected", [
    (False, 123, "club-offer", "false"), (True, 456, "club-offer", "false"),
    (True, 123, "menu-offer", "false"), (True, 123, "unknown", "false"),
    (True, 123, "club-offer", "true"),
])
async def test_check_specific_invoice_must_be_paid_owned_and_correct_product(
    monkeypatch, paid, owner, offer, expected,
):
    invoice = SimpleNamespace(paid=paid, telegram_user_id=owner, offer_id=offer)
    repo = SimpleNamespace(get_by_lava_id=AsyncMock(return_value=invoice))
    monkeypatch.setattr(payments, "PendingInvoiceRepo", lambda db: repo)
    service = SimpleNamespace(get_for_telegram_user=AsyncMock(return_value=Entitlement(
        status=EntitlementStatus.active, active_until=datetime.now(timezone.utc)+timedelta(days=30),
    )))
    response = await payments.check_payment(
        payments.CheckPaymentRequest(telegram_user_id=123, invoice_id="invoice"),
        service, object(), Settings.model_construct(LAVA_OFFER_CLUB_1M="club-offer", LAVA_OFFER_MENU="menu-offer"),
    )
    assert response.paid == expected
    repo.get_by_lava_id.assert_awaited_once_with("invoice")
