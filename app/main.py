from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any, AsyncGenerator

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import Settings, get_settings
from app.core.logging import setup_logging

# Boot logging before anything else.
_settings = get_settings()
setup_logging(_settings.LOG_LEVEL)

logger = logging.getLogger(__name__)

# Optional Sentry integration.
if _settings.SENTRY_DSN:
    import sentry_sdk

    sentry_sdk.init(dsn=_settings.SENTRY_DSN, environment=_settings.APP_ENV)
    logger.info("sentry_initialized dsn_prefix=%s", _settings.SENTRY_DSN[:20])


# ─────────────────────────────────────────────────────────────────────────────
# Lifespan
# ─────────────────────────────────────────────────────────────────────────────


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    settings: Settings = get_settings()

    # ── Startup ──────────────────────────────────────────────────────────────
    from app.bots.access_bot.bot import get_bot, get_dispatcher

    bot = get_bot()
    app.state.bot = bot

    # Pre-warm the dispatcher (registers handlers).
    get_dispatcher()

    await _set_telegram_webhook(settings, bot)

    kick_task = asyncio.create_task(_kick_loop(settings))
    app.state.kick_task = kick_task
    logger.info(
        "expiry_job_started interval_s=%d grace_s=%d telegram_kicks=%s",
        settings.KICK_CRON_SECONDS, settings.KICK_GRACE_SECONDS, settings.KICK_ON_EXPIRE,
    )

    from app.services.gsheet_delivery import delivery_loop, is_gsheet_configured
    from app.services.gsheet_status_report import is_status_report_configured

    if is_gsheet_configured(settings) or is_status_report_configured(settings):
        gsheet_task = asyncio.create_task(delivery_loop(settings))
        app.state.gsheet_task = gsheet_task
        logger.info(
            "gsheet_delivery_job_started interval_s=%d batch_size=%d",
            settings.GSHEET_RETRY_INTERVAL_SECONDS,
            settings.GSHEET_RETRY_BATCH_SIZE,
        )
        if is_status_report_configured(settings):
            logger.info(
                "gsheet_status_report_enabled sheet_id=%d update_hour_msk=%d",
                settings.GSHEET_STATUS_SHEET_ID,
                settings.GSHEET_STATUS_UPDATE_HOUR_MSK,
            )

    from app.services.bothelp_status_sync import (
        is_bothelp_status_sync_configured,
        status_sync_loop,
    )

    if is_bothelp_status_sync_configured(settings):
        status_sync_task = asyncio.create_task(status_sync_loop(settings))
        app.state.bothelp_status_sync_task = status_sync_task
        logger.info(
            "bothelp_status_sync_job_started interval_s=%d batch_size=%d",
            settings.BOTHELP_STATUS_SYNC_INTERVAL_SECONDS,
            settings.BOTHELP_STATUS_SYNC_BATCH_SIZE,
        )

    from app.services.bothelp_club_lifecycle import (
        club_lifecycle_loop,
        is_club_lifecycle_configured,
    )

    if is_club_lifecycle_configured(settings):
        club_lifecycle_task = asyncio.create_task(club_lifecycle_loop(settings))
        app.state.club_lifecycle_task = club_lifecycle_task
        logger.info(
            "club_lifecycle_job_started retention_delay_h=%d repeat_days=%d-%d "
            "send_hours_msk=%d-%d interval_s=%d batch_size=%d",
            settings.BOTHELP_RETENTION_DELAY_HOURS,
            settings.BOTHELP_RETENTION_REPEAT_MIN_DAYS,
            settings.BOTHELP_RETENTION_REPEAT_MAX_DAYS,
            settings.BOTHELP_RETENTION_SEND_START_HOUR_MSK,
            settings.BOTHELP_RETENTION_SEND_END_HOUR_MSK,
            settings.BOTHELP_REVIEW_INTERVAL_SECONDS,
            settings.BOTHELP_REVIEW_BATCH_SIZE,
        )

    logger.info("app_startup_complete env=%s", settings.APP_ENV)

    yield

    # ── Shutdown ─────────────────────────────────────────────────────────────
    if settings.KICK_ON_EXPIRE and hasattr(app.state, "kick_task"):
        app.state.kick_task.cancel()
        try:
            await app.state.kick_task
        except asyncio.CancelledError:
            pass

    if hasattr(app.state, "gsheet_task"):
        app.state.gsheet_task.cancel()
        try:
            await app.state.gsheet_task
        except asyncio.CancelledError:
            pass

    if hasattr(app.state, "bothelp_status_sync_task"):
        app.state.bothelp_status_sync_task.cancel()
        try:
            await app.state.bothelp_status_sync_task
        except asyncio.CancelledError:
            pass

    if hasattr(app.state, "club_lifecycle_task"):
        app.state.club_lifecycle_task.cancel()
        try:
            await app.state.club_lifecycle_task
        except asyncio.CancelledError:
            pass

    await bot.session.close()
    from app.services.bothelp_api import get_bothelp_client
    if get_bothelp_client.cache_info().currsize:
        await get_bothelp_client().aclose()
        get_bothelp_client.cache_clear()
    logger.info("app_shutdown_complete")


# ─────────────────────────────────────────────────────────────────────────────
# App factory
# ─────────────────────────────────────────────────────────────────────────────


def create_app() -> FastAPI:
    settings = get_settings()

    app = FastAPI(
        title="EasySteps Backend",
        version="0.1.0",
        # Disable docs in production to avoid leaking API structure.
        docs_url="/docs" if settings.APP_ENV == "dev" else None,
        redoc_url="/redoc" if settings.APP_ENV == "dev" else None,
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],  # TODO: restrict to known origins in production
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def log_requests(request, call_next):
        if request.url.path.startswith("/payments"):
            body = await request.body()
            logger.info(
                "incoming_request path=%s body=%s",
                request.url.path,
                body[:500],
            )
        response = await call_next(request)
        return response

    # ── Static routers ────────────────────────────────────────────────────────
    from app.api.routes.health import router as health_router
    from app.api.routes.admin import router as admin_router
    from app.api.routes.payments import router as payments_router
    from app.api.routes.pay_redirect import router as pay_redirect_router
    from app.api.routes.subscriptions import router as subscriptions_router

    app.include_router(health_router)
    app.include_router(admin_router)
    app.include_router(payments_router)
    app.include_router(pay_redirect_router)
    app.include_router(subscriptions_router)

    # ── Dynamic-path routes ───────────────────────────────────────────────────
    # These paths come from env vars and MUST match what is registered with
    # Telegram / Lava, so we register them programmatically.

    from app.api.routes.lava_webhook import lava_webhook_handler

    app.add_api_route(
        settings.LAVA_WEBHOOK_PATH,
        lava_webhook_handler,
        methods=["POST"],
        tags=["lava"],
        summary="Lava.top payment webhook",
    )

    from app.bots.access_bot.webhook import access_bot_webhook_handler

    app.add_api_route(
        settings.ACCESS_BOT_WEBHOOK_PATH,
        access_bot_webhook_handler,
        methods=["POST"],
        tags=["access-bot"],
        summary="Telegram Access Bot webhook",
    )

    from app.api.routes.bothelp_webhook import bothelp_webhook_handler

    app.add_api_route(
        settings.BOTHELP_WEBHOOK_PATH,
        bothelp_webhook_handler,
        methods=["POST"],
        tags=["bothelp"],
        summary="BotHelp subscriber mapping webhook",
    )

    return app


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────


async def _set_telegram_webhook(settings: Settings, bot) -> None:
    webhook_url = (
        settings.APP_PUBLIC_BASE_URL.rstrip("/") + settings.ACCESS_BOT_WEBHOOK_PATH
    )
    await bot.set_webhook(
        url=webhook_url,
        secret_token=settings.ACCESS_BOT_SECRET_TOKEN,
        allowed_updates=["chat_join_request"],
        drop_pending_updates=True,
    )
    logger.info("telegram_webhook_registered url=%s", webhook_url)


async def _kick_loop(settings: Settings) -> None:
    """Persist expiry independently; optionally notify and remove Telegram members."""
    while True:
        try:
            await _run_expiry_job()
        except Exception:
            logger.exception("expiry_job_error")
        if settings.KICK_ON_EXPIRE:
            try:
                await _run_notify_job(settings)
            except Exception:
                logger.exception("notify_job_error")
            try:
                await _run_kick_job(settings)
            except Exception:
                logger.exception("kick_job_error")
        await asyncio.sleep(settings.KICK_CRON_SECONDS)


async def _run_expiry_job() -> int:
    from app.core.time import utcnow
    from app.db.repo import EntitlementRepo
    from app.db.session import AsyncSessionFactory

    async with AsyncSessionFactory() as db:
        count = await EntitlementRepo(db).expire_access(utcnow())
        await db.commit()
    if count:
        logger.info("access_expired count=%d", count)
    return count


async def _run_notify_job(settings: Settings) -> None:
    """Send pre-expiry and post-kick notification steps through BotHelp."""
    from sqlalchemy import select

    from app.core.time import utcnow
    from app.db.models import User
    from app.db.repo import EntitlementRepo
    from app.db.session import AsyncSessionFactory
    from app.services.bothelp_api import get_bothelp_client, BotHelpAPIError

    steps_map = settings.notify_steps_map
    post_kick_hours_map = settings.notify_post_kick_hours_map
    if (not steps_map and not post_kick_hours_map) or not settings.BOTHELP_CLIENT_ID:
        return  # notifications not configured

    bothelp = get_bothelp_client()
    now = utcnow()
    total_sent = 0

    async with AsyncSessionFactory() as db:
        ent_repo = EntitlementRepo(db)

        # Disjoint remaining-day windows prevent sending outdated reminders.
        for days in sorted(steps_map.keys(), reverse=True):
            step_referral = steps_map[days]
            expiring = await ent_repo.get_expiring_soon(now, days)

            for ent in expiring:
                if not _should_send_expiry_notification(ent.duration_days, days):
                    continue
                result = await db.execute(select(User).where(User.id == ent.user_id))
                user: User | None = result.scalar_one_or_none()
                if not user or not user.bothelp_subscriber_id:
                    continue
                try:
                    await bothelp.trigger_bot_step(
                        bothelp_subscriber_id=user.bothelp_subscriber_id,
                        bot_referral=settings.BOTHELP_BOT_REFERRAL,
                        step_referral=step_referral,
                    )
                    ent.expiry_notified_days = days
                    total_sent += 1
                except BotHelpAPIError:
                    logger.warning(
                        "notify_failed tg_id=%d bothelp_id=%d days=%d",
                        user.telegram_user_id,
                        user.bothelp_subscriber_id,
                        days,
                    )

        # Process thresholds 10 and 72 hours after a successful Telegram kick.
        for hours in sorted(post_kick_hours_map.keys(), reverse=True):
            step_referral = post_kick_hours_map[hours]
            kicked = await ent_repo.get_kicked_since_hours(now, hours)

            for ent in kicked:
                if not _should_send_post_kick_notification(ent.duration_days, hours):
                    continue
                result = await db.execute(select(User).where(User.id == ent.user_id))
                user: User | None = result.scalar_one_or_none()
                if not user or not user.bothelp_subscriber_id:
                    continue
                try:
                    await bothelp.trigger_bot_step(
                        bothelp_subscriber_id=user.bothelp_subscriber_id,
                        bot_referral=settings.BOTHELP_BOT_REFERRAL,
                        step_referral=step_referral,
                    )
                    ent.last_post_kick_hours = hours
                    total_sent += 1
                except BotHelpAPIError:
                    logger.warning(
                        "notify_failed tg_id=%d bothelp_id=%d post_kick_hours=%d",
                        user.telegram_user_id,
                        user.bothelp_subscriber_id,
                        hours,
                    )

        await db.commit()

    if total_sent:
        logger.info("notify_job_complete sent=%d", total_sent)


def _should_send_expiry_notification(duration_days: int | None, days_before: int) -> bool:
    """Notification policy: all plans get 3-day, 2-day, and 1-day reminders."""
    return days_before in {1, 2, 3}


def _should_send_post_kick_notification(
    duration_days: int | None, hours_after: int
) -> bool:
    """Post-kick policy: send after 10 hours and 3 days for all plans."""
    return hours_after in {10, 72}


async def _run_kick_job(settings: Settings) -> None:
    from sqlalchemy import select

    from app.bots.access_bot.bot import get_bot
    from app.core.time import utcnow
    from app.db.models import Entitlement, EntitlementStatus, User
    from app.db.repo import EntitlementRepo
    from app.db.session import AsyncSessionFactory
    from app.services.telegram_access import TelegramAccessService

    now = utcnow()
    grace_cutoff = now - timedelta(seconds=settings.KICK_GRACE_SECONDS)

    async with AsyncSessionFactory() as db:
        ent_repo = EntitlementRepo(db)
        pending_ids = await ent_repo.get_pending_kick_ids(grace_cutoff)
        await db.commit()

        if not pending_ids:
            return

        bot = get_bot()
        tg_svc = TelegramAccessService(bot, settings.TG_CHANNEL_ID)
        kicked_count = 0

        for entitlement_id in pending_ids:
            # Lock/recheck each record, not a stale batch. Renewals then cannot race a kick.
            result = await db.execute(
                select(Entitlement, User).join(User, User.id == Entitlement.user_id).where(
                    Entitlement.id == entitlement_id,
                    Entitlement.product_key == "club",
                    Entitlement.status == EntitlementStatus.inactive,
                    Entitlement.kick_pending.is_(True),
                    Entitlement.active_until <= utcnow() - timedelta(seconds=settings.KICK_GRACE_SECONDS),
                ).with_for_update(of=Entitlement, skip_locked=True)
            )
            row = result.one_or_none()
            if row is None:
                continue
            ent, user = row
            if await tg_svc.kick_and_unban(user.telegram_user_id):
                _mark_entitlement_kicked(ent, utcnow())
                kicked_count += 1
            await db.commit()

    logger.info(
        "kick_job_complete candidates=%d kicked=%d",
        len(pending_ids),
        kicked_count,
    )


def _mark_entitlement_kicked(entitlement: Any, kicked_at: datetime) -> None:
    """Persist Telegram removal or confirmed absence, never an assumed exit date."""
    from app.db.models import EntitlementStatus

    entitlement.status = EntitlementStatus.inactive
    entitlement.kick_pending = False
    entitlement.kicked_at = kicked_at
    entitlement.retention_next_message_at = None
    entitlement.retention_next_message_index = 0
    entitlement.review_mailing_state = None
    entitlement.review_mailing_synced_at = None
    entitlement.updated_at = kicked_at


# ─────────────────────────────────────────────────────────────────────────────
# ASGI entry-point
# ─────────────────────────────────────────────────────────────────────────────

app = create_app()

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=_settings.APP_HOST,
        port=_settings.APP_PORT,
        reload=_settings.APP_ENV == "dev",
    )
