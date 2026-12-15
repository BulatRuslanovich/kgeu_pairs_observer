import asyncio
import logging
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError, TelegramNotFound,
    TelegramRetryAfter, TelegramServerError,
)

from .kgeu import KgeuClient, SourceUnavailable
from .model import MOSCOW, Group, Schedule, Teacher, academic_year, now_moscow
from .store import CHECK_INTERVAL, END_OF_DELIVERY, MORNING, Store

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Catalog:
    year: str
    groups: list[Group]
    stale: bool = False


class Schedules:
    def __init__(self, client: KgeuClient, store: Store, clock=now_moscow):
        self.client = client
        self.store = store
        self.clock = clock
        self.teacher_lock = asyncio.Lock()
        self.teacher_cache: tuple[str, datetime, list[Teacher]] | None = None
        self.catalog_lock = asyncio.Lock()
        self.catalog_retry: tuple[str, datetime] | None = None

    async def catalog(self) -> Catalog:
        async with self.catalog_lock:
            now = self.clock()
            year = academic_year(now.date())
            cache = self.store.read_catalog(year)
            if cache and cache[0] == year and now - cache[1] < timedelta(days=1):
                return Catalog(year, cache[2])
            if not self.catalog_retry or (
                year != self.catalog_retry[0] or now >= self.catalog_retry[1]
            ):
                try:
                    groups = await self.client.catalog(year)
                except SourceUnavailable as error:
                    logger.warning("Catalog request failed: %s", error)
                    self.catalog_retry = (year, now + CHECK_INTERVAL)
                else:
                    self.store.save_catalog(year, self.clock(), groups)
                    self.catalog_retry = None
                    return Catalog(year, groups)
            if cache:
                return Catalog(cache[0], cache[2], stale=True)
            raise SourceUnavailable("Каталог групп сейчас недоступен")

    async def teachers(self) -> tuple[str, list[Teacher]]:
        async with self.teacher_lock:
            now = self.clock()
            year = academic_year(now.date())
            cache = self.teacher_cache
            if cache and cache[0] == year and now < cache[1]:
                return year, cache[2]
            try:
                teachers = await self.client.teachers(year)
            except SourceUnavailable:
                if not cache or cache[0] != year:
                    raise
                self.teacher_cache = (year, now + CHECK_INTERVAL, cache[2])
                return year, cache[2]
            self.teacher_cache = (year, now + timedelta(days=1), teachers)
            return year, teachers

    async def manual(
        self, target: int | Teacher, days: list[date],
    ) -> dict[date, Schedule | SourceUnavailable]:
        # Catalog IDs are positive. Reserve negative cache keys for teacher schedules.
        cache_id = -target.id if isinstance(target, Teacher) else target
        now = self.clock()
        cached = {day: self.store.cached_schedule(cache_id, day) for day in days}
        result = {
            day: replace(schedule, stale=False)
            for day, schedule in cached.items()
            if schedule is not None and now - schedule.checked_at < timedelta(seconds=45)
        }
        pending = [day for day in days if day not in result]
        if not pending:
            return result
        for day, response in (await self.client.schedules(target, pending)).items():
            if isinstance(response, Schedule):
                self.store.save_schedule(cache_id, response)
            else:
                response = cached[day] or response
            result[day] = response
        return result

    async def refresh_catalog(self):
        while True:
            try:
                await self.catalog()
            except SourceUnavailable:
                pass  # The failed upstream attempt was logged by catalog().
            await asyncio.sleep(CHECK_INTERVAL.total_seconds())

    async def run_cycle(self, slot: datetime):
        day = slot.date()
        groups = iter(self.store.active_groups())

        async def check_groups():
            for group_id in groups:
                now = self.clock()
                if now.date() != day or now.time() >= END_OF_DELIVERY:
                    return
                response = (await self.client.schedules(group_id, [day]))[day]
                if isinstance(response, SourceUnavailable):
                    logger.warning("Schedule for group %s on %s unavailable: %s", group_id, day, response)
                    continue
                now = self.clock()
                if now.date() == day and now.time() < END_OF_DELIVERY:
                    count = self.store.apply_check(group_id, response, slot, now)
                    if count:
                        logger.info("Queued %d message(s) for group %s on %s", count, group_id, day)

        async with asyncio.TaskGroup() as tasks:
            for _ in range(8):
                tasks.create_task(check_groups())

    async def run_scheduler(self):
        last_slot = None
        while True:
            now = self.clock()
            slot, next_check = delivery_slot(now)
            if slot is not None and slot != last_slot:
                self.store.prune(now)
                await self.run_cycle(slot)
                last_slot = slot
                continue
            await asyncio.sleep(min(60, max(0, (next_check - now).total_seconds())))


def delivery_slot(now: datetime) -> tuple[datetime | None, datetime]:
    if now.time() < MORNING:
        return None, datetime.combine(now.date(), MORNING, MOSCOW)
    if now.time() >= END_OF_DELIVERY:
        return None, datetime.combine(now.date() + timedelta(days=1), MORNING, MOSCOW)
    slot = now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0)
    return slot, slot + CHECK_INTERVAL


class Delivery:
    def __init__(self, bot: Bot, store: Store, clock=now_moscow):
        self.bot = bot
        self.store = store
        self.clock = clock

    async def send_next(self) -> float:
        entry = self.store.next_delivery(self.clock())
        if entry is None:
            return 1
        entry_id = entry["id"]
        try:
            await self.bot.send_message(entry["chat_id"], entry["text"], parse_mode=entry["parse_mode"])
        except TelegramRetryAfter as error:
            delay = max(1, error.retry_after)
            self.store.retry_delivery(entry_id, self.clock() + timedelta(seconds=delay))
            logger.warning("Telegram requests a delivery pause of %s seconds", delay)
            return delay
        except TelegramForbiddenError:
            self.store.set_enabled(
                entry["chat_id"], False, self.clock(), generation=entry["generation"],
            )
        except (TelegramBadRequest, TelegramNotFound) as error:
            self.store.finish_delivery(entry_id)
            logger.warning("Telegram rejected message %s (%s)", entry_id, type(error).__name__)
        except (TelegramNetworkError, TelegramServerError) as error:
            delay = min(300, 5 * (2 ** min(entry["attempts"], 6)))
            self.store.retry_delivery(entry_id, self.clock() + timedelta(seconds=delay))
            logger.warning("Delivery %s deferred (%s)", entry_id, type(error).__name__)
        else:
            self.store.finish_delivery(entry_id, self.clock() + timedelta(seconds=1))
        return 0.05

    async def run(self):
        while True:
            await asyncio.sleep(await self.send_next())
