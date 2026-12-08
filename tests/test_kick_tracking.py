from datetime import datetime, timezone
from types import SimpleNamespace

from app.db.models import EntitlementStatus
from app.main import _mark_entitlement_kicked


def test_mark_entitlement_kicked_records_exact_time() -> None:
    kicked_at = datetime(2026, 9, 14, 12, 30, tzinfo=timezone.utc)
    entitlement = SimpleNamespace(
        status=EntitlementStatus.active,
        kick_pending=True,
        kicked_at=None,
        retention_next_message_at=kicked_at,
        retention_next_message_index=2,
        review_mailing_state="stopped",
        review_mailing_synced_at=kicked_at,
        updated_at=None,
    )

    _mark_entitlement_kicked(entitlement, kicked_at)

    assert entitlement.status == EntitlementStatus.inactive
    assert entitlement.kick_pending is False
    assert entitlement.kicked_at == kicked_at
    assert entitlement.retention_next_message_at is None
    assert entitlement.retention_next_message_index == 0
    assert entitlement.review_mailing_state is None
    assert entitlement.review_mailing_synced_at is None
    assert entitlement.updated_at == kicked_at
