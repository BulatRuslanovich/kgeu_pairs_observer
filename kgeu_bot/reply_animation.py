from asyncio import sleep

from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.methods import SendMessageDraft
from aiogram.types import InlineKeyboardMarkup, Message, ReplyKeyboardMarkup

DRAFT_PAUSE = 0.25


async def animated_answer(
    message: Message,
    text: str,
    *,
    reply: bool = False,
    reply_markup: InlineKeyboardMarkup | ReplyKeyboardMarkup | None = None,
):
    bot = message.bot
    assert bot is not None
    try:
        for end in (len(text) // 3, 2 * len(text) // 3):
            if not end:
                continue
            await bot(
                SendMessageDraft(
                    chat_id=message.chat.id,
                    message_thread_id=message.message_thread_id if message.is_topic_message else None,
                    draft_id=message.message_id,
                    text=text[:end],
                ),
                request_timeout=2,
            )
            await sleep(DRAFT_PAUSE)
    except TelegramRetryAfter as error:
        await sleep(error.retry_after)
    except TelegramAPIError:
        pass
    send = message.reply if reply else message.answer
    await send(text, reply_markup=reply_markup)
