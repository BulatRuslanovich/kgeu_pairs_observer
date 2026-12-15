import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendChatAction, SendMessage, SendMessageDraft, SetMessageReaction
from aiogram.types import Update

from kgeu_bot.handlers import create_router
from kgeu_bot.kgeu import SourceUnavailable
from kgeu_bot.message_pacing import MessagePacing
from kgeu_bot.model import MOSCOW, Group, Lesson, Schedule, Teacher
from kgeu_bot.service import Delivery, Schedules, delivery_slot
from kgeu_bot.store import Store

CHAT = 123
GROUP = Group(14664, "ИМСм-1-26", "ИАТЭ")
OTHER = Group(14701, "АУС-1-26", "ИЭЭ")
MORNING = datetime(2026, 11, 25, 8, tzinfo=MOSCOW)
DAY = MORNING.date()
LESSON = Lesson("16:40", "18:10", "Инжиниринг", "Корнилов В.Ю.", "А314", 1, source_id=9)


class TelegramSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.requests = []
        self.failure = None

    async def make_request(self, bot, method, timeout=None):
        self.requests.append(method)
        if self.failure:
            error = self.failure
            self.failure = None
            raise error
        return True

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        raise NotImplementedError

    @property
    def messages(self):
        return [request for request in self.requests if isinstance(request, SendMessage)]


class BotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.workspace = TemporaryDirectory()
        self.path = Path(self.workspace.name) / "bot.sqlite3"
        self.store = Store(self.path)
        self.current = MORNING
        self.clock = lambda: self.current
        self.session = TelegramSession()
        self.bot = Bot("123456:test", session=self.session)
        animation_sleep = patch("kgeu_bot.reply_animation.sleep", new_callable=AsyncMock)
        animation_sleep.start()
        self.addCleanup(animation_sleep.stop)

    def tearDown(self):
        self.store.close()
        self.workspace.cleanup()

    def enroll(self, chat_id=CHAT):
        self.store.select_group(chat_id, GROUP, MORNING - timedelta(days=1))

    def record(self, *lessons):
        slot, _ = delivery_slot(self.current)
        return self.store.apply_check(
            GROUP.id, Schedule(DAY, tuple(sorted(lessons)), self.current), slot, self.current,
        )

    async def test_one_kgeu_fetch_per_group_even_after_restart(self):
        self.enroll()
        self.enroll(CHAT + 1)
        client = AsyncMock()
        client.schedules.return_value = {DAY: Schedule(DAY, (LESSON,), MORNING)}
        await Schedules(client, self.store, self.clock).run_cycle(MORNING)
        client.schedules.assert_awaited_once_with(GROUP.id, [DAY])

        self.store.close()
        self.store = Store(self.path)
        self.assertEqual(self.record(LESSON), 0)
        delivery = Delivery(self.bot, self.store, self.clock)
        await delivery.send_next()
        await delivery.send_next()
        self.assertEqual([message.chat_id for message in self.session.messages], [CHAT, CHAT + 1])
        message = self.session.messages[0]
        self.assertEqual(message.parse_mode, "HTML")
        self.assertIn("<b>Расписание на сегодня</b>", message.text)
        self.assertIn("<blockquote>16:40–18:10 · ауд. <b>А314</b>", message.text)
        self.assertIn("Подгруппа 1", message.text)
        self.store.close()
        self.store = Store(self.path)
        self.assertIsNone(self.store.next_delivery(self.current))
        self.assertEqual(self.record(LESSON), 0)

    async def test_empty_morning_followed_by_late_addition_and_outage(self):
        self.enroll()
        self.assertEqual(self.record(), 0)
        self.current += timedelta(minutes=15)
        self.assertEqual(self.record(LESSON), 1)
        delivery = self.store.next_delivery(self.current)
        self.assertIn("Добавлена пара", delivery["text"])
        self.store.finish_delivery(delivery["id"])
        self.current += timedelta(minutes=15)
        client = AsyncMock()
        client.schedules.return_value = {DAY: SourceUnavailable("timeout")}
        await Schedules(client, self.store, self.clock).run_cycle(self.current)
        self.assertIsNone(self.store.next_delivery(self.current))
        self.assertEqual(self.record(LESSON), 0)

    def test_changes_and_empty_confirmation_survive_restart(self):
        self.enroll()
        self.record(LESSON)
        self.store.finish_delivery(self.store.next_delivery(self.current)["id"])
        self.current += timedelta(minutes=15)
        self.assertEqual(self.record(replace(LESSON, source_id=82)), 0)
        moved = replace(LESSON, start="17:00", room="Б210", teacher="Иванов И.И.")
        self.assertEqual(self.record(moved), 1)
        entry = self.store.next_delivery(self.current)
        self.assertIn("<b>Пара перенесена</b>", entry["text"])
        self.assertIn("<i>Было</i>", entry["text"])
        self.assertIn("<i>Стало</i>", entry["text"])
        self.assertIn("А314", entry["text"])
        self.assertIn("Б210", entry["text"])
        self.assertIn("Иванов И.И.", entry["text"])
        self.store.finish_delivery(entry["id"])
        self.current += timedelta(minutes=15)
        self.assertEqual(self.record(), 0)
        self.store.close()
        self.store = Store(self.path)
        self.assertEqual(self.record(), 0)
        self.current += timedelta(minutes=15)
        self.assertEqual(self.record(), 1)
        self.assertIn("Пара исчезла", self.store.next_delivery(self.current)["text"])

    def test_catchup_excludes_finished_lessons_and_stops_at_22(self):
        self.current = MORNING.replace(hour=17)
        self.store.select_group(CHAT, GROUP, self.current)
        finished = replace(LESSON, start="09:00", end="10:30", subject="Утренняя пара")
        self.assertEqual(self.record(finished, LESSON), 1)
        entry = self.store.next_delivery(self.current)
        self.assertIn("Инжиниринг", entry["text"])
        self.assertNotIn("Утренняя пара", entry["text"])
        self.store.finish_delivery(entry["id"])
        self.current = self.current.replace(hour=18, minute=30)
        self.assertEqual(self.record(replace(finished, room="В102"), LESSON), 0)
        self.assertEqual(delivery_slot(MORNING - timedelta(minutes=1))[1], MORNING)
        self.assertIsNone(delivery_slot(MORNING.replace(hour=22))[0])

    def test_regular_morning_includes_lessons_earlier_than_08(self):
        self.enroll()
        early = replace(LESSON, start="06:30", end="07:59")
        self.assertEqual(self.record(early), 1)
        self.assertIn("06:30–07:59", self.store.next_delivery(self.current)["text"])

    async def test_retry_after_and_block_clear_subscription_queue(self):
        self.enroll()
        self.record(LESSON)
        method = SendMessage(chat_id=CHAT, text="test")
        self.session.failure = TelegramRetryAfter(method=method, message="retry later", retry_after=20)
        delivery = Delivery(self.bot, self.store, self.clock)
        self.assertEqual(await delivery.send_next(), 20)
        self.assertIsNone(self.store.next_delivery(self.current))
        self.current += timedelta(seconds=20)
        self.session.failure = TelegramForbiddenError(method=method, message="blocked")
        await delivery.send_next()
        self.assertFalse(self.store.subscriber(CHAT).enabled)
        self.assertIsNone(self.store.next_delivery(self.current))

    async def test_legacy_outbox_keeps_plain_text_after_upgrade(self):
        self.enroll()
        body = "Старая рассылка <пара> & преподаватель"
        with self.store.db:
            self.store.db.execute("ALTER TABLE outbox DROP COLUMN parse_mode")
            self.store.db.execute("""
                INSERT INTO outbox (chat_id, generation, text, available_at, expires_at)
                VALUES (?, ?, ?, ?, ?)
            """, (CHAT, 1, body, self.current.timestamp(), self.current.timestamp() + 60))
        self.store.close()
        self.store = Store(self.path)

        await Delivery(self.bot, self.store, self.clock).send_next()
        self.assertEqual(self.session.messages[-1].text, body)
        self.assertIsNone(self.session.messages[-1].parse_mode)

    async def test_teacher_search_navigation_and_separate_cache(self):
        source = AsyncMock()
        teacher = Teacher(GROUP.id, "Семёнов Иван Петрович")
        source.teachers.return_value = [teacher, Teacher(2, "Семёнов Александр Петрович")]
        source.schedules.side_effect = lambda target, days: {
            day: Schedule(day, (replace(LESSON, group="А-1"),) if day == DAY else (), self.current)
            for day in days
        }
        dispatcher = Dispatcher()
        dispatcher.include_router(create_router(self.store, Schedules(source, self.store, self.clock)))
        user = {"id": CHAT, "is_bot": False, "first_name": "Test"}

        async def send(text="", callback=None):
            message = {
                "message_id": 1, "from": user, "chat": {"id": CHAT, "type": "private"},
                "date": int(self.current.timestamp()), "text": text or "Меню",
            }
            fields = {"message": message}
            if callback:
                fields = {"callback_query": {
                    "id": "1", "from": user, "message": message,
                    "chat_instance": "test", "data": callback,
                }}
            await dispatcher.feed_update(self.bot, Update.model_validate({"update_id": 1, **fields}))
            return self.session.messages[-1]

        await send("Преподаватель")
        self.assertIn("не найден", (await send("Петров")).text)
        self.assertEqual(len((await send("Семен")).reply_markup.inline_keyboard), 2)
        choices = (await send("/teacher семенов и.п.")).reply_markup.inline_keyboard
        self.assertEqual(len(choices), 1)
        week = await send(callback=choices[0][0].callback_data)
        self.assertIn(teacher.name, week.text)
        self.assertIn("А-1", week.text)
        self.assertIsNone(self.store.subscriber(CHAT))
        self.assertIsNone(self.store.cached_schedule(GROUP.id, DAY))
        self.enroll()
        subscription = self.store.subscriber(CHAT)
        buttons = week.reply_markup.inline_keyboard
        today = await send(callback=buttons[0][0].callback_data)
        self.assertIn("на сегодня", today.text)
        source.schedules.assert_awaited_once()
        following = await send(callback=buttons[1][1].callback_data)
        self.assertIn("пн 30.11", following.text)
        self.assertEqual(self.store.subscriber(CHAT), subscription)
        source.teachers.assert_awaited_once_with("2026-2027")

    async def test_search_confirmation_pause_change_and_manual_schedule(self):
        source = AsyncMock()
        source.catalog.return_value = [GROUP, OTHER]
        source.schedules.return_value = {DAY: Schedule(DAY, (LESSON,), self.current)}
        dispatcher = Dispatcher()
        dispatcher.include_router(create_router(self.store, Schedules(source, self.store, self.clock)))

        async def press(data):
            await dispatch(callback_query={
                "id": str(len(self.session.requests)), "from": user, "message": message("Меню"),
                "chat_instance": "test-chat", "data": data,
            })

        user = {"id": CHAT, "is_bot": False, "first_name": "Test"}

        def message(text):
            return {
                "message_id": len(self.session.requests) + 1, "from": user,
                "chat": {"id": CHAT, "type": "private"}, "date": int(self.current.timestamp()),
                "text": text,
            }

        async def dispatch(**fields):
            update = Update.model_validate({"update_id": len(self.session.requests) + 1, **fields})
            await dispatcher.feed_update(self.bot, update)

        async def choose(text):
            await dispatch(message=message(text))
            choice = self.session.messages[-1].reply_markup.inline_keyboard[0][0].callback_data
            await press(choice)
            self.assertIn("Выбрать", self.session.messages[-1].reply_markup.inline_keyboard[0][0].text)
            return self.session.messages[-1].reply_markup.inline_keyboard[0][0].callback_data

        await dispatch(message=message("/start"))
        self.assertIn("Введите название", self.session.messages[-1].text)
        first_confirmation = await choose("имсм – 1‑26")
        self.assertIsNone(self.store.subscriber(CHAT))
        await press(first_confirmation)
        self.assertTrue(self.store.subscriber(CHAT).enabled)
        checkpoint = len(self.session.requests)
        await dispatch(message=message("Сегодня"))
        self.assertEqual(len(self.session.requests[checkpoint:]), 1)
        response = self.session.messages[-1]
        self.assertEqual(response.parse_mode, "HTML")
        self.assertIn("<b>Среда</b> · <code>25.11.2026</code>", response.text)
        self.assertIn("<b>Инжиниринг</b>", response.text)
        self.assertEqual(response.text.count("16:40–18:10"), 1)

        monday = DAY - timedelta(days=DAY.weekday())
        stale_day, unavailable_day = DAY + timedelta(days=1), DAY + timedelta(days=2)
        week = {
            monday + timedelta(days=offset): Schedule(monday + timedelta(days=offset), (), self.current)
            for offset in range(7)
        }
        week[stale_day] = replace(week[stale_day], stale=True)
        week[unavailable_day] = SourceUnavailable("timeout")
        source.schedules.side_effect = lambda _, days: {day: week[day] for day in days}
        checkpoint = len(self.session.requests)
        await dispatch(message=message("На неделю"))
        self.assertEqual(len(self.session.requests[checkpoint:]), 1)
        response = self.session.messages[-1]
        self.assertIn("<b>Без пар</b> · пн 23.11, вт 24.11, сб 28.11, вс 29.11", response.text)
        self.assertIn("В сохранённой версии пар нет.", response.text)
        self.assertIn("Расписание КГЭУ недоступно.", response.text)
        self.assertEqual(response.text.count("<blockquote>"), 1)
        await dispatch(message=message("Уведомления"))
        pause = self.session.messages[-1].reply_markup.inline_keyboard[0][0].callback_data
        await press(pause)
        await dispatch(message=message("Группа"))
        await dispatch(message=message("/cancel"))
        checkpoint = len(self.session.requests)
        await dispatch(message=message(OTHER.name))
        reaction, = self.session.requests[checkpoint:]
        self.assertIsInstance(reaction, SetMessageReaction)
        self.assertTrue(reaction.is_big)
        self.assertEqual(reaction.reaction[0].emoji, "👍")
        self.assertEqual(self.store.subscriber(CHAT).group, GROUP)
        await dispatch(message=message("Группа"))
        await press(await choose("АУС-1-26"))
        self.assertEqual(self.store.subscriber(CHAT).group, OTHER)
        self.assertFalse(self.store.subscriber(CHAT).enabled)
        await dispatch(message=message("/subscribe"))
        self.assertTrue(self.store.subscriber(CHAT).enabled)

    async def test_media_and_emoji_are_replied_to_even_during_group_search(self):
        source = AsyncMock()
        source.catalog.return_value = [GROUP]
        dispatcher = Dispatcher()
        dispatcher.include_router(create_router(self.store, Schedules(source, self.store, self.clock)))

        async def send(**content):
            message_id = len(self.session.requests) + 1
            update = Update.model_validate({"update_id": message_id, "message": {
                "message_id": message_id,
                "from": {"id": CHAT, "is_bot": False, "first_name": "Test"},
                "chat": {"id": CHAT, "type": "private"},
                "date": int(self.current.timestamp()),
                **content,
            }})
            await dispatcher.feed_update(self.bot, update)
            return message_id

        await send(text="/group")
        file = {"file_id": "file", "file_unique_id": "unique"}
        image = {**file, "width": 128, "height": 128}
        sound = {**file, "duration": 5}
        sticker_reply = "Я бот, а не собеседник которому нечего ответить"
        audio_reply = "потом послушаю, занят, сори"
        samples = [
            ({"photo": [image], "caption": GROUP.name}, "Нах мне твое фото"),
            ({"document": {**file, "file_name": "observer.png", "mime_type": "image/png"}}, "Нах мне твой файл"),
            ({"sticker": {**image, "type": "regular", "is_animated": False, "is_video": False}}, sticker_reply),
            ({"text": "😢 😅"}, sticker_reply),
            ({"text": "1️⃣"}, sticker_reply),
            ({"audio": sound}, audio_reply),
            ({"voice": sound}, audio_reply),
        ]
        for content, expected in samples:
            with self.subTest(content=content):
                checkpoint = len(self.session.requests)
                message_id = await send(**content)
                first, second, response = self.session.requests[checkpoint:]
                self.assertIsInstance(first, SendMessageDraft)
                self.assertIsInstance(second, SendMessageDraft)
                self.assertEqual(first.draft_id, message_id)
                self.assertEqual(second.draft_id, message_id)
                self.assertTrue(second.text.startswith(first.text))
                self.assertTrue(expected.startswith(second.text))
                self.assertLess(len(first.text), len(second.text))
                self.assertEqual(response.text, expected)
                self.assertEqual(response.reply_parameters.message_id, message_id)

        draft = SendMessageDraft(chat_id=CHAT, draft_id=1, text="preview")
        self.session.failure = TelegramBadRequest(method=draft, message="draft unavailable")
        checkpoint = len(self.session.requests)
        message_id = await send(photo=[image])
        preview, response = self.session.requests[checkpoint:]
        self.assertIsInstance(preview, SendMessageDraft)
        self.assertIsInstance(response, SendMessage)
        self.assertEqual(response.text, "Нах мне твое фото")
        self.assertEqual(response.reply_parameters.message_id, message_id)
        source.catalog.assert_not_awaited()
        await send(text=GROUP.name)
        source.catalog.assert_awaited_once_with("2026-2027")
        self.assertEqual(self.session.messages[-1].reply_markup.inline_keyboard[0][0].text, GROUP.label)

    async def test_message_pacing_limits_each_chat_and_shows_typing_before_reply(self):
        elapsed = 0
        router = create_router(self.store, Schedules(AsyncMock(), self.store, self.clock))
        router.message.middleware(MessagePacing(clock=lambda: elapsed))
        dispatcher = Dispatcher()
        dispatcher.include_router(router)

        async def send(chat_id: int, text: str = "Привет"):
            message_id = len(self.session.requests) + 1
            update = Update.model_validate({"update_id": message_id, "message": {
                "message_id": message_id,
                "from": {"id": chat_id, "is_bot": False, "first_name": "Test"},
                "chat": {"id": chat_id, "type": "private"},
                "date": int(self.current.timestamp()),
                "text": text,
            }})
            await dispatcher.feed_update(self.bot, update)

        with patch("kgeu_bot.message_pacing.sleep", new_callable=AsyncMock) as pause:
            for _ in range(7):
                await send(CHAT)
            self.assertEqual(len(self.session.requests), 6)
            self.assertTrue(all(isinstance(request, SetMessageReaction) for request in self.session.requests))
            pause.assert_not_awaited()

            await send(CHAT + 1)
            self.assertEqual(self.session.requests[-1].chat_id, CHAT + 1)
            elapsed = 10
            action = SendChatAction(chat_id=CHAT, action="typing")
            self.session.failure = TelegramRetryAfter(method=action, message="slow down", retry_after=1)
            checkpoint = len(self.session.requests)
            await send(CHAT, "/cancel")
            typing, first, second, reply = self.session.requests[checkpoint:]
            self.assertIsInstance(typing, SendChatAction)
            self.assertEqual(typing.action, "typing")
            self.assertIsInstance(first, SendMessageDraft)
            self.assertIsInstance(second, SendMessageDraft)
            self.assertIsInstance(reply, SendMessage)
            self.assertEqual(reply.chat_id, CHAT)
            pause.assert_awaited_once_with(0.8)
