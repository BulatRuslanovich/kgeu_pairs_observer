import asyncio
import re
import unicodedata
from datetime import timedelta

from aiogram import F, Router
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.filters.command import CommandObject
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, Message,
    ReactionTypeEmoji, ReplyKeyboardMarkup,
)

from .kgeu import SourceUnavailable, UndatedSchedule
from .messages import day_note, empty_days_note, schedule_blocks, schedule_title, split_message
from .model import Schedule, Teacher, monday, search_groups, search_teachers
from .reply_animation import animated_answer
from .service import Schedules
from .store import Store

MENU = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text=label) for label in ("Сегодня", "Завтра", "На неделю")],
        [KeyboardButton(text=label) for label in ("Группа", "Преподаватель", "Уведомления")],
    ],
    resize_keyboard=True,
)
SCHEDULE_TITLES = {
    "today": "Расписание на сегодня",
    "tomorrow": "Расписание на завтра",
    "next": "Расписание на следующую неделю",
    "week": "Расписание на неделю",
}
STICKER_REPLY = "Я бот, а не собеседник которому нечего ответить"


class GroupSearch(StatesGroup):
    name = State()


class TeacherSearch(StatesGroup):
    name = State()


class TeacherAction(CallbackData, prefix="teacher"):
    year: str
    id: int
    period: str = "week"


class GroupAction(CallbackData, prefix="group"):
    action: str
    year: str
    id: int


class NoticeAction(CallbackData, prefix="notice"):
    enabled: bool


def inline_button(text: str, data: CallbackData) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=text, callback_data=data.pack())],
    ])


def is_emoji_only(text: str | None) -> bool:
    if not text:
        return False
    text = re.sub(r"[#*0-9]\ufe0f?\u20e3", "\u20e3", text)
    categories = {unicodedata.category(char) for char in text if not char.isspace()}
    return bool(categories & {"So", "Me"}) and categories <= {"So", "Me", "Sk", "Mn", "Cf"}


def create_router(store: Store, schedules: Schedules) -> Router:
    router = Router()
    router.message.filter(F.chat.type == "private")
    router.callback_query.filter(F.message.chat.type == "private")

    @router.message(CommandStart())
    @router.message(Command("help"))
    async def start(message: Message, state: FSMContext):
        subscription = store.subscriber(message.chat.id)
        if subscription:
            await state.clear()
            status = "включены" if subscription.enabled else "приостановлены"
            body = f"Группа {subscription.group.label}\nУведомления {status}."
        else:
            await state.set_state(GroupSearch.name)
            body = "Введите название учебной группы, например ИМСм-1-26."
        body += "\nРасписание преподавателя — /teacher или кнопка «Преподаватель»."
        await animated_answer(message, body, reply_markup=MENU)

    @router.message(Command("group"))
    @router.message(F.text == "Группа")
    async def group_help(message: Message, state: FSMContext):
        await state.set_state(GroupSearch.name)
        subscription = store.subscriber(message.chat.id)
        current = f"Сейчас выбрана {subscription.group.label}.\n" if subscription else ""
        await animated_answer(message, f"{current}Введите название учебной группы. Для выхода отправьте /cancel.")

    @router.message(Command("cancel"))
    async def cancel(message: Message, state: FSMContext):
        await state.clear()
        await animated_answer(message, "Поиск закрыт.", reply_markup=MENU)

    async def show_schedule(
        message: Message, period: str, state: FSMContext, teacher: Teacher | None = None,
        keyboard: InlineKeyboardMarkup | None = None,
    ):
        await state.clear()
        if teacher:
            target, label = teacher, teacher.name
        else:
            subscription = store.subscriber(message.chat.id)
            if not subscription:
                await message.answer("Сначала выберите учебную группу.", reply_markup=MENU)
                return
            target, label = subscription.group.id, subscription.group.label
        today = schedules.clock().date()
        if period in ("week", "next"):
            start = monday(today) + timedelta(weeks=int(period == "next"))
            days = [start + timedelta(days=offset) for offset in range(7)]
        else:
            days = [today + timedelta(days=period == "tomorrow")]

        result = await schedules.manual(target, days)
        blocks = [schedule_title(SCHEDULE_TITLES[period], label)]
        free_days = []
        for day in days:
            response = result[day]
            if isinstance(response, Schedule):
                if len(days) > 1 and not response.lessons and not response.stale:
                    free_days.append(day)
                else:
                    blocks.extend(schedule_blocks(response))
            elif isinstance(response, UndatedSchedule):
                blocks.append(day_note(day, "КГЭУ не опубликовал расписание по датам."))
            else:
                blocks.append(day_note(day, "Расписание КГЭУ недоступно. Попробуйте позже."))
        if free_days:
            blocks.append(empty_days_note(free_days))

        parts = split_message(blocks)
        for index, part in enumerate(parts):
            if index:
                await asyncio.sleep(1)
            await message.answer(
                part, parse_mode=ParseMode.HTML,
                reply_markup=keyboard if index == len(parts) - 1 else None,
            )

    async def find_teacher(message: Message, query: str):
        try:
            year, teachers = await schedules.teachers()
        except SourceUnavailable:
            await message.answer("Каталог преподавателей недоступен. Повторите поиск позже.")
            return
        matches = search_teachers(teachers, query)
        if not matches:
            await message.answer("Преподаватель не найден. Проверьте фамилию или отправьте /cancel.")
            return
        body = "Выберите преподавателя, чтобы открыть расписание на неделю."
        if len(matches) > 8:
            body += f"\nПоказаны первые 8 из {len(matches)}. Можно уточнить фамилию и инициалы."
        await message.answer(body, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text=t.name, callback_data=TeacherAction(year=year, id=t.id).pack(),
            )] for t in matches[:8]
        ]))

    @router.message(Command("teacher"))
    @router.message(F.text == "Преподаватель")
    async def teacher_help(message: Message, state: FSMContext, command: CommandObject | None = None):
        await state.set_state(TeacherSearch.name)
        if command and command.args:
            await find_teacher(message, command.args)
        else:
            await message.answer("Введите фамилию, например Абдулин или Абдулин С. А. Для выхода — /cancel.")

    @router.callback_query(TeacherAction.filter())
    async def teacher_schedule(query: CallbackQuery, callback_data: TeacherAction, state: FSMContext):
        await query.answer()
        message = query.message
        if not isinstance(message, Message) or callback_data.period not in SCHEDULE_TITLES:
            return
        try:
            year, teachers = await schedules.teachers()
        except SourceUnavailable:
            await message.answer("Каталог преподавателей недоступен. Попробуйте позже.")
            return
        teacher = next((t for t in teachers if t.id == callback_data.id), None)
        if not teacher or year != callback_data.year:
            await state.set_state(TeacherSearch.name)
            await message.answer("Список устарел. Введите фамилию преподавателя ещё раз.")
            return

        def button(period: str, text: str):
            data = TeacherAction(year=year, id=teacher.id, period=period)
            return InlineKeyboardButton(text=text, callback_data=data.pack())

        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [button("today", "Сегодня"), button("tomorrow", "Завтра")],
            [button("week", "Эта неделя"), button("next", "Следующая неделя")],
        ])
        await show_schedule(message, callback_data.period, state, teacher, keyboard)

    @router.message(Command("today"))
    @router.message(F.text == "Сегодня")
    async def today(message: Message, state: FSMContext):
        await show_schedule(message, "today", state)

    @router.message(Command("tomorrow"))
    @router.message(F.text == "Завтра")
    async def tomorrow(message: Message, state: FSMContext):
        await show_schedule(message, "tomorrow", state)

    @router.message(Command("week"))
    @router.message(F.text == "На неделю")
    async def week(message: Message, state: FSMContext):
        await show_schedule(message, "week", state)

    async def show_notices(message: Message, state: FSMContext):
        await state.clear()
        subscription = store.subscriber(message.chat.id)
        if not subscription:
            await animated_answer(message, "Сначала выберите учебную группу.", reply_markup=MENU)
            return
        if subscription.enabled:
            body = "Уведомления включены. Расписание приходит в 08:00 МСК в дни с парами."
            label = "Приостановить"
        else:
            body = "Уведомления приостановлены. Расписание доступно по кнопкам меню."
            label = "Возобновить"
        await animated_answer(
            message, body, reply_markup=inline_button(label, NoticeAction(enabled=not subscription.enabled)),
        )

    @router.message(Command("notifications"))
    @router.message(F.text == "Уведомления")
    async def notices(message: Message, state: FSMContext):
        await show_notices(message, state)

    @router.message(Command("stop"))
    async def stop(message: Message, state: FSMContext):
        store.set_enabled(message.chat.id, False, schedules.clock())
        await show_notices(message, state)

    @router.message(Command("subscribe"))
    async def subscribe(message: Message, state: FSMContext):
        store.set_enabled(message.chat.id, True, schedules.clock())
        await show_notices(message, state)

    @router.callback_query(NoticeAction.filter())
    async def toggle(query: CallbackQuery, callback_data: NoticeAction, state: FSMContext):
        await query.answer()
        if isinstance(query.message, Message):
            store.set_enabled(query.message.chat.id, callback_data.enabled, schedules.clock())
            await show_notices(query.message, state)

    @router.callback_query(GroupAction.filter())
    async def choose(query: CallbackQuery, callback_data: GroupAction, state: FSMContext):
        await query.answer()
        message = query.message
        if not isinstance(message, Message):
            return
        try:
            catalog = await schedules.catalog()
        except SourceUnavailable:
            await animated_answer(message, "Каталог групп сейчас недоступен. Попробуйте позже.")
            return

        group = next((group for group in catalog.groups if group.id == callback_data.id), None)
        if catalog.year != callback_data.year or group is None:
            await state.set_state(GroupSearch.name)
            await animated_answer(message, "Эта выдача устарела. Введите название группы ещё раз.")
            return
        if callback_data.action == "confirm":
            subscription = store.select_group(message.chat.id, group, schedules.clock())
            await state.clear()
            status = "включены" if subscription.enabled else "приостановлены"
            await animated_answer(message, f"Группа {group.label} выбрана. Уведомления {status}.", reply_markup=MENU)
        elif callback_data.action == "pick":
            current = store.subscriber(message.chat.id)
            label = "Выбрать группу" if current else "Выбрать и подписаться"
            await animated_answer(
                message, group.label,
                reply_markup=inline_button(label, GroupAction(action="confirm", year=catalog.year, id=group.id)),
            )

    @router.message(F.photo)
    async def photo(message: Message):
        await animated_answer(message, "Нах мне твое фото", reply=True)

    @router.message(F.document)
    async def document(message: Message):
        await animated_answer(message, "Нах мне твой файл", reply=True)

    @router.message(F.sticker | F.dice)
    @router.message(F.text.func(is_emoji_only))
    async def sticker(message: Message):
        await animated_answer(message, STICKER_REPLY, reply=True)

    @router.message(F.audio | F.voice)
    async def audio(message: Message):
        await animated_answer(message, "потом послушаю, занят, сори", reply=True)

    @router.message(TeacherSearch.name, F.text, ~F.text.startswith("/"))
    async def teacher_search(message: Message):
        await find_teacher(message, message.text)

    @router.message(GroupSearch.name, F.text, ~F.text.startswith("/"))
    async def search(message: Message):
        try:
            catalog = await schedules.catalog()
        except SourceUnavailable:
            await animated_answer(message, "Каталог групп сейчас недоступен. Попробуйте позже.")
            return
        groups, total = search_groups(catalog.groups, message.text)
        if not groups:
            body = "Группы не найдены. Проверьте название."
        elif total > len(groups):
            body = f"Найдено {total}. Уточните название или выберите группу из списка."
        else:
            body = "Выберите учебную группу."
        if catalog.stale:
            body += f"\nПоказан сохранённый каталог за {catalog.year} учебный год."
        keyboard = None
        if groups:
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(
                    text=group.label,
                    callback_data=GroupAction(action="pick", year=catalog.year, id=group.id).pack(),
                )]
                for group in groups
            ])
        await animated_answer(message, body, reply_markup=keyboard)

    @router.message(F.text, flags={"typing": False})
    async def acknowledge_text(message: Message):
        await message.react([ReactionTypeEmoji(emoji="👍")], is_big=True)

    return router
