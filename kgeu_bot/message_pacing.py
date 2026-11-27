from asyncio import sleep
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from contextlib import suppress
from time import monotonic
from typing import Any

from aiogram import BaseMiddleware
from aiogram.dispatcher.flags import get_flag
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramAPIError
from aiogram.methods import SendChatAction
from aiogram.types import Message

MESSAGE_LIMIT = 6
WINDOW_SECONDS = 10
REPLY_PAUSE = 0.8


class MessagePacing(BaseMiddleware):
    def __init__(self, clock: Callable[[], float] = monotonic):
        self.clock = clock
        self.recent: OrderedDict[int, deque[float]] = OrderedDict()

    async def __call__(
        self,
        handler: Callable[[Message, dict[str, Any]], Awaitable[Any]],
        event: Message,
        data: dict[str, Any],
    ) -> Any:
        now = self.clock()
        cutoff = now - WINDOW_SECONDS
        while self.recent and next(iter(self.recent.values()))[-1] <= cutoff:
            self.recent.popitem(last=False)

        chat_id = event.chat.id
        timestamps = self.recent.setdefault(chat_id, deque())
        while timestamps and timestamps[0] <= cutoff:
            timestamps.popleft()
        if len(timestamps) >= MESSAGE_LIMIT:
            return None
        timestamps.append(now)
        self.recent.move_to_end(chat_id)

        if get_flag(data, "typing", default=True):
            with suppress(TelegramAPIError):
                await data["bot"](
                    SendChatAction(chat_id=chat_id, action=ChatAction.TYPING),
                    request_timeout=2,
                )
            await sleep(REPLY_PAUSE)
        return await handler(event, data)
