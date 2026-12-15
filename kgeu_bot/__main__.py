import asyncio
import logging
import os
from pathlib import Path

import aiohttp
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import BotCommand
from aiogram.utils.token import TokenValidationError

from .handlers import create_router
from .kgeu import BASE_URL, KgeuClient
from .message_pacing import MessagePacing
from .service import Delivery, Schedules
from .store import Store

logger = logging.getLogger(__name__)
COMMANDS = [
    BotCommand(command="start", description="Открыть меню"),
    BotCommand(command="today", description="Расписание на сегодня"),
    BotCommand(command="tomorrow", description="Расписание на завтра"),
    BotCommand(command="week", description="Расписание на эту неделю"),
    BotCommand(command="teacher", description="Расписание преподавателя"),
    BotCommand(command="group", description="Выбрать группу"),
    BotCommand(command="notifications", description="Настроить уведомления"),
]


async def serve():
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Укажите BOT_TOKEN в окружении.")
    try:
        instance = Bot(token=token)
    except TokenValidationError:
        raise SystemExit("Проверьте BOT_TOKEN.") from None

    database = Path(os.environ.get("BOT_DATABASE", "data/bot.sqlite3"))
    store = Store(database)
    try:
        async with instance as bot, aiohttp.ClientSession(
            base_url=BASE_URL,
            headers={"Accept": "application/json"},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as session:
            client = KgeuClient(session)
            schedules = Schedules(client, store)
            dispatcher = Dispatcher(events_isolation=SimpleEventIsolation())
            router = create_router(store, schedules)
            router.message.middleware(MessagePacing())
            dispatcher.include_router(router)
            try:
                await bot.delete_webhook(drop_pending_updates=False)
                await bot.set_my_commands(COMMANDS)
            except TelegramAPIError as error:
                raise SystemExit(f"Telegram недоступен при запуске ({type(error).__name__}).") from None
            logger.info("Starting Telegram polling and KGEU scheduler")
            try:
                async with asyncio.TaskGroup() as background:
                    tasks = [
                        background.create_task(schedules.run_scheduler()),
                        background.create_task(schedules.refresh_catalog()),
                        background.create_task(Delivery(bot, store).run()),
                    ]
                    try:
                        await dispatcher.start_polling(bot, close_bot_session=False, tasks_concurrency_limit=32)
                    finally:
                        for task in tasks:
                            task.cancel()
            finally:
                await client.close()
    finally:
        store.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(serve())
