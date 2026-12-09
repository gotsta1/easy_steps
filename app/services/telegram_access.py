from __future__ import annotations

import logging

from aiogram import Bot
from aiogram.enums import ChatMemberStatus

logger = logging.getLogger(__name__)


class TelegramAccessService:
    """Thin wrapper around Telegram Bot API calls for channel access management."""

    def __init__(self, bot: Bot, channel_id: int) -> None:
        self._bot = bot
        self._channel_id = channel_id

    async def approve_join_request(self, telegram_user_id: int) -> None:
        await self._bot.approve_chat_join_request(
            chat_id=self._channel_id, user_id=telegram_user_id
        )
        logger.info("join_approved telegram_id=%d", telegram_user_id)

    async def decline_join_request(self, telegram_user_id: int) -> None:
        await self._bot.decline_chat_join_request(
            chat_id=self._channel_id, user_id=telegram_user_id
        )
        logger.info("join_declined telegram_id=%d", telegram_user_id)

    async def kick_and_unban(self, telegram_user_id: int) -> bool:
        """
        Confirm absence, or remove a present user with ban + unban.

        This is the standard Telegram trick to remove a member without a
        permanent ban, leaving them able to re-join if they renew.
        """
        try:
            member = await self._bot.get_chat_member(
                chat_id=self._channel_id, user_id=telegram_user_id,
            )
            absent = member.status == ChatMemberStatus.LEFT or (
                member.status == ChatMemberStatus.RESTRICTED
                and member.is_member is False
            )
            if absent:
                logger.info(
                    "user_already_absent telegram_id=%d status=%s",
                    telegram_user_id, member.status,
                )
                return True
            if member.status in {ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR}:
                logger.warning("kick_skipped_protected telegram_id=%d", telegram_user_id)
                return False
            if member.status not in {
                ChatMemberStatus.MEMBER, ChatMemberStatus.RESTRICTED, ChatMemberStatus.KICKED,
            }:
                logger.warning("kick_unknown_membership telegram_id=%d", telegram_user_id)
                return False
            if member.status != ChatMemberStatus.KICKED:
                if not await self._bot.ban_chat_member(
                    chat_id=self._channel_id, user_id=telegram_user_id,
                ):
                    return False
            if not await self._bot.unban_chat_member(
                chat_id=self._channel_id,
                user_id=telegram_user_id,
                only_if_banned=True,
            ):
                return False
            logger.info("user_kicked telegram_id=%d", telegram_user_id)
            return True
        except Exception as exc:
            logger.warning(
                "kick_failed telegram_id=%d error=%s", telegram_user_id, exc
            )
            return False
