import asyncio
import json
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from email.utils import parsedate_to_datetime

import aiohttp

from .model import Group, Lesson, Schedule, Teacher, academic_year, monday, now_moscow

BASE_URL = "https://kabinet.kgeu.ru"


class SourceUnavailable(Exception):
    pass


class UndatedSchedule(SourceUnavailable):
    pass


def clean_text(value: str | None) -> str:
    if value is None:
        return ""
    return " ".join(value.split())


def wire_date(value: str) -> date:
    return datetime.fromisoformat(value).date()


def wire_time(row: dict, field: str, fallback: str) -> str:
    value = row.get(field)
    parsed = time.fromisoformat(value) if value else datetime.fromisoformat(row[fallback]).time()
    return parsed.strftime("%H:%M")


def data_field(payload):
    if not isinstance(payload, dict) or payload.get("state") != 1 or "data" not in payload:
        raise SourceUnavailable("API отклонил запрос")
    return payload["data"]


def parse_catalog(payload) -> list[Group]:
    try:
        rows = data_field(payload)
        if not isinstance(rows, list) or not rows:
            raise TypeError
        groups = {}
        for row in rows:
            group = Group(row["id"], clean_text(row["name"]), clean_text(row.get("facul")))
            if type(group.id) is not int or group.id <= 0 or not group.name:
                raise ValueError
            if group.name.casefold() != "нет":
                groups[group.id] = group
        if not groups:
            raise ValueError
        return list(groups.values())
    except (AttributeError, TypeError, ValueError, KeyError) as error:
        raise SourceUnavailable("Некорректный каталог групп") from error


@dataclass(frozen=True)
class Week:
    start: date | None
    end: date | None
    days: dict[date, tuple[Lesson, ...]]
    checked_at: datetime

    def covers(self, day: date) -> bool:
        if self.start is None or self.end is None:
            return day in self.days
        return self.start <= day < self.end


def parse_week(payload, target: int | Teacher, checked_at: datetime) -> Week:
    try:
        data = data_field(payload)
        info = data["info"]
        rows = data["rasp"]
        cyclical = data["isCyclicalSchedule"]
        teacher = isinstance(target, Teacher)
        if teacher:
            # prepod.userID identifies a user account, not the teacher catalog entry.
            if not clean_text(info["prepod"]["name"]):
                raise ValueError
        elif info["group"]["groupID"] != target:
            raise ValueError
        if not isinstance(rows, list) or type(cyclical) is not bool:
            raise ValueError

        by_day: dict[date, dict[Lesson, Lesson]] = {}
        for row in rows:
            if cyclical and row.get("дата") is None:
                continue

            if teacher and row["кодПреподавателя"] != target.id:
                raise ValueError
            day = wire_date(row["дата"])
            subject = clean_text(row["дисциплина"])
            subgroup = row.get("номерПодгруппы") or 0
            replacement = row.get("замена", False)
            if not subject or type(subgroup) is not int or subgroup < 0 or type(replacement) is not bool:
                raise ValueError
            source_id = row.get("код")
            lesson = Lesson(
                wire_time(row, "начало", "датаНачала"),
                wire_time(row, "конец", "датаОкончания"),
                subject,
                clean_text(row.get("преподаватель")),
                clean_text(row.get("аудитория")),
                subgroup,
                replacement,
                source_id if type(source_id) is int else None,
                group=clean_text(row.get("группа")) if teacher else "",
            )
            lessons = by_day.setdefault(day, {})
            previous = lessons.get(lesson)
            if previous is None or (
                lesson.source_id is not None
                and (previous.source_id is None or lesson.source_id < previous.source_id)
            ):
                lessons[lesson] = lesson

        if cyclical and not by_day:
            raise UndatedSchedule("КГЭУ вернул только расписание без дат")
        start = wire_date(info["date"]) if info.get("date") else None
        end = wire_date(info["lastDate"]) if info.get("lastDate") else None
        if not cyclical and (start is None or end is None or start >= end):
            raise ValueError
        # Explicit dates in a cyclical feed are usable, but absence never proves a day is empty.
        return Week(
            None if cyclical else start,
            None if cyclical else end,
            {day: tuple(sorted(lessons.values())) for day, lessons in by_day.items()},
            checked_at,
        )
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise SourceUnavailable("Некорректный ответ расписания") from error


def retry_after(value: str | None) -> float:
    if value:
        try:
            if value.isdecimal():
                return float(value)
            until = parsedate_to_datetime(value)
            return max(0, (until - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            pass
    return 60


class KgeuClient:
    def __init__(self, session: aiohttp.ClientSession, clock=now_moscow):
        self.session = session
        self.clock = clock
        self.rate_lock = asyncio.Lock()
        self.connections = asyncio.Semaphore(4)
        self.next_request = 0.0
        self.pause_until = 0.0
        self.loading: dict[tuple[int | Teacher, str, date], asyncio.Task[Week]] = {}

    async def _get(self, path: str, params: dict):
        loop = asyncio.get_running_loop()
        failure = "Нет ответа КГЭУ"
        for delay in (0, 1, 3):
            if delay:
                await asyncio.sleep(delay)
            async with self.connections:
                async with self.rate_lock:
                    wait = max(self.next_request, self.pause_until) - loop.time()
                    if wait > 8:
                        raise SourceUnavailable("КГЭУ ограничил частоту запросов")
                    if wait > 0:
                        await asyncio.sleep(wait)
                    if self.pause_until > loop.time():
                        raise SourceUnavailable("КГЭУ ограничил частоту запросов")
                    self.next_request = loop.time() + 1
                try:
                    async with self.session.get(path, params=params) as response:
                        if response.status == 200:
                            return await response.json()
                        failure = f"Ответ КГЭУ HTTP {response.status}"
                        if response.status == 429:
                            pause = retry_after(response.headers.get("Retry-After"))
                            self.pause_until = max(self.pause_until, loop.time() + pause)
                        elif response.status != 408 and response.status < 500:
                            raise SourceUnavailable(failure)
                except (aiohttp.ClientError, asyncio.TimeoutError, json.JSONDecodeError, UnicodeError) as error:
                    failure = f"Ошибка запроса КГЭУ ({type(error).__name__})"
        raise SourceUnavailable(failure)

    async def catalog(self, year: str) -> list[Group]:
        return parse_catalog(await self._get("/api/raspGrouplist", {"year": year}))

    async def teachers(self, year: str) -> list[Teacher]:
        rows = data_field(await self._get("/api/raspTeacherlist", {"year": year}))
        try:
            if not isinstance(rows, list) or not rows:
                raise ValueError
            teachers = []
            for row in rows:
                teacher = Teacher(row["id"], clean_text(row["name"]))
                if type(teacher.id) is not int or teacher.id <= 0 or not teacher.name:
                    raise ValueError
                teachers.append(teacher)
            return teachers
        except (AttributeError, TypeError, ValueError, KeyError) as error:
            raise SourceUnavailable("Некорректный каталог преподавателей") from error

    async def _load_week(self, target: int | Teacher, year: str, anchor: date) -> Week:
        params = {"idTeacher": target.id} if isinstance(target, Teacher) else {"idGroup": target}
        payload = await self._get("/api/Rasp", {
            **params,
            "sdate": anchor.isoformat(),
            "year": year,
        })
        return parse_week(payload, target, self.clock())

    async def _week(self, target: int | Teacher, year: str, anchor: date) -> Week:
        key = (target, year, anchor)
        task = self.loading.get(key)
        if task is None:
            task = asyncio.create_task(self._load_week(*key))
            self.loading[key] = task

            def completed(finished: asyncio.Task):
                self.loading.pop(key, None)
                if not finished.cancelled():
                    finished.exception()

            task.add_done_callback(completed)
        return await asyncio.shield(task)

    async def close(self):
        tasks = tuple(self.loading.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def schedules(self, target: int | Teacher, days: list[date]) -> dict[date, Schedule | SourceUnavailable]:
        loaded: dict[tuple[str, date], Week | SourceUnavailable] = {}
        result = {}

        async def load(year: str, anchor: date) -> Week | SourceUnavailable:
            key = (year, anchor)
            if key not in loaded:
                try:
                    loaded[key] = await self._week(target, year, anchor)
                except SourceUnavailable as error:
                    loaded[key] = error
            return loaded[key]

        for day in days:
            year, anchor = academic_year(day), monday(day)
            week = await load(year, anchor)
            if academic_year(anchor) != year and (
                isinstance(week, SourceUnavailable) or not week.covers(day)
            ):
                week = await load(year, day)
            if isinstance(week, SourceUnavailable):
                result[day] = week
            elif week.covers(day):
                result[day] = Schedule(day, week.days.get(day, ()), week.checked_at)
            elif week.start is None:
                result[day] = UndatedSchedule("КГЭУ не подтвердил расписание на эту дату")
            else:
                result[day] = SourceUnavailable("Ответ КГЭУ не покрывает нужную дату")
        return result
