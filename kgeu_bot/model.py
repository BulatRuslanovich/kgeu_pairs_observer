import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

MOSCOW = ZoneInfo("Europe/Moscow")
DASHES = str.maketrans("‐‑‒–—―−", "-------")


def now_moscow() -> datetime:
    return datetime.now(MOSCOW)


def monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def academic_year(day: date) -> str:
    year = day.year - (day.month < 8)
    return f"{year}-{year + 1}"


def normalize_group(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).translate(DASHES).casefold()
    return re.sub(r"\s+", "", text)


@dataclass(frozen=True)
class Group:
    id: int
    name: str
    faculty: str

    @property
    def label(self) -> str:
        return f"{self.name} · {self.faculty}" if self.faculty else self.name


def search_groups(groups: list[Group], query: str, limit: int = 8) -> tuple[list[Group], int]:
    needle = normalize_group(query)
    if not needle:
        return [], 0
    matches = [(normalize_group(group.name), group) for group in groups]
    matches = sorted(
        ((name, group) for name, group in matches if needle in name),
        key=lambda row: (
            row[0] != needle,
            not row[0].startswith(needle),
            row[0],
            row[1].faculty,
            row[1].id,
        ),
    )
    return [group for _, group in matches[:limit]], len(matches)


@dataclass(frozen=True)
class Teacher:
    id: int
    name: str


def normalize_name(text: str) -> str:
    return normalize_group(text).replace("ё", "е").replace(".", "")


def search_teachers(teachers: list[Teacher], query: str) -> list[Teacher]:
    needle = normalize_name(query)
    if not needle:
        return []
    matches = []
    for teacher in teachers:
        surname, *names = teacher.name.split()
        short = surname + "".join(part[0] for part in names)
        if normalize_name(teacher.name).startswith(needle) or normalize_name(short).startswith(needle):
            matches.append(teacher)
    return sorted(matches, key=lambda t: (normalize_name(t.name.split()[0]) != needle, t.name))


@dataclass(frozen=True, order=True)
class Lesson:
    start: str
    end: str
    subject: str
    teacher: str = ""
    room: str = ""
    subgroup: int = 0
    replacement: bool = False
    source_id: int | None = field(default=None, compare=False)
    group: str = ""

    def ends_at(self, day: date) -> datetime:
        end_day = day + timedelta(days=self.end < self.start)
        return datetime.combine(end_day, time.fromisoformat(self.end), MOSCOW)


@dataclass(frozen=True)
class Schedule:
    day: date
    lessons: tuple[Lesson, ...]
    checked_at: datetime
    stale: bool = False


@dataclass(frozen=True)
class Change:
    before: Lesson | None
    after: Lesson | None

    def ends_at(self, day: date) -> datetime:
        return max(lesson.ends_at(day) for lesson in (self.before, self.after) if lesson)


def compare_lessons(before: tuple[Lesson, ...], after: tuple[Lesson, ...]) -> list[Change]:
    removed = set(before) - set(after)
    added = set(after) - set(before)
    changes = []

    def subject_key(lesson: Lesson) -> tuple[str, int]:
        return lesson.subject.casefold(), lesson.subgroup

    for key in (
        lambda lesson: lesson.source_id,
        lambda lesson: (*subject_key(lesson), lesson.start),
        subject_key,
    ):
        old_by_key = defaultdict(list)
        new_by_key = defaultdict(list)
        for lesson in removed:
            old_by_key[key(lesson)].append(lesson)
        for lesson in added:
            new_by_key[key(lesson)].append(lesson)

        for match, old in old_by_key.items():
            new = new_by_key[match]
            if match is not None and len(old) == len(new) == 1:
                changes.append(Change(old[0], new[0]))
                removed.remove(old[0])
                added.remove(new[0])

    changes.extend(Change(lesson, None) for lesson in removed)
    changes.extend(Change(None, lesson) for lesson in added)
    return sorted(changes, key=lambda change: (
        change.after or change.before,
        change.before is None,
    ))


