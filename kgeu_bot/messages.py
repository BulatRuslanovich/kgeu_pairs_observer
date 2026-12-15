from datetime import date
from html import escape

from aiogram.utils.formatting import BlockQuote, Bold, Code, Italic, Text, as_list, sizeof

from .model import Change, Lesson, Schedule

DAYS = ("Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье")
SHORT_DAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
LESSON_TYPES = {"лек": "Лекция", "пр": "Практика", "лаб": "Лабораторная"}
MESSAGE_LIMIT = 4096
BLOCK_SEPARATOR = "\n\n"


def schedule_title(title: str, group: str) -> Text:
    return Text(Bold(title), "\n", Italic(group))


def day_heading(day: date) -> Text:
    return Text(Bold(DAYS[day.weekday()]), " · ", Code(f"{day:%d.%m.%Y}"))


def day_note(day: date, note: str) -> Text:
    return Text(day_heading(day), "\n", Italic(note))


def empty_days_note(days: list[date]) -> Text:
    dates = ", ".join(f"{SHORT_DAYS[day.weekday()]} {day:%d.%m}" for day in days)
    return Text(Bold("Без пар"), " · ", dates)


def format_lesson(lesson: Lesson) -> Text:
    parts = lesson.subject.split(maxsplit=1)
    kind = LESSON_TYPES.get(parts[0].casefold().rstrip(".")) if len(parts) == 2 else None
    info = [f"{lesson.start}–{lesson.end}"]
    if lesson.room:
        info.append(Text("ауд. ", Bold(lesson.room)))
    if kind:
        info.append(Italic(kind))
    heading = as_list(*info, sep=" · ")
    title = Bold(parts[1] if kind else lesson.subject)

    details = []
    if lesson.group:
        details.append(lesson.group)
    elif lesson.teacher:
        details.append(lesson.teacher)
    if lesson.subgroup:
        details.append(f"Подгруппа {lesson.subgroup}")
    if lesson.replacement:
        details.append(Italic("Замена"))
    if details:
        return Text(heading, "\n", title, "\n", as_list(*details, sep=" · "))
    return Text(heading, "\n", title)


def schedule_blocks(schedule: Schedule) -> list[Text]:
    heading = day_heading(schedule.day)
    if schedule.stale:
        checked_at = Italic(f"Сохранённые данные от {schedule.checked_at:%d.%m.%Y, %H:%M} МСК")
        heading = Text(heading, "\n", checked_at)
    if not schedule.lessons:
        empty = "В сохранённой версии пар нет." if schedule.stale else "Пар нет."
        return [Text(heading, "\n", Italic(empty))]
    lessons = [format_lesson(lesson) for lesson in schedule.lessons]
    section = Text(heading, "\n", BlockQuote(as_list(*lessons, sep=BLOCK_SEPARATOR)))
    if sizeof(section.render()[0]) <= MESSAGE_LIMIT:
        return [section]
    first, *others = map(BlockQuote, lessons)
    return [Text(heading, "\n", first), *others]


def format_change(change: Change) -> Text:
    if change.before is None:
        return Text(Bold("Добавлена пара"), "\n", BlockQuote(format_lesson(change.after)))
    if change.after is None:
        return Text(Bold("Пара исчезла из расписания"), "\n", BlockQuote(format_lesson(change.before)))
    action = "Пара перенесена" if (
        change.before.start, change.before.end
    ) != (change.after.start, change.after.end) else "Пара изменена"
    return Text(
        Bold(action), "\n\n",
        Italic("Было"), "\n", BlockQuote(format_lesson(change.before)), "\n",
        Italic("Стало"), "\n", BlockQuote(format_lesson(change.after)),
    )


def split_message(blocks: list[Text]) -> list[str]:
    chunks = []
    current = []
    units = 0
    for block in blocks:
        plain, _ = block.render()
        size = sizeof(plain)
        if current and units + len(BLOCK_SEPARATOR) + size > MESSAGE_LIMIT:
            chunks.append(BLOCK_SEPARATOR.join(current))
            current = []
            units = 0
        if size > MESSAGE_LIMIT:
            # Split exceptional oversized entries as text so each HTML message is valid.
            start = 0
            for index, char in enumerate(plain):
                width = 2 if ord(char) > 0xFFFF else 1
                if units + width > MESSAGE_LIMIT:
                    chunks.append(escape(plain[start:index]))
                    start = index
                    units = 0
                units += width
            current.append(escape(plain[start:]))
        else:
            units += size + (len(BLOCK_SEPARATOR) if current else 0)
            current.append(block.as_html())
    if current:
        chunks.append(BLOCK_SEPARATOR.join(current))
    return chunks
