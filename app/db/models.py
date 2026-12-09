from __future__ import annotations

import enum
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


class EntitlementStatus(str, enum.Enum):
    active = "active"
    inactive = "inactive"
    past_due = "past_due"
    canceled = "canceled"


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("bothelp_subscriber_id", name="uq_users_bothelp_subscriber_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id: Mapped[int] = mapped_column(
        BigInteger, unique=True, nullable=False, index=True
    )
    bothelp_subscriber_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, default=None
    )
    # Last subscription status whose direct BotHelp field update was confirmed.
    # NULL means the subscriber still needs an initial sync.
    bothelp_subscription_status: Mapped[str | None] = mapped_column(
        Text, nullable=True, default=None
    )
    bothelp_status_sync_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    bothelp_status_sync_last_error: Mapped[str | None] = mapped_column(
        Text, nullable=True, default=None
    )
    bothelp_status_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    bothelp_mapping_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    bothelp_status_next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=sa.text("now()"),
        nullable=False,
    )

    entitlements: Mapped[list[Entitlement]] = relationship(
        "Entitlement", back_populates="user", lazy="select"
    )

    def __repr__(self) -> str:
        return f"<User id={self.id} tg={self.telegram_user_id}>"


class Entitlement(Base):
    __tablename__ = "entitlements"
    __table_args__ = (
        Index("ix_entitlements_user_product", "user_id", "product_key"),
        Index(
            "ix_entitlements_pending_kicks", "active_until", "id",
            postgresql_where=sa.text("kick_pending IS TRUE AND product_key = 'club'"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    product_key: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[EntitlementStatus] = mapped_column(
        sa.Enum(EntitlementStatus, name="entitlement_status"),
        nullable=False,
        default=EntitlementStatus.inactive,
    )
    # Subscription validity end. NULL means never expires.
    active_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Successful removal or confirmed absence time for the expired access cycle.
    # Reset to NULL when access becomes active again.
    kicked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    # Expiry revokes access first; Telegram removal is a separate durable task.
    kick_pending: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    # Last retention message for the current or previous kick cycle.
    retention_message_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    # Persisted randomized delivery time for the next retention message.
    retention_next_message_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    # Zero-based position of the next message in the current three-step cycle.
    retention_next_message_index: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    retention_offers: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # Original plan duration in days (7, 30, 90, etc.). NULL = lifetime.
    duration_days: Mapped[int | None] = mapped_column(
        Integer, nullable=True, default=None
    )
    # Tracks the last expiry notification sent (3, 2, or 1 days before).
    # NULL = no notification sent yet. Reset to NULL on subscription renewal.
    expiry_notified_days: Mapped[int | None] = mapped_column(
        Integer, nullable=True, default=None
    )
    # Tracks the highest post-kick notification threshold (in hours) already sent.
    # NULL = none sent yet. Reset to NULL on renewal.
    last_post_kick_hours: Mapped[int | None] = mapped_column(
        Integer, nullable=True, default=None
    )
    # Durable state for removing active users from inactive-user mailings.
    review_mailing_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    # The only currently applied state is "stopped".
    review_mailing_state: Mapped[str | None] = mapped_column(
        Text, nullable=True, default=None
    )
    review_mailing_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    review_mailing_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    review_mailing_last_error: Mapped[str | None] = mapped_column(
        Text, nullable=True, default=None
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=sa.text("now()"),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=sa.text("now()"),
        nullable=False,
    )

    user: Mapped[User] = relationship("User", back_populates="entitlements")

    def __repr__(self) -> str:
        return (
            f"<Entitlement id={self.id} user_id={self.user_id}"
            f" product={self.product_key} status={self.status}>"
        )


class PendingInvoice(Base):
    """Maps a Lava invoice ID to the Telegram user who initiated payment."""

    __tablename__ = "pending_invoices"
    __table_args__ = (
        Index(
            "ix_pending_invoices_gsheet_pending",
            "ref", "gsheet_attempts", "id",
            postgresql_where=sa.text("paid IS TRUE AND gsheet_recorded_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    lava_invoice_id: Mapped[str] = mapped_column(
        Text, unique=True, nullable=False, index=True
    )
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    offer_id: Mapped[str] = mapped_column(Text, nullable=False)
    plan: Mapped[str] = mapped_column(Text, nullable=False)  # "1w", "1m", "3m", "6m", "12m"
    payment_url: Mapped[str] = mapped_column(Text, nullable=False)
    paid: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False)
    cuid: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    first_name: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    ref: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    # Actual RUB charge, or the frozen offer price in RUB for a foreign-currency payment.
    amount_rub: Mapped[float | None] = mapped_column(sa.Float, nullable=True, default=None)
    paid_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    gsheet_recorded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    gsheet_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    gsheet_last_error: Mapped[str | None] = mapped_column(
        Text, nullable=True, default=None
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=sa.text("now()"),
        nullable=False,
    )

    def __repr__(self) -> str:
        return (
            f"<PendingInvoice id={self.id} lava={self.lava_invoice_id}"
            f" tg={self.telegram_user_id} plan={self.plan} paid={self.paid}>"
        )


class LavaEvent(Base):
    """Idempotency log for incoming Lava webhook events."""

    __tablename__ = "lava_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # Stable unique ID derived from the payload (or a SHA-256 hash fallback).
    event_id: Mapped[str] = mapped_column(Text, unique=True, nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=sa.text("now()"),
        nullable=False,
    )
    payload_json: Mapped[dict] = mapped_column(JSONB, nullable=False)

    def __repr__(self) -> str:
        return f"<LavaEvent id={self.id} event_id={self.event_id} type={self.event_type}>"
