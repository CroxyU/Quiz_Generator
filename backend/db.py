"""База данных: подключение, модели и лёгкая миграция схемы SQLite."""
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from sqlalchemy import (
    Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text, event, text,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

ROOT_DIR = Path(__file__).resolve().parent.parent
DATABASE_URL = os.getenv("DATABASE_URL") or f"sqlite+aiosqlite:///{(ROOT_DIR / 'education.db').as_posix()}"

engine = create_async_engine(DATABASE_URL, echo=False)
AsyncSessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

if DATABASE_URL.startswith("sqlite"):
    @event.listens_for(engine.sync_engine, "connect")
    def _enable_sqlite_foreign_keys(dbapi_connection, _record):
        # Без этого SQLite игнорирует ON DELETE CASCADE / SET NULL.
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


def utcnow() -> datetime:
    """Текущее UTC-время без tzinfo (так значения хранятся в БД)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def iso(value: Optional[datetime]) -> Optional[str]:
    """ISO-строка с суффиксом Z, чтобы браузер понимал, что это UTC."""
    return value.isoformat() + "Z" if value else None


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    email: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    name: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    # Фото профиля: маленький квадратный JPEG в виде data:-URL. None — показывается заглушка с первой буквой имени.
    avatar: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    directions: Mapped[str] = mapped_column(Text, default="[]")
    settings: Mapped[str] = mapped_column(Text, default="{}")
    # Увеличивается при смене/сбросе пароля — все ранее выданные токены перестают действовать.
    token_version: Mapped[int] = mapped_column(Integer, default=0)
    # Локальная дата (по часовому поясу пользователя), за которую уже рассматривалось напоминание.
    last_reminder_day: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    sets: Mapped[List["FlashcardSet"]] = relationship(back_populates="owner", cascade="all, delete-orphan")


class FlashcardSet(Base):
    __tablename__ = "sets"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    subject: Mapped[str] = mapped_column(String(100), default="Другое")
    source: Mapped[str] = mapped_column(String(255), default="Вставленный текст")
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    difficulty: Mapped[str] = mapped_column(String(10), default="mid")
    graph_data: Mapped[str] = mapped_column(Text, default="{}")
    # Распознанный/исходный текст конспекта (вкладка «Конспект и карта»).
    summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    folder: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    tags_json: Mapped[str] = mapped_column(Text, default="[]")
    # Режим «Строго по тексту» при создании — учитывается при догенерации карточек.
    strict: Mapped[bool] = mapped_column(Boolean, default=True)
    # Секретный токен публичной ссылки (None — колода не опубликована).
    share_token: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    owner: Mapped["User"] = relationship(back_populates="sets")
    cards: Mapped[List["Card"]] = relationship(back_populates="set", cascade="all, delete-orphan")


class Card(Base):
    __tablename__ = "cards"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    set_id: Mapped[int] = mapped_column(ForeignKey("sets.id", ondelete="CASCADE"), index=True)

    type: Mapped[str] = mapped_column(String(20))
    q: Mapped[str] = mapped_column(Text)
    a: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    options_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    correct: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    truth: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    yes: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    why: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # id понятий графа, к которым относится карточка (JSON-массив строк).
    concepts_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    set: Mapped["FlashcardSet"] = relationship(back_populates="cards")
    stat: Mapped[Optional["CardStat"]] = relationship(
        back_populates="card", cascade="all, delete-orphan", uselist=False, passive_deletes=True
    )


class CardStat(Base):
    """Прогресс пользователя по карточке + расписание повторений (SM-2)."""
    __tablename__ = "card_stats"
    card_id: Mapped[int] = mapped_column(ForeignKey("cards.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    n: Mapped[int] = mapped_column(Integer, default=0)
    ok: Mapped[int] = mapped_column(Integer, default=0)
    last: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    last_answer_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    ease: Mapped[float] = mapped_column(Float, default=2.5)
    interval_days: Mapped[int] = mapped_column(Integer, default=0)
    repetitions: Mapped[int] = mapped_column(Integer, default=0)
    due_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    card: Mapped["Card"] = relationship(back_populates="stat")


class StudySession(Base):
    """Одно занятие (прохождение карточек или квиза)."""
    __tablename__ = "study_sessions"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    set_id: Mapped[Optional[int]] = mapped_column(ForeignKey("sets.id", ondelete="SET NULL"), nullable=True, index=True)
    title: Mapped[str] = mapped_column(String(200))
    mode: Mapped[str] = mapped_column(String(10), default="cards")
    n: Mapped[int] = mapped_column(Integer, default=0)
    ok: Mapped[int] = mapped_column(Integer, default=0)
    duration_sec: Mapped[int] = mapped_column(Integer, default=0)
    day: Mapped[str] = mapped_column(String(10))
    # Идентификатор, который генерирует клиент: повторная отправка того же занятия
    # (например, после офлайна) не создаёт дубликат.
    client_id: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    __table_args__ = (Index("ix_study_sessions_user_client", "user_id", "client_id"),)


class AnswerLog(Base):
    """Журнал ответов — источник статистики по дням и видам вопросов."""
    __tablename__ = "answer_log"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    session_id: Mapped[int] = mapped_column(ForeignKey("study_sessions.id", ondelete="CASCADE"), index=True)
    card_id: Mapped[Optional[int]] = mapped_column(ForeignKey("cards.id", ondelete="SET NULL"), nullable=True)
    type: Mapped[str] = mapped_column(String(20))
    ok: Mapped[bool] = mapped_column(Boolean)
    day: Mapped[str] = mapped_column(String(10))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    __table_args__ = (Index("ix_answer_log_user_day", "user_id", "day"),)


class ExampleProgress(Base):
    """Прогресс по карточкам встроенных примеров колод (сами примеры лежат во фронтенде, ключ — id карточки)."""
    __tablename__ = "example_progress"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    key: Mapped[str] = mapped_column(String(40), primary_key=True)
    n: Mapped[int] = mapped_column(Integer, default=0)
    ok: Mapped[int] = mapped_column(Integer, default=0)
    last: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    last_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class PasswordReset(Base):
    """Одноразовая ссылка сброса пароля. Хранится только хэш токена."""
    __tablename__ = "password_resets"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


# Колонки, добавленные после первого релиза. create_all не меняет существующие таблицы,
# поэтому недостающие колонки добавляются здесь (имена — константы, не пользовательский ввод).
_COLUMN_MIGRATIONS = [
    ("users", "settings", "TEXT NOT NULL DEFAULT '{}'"),
    ("users", "token_version", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "last_reminder_day", "VARCHAR(10)"),
    ("users", "avatar", "TEXT"),
    ("sets", "summary", "TEXT"),
    ("sets", "folder", "VARCHAR(60)"),
    ("sets", "tags_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("sets", "strict", "BOOLEAN NOT NULL DEFAULT 1"),
    ("sets", "share_token", "VARCHAR(64)"),
    ("cards", "concepts_json", "TEXT"),
    ("study_sessions", "client_id", "VARCHAR(40)"),
]
# Индексы для колонок, добавленных миграцией (create_all их не создаёт для старых таблиц).
_INDEX_MIGRATIONS = [
    "CREATE UNIQUE INDEX IF NOT EXISTS ix_sets_share_token ON sets (share_token)",
    "CREATE INDEX IF NOT EXISTS ix_study_sessions_user_client ON study_sessions (user_id, client_id)",
]


async def apply_migrations(conn) -> None:
    """Создаёт недостающие таблицы и добавляет недостающие колонки в существующие (SQLite)."""
    await conn.run_sync(Base.metadata.create_all)
    if conn.dialect.name == "sqlite":
        for table, column, ddl in _COLUMN_MIGRATIONS:
            rows = (await conn.execute(text(f"PRAGMA table_info({table})"))).all()
            if column not in {row[1] for row in rows}:
                await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
        for statement in _INDEX_MIGRATIONS:
            await conn.execute(text(statement))


async def init_db() -> None:
    async with engine.begin() as conn:
        await apply_migrations(conn)


async def get_db():
    async with AsyncSessionLocal() as session:
        yield session
