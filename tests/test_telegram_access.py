from unittest.mock import AsyncMock
from types import SimpleNamespace

import pytest
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import GetChatMember

from app.services.telegram_access import TelegramAccessService


async def test_kick_and_unban_reports_success() -> None:
    bot = AsyncMock()
    bot.get_chat_member.return_value = SimpleNamespace(status=ChatMemberStatus.MEMBER)
    service = TelegramAccessService(bot, channel_id=-100123)

    succeeded = await service.kick_and_unban(123456)

    assert succeeded is True
    bot.ban_chat_member.assert_awaited_once_with(
        chat_id=-100123,
        user_id=123456,
    )
    bot.unban_chat_member.assert_awaited_once_with(
        chat_id=-100123,
        user_id=123456,
        only_if_banned=True,
    )


async def test_kick_and_unban_reports_failure() -> None:
    bot = AsyncMock()
    bot.get_chat_member.return_value = SimpleNamespace(status=ChatMemberStatus.MEMBER)
    bot.ban_chat_member.side_effect = RuntimeError("telegram unavailable")
    service = TelegramAccessService(bot, channel_id=-100123)

    succeeded = await service.kick_and_unban(123456)

    assert succeeded is False
    bot.unban_chat_member.assert_not_awaited()


@pytest.mark.parametrize("status, is_member", [
    (ChatMemberStatus.LEFT, False), (ChatMemberStatus.RESTRICTED, False),
])
async def test_confirmed_absence_is_success_without_ban(status, is_member):
    bot = AsyncMock()
    bot.get_chat_member.return_value = SimpleNamespace(status=status, is_member=is_member)
    assert await TelegramAccessService(bot, -100123).kick_and_unban(123456) is True
    bot.ban_chat_member.assert_not_awaited()
    bot.unban_chat_member.assert_not_awaited()


@pytest.mark.parametrize("unban_success", [True, False])
async def test_already_banned_user_must_be_unbanned(unban_success):
    bot = AsyncMock()
    bot.get_chat_member.return_value = SimpleNamespace(status=ChatMemberStatus.KICKED)
    bot.unban_chat_member.return_value = unban_success
    assert await TelegramAccessService(bot, -100123).kick_and_unban(123456) is unban_success
    bot.ban_chat_member.assert_not_awaited()
    bot.unban_chat_member.assert_awaited_once_with(
        chat_id=-100123, user_id=123456, only_if_banned=True,
    )


@pytest.mark.parametrize("status", [ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR, "unknown"])
async def test_unconfirmed_or_protected_member_is_not_marked_removed(status):
    bot = AsyncMock()
    bot.get_chat_member.return_value = SimpleNamespace(status=status)
    assert not await TelegramAccessService(bot, -100123).kick_and_unban(123456)
    bot.ban_chat_member.assert_not_awaited()
    bot.unban_chat_member.assert_not_awaited()


async def test_participant_id_invalid_is_not_confirmed_absence():
    bot = AsyncMock()
    bot.get_chat_member.side_effect = TelegramBadRequest(
        method=GetChatMember(chat_id=-100123, user_id=123456),
        message="PARTICIPANT_ID_INVALID",
    )
    assert not await TelegramAccessService(bot, -100123).kick_and_unban(123456)
    bot.ban_chat_member.assert_not_awaited()
    bot.unban_chat_member.assert_not_awaited()


async def test_restricted_current_member_is_still_removed():
    bot = AsyncMock()
    bot.get_chat_member.return_value = SimpleNamespace(status=ChatMemberStatus.RESTRICTED, is_member=True)
    assert await TelegramAccessService(bot, -100123).kick_and_unban(123456)
    bot.ban_chat_member.assert_awaited_once()
    bot.unban_chat_member.assert_awaited_once()
