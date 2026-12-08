from __future__ import annotations

import logging
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.dialects.postgresql import insert

from app.core.time import utcnow
from app.db.models import Entitlement, EntitlementStatus, LavaEvent, PendingInvoice, User

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# User repository
# ─────────────────────────────────────────────────────────────────────────────


class UserRepo:
    def __init__(self, session: AsyncSession) -> None:
        self._db = session

    async def get_by_telegram_id(self, telegram_user_id: int) -> User | None:
        result = await self._db.execute(
            select(User).where(User.telegram_user_id == telegram_user_id)
        )
        return result.scalar_one_or_none()

    async def get_or_create(self, telegram_user_id: int) -> tuple[User, bool]:
        """Return (user, created). Flushes but does not commit."""
        user = await self.get_by_telegram_id(telegram_user_id)
        if user:
            return user, False
        result = await self._db.execute(
            insert(User).values(telegram_user_id=telegram_user_id)
            .on_conflict_do_nothing(index_elements=[User.telegram_user_id])
            .returning(User)
        )
        user = result.scalar_one_or_none()
        if user is None:
            user = await self.get_by_telegram_id(telegram_user_id)
            if user is None:
                raise RuntimeError("Concurrent user creation did not yield a user")
            return user, False
        logger.info("user_created telegram_user_id=%d", telegram_user_id)
        return user, True


# ─────────────────────────────────────────────────────────────────────────────
# Entitlement repository
# ─────────────────────────────────────────────────────────────────────────────


class EntitlementRepo:
    def __init__(self, session: AsyncSession) -> None:
        self._db = session

    async def get_by_user_and_product(
        self, user_id: int, product_key: str
    ) -> Entitlement | None:
        result = await self._db.execute(
            select(Entitlement).where(
                Entitlement.user_id == user_id,
                Entitlement.product_key == product_key,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_telegram_and_product(
        self, telegram_user_id: int, product_key: str
    ) -> Entitlement | None:
        result = await self._db.execute(
            select(Entitlement)
            .join(User, Entitlement.user_id == User.id)
            .where(
                User.telegram_user_id == telegram_user_id,
                Entitlement.product_key == product_key,
            )
        )
        return result.scalar_one_or_none()

    async def upsert(
        self,
        user_id: int,
        product_key: str,
        status: EntitlementStatus,
        active_until: datetime | None = None,
        duration_days: int | None = None,
    ) -> Entitlement:
        """Insert or update entitlement; flushes but does not commit."""
        ent = await self.get_by_user_and_product(user_id, product_key)
        now = utcnow()
        if ent is None:
            ent = Entitlement(
                user_id=user_id,
                product_key=product_key,
                status=status,
                active_until=active_until,
                duration_days=duration_days,
                updated_at=now,
            )
            self._db.add(ent)
        else:
            ent.status = status
            ent.updated_at = now
            if status == EntitlementStatus.active:
                ent.kicked_at = None
                ent.kick_pending = False
                ent.retention_next_message_at = None
                ent.retention_next_message_index = 0
            if active_until is not None:
                if ent.active_until is None or active_until > ent.active_until:
                    ent.expiry_notified_days = None  # reset notifications on renewal
                    ent.last_post_kick_hours = None
                ent.active_until = active_until
            if duration_days is not None:
                ent.duration_days = duration_days
        await self._db.flush()
        return ent

    async def get_expiring_soon(
        self, now: datetime, days: int
    ) -> list[Entitlement]:
        """
        Return club entitlements in the matching remaining-day window,
        excluding thresholds already delivered in this access cycle.
        """
        from datetime import timedelta

        deadline = now + timedelta(days=days)
        window_start = now + timedelta(days=days - 1)
        result = await self._db.execute(
            select(Entitlement).where(
                Entitlement.product_key == "club",
                Entitlement.status == EntitlementStatus.active,
                Entitlement.active_until.isnot(None),
                Entitlement.active_until > window_start,
                Entitlement.active_until <= deadline,
                sa.or_(
                    Entitlement.expiry_notified_days.is_(None),
                    Entitlement.expiry_notified_days > days,
                ),
            )
        )
        return list(result.scalars().all())

    async def get_kicked_since_hours(
        self, now: datetime, hours: int
    ) -> list[Entitlement]:
        """
        Return inactive entitlements kicked at least ``hours`` ago that have
        not received that post-kick notification.
        """
        from datetime import timedelta

        cutoff = now - timedelta(hours=hours)
        result = await self._db.execute(
            select(Entitlement).where(
                Entitlement.product_key == "club",
                Entitlement.status != EntitlementStatus.active,
                Entitlement.kicked_at.isnot(None),
                Entitlement.kicked_at <= cutoff,
                sa.or_(
                    Entitlement.last_post_kick_hours.is_(None),
                    Entitlement.last_post_kick_hours < hours,
                ),
            )
        )
        return list(result.scalars().all())

    async def expire_access(self, now: datetime) -> int:
        """Revoke expired access regardless of Telegram/API availability."""
        result = await self._db.execute(
            sa.update(Entitlement).where(
                Entitlement.status == EntitlementStatus.active,
                Entitlement.active_until.isnot(None),
                Entitlement.active_until <= now,
            ).values(
                status=EntitlementStatus.inactive,
                kick_pending=sa.case((Entitlement.product_key == "club", True), else_=False),
                updated_at=now,
            ).returning(Entitlement.id)
        )
        return len(result.scalars().all())

    async def get_pending_kick_ids(self, cutoff: datetime) -> list[int]:
        result = await self._db.execute(select(Entitlement.id).where(
            Entitlement.product_key == "club",
            Entitlement.status == EntitlementStatus.inactive,
            Entitlement.kick_pending.is_(True),
            Entitlement.active_until <= cutoff,
        ).order_by(Entitlement.active_until, Entitlement.id))
        return list(result.scalars().all())

    async def get_pending_review_mailing_stops(
        self,
        now: datetime,
        limit: int,
    ) -> list[tuple[Entitlement, User]]:
        """Return active club users that must be removed from the mailing."""
        result = await self._db.execute(
            select(Entitlement, User)
            .join(User, User.id == Entitlement.user_id)
            .where(
                Entitlement.product_key == "club",
                Entitlement.status == EntitlementStatus.active,
                sa.or_(
                    Entitlement.active_until.is_(None),
                    Entitlement.active_until > now,
                ),
                Entitlement.review_mailing_state.is_distinct_from("stopped"),
                User.bothelp_subscriber_id.isnot(None),
            )
            .order_by(Entitlement.updated_at.desc(), Entitlement.id)
            .limit(limit)
            .with_for_update(of=Entitlement, skip_locked=True)
        )
        return [(row[0], row[1]) for row in result.all()]

    async def get_pending_retention_messages(
        self,
        first_send_cutoff: datetime,
        historical_first_send_cutoff: datetime,
        now: datetime,
        limit: int,
        *,
        repeat_min_days: int = 3,
        repeat_max_days: int = 3,
        start_hour: int = 20,
        end_hour: int = 21,
        end_minute: int = 30,
    ) -> list[tuple[Entitlement, User]]:
        """Return current and historical club users due for retention."""
        local_next = sa.func.timezone("Europe/Moscow", Entitlement.retention_next_message_at)
        next_date = sa.cast(local_next, sa.Date)
        last_date = sa.cast(sa.func.timezone("Europe/Moscow", Entitlement.retention_message_sent_at), sa.Date)
        latest_date = last_date + repeat_max_days
        local_now = sa.func.timezone("Europe/Moscow", now)
        today = sa.cast(local_now, sa.Date)
        now_minutes = sa.extract("hour", local_now) * 60 + sa.extract("minute", local_now)
        latest_window_available = sa.or_(
            latest_date > today,
            sa.and_(latest_date == today, now_minutes < end_hour * 60 + end_minute),
        )
        next_minutes = sa.extract("hour", local_next) * 60 + sa.extract("minute", local_next)
        outdated_repeat = sa.and_(
            Entitlement.retention_message_sent_at >= sa.func.coalesce(
                Entitlement.kicked_at, Entitlement.active_until,
            ),
            sa.or_(
                next_date < last_date + repeat_min_days,
                sa.and_(latest_window_available, next_date > latest_date),
                next_minutes < start_hour * 60,
                next_minutes >= end_hour * 60 + end_minute,
            ),
        )
        result = await self._db.execute(
            select(Entitlement, User)
            .join(User, User.id == Entitlement.user_id)
            .where(
                Entitlement.product_key == "club",
                Entitlement.status != EntitlementStatus.active,
                Entitlement.kick_pending.is_(False),
                sa.or_(
                    Entitlement.kicked_at <= first_send_cutoff,
                    sa.and_(
                        Entitlement.kicked_at.is_(None),
                        Entitlement.active_until.isnot(None),
                        Entitlement.active_until <= historical_first_send_cutoff,
                    ),
                ),
                sa.or_(
                    Entitlement.retention_next_message_at.is_(None),
                    Entitlement.retention_next_message_at <= now,
                    outdated_repeat,
                ),
                User.bothelp_subscriber_id.isnot(None),
            )
            .order_by(
                sa.func.coalesce(
                    Entitlement.retention_next_message_at,
                    Entitlement.kicked_at,
                    Entitlement.active_until,
                ),
                Entitlement.id,
            )
            .limit(limit)
            .with_for_update(of=Entitlement, skip_locked=True)
        )
        return [(row[0], row[1]) for row in result.all()]


# ─────────────────────────────────────────────────────────────────────────────
# Lava event repository (idempotency)
# ─────────────────────────────────────────────────────────────────────────────


class LavaEventRepo:
    def __init__(self, session: AsyncSession) -> None:
        self._db = session

    async def latest_success_payload(self, invoice_id: str) -> dict | None:
        return await self._db.scalar(
            select(LavaEvent.payload_json)
            .where(
                LavaEvent.payload_json["contractId"].astext == invoice_id,
                LavaEvent.event_type.in_(("payment.success", "subscription.recurring.payment.success")),
            )
            .order_by(LavaEvent.received_at.desc(), LavaEvent.id.desc())
            .limit(1)
        )

    async def exists(self, event_id: str) -> bool:
        result = await self._db.execute(
            select(LavaEvent.id).where(LavaEvent.event_id == event_id)
        )
        return result.scalar_one_or_none() is not None

    async def create(
        self, event_id: str, event_type: str, payload: dict
    ) -> LavaEvent:
        evt = LavaEvent(
            event_id=event_id,
            event_type=event_type,
            payload_json=payload,
        )
        self._db.add(evt)
        await self._db.flush()
        return evt


# ─────────────────────────────────────────────────────────────────────────────
# Pending invoice repository
# ─────────────────────────────────────────────────────────────────────────────


class PendingInvoiceRepo:
    def __init__(self, session: AsyncSession) -> None:
        self._db = session

    async def create(
        self,
        lava_invoice_id: str,
        telegram_user_id: int,
        offer_id: str,
        plan: str,
        payment_url: str,
        cuid: str | None = None,
        first_name: str | None = None,
        ref: str | None = None,
        amount_rub: float | None = None,
    ) -> PendingInvoice:
        inv = PendingInvoice(
            lava_invoice_id=lava_invoice_id,
            telegram_user_id=telegram_user_id,
            offer_id=offer_id,
            plan=plan,
            payment_url=payment_url,
            cuid=cuid,
            first_name=first_name,
            ref=ref,
            amount_rub=amount_rub,
        )
        self._db.add(inv)
        await self._db.flush()
        return inv

    async def get_by_lava_id(self, lava_invoice_id: str) -> PendingInvoice | None:
        result = await self._db.execute(
            select(PendingInvoice).where(
                PendingInvoice.lava_invoice_id == lava_invoice_id
            )
        )
        return result.scalar_one_or_none()

    async def get_by_contract_id(self, contract_id: str) -> PendingInvoice | None:
        """Alias — Lava uses 'contractId' in webhooks, same as invoice ID."""
        return await self.get_by_lava_id(contract_id)

    async def mark_paid(
        self,
        lava_invoice_id: str,
        paid_at: datetime | None = None,
    ) -> PendingInvoice | None:
        inv = await self.get_by_lava_id(lava_invoice_id)
        if inv:
            inv.paid = True
            if paid_at is not None:
                inv.paid_at = paid_at
            await self._db.flush()
        return inv

    async def get_next_gsheet_pending(self, referral: str) -> PendingInvoice | None:
        """Lock and return one undelivered paid invoice for this referral."""
        result = await self._db.execute(
            select(PendingInvoice)
            .where(
                PendingInvoice.paid.is_(True),
                PendingInvoice.ref == referral,
                PendingInvoice.gsheet_recorded_at.is_(None),
            )
            .order_by(PendingInvoice.gsheet_attempts, PendingInvoice.id)
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def mark_gsheet_recorded(self, invoice: PendingInvoice) -> None:
        invoice.gsheet_recorded_at = utcnow()
        invoice.gsheet_attempts += 1
        invoice.gsheet_last_error = None
        await self._db.flush()

    async def mark_gsheet_failed(
        self,
        invoice: PendingInvoice,
        error: str,
    ) -> None:
        invoice.gsheet_attempts += 1
        invoice.gsheet_last_error = error[:2000]
        await self._db.flush()

    async def has_paid_plan(
        self,
        telegram_user_id: int,
        plan: str,
    ) -> bool:
        """Return True if user already has at least one paid invoice for plan."""
        result = await self._db.execute(
            select(PendingInvoice.id).where(
                PendingInvoice.telegram_user_id == telegram_user_id,
                PendingInvoice.plan == plan,
                PendingInvoice.paid.is_(True),
            ).limit(1)
        )
        return result.scalar() is not None
