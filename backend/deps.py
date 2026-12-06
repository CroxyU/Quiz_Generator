"""Общие зависимости и помощники для маршрутов."""
import json
import os
import re
from datetime import date
from typing import Any, Dict, List, Optional

from fastapi import Depends, HTTPException, Request
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ai.llm_client import LLMClient, llm
from .db import Card, CardStat, FlashcardSet, StudySession, User, get_db, iso, utcnow
from .security import LIMITS, limiter, parse_access_token

# ------------------------------------------------------------------ LLM

def require_llm() -> LLMClient:
    """ИИ-клиент для обработчика запроса; без ключа — понятная ошибка 503. Настройка — в ai/llm_client.py."""
    if not llm.configured:
        raise HTTPException(status_code=503, detail="ИИ-сервис не настроен на сервере (нет API-ключа).")
    return llm


# ---------------------------------------------------------------- настройки

MAX_UPLOAD_BYTES = 20 * 1024 * 1024  # одно фото
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_CARDS_PER_SET = 500
MAX_TAGS = 10

DEFAULT_SETTINGS: Dict[str, Any] = {
    "goal": 20, "shuffle": True, "mistakes": True,
    "typed": False,          # отвечать на определения текстом (с проверкой ИИ)
    "remind": False,         # напоминания на почту
    "remind_hour": 19,       # час напоминания по местному времени
    "tz_offset": 0,          # смещение часового пояса пользователя относительно UTC, минуты
}


def loads(value: Optional[str], default):
    try:
        return json.loads(value) if value else default
    except (TypeError, ValueError):
        return default


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def normalize_settings(raw: Any, base: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Оставляет только известные ключи с допустимыми значениями; остальное берётся из base/по умолчанию."""
    out = dict(DEFAULT_SETTINGS)
    out.update({k: v for k, v in (base or {}).items() if k in DEFAULT_SETTINGS})
    if isinstance(raw, dict):
        if _is_int(raw.get("goal")) and 1 <= raw["goal"] <= 500:
            out["goal"] = raw["goal"]
        if _is_int(raw.get("remind_hour")) and 0 <= raw["remind_hour"] <= 23:
            out["remind_hour"] = raw["remind_hour"]
        if _is_int(raw.get("tz_offset")) and -840 <= raw["tz_offset"] <= 840:
            out["tz_offset"] = raw["tz_offset"]
        for key in ("shuffle", "mistakes", "typed", "remind"):
            if isinstance(raw.get(key), bool):
                out[key] = raw[key]
    return out


def clean_tags(raw: Any) -> List[str]:
    """Теги: непустые строки до 30 символов, без повторов (без учёта регистра), не больше MAX_TAGS."""
    if not isinstance(raw, list):
        return []
    out: List[str] = []
    seen = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        tag = " ".join(item.split())[:30]
        if tag and tag.casefold() not in seen:
            seen.add(tag.casefold())
            out.append(tag)
    return out[:MAX_TAGS]


def clean_folder(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    folder = " ".join(raw.split())[:60]
    return folder or None


# --------------------------------------------------------------- ответы API

def user_payload(user: User) -> Dict[str, Any]:
    return {
        "id": user.id, "username": user.username, "email": user.email, "name": user.name,
        "avatar": user.avatar or None,
        "directions": loads(user.directions, []), "settings": normalize_settings(loads(user.settings, {})),
    }


def card_payload(card: Card, stat: Optional[CardStat] = None) -> Dict[str, Any]:
    return {
        "id": card.id, "type": card.type, "q": card.q, "a": card.a,
        "options": loads(card.options_json, None), "correct": card.correct,
        "truth": card.truth, "yes": card.yes, "why": card.why,   # yes — только у старых карточек «Да/нет»
        "concepts": loads(card.concepts_json, []),
        "n": stat.n if stat else 0, "ok": stat.ok if stat else 0,
        "last": stat.last if stat else None,
        "last_answer_at": iso(stat.last_answer_at) if stat else None,
        "due_at": iso(stat.due_at) if stat else None,
    }


def card_row(data: Dict[str, Any], set_id: int) -> Card:
    """Новая запись Card из проверенного словаря (результат llm.validate_card)."""
    return Card(
        set_id=set_id, type=data["type"], q=data["q"], a=data["a"],
        options_json=json.dumps(data["options"], ensure_ascii=False) if data["options"] is not None else None,
        correct=data["correct"], truth=data["truth"], yes=data["yes"], why=data["why"],
        concepts_json=json.dumps(data.get("concepts") or [], ensure_ascii=False),
    )


def set_payload(s: FlashcardSet, agg: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": s.id, "title": s.title, "subject": s.subject, "source": s.source,
        "difficulty": s.difficulty, "folder": s.folder, "tags": loads(s.tags_json, []),
        "shared": bool(s.share_token), "created_at": iso(s.created_at), **agg,
    }


# ---------------------------------------------------------------- проверки

def enforce_limit(name: str, subject: Any) -> None:
    limit, window = LIMITS[name]
    wait = limiter.hit(f"{name}:{subject}", limit, window)
    if wait:
        raise HTTPException(
            status_code=429,
            detail=f"Слишком много запросов. Повторите через {wait} с.",
            headers={"Retry-After": str(wait)},
        )


def resolve_day(value: Optional[str]) -> str:
    """Локальная дата клиента принимается только если она близка к текущей (±2 дня)."""
    today = utcnow().date()
    if value and DAY_RE.match(value):
        try:
            candidate = date.fromisoformat(value)
            if abs((candidate - today).days) <= 2:
                return candidate.isoformat()
        except ValueError:
            pass
    return today.isoformat()


async def get_current_user(request: Request, db: AsyncSession = Depends(get_db)) -> User:
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(401, "Требуется авторизация. Войдите в аккаунт.", headers={"WWW-Authenticate": "Bearer"})

    parsed = parse_access_token(token.strip())
    if parsed is None:
        raise HTTPException(401, "Токен недействителен или истёк. Войдите снова.", headers={"WWW-Authenticate": "Bearer"})
    user_id, version = parsed

    user = await db.get(User, user_id)
    if not user:
        raise HTTPException(401, "Пользователь не найден. Войдите снова.", headers={"WWW-Authenticate": "Bearer"})
    if (user.token_version or 0) != version:
        raise HTTPException(401, "Сессия завершена (пароль изменён). Войдите снова.", headers={"WWW-Authenticate": "Bearer"})
    return user


async def get_owned_set(db: AsyncSession, set_id: int, user_id: int) -> FlashcardSet:
    result = await db.execute(
        select(FlashcardSet).where(FlashcardSet.id == set_id, FlashcardSet.user_id == user_id)
    )
    set_obj = result.scalar_one_or_none()
    if not set_obj:
        # Не раскрываем, существует ли чужой набор.
        raise HTTPException(status_code=404, detail="Набор не найден")
    return set_obj


async def get_owned_card(db: AsyncSession, card_id: int, user_id: int) -> Card:
    result = await db.execute(
        select(Card).join(FlashcardSet, FlashcardSet.id == Card.set_id)
        .where(Card.id == card_id, FlashcardSet.user_id == user_id)
    )
    card = result.scalar_one_or_none()
    if not card:
        raise HTTPException(status_code=404, detail="Карточка не найдена")
    return card


async def set_aggregates(db: AsyncSession, user_id: int, set_ids: List[int]) -> Dict[int, Dict[str, Any]]:
    """Число карточек, выученные, «к повторению» и дата последнего занятия по наборам."""
    agg = {i: {"card_count": 0, "learned": 0, "due": 0, "last_study": None} for i in set_ids}
    if not set_ids:
        return agg
    now = utcnow()

    rows = await db.execute(
        select(Card.set_id, func.count(Card.id)).where(Card.set_id.in_(set_ids)).group_by(Card.set_id)
    )
    for set_id, count in rows:
        agg[set_id]["card_count"] = count

    rows = await db.execute(
        select(
            Card.set_id,
            func.sum(case((CardStat.last.is_(True), 1), else_=0)),
            func.sum(case((CardStat.due_at <= now, 1), else_=0)),
        )
        .join(CardStat, CardStat.card_id == Card.id)
        .where(Card.set_id.in_(set_ids), CardStat.user_id == user_id)
        .group_by(Card.set_id)
    )
    for set_id, learned, due in rows:
        agg[set_id]["learned"] = int(learned or 0)
        agg[set_id]["due"] = int(due or 0)

    rows = await db.execute(
        select(StudySession.set_id, func.max(StudySession.created_at))
        .where(StudySession.user_id == user_id, StudySession.set_id.in_(set_ids))
        .group_by(StudySession.set_id)
    )
    for set_id, last in rows:
        agg[set_id]["last_study"] = iso(last)
    return agg
