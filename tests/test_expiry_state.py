from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.base import Base
from app.db.models import Entitlement, EntitlementStatus, User
from app.db.repo import EntitlementRepo
from app.services.entitlements import EntitlementService

NOW = datetime(2026, 12, 8, 18, tzinfo=timezone.utc)


@pytest.fixture
def repo_db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[User.__table__, Entitlement.__table__])
    with Session(engine, expire_on_commit=False) as db:
        db.add(User(id=1, telegram_user_id=123, created_at=NOW))
        db.commit()
        adapter = SimpleNamespace(
            execute=AsyncMock(side_effect=db.execute),
            flush=AsyncMock(side_effect=db.flush), add=db.add,
        )
        yield EntitlementRepo(adapter), db
    engine.dispose()


def add(db, **kwargs):
    values = dict(user_id=1, product_key="club", status=EntitlementStatus.active,
                  active_until=NOW-timedelta(days=2), created_at=NOW, updated_at=NOW)
    values.update(kwargs)
    ent = Entitlement(**values)
    db.add(ent)
    db.commit()
    return ent


async def test_expiry_revokes_access_before_telegram_and_preserves_history(repo_db):
    repo, db = repo_db
    old_send = NOW-timedelta(days=10)
    ent = add(db, retention_offers=1, retention_message_sent_at=old_send,
              retention_next_message_index=2)
    assert await repo.expire_access(NOW) == 1
    db.commit()
    db.refresh(ent)
    assert ent.status == EntitlementStatus.inactive
    assert ent.kick_pending is True
    assert ent.kicked_at is None
    assert ent.retention_offers == 1
    assert ent.retention_message_sent_at.replace(tzinfo=timezone.utc) == old_send
    assert ent.retention_next_message_index == 2
    assert await repo.expire_access(NOW) == 0
    assert await repo.get_pending_kick_ids(NOW-timedelta(days=1)) == [ent.id]


@pytest.mark.parametrize("overrides", [
    {"active_until": NOW+timedelta(days=1)}, {"active_until": None},
    {"status": EntitlementStatus.inactive}, {"status": EntitlementStatus.canceled},
    {"status": EntitlementStatus.past_due},
])
async def test_expiry_preserves_unexpired_lifetime_and_explicitly_disabled(repo_db, overrides):
    repo, db = repo_db
    ent = add(db, **overrides)
    original = ent.status
    assert await repo.expire_access(NOW) == 0
    db.refresh(ent)
    assert ent.status == original
    assert not ent.kick_pending


async def test_grace_delays_only_kick_not_expiry(repo_db):
    repo, db = repo_db
    ent = add(db, active_until=NOW)
    assert await repo.expire_access(NOW) == 1
    db.commit()
    db.refresh(ent)
    assert ent.status == EntitlementStatus.inactive
    assert ent.kick_pending
    assert await repo.get_pending_kick_ids(NOW-timedelta(days=1)) == []
    assert await repo.get_pending_kick_ids(NOW) == [ent.id]


async def test_historical_inactive_users_do_not_enter_kick_queue(repo_db):
    repo, db = repo_db
    add(db, status=EntitlementStatus.inactive, active_until=NOW-timedelta(days=365))
    assert await repo.get_pending_kick_ids(NOW) == []


async def test_finite_menu_expiry_does_not_queue_club_kick(repo_db):
    repo, db = repo_db
    ent = add(db, product_key="menu")
    assert await repo.expire_access(NOW) == 1
    db.commit()
    db.refresh(ent)
    assert ent.status == EntitlementStatus.inactive
    assert not ent.kick_pending
    assert await repo.get_pending_kick_ids(NOW) == []


async def test_renewal_clears_pending_kick_and_schedule(repo_db):
    repo, db = repo_db
    ent = add(db, status=EntitlementStatus.inactive, kick_pending=True)
    renewed = await repo.upsert(1, "club", EntitlementStatus.active, NOW+timedelta(days=30), 30)
    db.commit()
    assert renewed.id == ent.id
    assert renewed.kick_pending is False
    assert renewed.retention_next_message_at is None
    assert await repo.get_pending_kick_ids(NOW) == []


async def test_lifetime_grant_clears_pending_kick():
    ent = Entitlement(status=EntitlementStatus.inactive, kick_pending=True)
    service = EntitlementService(SimpleNamespace(flush=AsyncMock()))
    service._users = SimpleNamespace(get_or_create=AsyncMock(return_value=(SimpleNamespace(id=1), False)))
    service._entitlements = SimpleNamespace(get_by_user_and_product=AsyncMock(return_value=ent))
    result = await service.apply_lifetime_success(123, "club")
    assert result.status == EntitlementStatus.active
    assert result.active_until is None
    assert result.kick_pending is False


async def test_failed_telegram_kick_leaves_access_inactive_and_retry_pending(monkeypatch):
    from app.main import _run_kick_job
    import app.db.session as session_module
    import app.bots.access_bot.bot as bot_module
    from app.services.telegram_access import TelegramAccessService

    ent = Entitlement(id=5, user_id=1, product_key="club", status=EntitlementStatus.inactive,
                      active_until=NOW-timedelta(days=2), kick_pending=True)
    db = SimpleNamespace(commit=AsyncMock())
    db.execute = AsyncMock(side_effect=[
        SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [5])),
        SimpleNamespace(one_or_none=lambda: (ent, SimpleNamespace(telegram_user_id=123))),
    ])

    @asynccontextmanager
    async def factory():
        yield db

    monkeypatch.setattr(session_module, "AsyncSessionFactory", factory)
    monkeypatch.setattr(bot_module, "get_bot", lambda: object())
    kick = AsyncMock(return_value=False)
    monkeypatch.setattr(TelegramAccessService, "kick_and_unban", kick)
    await _run_kick_job(Settings.model_construct(TG_CHANNEL_ID=-1001, KICK_GRACE_SECONDS=86400))
    kick.assert_awaited_once_with(123)
    assert ent.status == EntitlementStatus.inactive
    assert ent.kick_pending is True
    assert ent.kicked_at is None
    assert db.commit.await_count == 2


async def test_expiry_job_commits_without_telegram(monkeypatch):
    from app.main import _run_expiry_job
    import app.db.session as session_module

    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: [1, 2]),
    )), commit=AsyncMock())

    @asynccontextmanager
    async def factory():
        yield db

    monkeypatch.setattr(session_module, "AsyncSessionFactory", factory)
    assert await _run_expiry_job() == 2
    db.commit.assert_awaited_once()


async def test_pending_kick_never_fabricates_retention_anchor():
    from app.services.bothelp_club_lifecycle import retention_message_is_due
    ent = Entitlement(status=EntitlementStatus.inactive, active_until=NOW-timedelta(days=30),
                      kicked_at=None, kick_pending=True)
    assert not retention_message_is_due(ent, NOW, 168, 86400)


async def test_expiry_runs_even_when_telegram_kicks_are_disabled(monkeypatch):
    import asyncio
    import app.main as main
    expiry = AsyncMock()
    kick = AsyncMock()
    notify = AsyncMock()
    monkeypatch.setattr(main, "_run_expiry_job", expiry)
    monkeypatch.setattr(main, "_run_kick_job", kick)
    monkeypatch.setattr(main, "_run_notify_job", notify)
    monkeypatch.setattr(main.asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await main._kick_loop(Settings.model_construct(KICK_ON_EXPIRE=False))
    expiry.assert_awaited_once()
    kick.assert_not_awaited()
    notify.assert_not_awaited()


async def test_kick_rechecks_and_skips_a_renewed_record(monkeypatch):
    from app.main import _run_kick_job
    import app.db.session as session_module
    import app.bots.access_bot.bot as bot_module
    from app.services.telegram_access import TelegramAccessService
    db = SimpleNamespace(commit=AsyncMock(), execute=AsyncMock(side_effect=[
        SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [5])),
        SimpleNamespace(one_or_none=lambda: None),
    ]))

    @asynccontextmanager
    async def factory():
        yield db

    monkeypatch.setattr(session_module, "AsyncSessionFactory", factory)
    monkeypatch.setattr(bot_module, "get_bot", lambda: object())
    kick = AsyncMock()
    monkeypatch.setattr(TelegramAccessService, "kick_and_unban", kick)
    await _run_kick_job(Settings.model_construct(TG_CHANNEL_ID=-1001))
    kick.assert_not_awaited()


async def test_voluntary_exit_completes_pending_kick_and_starts_retention_clock(monkeypatch):
    from app.main import _run_kick_job
    import app.db.session as session_module
    import app.bots.access_bot.bot as bot_module
    import app.core.time as clock
    from app.services.bothelp_club_lifecycle import retention_message_is_due

    ent = Entitlement(id=5, user_id=1, product_key="club", status=EntitlementStatus.inactive,
                      active_until=NOW-timedelta(days=30), kick_pending=True)
    db = SimpleNamespace(commit=AsyncMock(), execute=AsyncMock(side_effect=[
        SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [5])),
        SimpleNamespace(one_or_none=lambda: (ent, SimpleNamespace(telegram_user_id=123))),
    ]))
    bot = SimpleNamespace(get_chat_member=AsyncMock(return_value=SimpleNamespace(status="left")),
                          ban_chat_member=AsyncMock(), unban_chat_member=AsyncMock())

    @asynccontextmanager
    async def factory():
        yield db

    monkeypatch.setattr(session_module, "AsyncSessionFactory", factory)
    monkeypatch.setattr(bot_module, "get_bot", lambda: bot)
    monkeypatch.setattr(clock, "utcnow", lambda: NOW)
    await _run_kick_job(Settings.model_construct(TG_CHANNEL_ID=-1001))
    assert ent.status == EntitlementStatus.inactive
    assert ent.kick_pending is False
    assert ent.kicked_at == NOW  # Confirmation, not a fabricated earlier exit date.
    bot.ban_chat_member.assert_not_awaited()
    bot.unban_chat_member.assert_not_awaited()
    assert not retention_message_is_due(ent, NOW+timedelta(days=7, seconds=-1), 168)
    assert retention_message_is_due(ent, NOW+timedelta(days=7), 168)
