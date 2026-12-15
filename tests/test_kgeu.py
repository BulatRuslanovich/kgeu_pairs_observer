import unittest
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock
from xml.etree.ElementTree import fromstring

from aiogram.utils.formatting import Bold

from kgeu_bot.kgeu import KgeuClient, SourceUnavailable, UndatedSchedule, parse_catalog, parse_week
from kgeu_bot.messages import format_lesson, schedule_blocks, split_message
from kgeu_bot.model import MOSCOW, Group, Lesson, Schedule, Teacher, academic_year, search_groups
from kgeu_bot.service import Schedules
from kgeu_bot.store import Store

MONDAY = date(2026, 11, 23)
WEDNESDAY = date(2026, 11, 25)
SUNDAY = date(2026, 11, 29)
NOW = datetime(2026, 11, 25, 8, tzinfo=MOSCOW)
GROUP = Group(14664, "ИМСм-1-26", "ИАТЭ")


def row(day: date | None, start: str = "16:40", end: str = "18:10", **fields):
    return {
        "код": 7614394,
        "дата": f"{day}T00:00:00" if day is not None else None,
        "начало": start,
        "конец": end,
        "дисциплина": "лек Инжиниринг медицинских технических систем",
        "преподаватель": "Корнилов В.Ю.",
        "аудитория": "А314",
        "номерПодгруппы": 0,
        "замена": False,
        **fields,
    }


def payload(rows, start=MONDAY, cyclical=False):
    return {"state": 1, "data": {
        "isCyclicalSchedule": cyclical,
        "rasp": rows,
        "info": {
            "group": {"groupID": GROUP.id},
            "date": f"{start}T00:00:00",
            "lastDate": f"{start + timedelta(days=7)}T00:00:00",
        },
    }}


class SourceTests(unittest.IsolatedAsyncioTestCase):
    async def test_teacher_week_checks_teacher_code_and_preserves_groups(self):
        client = KgeuClient(None, clock=lambda: NOW)
        teacher = Teacher(26, "Абдулин Сергей Айдарович")
        data = payload([row(WEDNESDAY, кодПреподавателя=26, группа=name) for name in ("А", "Б")])
        data["data"]["info"].update(group={"groupID": None}, prepod={"name": "Абдулин С. А.", "userID": 1232})
        client._get = AsyncMock(return_value=data)
        result = await client.schedules(teacher, [WEDNESDAY])
        client._get.assert_awaited_once_with("/api/Rasp", {
            "idTeacher": 26, "sdate": "2026-11-23", "year": "2026-2027",
        })
        self.assertEqual([lesson.group for lesson in result[WEDNESDAY].lessons], ["А", "Б"])
        data["data"]["rasp"][0]["кодПреподавателя"] = 99
        with self.assertRaises(SourceUnavailable):
            parse_week(data, teacher, NOW)

    async def test_week_fetch_filters_dates_and_covers_sunday(self):
        client = KgeuClient(None, clock=lambda: NOW)
        first = row(WEDNESDAY)
        second = row(WEDNESDAY, "18:20", "19:50", номерПодгруппы=2)
        third = row(WEDNESDAY, "20:00", "21:30")
        client._get = AsyncMock(return_value=payload([
            third, row(WEDNESDAY + timedelta(days=1)), second, first, {**first, "код": 9},
        ]))
        results = await client.schedules(GROUP.id, [WEDNESDAY, SUNDAY])
        self.assertEqual([lesson.start for lesson in results[WEDNESDAY].lessons], [
            "16:40", "18:20", "20:00",
        ])
        self.assertEqual(results[WEDNESDAY].lessons[1].subgroup, 2)
        self.assertEqual(results[SUNDAY].lessons, ())
        client._get.assert_awaited_once_with("/api/Rasp", {
            "idGroup": GROUP.id, "sdate": "2026-11-23", "year": "2026-2027",
        })

    async def test_wrong_week_and_upstream_error_are_not_empty_days(self):
        client = KgeuClient(None, clock=lambda: NOW)
        client._get = AsyncMock(return_value=payload([], start=MONDAY + timedelta(days=7)))
        self.assertIsInstance((await client.schedules(GROUP.id, [SUNDAY]))[SUNDAY], SourceUnavailable)
        for malformed in ({"state": -1}, payload(None), payload([row(WEDNESDAY, "99:00")])):
            with self.subTest(response=malformed), self.assertRaises(SourceUnavailable):
                parse_week(malformed, GROUP.id, NOW)

    async def test_undated_templates_are_not_projected(self):
        client = KgeuClient(None, clock=lambda: NOW)
        client._get = AsyncMock(return_value=payload([row(None)], cyclical=True))
        self.assertIsInstance((await client.schedules(GROUP.id, [WEDNESDAY]))[WEDNESDAY], UndatedSchedule)
        client._get.return_value = payload([row(None), row(WEDNESDAY)], cyclical=True)
        mixed = await client.schedules(GROUP.id, [WEDNESDAY, SUNDAY])
        self.assertEqual(len(mixed[WEDNESDAY].lessons), 1)
        self.assertIsInstance(mixed[SUNDAY], UndatedSchedule)

    async def test_year_boundary(self):
        before, after = date(2026, 7, 31), date(2026, 8, 1)
        self.assertEqual(academic_year(before), "2025-2026")
        self.assertEqual(academic_year(after), "2026-2027")
        client = KgeuClient(None, clock=lambda: NOW)
        client._get = AsyncMock(side_effect=[
            payload([row(before)], start=date(2026, 7, 27)),
            payload([], start=date(2026, 8, 3)),
            payload([row(after)], start=after),
        ])
        result = await client.schedules(GROUP.id, [before, after])
        self.assertEqual([len(result[day].lessons) for day in (before, after)], [1, 1])
        self.assertEqual([
            (call.args[1]["year"], call.args[1]["sdate"]) for call in client._get.await_args_list
        ], [
            ("2025-2026", "2026-07-27"), ("2026-2027", "2026-07-27"), ("2026-2027", "2026-08-01"),
        ])

    def test_catalog_search(self):
        groups = parse_catalog({"state": 1, "data": [
            {"id": 2, "name": "ИМСм-1-26 (1)", "facul": "ИАТЭ"},
            {"id": GROUP.id, "name": GROUP.name, "facul": GROUP.faculty},
            {"id": 3, "name": GROUP.name, "facul": "ИЦТЭ"},
            {"id": 4, "name": "Нет"},
        ]})
        matches, total = search_groups(groups, "имсм – 1‑26")
        self.assertEqual(total, 3)
        self.assertEqual([group.label for group in matches], [
            "ИМСм-1-26 · ИАТЭ", "ИМСм-1-26 · ИЦТЭ", "ИМСм-1-26 (1) · ИАТЭ",
        ])

    async def test_stale_cache_and_rate_limited_catalog_refresh(self):
        with TemporaryDirectory() as workspace, closing(Store(Path(workspace) / "test.sqlite3")) as store:
            old = NOW - timedelta(days=2)
            store.save_catalog("2026-2027", old, [GROUP])
            store.save_schedule(GROUP.id, Schedule(WEDNESDAY, (), old))
            client = KgeuClient(None, clock=lambda: NOW)
            client._get = AsyncMock(side_effect=SourceUnavailable("timeout"))
            service = Schedules(client, store, clock=lambda: NOW)
            self.assertTrue((await service.catalog()).stale)
            self.assertTrue((await service.catalog()).stale)
            self.assertEqual(client._get.await_count, 1)
            result = await service.manual(GROUP.id, [WEDNESDAY, SUNDAY])
            self.assertTrue(result[WEDNESDAY].stale)
            self.assertIsInstance(result[SUNDAY], SourceUnavailable)

    def test_message_size_preserves_unicode(self):
        body = "🔧<&>" * 1300
        parts = split_message([Bold(body)])
        decoded = ["".join(fromstring(f"<root>{part}</root>").itertext()) for part in parts]
        self.assertEqual("".join(decoded), body)
        self.assertTrue(all(len(part.encode("utf-16-le")) // 2 <= 4096 for part in decoded))

        blocks = split_message([Bold("А" * 4094), Bold("Б" * 4)])
        self.assertEqual(blocks, [f"<b>{'А' * 4094}</b>", "<b>ББББ</b>"])

    def test_lesson_markup_escapes_source_strings(self):
        lesson = Lesson("16:40", "18:10", "лек C++ <iostream>", "Иванов & Петров", "А<1>")
        html = format_lesson(lesson).as_html()
        self.assertIn("16:40–18:10 · ауд. <b>А&lt;1&gt;</b> · <i>Лекция</i>", html)
        self.assertIn("<b>C++ &lt;iostream&gt;</b>", html)
        self.assertIn("\nИванов &amp; Петров", html)
        another = replace(lesson, start="18:20", end="19:50")
        blocks = schedule_blocks(Schedule(WEDNESDAY, (lesson, another), NOW))
        self.assertEqual(len(blocks), 1)
        markup = split_message(blocks)[0]
        quote = fromstring(f"<root>{markup}</root>").find("blockquote")
        self.assertIsNotNone(quote)
        self.assertIn("18:20–19:50", "".join(quote.itertext()))
        self.assertEqual(markup.count("16:40–18:10"), 1)
        self.assertIn("<b>Семинар</b>", format_lesson(replace(lesson, subject="Семинар")).as_html())
        empty = schedule_blocks(Schedule(WEDNESDAY, (), NOW, stale=True))[0].as_html()
        self.assertIn("<i>В сохранённой версии пар нет.</i>", empty)
