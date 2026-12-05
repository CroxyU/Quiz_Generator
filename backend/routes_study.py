"""Учёба: подбор карточек, сохранение занятий, статистика, очередь повторений."""
import random
from typing import Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .db import (
    AnswerLog, Card, CardStat, ExampleProgress, FlashcardSet, StudySession, User, get_db, iso, utcnow,
)
from .deps import (
    card_payload, get_current_user, get_owned_set, loads, normalize_settings, resolve_day, set_aggregates,
)
from .srs import DEFAULT_EASE, next_schedule, order_cards

router = APIRouter()


class QuizRequest(BaseModel):
    counts: Dict[str, int] = {}
    # random — выбирать карточки случайно (а не «сначала ошибки и те, что пора повторить»);
    # limit — взять не больше стольких карточек (из числа подходящих под counts).
    random: bool = False
    limit: Optional[int] = Field(None, ge=1, le=1000)

    @field_validator("counts")
    @classmethod
    def _counts(cls, v: Dict[str, int]) -> Dict[str, int]:
        for amount in v.values():
            if amount < 0 or amount > 1000:
                raise ValueError("Количество карточек должно быть неотрицательным целым числом")
        return v


class AnswerIn(BaseModel):
    card_id: int
    ok: bool


class SessionIn(BaseModel):
    set_id: int
    title: Optional[str] = Field(None, max_length=200)
    mode: Literal["cards", "quiz", "review"] = "cards"
    answers: List[AnswerIn] = Field(min_length=1, max_length=500)
    duration_sec: int = Field(0, ge=0, le=4 * 3600)
    day: Optional[str] = Field(None, max_length=10)
    client_id: Optional[str] = Field(None, pattern=r"^[A-Za-z0-9_\-]{8,40}$")


@router.post("/api/sets/{set_id}/quiz")
async def start_quiz(
    set_id: int, payload: QuizRequest,
    db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user),
):
    await get_owned_set(db, set_id, user.id)
    rows = await db.execute(
        select(Card, CardStat)
        .outerjoin(CardStat, (CardStat.card_id == Card.id) & (CardStat.user_id == user.id))
        .where(Card.set_id == set_id)
        .order_by(Card.id)
    )
    items = [(card, stat) for card, stat in rows]
    if not items:
        raise HTTPException(status_code=404, detail="В этом наборе нет карточек")

    settings = normalize_settings(loads(user.settings, {}))
    ordered = order_cards(items, utcnow(), shuffle=settings["shuffle"], mistakes_first=settings["mistakes"])
    if payload.random:
        random.shuffle(ordered)

    if payload.counts:
        # counts задаёт точное количество карточек каждого вида; не названные виды не берутся.
        left = dict(payload.counts)
        chosen = []
        for card, stat in ordered:
            if left.get(card.type, 0) > 0:
                left[card.type] -= 1
                chosen.append((card, stat))
    else:
        chosen = ordered

    if payload.limit and len(chosen) > payload.limit:
        chosen = random.sample(chosen, payload.limit) if payload.random else chosen[:payload.limit]
    if payload.random:
        random.shuffle(chosen)

    return {"cards": [card_payload(card, stat) for card, stat in chosen]}


@router.get("/api/review/today")
async def review_today(limit: int = 30, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """Карточки из всех колод, у которых подошёл срок повторения (самые просроченные — первыми)."""
    limit = max(1, min(limit, 100))
    now = utcnow()
    due = (
        select(Card, CardStat, FlashcardSet)
        .join(CardStat, (CardStat.card_id == Card.id) & (CardStat.user_id == user.id))
        .join(FlashcardSet, FlashcardSet.id == Card.set_id)
        .where(FlashcardSet.user_id == user.id, CardStat.due_at <= now)
    )
    total = (await db.execute(
        select(func.count()).select_from(due.with_only_columns(Card.id).subquery())
    )).scalar_one()
    rows = await db.execute(due.order_by(CardStat.due_at).limit(limit))
    return {
        "total_due": total,
        "cards": [
            {**card_payload(card, stat), "set_id": s.id, "set_title": s.title, "subject": s.subject}
            for card, stat, s in rows
        ],
    }


@router.post("/api/sessions")
async def save_session(payload: SessionIn, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    set_obj = await get_owned_set(db, payload.set_id, user.id)
    user_id, set_title = user.id, set_obj.title

    if payload.client_id:
        # Повторная отправка того же занятия (например, после офлайна) не должна дублировать статистику.
        existing = (await db.execute(
            select(StudySession).where(StudySession.user_id == user_id, StudySession.client_id == payload.client_id)
        )).scalars().first()
        if existing:
            return {"session_id": existing.id, "n": existing.n, "ok": existing.ok, "duplicate": True}

    card_ids = {a.card_id for a in payload.answers}
    cards = {
        c.id: c for c in (await db.execute(
            select(Card).where(Card.set_id == payload.set_id, Card.id.in_(card_ids))
        )).scalars()
    }
    answers = [a for a in payload.answers if a.card_id in cards]
    if not answers:
        raise HTTPException(status_code=400, detail="Ответы не относятся к карточкам этого набора")

    stats = {
        s.card_id: s for s in (await db.execute(
            select(CardStat).where(CardStat.card_id.in_(list(cards)), CardStat.user_id == user_id)
        )).scalars()
    }

    now = utcnow()
    day = resolve_day(payload.day)
    session = StudySession(
        user_id=user_id, set_id=payload.set_id, title=(payload.title or "").strip() or set_title,
        mode=payload.mode, n=len(answers), ok=sum(1 for a in answers if a.ok),
        duration_sec=payload.duration_sec, day=day, client_id=payload.client_id, created_at=now,
    )
    db.add(session)
    await db.flush()

    for answer in answers:
        card = cards[answer.card_id]
        stat = stats.get(card.id)
        if stat is None:
            stat = stats[card.id] = CardStat(
                card_id=card.id, user_id=user_id, n=0, ok=0, ease=DEFAULT_EASE, interval_days=0, repetitions=0,
            )
            db.add(stat)
        stat.ease, stat.interval_days, stat.repetitions, stat.due_at = next_schedule(
            stat.ease, stat.interval_days, stat.repetitions, answer.ok, now
        )
        stat.n += 1
        stat.ok += 1 if answer.ok else 0
        stat.last = answer.ok
        stat.last_answer_at = now
        db.add(AnswerLog(
            user_id=user_id, session_id=session.id, card_id=card.id, type=card.type,
            ok=answer.ok, day=day, created_at=now,
        ))

    await db.commit()
    return {"session_id": session.id, "n": session.n, "ok": session.ok}


# ------------------------------------------ занятия по встроенным примерам колод

class ExampleAnswerIn(BaseModel):
    card_key: str = Field(pattern=r"^[A-Za-z0-9_\-]{1,40}$")
    type: Literal["def", "choice", "stmt", "tf"]
    ok: bool


class ExampleSessionIn(BaseModel):
    deck_id: str = Field(pattern=r"^[A-Za-z0-9_\-]{1,40}$")
    title: str = Field(max_length=200)
    mode: Literal["cards", "quiz", "review"] = "cards"
    answers: List[ExampleAnswerIn] = Field(min_length=1, max_length=500)
    duration_sec: int = Field(0, ge=0, le=4 * 3600)
    day: Optional[str] = Field(None, max_length=10)
    client_id: Optional[str] = Field(None, pattern=r"^[A-Za-z0-9_\-]{8,40}$")


@router.get("/api/examples/progress")
async def examples_progress(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """Прогресс пользователя по карточкам примеров: {ключ карточки: {n, ok, last, at}}."""
    rows = (await db.execute(select(ExampleProgress).where(ExampleProgress.user_id == user.id))).scalars()
    return {"cards": {r.key: {"n": r.n, "ok": r.ok, "last": r.last, "at": iso(r.last_at)} for r in rows}}


@router.post("/api/sessions/example")
async def save_example_session(
    payload: ExampleSessionIn, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user),
):
    """Сохраняет занятие по встроенному примеру: статистика (дни, виды, занятия) и прогресс по карточкам."""
    user_id = user.id
    if payload.client_id:
        existing = (await db.execute(
            select(StudySession).where(StudySession.user_id == user_id, StudySession.client_id == payload.client_id)
        )).scalars().first()
        if existing:
            return {"session_id": existing.id, "n": existing.n, "ok": existing.ok, "duplicate": True}

    now = utcnow()
    day = resolve_day(payload.day)
    session = StudySession(
        user_id=user_id, set_id=None, title=payload.title.strip() or "Пример колоды", mode=payload.mode,
        n=len(payload.answers), ok=sum(1 for a in payload.answers if a.ok),
        duration_sec=payload.duration_sec, day=day, client_id=payload.client_id, created_at=now,
    )
    db.add(session)
    await db.flush()

    keys = {a.card_key for a in payload.answers}
    progress = {
        r.key: r for r in (await db.execute(
            select(ExampleProgress).where(ExampleProgress.user_id == user_id, ExampleProgress.key.in_(keys))
        )).scalars()
    }
    for answer in payload.answers:
        row = progress.get(answer.card_key)
        if row is None:
            row = progress[answer.card_key] = ExampleProgress(user_id=user_id, key=answer.card_key, n=0, ok=0)
            db.add(row)
        row.n += 1
        row.ok += 1 if answer.ok else 0
        row.last, row.last_at = answer.ok, now
        db.add(AnswerLog(
            user_id=user_id, session_id=session.id, card_id=None, type=answer.type,
            ok=answer.ok, day=day, created_at=now,
        ))
    await db.commit()
    return {"session_id": session.id, "n": session.n, "ok": session.ok}


@router.get("/api/stats")
async def get_stats(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    uid = user.id
    correct = func.sum(case((AnswerLog.ok.is_(True), 1), else_=0))

    days = [
        {"date": day, "n": n, "ok": int(ok or 0)}
        for day, n, ok in await db.execute(
            select(AnswerLog.day, func.count(AnswerLog.id), correct)
            .where(AnswerLog.user_id == uid).group_by(AnswerLog.day).order_by(AnswerLog.day)
        )
    ]
    types = {
        t: {"n": n, "ok": int(ok or 0)}
        for t, n, ok in await db.execute(
            select(AnswerLog.type, func.count(AnswerLog.id), correct)
            .where(AnswerLog.user_id == uid).group_by(AnswerLog.type)
        )
    }
    sessions = (await db.execute(
        select(StudySession).where(StudySession.user_id == uid)
        .order_by(StudySession.created_at.desc()).limit(20)
    )).scalars().all()
    time_spent = (await db.execute(
        select(func.coalesce(func.sum(StudySession.duration_sec), 0)).where(StudySession.user_id == uid)
    )).scalar_one()

    user_sets = (await db.execute(
        select(FlashcardSet).where(FlashcardSet.user_id == uid).order_by(FlashcardSet.id.desc())
    )).scalars().all()
    agg = await set_aggregates(db, uid, [s.id for s in user_sets])

    return {
        "days": days,
        "totals": {"n": sum(d["n"] for d in days), "ok": sum(d["ok"] for d in days)},
        "types": types,
        "sessions": [{
            "set_id": s.set_id, "title": s.title, "mode": s.mode, "n": s.n, "ok": s.ok,
            "duration_sec": s.duration_sec, "created_at": iso(s.created_at),
        } for s in sessions],
        "sets": [
            {"id": s.id, "title": s.title, "learned": agg[s.id]["learned"], "total": agg[s.id]["card_count"],
             "due": agg[s.id]["due"]}
            for s in user_sets
        ],
        "time_spent_sec": int(time_spent or 0),
        "since": iso(user.created_at),
    }
