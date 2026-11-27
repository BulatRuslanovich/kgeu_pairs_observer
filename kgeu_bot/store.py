import json
import sqlite3
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path

from aiogram.enums import ParseMode

from .messages import day_heading, format_change, schedule_blocks, schedule_title, split_message
from .model import MOSCOW, Group, Lesson, Schedule, compare_lessons

MORNING = time(8)
END_OF_DELIVERY = time(22)
CHECK_INTERVAL = timedelta(minutes=15)

SCHEMA = """
CREATE TABLE IF NOT EXISTS subscribers (
    chat_id INTEGER PRIMARY KEY,
    group_id INTEGER NOT NULL,
    group_name TEXT NOT NULL,
    faculty TEXT NOT NULL,
    enabled INTEGER NOT NULL,
    generation INTEGER NOT NULL,
    configured_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS subscribers_group ON subscribers(group_id, enabled);
CREATE TABLE IF NOT EXISTS catalogs (
    year TEXT PRIMARY KEY,
    checked_at REAL NOT NULL,
    groups TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS schedule_cache (
    group_id INTEGER NOT NULL,
    day TEXT NOT NULL,
    lessons TEXT NOT NULL,
    checked_at REAL NOT NULL,
    PRIMARY KEY (group_id, day)
);
CREATE TABLE IF NOT EXISTS group_days (
    group_id INTEGER NOT NULL,
    day TEXT NOT NULL,
    lessons TEXT NOT NULL,
    empty_slot REAL,
    PRIMARY KEY (group_id, day)
);
CREATE TABLE IF NOT EXISTS subscriber_days (
    chat_id INTEGER NOT NULL,
    generation INTEGER NOT NULL,
    day TEXT NOT NULL,
    lessons TEXT NOT NULL,
    PRIMARY KEY (chat_id, generation, day)
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    generation INTEGER NOT NULL,
    text TEXT NOT NULL,
    available_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    parse_mode TEXT
);
CREATE INDEX IF NOT EXISTS outbox_chat ON outbox(chat_id, id);
"""


def pack(items) -> str:
    return json.dumps([asdict(item) for item in items], ensure_ascii=False)


def unpack_lessons(value: str) -> tuple[Lesson, ...]:
    return tuple(Lesson(**item) for item in json.loads(value))


@dataclass(frozen=True)
class Subscriber:
    group: Group
    enabled: bool
    generation: int


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("PRAGMA synchronous = FULL")
        self.db.executescript(SCHEMA)
        columns = {column["name"] for column in self.db.execute("PRAGMA table_info(outbox)")}
        if "parse_mode" not in columns:
            self.db.execute("ALTER TABLE outbox ADD COLUMN parse_mode TEXT")

    def close(self):
        self.db.close()

    def subscriber(self, chat_id: int) -> Subscriber | None:
        row = self.db.execute(
            "SELECT * FROM subscribers WHERE chat_id = ?", (chat_id,),
        ).fetchone()
        if row is None:
            return None
        group = Group(row["group_id"], row["group_name"], row["faculty"])
        return Subscriber(group, bool(row["enabled"]), row["generation"])

    def _clear_subscription_queue(self, chat_id: int):
        self.db.execute("DELETE FROM outbox WHERE chat_id = ?", (chat_id,))
        self.db.execute("DELETE FROM subscriber_days WHERE chat_id = ?", (chat_id,))

    def select_group(self, chat_id: int, group: Group, now: datetime) -> Subscriber:
        old = self.subscriber(chat_id)
        with self.db:
            if old and old.group.id == group.id:
                self.db.execute("""
                    UPDATE subscribers SET group_name = ?, faculty = ? WHERE chat_id = ?
                """, (group.name, group.faculty, chat_id))
                return Subscriber(group, old.enabled, old.generation)
            enabled = old.enabled if old else True
            generation = old.generation + 1 if old else 1
            self.db.execute("""
                INSERT INTO subscribers VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET group_id = excluded.group_id,
                    group_name = excluded.group_name, faculty = excluded.faculty,
                    enabled = excluded.enabled, generation = excluded.generation,
                    configured_at = excluded.configured_at
            """, (chat_id, group.id, group.name, group.faculty, enabled, generation, now.timestamp()))
            self._clear_subscription_queue(chat_id)
        return Subscriber(group, enabled, generation)

    def set_enabled(self, chat_id: int, enabled: bool, now: datetime, generation: int | None = None):
        with self.db:
            result = self.db.execute("""
                UPDATE subscribers SET enabled = ?, generation = generation + 1, configured_at = ?
                WHERE chat_id = ? AND enabled != ? AND (? IS NULL OR generation = ?)
            """, (enabled, now.timestamp(), chat_id, enabled, generation, generation))
            if result.rowcount:
                self._clear_subscription_queue(chat_id)

    def active_groups(self) -> list[int]:
        return [row[0] for row in self.db.execute(
            "SELECT DISTINCT group_id FROM subscribers WHERE enabled = 1 ORDER BY group_id",
        )]

    def read_catalog(self, year: str) -> tuple[str, datetime, list[Group]] | None:
        row = self.db.execute("""
            SELECT * FROM catalogs ORDER BY year = ? DESC, checked_at DESC LIMIT 1
        """, (year,)).fetchone()
        if row is None:
            return None
        return (
            row["year"],
            datetime.fromtimestamp(row["checked_at"], MOSCOW),
            [Group(**item) for item in json.loads(row["groups"])],
        )

    def save_catalog(self, year: str, now: datetime, groups: list[Group]):
        with self.db:
            self.db.execute("""
                INSERT INTO catalogs VALUES (?, ?, ?)
                ON CONFLICT(year) DO UPDATE SET checked_at = excluded.checked_at, groups = excluded.groups
            """, (year, now.timestamp(), pack(groups)))

    def _save_schedule(self, group_id: int, schedule: Schedule, lessons: str):
        self.db.execute("""
            INSERT INTO schedule_cache VALUES (?, ?, ?, ?)
            ON CONFLICT(group_id, day) DO UPDATE SET lessons = excluded.lessons,
                checked_at = excluded.checked_at
            WHERE excluded.checked_at >= schedule_cache.checked_at
        """, (group_id, schedule.day.isoformat(), lessons, schedule.checked_at.timestamp()))

    def save_schedule(self, group_id: int, schedule: Schedule):
        with self.db:
            self._save_schedule(group_id, schedule, pack(schedule.lessons))

    def cached_schedule(self, group_id: int, day: date) -> Schedule | None:
        row = self.db.execute("""
            SELECT lessons, checked_at FROM schedule_cache WHERE group_id = ? AND day = ?
        """, (group_id, day.isoformat())).fetchone()
        if row is None:
            return None
        return Schedule(
            day, unpack_lessons(row["lessons"]),
            datetime.fromtimestamp(row["checked_at"], MOSCOW), stale=True,
        )

    def apply_check(self, group_id: int, schedule: Schedule, slot: datetime, now: datetime) -> int:
        day = schedule.day.isoformat()
        lessons = pack(schedule.lessons)
        with self.db:
            self._save_schedule(group_id, schedule, lessons)
            current = self.db.execute("""
                SELECT lessons, empty_slot FROM group_days WHERE group_id = ? AND day = ?
            """, (group_id, day)).fetchone()
            if not schedule.lessons and current and current["lessons"] != "[]":
                if current["empty_slot"] is None:
                    self.db.execute("""
                        UPDATE group_days SET empty_slot = ? WHERE group_id = ? AND day = ?
                    """, (slot.timestamp(), group_id, day))
                    return 0
                if current["empty_slot"] >= slot.timestamp():
                    return 0

            self.db.execute("""
                INSERT INTO group_days VALUES (?, ?, ?, NULL)
                ON CONFLICT(group_id, day) DO UPDATE SET lessons = excluded.lessons, empty_slot = NULL
            """, (group_id, day, lessons))
            recipients = self.db.execute("""
                SELECT s.*, d.lessons AS seen
                FROM subscribers AS s
                LEFT JOIN subscriber_days AS d
                    ON d.chat_id = s.chat_id AND d.generation = s.generation AND d.day = ?
                WHERE s.group_id = ? AND s.enabled = 1
            """, (day, group_id)).fetchall()

            messages = 0
            for recipient in recipients:
                before = None if recipient["seen"] is None else unpack_lessons(recipient["seen"])
                if before == schedule.lessons:
                    continue
                messages += self._enqueue(recipient, before, schedule, slot, now)
                self.db.execute("""
                    INSERT INTO subscriber_days VALUES (?, ?, ?, ?)
                    ON CONFLICT(chat_id, generation, day) DO UPDATE SET lessons = excluded.lessons
                """, (recipient["chat_id"], recipient["generation"], day, lessons))
            return messages

    def _enqueue(
        self,
        recipient: sqlite3.Row,
        before: tuple[Lesson, ...] | None,
        schedule: Schedule,
        slot: datetime,
        now: datetime,
    ) -> int:
        day = schedule.day
        group = Group(recipient["group_id"], recipient["group_name"], recipient["faculty"]).label
        if before is None:
            morning = (
                slot.time() == MORNING
                and now < slot + CHECK_INTERVAL
                and recipient["configured_at"] <= slot.timestamp()
            )
            upcoming = tuple(lesson for lesson in schedule.lessons if lesson.ends_at(day) > now)
            shown = schedule.lessons if morning else upcoming
            if not shown:
                return 0
            blocks = [
                schedule_title("Расписание на сегодня", group),
                *schedule_blocks(Schedule(day, shown, schedule.checked_at)),
            ]
            last_end = max((lesson.ends_at(day) for lesson in upcoming), default=slot + CHECK_INTERVAL)
        else:
            changes = [change for change in compare_lessons(before, schedule.lessons) if change.ends_at(day) > now]
            if not changes:
                return 0
            blocks = [
                schedule_title("Изменения в расписании", group),
                day_heading(day),
                *map(format_change, changes),
            ]
            last_end = max(change.ends_at(day) for change in changes)
        expires = min(last_end, datetime.combine(day, END_OF_DELIVERY, MOSCOW))
        chunks = split_message(blocks)
        self.db.executemany("""
            INSERT INTO outbox (chat_id, generation, text, available_at, expires_at, parse_mode)
            VALUES (?, ?, ?, ?, ?, ?)
        """, [
            (
                recipient["chat_id"], recipient["generation"], chunk, now.timestamp(),
                expires.timestamp(), ParseMode.HTML,
            )
            for chunk in chunks
        ])
        return len(chunks)

    def next_delivery(self, now: datetime) -> sqlite3.Row | None:
        timestamp = now.timestamp()
        return self.db.execute("""
            SELECT o.* FROM outbox AS o
            JOIN subscribers AS s ON s.chat_id = o.chat_id AND s.generation = o.generation
            WHERE s.enabled = 1 AND o.available_at <= ? AND o.expires_at > ?
                AND NOT EXISTS (
                    SELECT 1 FROM outbox AS older
                    WHERE older.chat_id = o.chat_id AND older.id < o.id AND older.expires_at > ?
                )
            ORDER BY o.id LIMIT 1
        """, (timestamp, timestamp, timestamp)).fetchone()

    def finish_delivery(self, entry_id: int, next_at: datetime | None = None):
        with self.db:
            removed = self.db.execute(
                "DELETE FROM outbox WHERE id = ? RETURNING chat_id", (entry_id,),
            ).fetchone()
            if removed and next_at is not None:
                self.db.execute("""
                    UPDATE outbox SET available_at = MAX(available_at, ?)
                    WHERE id = (SELECT MIN(id) FROM outbox WHERE chat_id = ? AND expires_at > ?)
                """, (next_at.timestamp(), removed["chat_id"], next_at.timestamp()))

    def retry_delivery(self, entry_id: int, after: datetime):
        with self.db:
            self.db.execute("""
                UPDATE outbox SET attempts = attempts + 1, available_at = ? WHERE id = ?
            """, (after.timestamp(), entry_id))

    def prune(self, now: datetime):
        cutoff = (now.date() - timedelta(days=30)).isoformat()
        with self.db:
            self.db.execute("DELETE FROM outbox WHERE expires_at <= ?", (now.timestamp(),))
            self.db.execute("DELETE FROM subscriber_days WHERE day < ?", (cutoff,))
            self.db.execute("DELETE FROM group_days WHERE day < ?", (cutoff,))
            self.db.execute("DELETE FROM schedule_cache WHERE day < ?", (cutoff,))
