"""Колоды: распознавание фото, генерация, редактирование, экспорт, публичные ссылки, поиск."""
import asyncio
import csv
import html
import io
import json
import os
import re
import tempfile
import traceback
from typing import Any, Dict, List, Literal, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ai.OCR import OCR_API, OCREmptyError, OCRInvalidFormatError, OCRServiceError, OCRTimeoutError
from . import grading
from .db import AsyncSessionLocal, Card, CardStat, FlashcardSet, User, get_db, iso
from .deps import (
    MAX_CARDS_PER_SET, MAX_UPLOAD_BYTES, card_payload, card_row, clean_folder, clean_tags,
    enforce_limit, get_current_user, get_owned_card, get_owned_set, loads, require_llm,
    set_aggregates, set_payload,
)
from ai.llm_client import llm
from .images import HEIC_SUPPORTED, ImageError, normalize_for_ocr
from .llm import (
    ALLOWED_CARD_TYPES, CARD_TYPES, MAX_PER_TYPE, MAX_TEXT_CHARS, MAX_TOTAL_CARDS,
    GenerationFailed, InvalidGenerationOutput, analyze_material, generate_study_material, material_capacity,
    validate_card, validate_graph,
)
from .security import client_ip, new_secret_token, sniff_image

router = APIRouter()

TYPE_LABEL = {
    "def": "Определение", "choice": "Выбор ответа", "stmt": "Верное утверждение",
    "tf": "Верно или неверно",
    "yn": "Да или нет",   # вид больше не создаётся; подпись нужна для экспорта старых карточек
}


# ------------------------------------------------------------------ схемы

def _check_counts(v: Dict[str, int], *, min_total: int = 1) -> Dict[str, int]:
    clean: Dict[str, int] = {}
    for card_type, amount in v.items():
        if card_type not in ALLOWED_CARD_TYPES:
            raise ValueError(f"Неизвестный вид карточек: {card_type}")
        if not 0 <= amount <= MAX_PER_TYPE:
            raise ValueError(f"Количество карточек каждого вида — от 0 до {MAX_PER_TYPE}")
        clean[card_type] = amount
    total = sum(clean.values())
    if total < min_total:
        raise ValueError("Выберите хотя бы одну карточку")
    if total > MAX_TOTAL_CARDS:
        raise ValueError(f"Всего карточек — не более {MAX_TOTAL_CARDS}")
    return clean


class GraphIn(BaseModel):
    """Готовая карта знаний (результат /api/analyze, возможно, правленый): карточки привяжутся к её понятиям."""
    nodes: List[Dict[str, Any]] = Field(max_length=300)
    edges: List[Dict[str, Any]] = Field(max_length=1500)


class AnalyzeRequest(BaseModel):
    mode: Literal["text", "topic"] = "text"
    text: Optional[str] = Field(None, max_length=MAX_TEXT_CHARS)
    topic: Optional[str] = Field(None, max_length=200)


class GenerateRequest(BaseModel):
    mode: Literal["text", "topic"] = "text"
    text: Optional[str] = Field(None, max_length=MAX_TEXT_CHARS)
    topic: Optional[str] = Field(None, max_length=200)
    title: str = Field("Новый конспект", max_length=200)
    subject: str = Field("Другое", max_length=100)
    source: Optional[str] = Field(None, max_length=255)
    counts: Dict[str, int] = {"def": 3, "choice": 3, "stmt": 2, "tf": 2}
    graph: Optional[GraphIn] = None
    difficulty: Literal["easy", "mid", "hard"] = "mid"
    strict: bool = True
    folder: Optional[str] = Field(None, max_length=60)
    tags: Optional[List[str]] = Field(None, max_length=20)

    @field_validator("counts")
    @classmethod
    def _counts(cls, v: Dict[str, int]) -> Dict[str, int]:
        return _check_counts(v)


class MoreRequest(BaseModel):
    counts: Dict[str, int]

    @field_validator("counts")
    @classmethod
    def _counts(cls, v: Dict[str, int]) -> Dict[str, int]:
        return _check_counts(v)


class PatchSet(BaseModel):
    title: Optional[str] = Field(None, min_length=1, max_length=200)
    subject: Optional[str] = Field(None, min_length=1, max_length=100)
    folder: Optional[str] = Field(None, max_length=60)
    tags: Optional[List[str]] = Field(None, max_length=20)


class CardIn(BaseModel):
    type: Literal["def", "choice", "stmt", "tf"]
    q: str = Field(min_length=1, max_length=2000)
    a: Optional[str] = Field(None, max_length=4000)
    options: Optional[List[str]] = Field(None, max_length=8)
    correct: Optional[int] = None
    truth: Optional[bool] = None
    why: Optional[str] = Field(None, max_length=4000)


class GradeRequest(BaseModel):
    answer: str = Field(max_length=grading.MAX_ANSWER_CHARS)


# --------------------------------------------------------------- помощники

def _node_ids(set_obj: FlashcardSet) -> set:
    graph = loads(set_obj.graph_data, {})
    return {n.get("id") for n in graph.get("nodes", []) if isinstance(n, dict)}


def _validated_card(payload: CardIn, node_ids: set, concepts: Optional[List[str]] = None) -> Dict[str, Any]:
    data = payload.model_dump()
    data["concepts"] = concepts or []
    try:
        return validate_card(data, 0, node_ids)
    except InvalidGenerationOutput as exc:
        # Сообщения содержат номер карточки («#1») — для одиночной карточки он лишний.
        raise HTTPException(status_code=422, detail=re.sub(r"\s*#1\b", "", str(exc)))


def _is_topic_source(set_obj: FlashcardSet) -> bool:
    return (set_obj.source or "").startswith("Тема:")


async def _all_questions(db: AsyncSession, set_id: int) -> List[str]:
    return [q for (q,) in await db.execute(select(Card.q).where(Card.set_id == set_id))]


def _material_from(mode: str, text: Optional[str], topic: Optional[str]) -> str:
    if mode == "topic":
        material = (topic or "").strip()
        if len(material) < 3:
            raise HTTPException(status_code=400, detail="Укажите тему (минимум 3 символа)")
        return material
    material = (text or "").strip()
    if not material:
        raise HTTPException(status_code=400, detail="Текст пуст")
    return material


def _prepare_generation(payload: GenerateRequest):
    """Проверяет вход и возвращает (материал для ИИ, подпись источника, готовая карта или None)."""
    material = _material_from(payload.mode, payload.text, payload.topic)
    graph = None
    if payload.graph is not None:
        try:
            graph = validate_graph(payload.graph.model_dump())
        except InvalidGenerationOutput as exc:
            raise HTTPException(status_code=422, detail=f"Некорректная карта понятий: {exc}")
    if payload.mode == "topic":
        return material, f"Тема: {material}"[:255], graph

    # Потолок числа карточек по объёму материала: больше модель не из чего сделать и начнёт повторяться.
    capacity = material_capacity(material, len(graph["nodes"]) if graph else 0)
    total = sum(payload.counts.values())
    if total > capacity:
        raise HTTPException(
            status_code=422,
            detail=f"Из такого объёма материала можно сделать не более {capacity} карточек, а вы просите {total}. "
                   "Добавьте материала или уменьшите количество.",
        )
    return material, (payload.source or "").strip()[:255] or "Вставленный текст", graph


async def _generate_cards(client, payload: GenerateRequest, material: str, graph, on_progress=None):
    """Карточки (и граф, если готовой карты нет). Готовая карта сохраняется как есть, карточки привязываются к ней."""
    result = await generate_study_material(
        client, text=material, mode=payload.mode, strict=payload.strict,
        difficulty=payload.difficulty, counts=payload.counts,
        with_graph=graph is None, nodes=graph["nodes"] if graph else None, on_progress=on_progress,
    )
    if graph is not None:
        result.graph = graph
    return result


async def _save_new_set(session: AsyncSession, user_id: int, payload: GenerateRequest, result, material, source):
    new_set = FlashcardSet(
        user_id=user_id,
        title=payload.title.strip() or "Новый конспект",
        subject=payload.subject.strip() or "Другое",
        source=source,
        difficulty=payload.difficulty,
        strict=payload.strict,
        folder=clean_folder(payload.folder),
        tags_json=json.dumps(clean_tags(payload.tags), ensure_ascii=False),
        graph_data=json.dumps(result.graph, ensure_ascii=False),
        summary=result.summary if payload.mode == "topic" else material,
    )
    try:
        session.add(new_set)
        await session.flush()  # получаем new_set.id до сохранения карточек
        for card in result.cards:
            session.add(card_row(card, new_set.id))
        await session.commit()
    except Exception as exc:
        await session.rollback()
        print(f"Ошибка сохранения набора: {exc!r}")
        raise HTTPException(status_code=500, detail="ИИ сформировал результат, но не удалось сохранить набор")
    return new_set


def _result_body(new_set: FlashcardSet, result) -> Dict[str, Any]:
    return {
        "set_id": new_set.id, "graph": result.graph, "cards": result.cards,
        "summary": new_set.summary, "short": result.short, "partial": result.partial,
    }


# --------------------------------------------------------------------- OCR

@router.post("/api/ocr")
async def process_ocr(file: UploadFile = File(...), user: User = Depends(get_current_user)):
    enforce_limit("ocr_user", user.id)

    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Файл больше 20 МБ. Уменьшите фото или разделите конспект.")
    # Тип определяем по содержимому: имя файла и Content-Type задаёт клиент и им можно манипулировать.
    kind = sniff_image(data)
    if kind not in ("jpeg", "png", "heic"):
        raise HTTPException(status_code=400, detail="Допустимы только фото в формате JPG, PNG или HEIC")
    if kind == "heic" and not HEIC_SUPPORTED:
        raise HTTPException(status_code=415, detail="Формат HEIC на сервере не поддерживается. Сохраните фото как JPG.")
    try:
        # Приводим к JPEG разумного размера: HEIC→JPEG, поворот по EXIF, сжатие под лимит OCR, без метаданных.
        jpeg = await run_in_threadpool(normalize_for_ocr, data)
    except ImageError:
        raise HTTPException(status_code=400, detail="Не удалось прочитать изображение. Возможно, файл повреждён.")

    fd, temp_path = tempfile.mkstemp(prefix="ocr_", suffix=".jpg")
    try:
        with os.fdopen(fd, "wb") as buffer:
            buffer.write(jpeg)
        # OCR и LLM-коррекция синхронные и долгие — выносим из цикла событий.
        text = await run_in_threadpool(OCR_API, temp_path)
        return {"text": text}
    except OCRTimeoutError:
        raise HTTPException(status_code=504, detail="Сервис распознавания не ответил вовремя. Попробуйте ещё раз.")
    except OCREmptyError:
        raise HTTPException(status_code=422, detail="Не удалось найти текст на фото. Сфотографируйте чётче и ближе.")
    except OCRInvalidFormatError:
        raise HTTPException(status_code=400, detail="Не удалось обработать файл. Загрузите фото в формате JPG, PNG или HEIC.")
    except OCRServiceError as exc:
        print(f"Ошибка сервиса OCR: {exc}")
        raise HTTPException(status_code=502, detail="Сервис распознавания временно недоступен. Попробуйте позже.")
    except Exception:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail="Не удалось распознать текст.")
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


# -------------------------------------------------------------- генерация

@router.post("/api/analyze")
async def analyze(payload: AnalyzeRequest, user: User = Depends(get_current_user)):
    """Первый шаг создания колоды: карта знаний по материалу (при генерации по теме — ещё и конспект).

    Ничего не сохраняет. Ответ содержит граф, текст, из которого потом делаются карточки, и потолок их числа
    по объёму материала — по нему интерфейс ограничивает выбор количества вопросов.
    """
    client = require_llm()
    material = _material_from(payload.mode, payload.text, payload.topic)
    enforce_limit("analyze_user", user.id)
    try:
        result = await analyze_material(client, text=material, mode=payload.mode)
    except GenerationFailed as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    text = result.summary if payload.mode == "topic" else material
    capacity = material_capacity(text, len(result.graph["nodes"]))
    return {
        "graph": result.graph, "text": text, "words": len(text.split()),
        "capacity": {"total": capacity, "per_type": min(MAX_PER_TYPE, capacity)},
    }


@router.post("/api/generate")
async def generate_set(
    payload: GenerateRequest, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user),
):
    client = require_llm()
    material, source, graph = _prepare_generation(payload)
    enforce_limit("generate_user", user.id)
    user_id = user.id

    try:
        result = await _generate_cards(client, payload, material, graph)
    except GenerationFailed as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)

    new_set = await _save_new_set(db, user_id, payload, result, material, source)
    return _result_body(new_set, result)


@router.post("/api/generate/stream")
async def generate_set_stream(payload: GenerateRequest, user: User = Depends(get_current_user)):
    """То же, что /api/generate, но ответ приходит построчным JSON (NDJSON) с ходом работы модели:
    {"event":"progress","stage":"model|graph|cards|retry|save",...}, затем {"event":"result",...}
    или {"event":"error","status":...,"detail":...}."""
    client = require_llm()
    material, source, graph = _prepare_generation(payload)
    enforce_limit("generate_user", user.id)
    user_id = user.id

    queue: asyncio.Queue = asyncio.Queue()

    async def emit(event: Dict[str, Any]) -> None:
        await queue.put(event if "event" in event else {"event": "progress", **event})

    async def worker() -> None:
        try:
            result = await _generate_cards(client, payload, material, graph, on_progress=emit)
            await emit({"stage": "save"})
            # Своя сессия БД: сессия запроса к этому моменту может быть уже закрыта.
            async with AsyncSessionLocal() as session:
                new_set = await _save_new_set(session, user_id, payload, result, material, source)
            await emit({"event": "result", **_result_body(new_set, result)})
        except GenerationFailed as exc:
            await emit({"event": "error", "status": exc.status_code, "detail": exc.detail})
        except HTTPException as exc:
            await emit({"event": "error", "status": exc.status_code, "detail": exc.detail})
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            await emit({"event": "error", "status": 500, "detail": "Ошибка генерации. Подробности — в логах сервера."})
        finally:
            await queue.put(None)

    task = asyncio.create_task(worker())

    async def body():
        # Браузеры копят первые килобайты ответа неизвестного типа, прежде чем отдать их странице, —
        # из-за этого первые события прогресса приходили бы пачкой. Пустая строка-«разгонка» это снимает
        # (клиент пустые строки пропускает).
        yield b" " * 2048 + b"\n"
        try:
            while True:
                event = await queue.get()
                if event is None:
                    break
                yield (json.dumps(event, ensure_ascii=False) + "\n").encode()
        finally:
            if not task.done():
                task.cancel()   # клиент ушёл или нажал «Отменить» — не тратим токены впустую

    return StreamingResponse(
        body(), media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


# ------------------------------------------------------------------ наборы

@router.get("/api/sets")
async def get_sets(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    result = await db.execute(
        select(FlashcardSet).where(FlashcardSet.user_id == user.id).order_by(FlashcardSet.id.desc())
    )
    sets = result.scalars().all()
    agg = await set_aggregates(db, user.id, [s.id for s in sets])
    return [set_payload(s, agg[s.id]) for s in sets]


@router.get("/api/sets/{set_id}")
async def get_set_detail(set_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    set_obj = await get_owned_set(db, set_id, user.id)
    rows = await db.execute(
        select(Card, CardStat)
        .outerjoin(CardStat, (CardStat.card_id == Card.id) & (CardStat.user_id == user.id))
        .where(Card.set_id == set_id)
        .order_by(Card.id)
    )
    return {
        "set": {
            "id": set_obj.id, "title": set_obj.title, "subject": set_obj.subject, "source": set_obj.source,
            "difficulty": set_obj.difficulty, "summary": set_obj.summary, "folder": set_obj.folder,
            "tags": loads(set_obj.tags_json, []), "share_token": set_obj.share_token, "strict": set_obj.strict,
            "created_at": iso(set_obj.created_at),
            "graph": loads(set_obj.graph_data, {"nodes": [], "edges": []}),
        },
        "cards": [card_payload(card, stat) for card, stat in rows],
    }


@router.patch("/api/sets/{set_id}")
async def patch_set(
    set_id: int, payload: PatchSet, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
):
    set_obj = await get_owned_set(db, set_id, user.id)
    fields = payload.model_fields_set
    if "title" in fields and payload.title is not None:
        set_obj.title = payload.title.strip() or set_obj.title
    if "subject" in fields and payload.subject is not None:
        set_obj.subject = payload.subject.strip() or set_obj.subject
    if "folder" in fields:
        set_obj.folder = clean_folder(payload.folder)
    if "tags" in fields:
        set_obj.tags_json = json.dumps(clean_tags(payload.tags), ensure_ascii=False)
    await db.commit()
    agg = await set_aggregates(db, user.id, [set_obj.id])
    return set_payload(set_obj, agg[set_obj.id])


@router.delete("/api/sets/{set_id}")
async def delete_set(set_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    set_obj = await get_owned_set(db, set_id, user.id)
    try:
        # cascade="all, delete-orphan" удалит и карточки набора (вместе с их статистикой).
        await db.delete(set_obj)
        await db.commit()
    except Exception as exc:
        await db.rollback()
        print(f"Ошибка удаления набора {set_id}: {exc!r}")
        raise HTTPException(status_code=500, detail="Не удалось удалить набор")
    return {"message": "Набор и связанные карточки успешно удалены", "set_id": set_id}


# ---------------------------------------------------------------- карточки

@router.post("/api/sets/{set_id}/cards")
async def add_card(
    set_id: int, payload: CardIn, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
):
    """Добавляет карточку, составленную вручную."""
    set_obj = await get_owned_set(db, set_id, user.id)
    count = len(await _all_questions(db, set_id))
    if count >= MAX_CARDS_PER_SET:
        raise HTTPException(status_code=400, detail=f"В колоде не может быть больше {MAX_CARDS_PER_SET} карточек")
    card = card_row(_validated_card(payload, _node_ids(set_obj)), set_id)
    db.add(card)
    await db.commit()
    return card_payload(card)


@router.patch("/api/cards/{card_id}")
async def edit_card(
    card_id: int, payload: CardIn, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
):
    """Заменяет содержимое карточки. Прогресс сбрасывается, только если изменился вопрос или ответ."""
    card = await get_owned_card(db, card_id, user.id)
    set_obj = await get_owned_set(db, card.set_id, user.id)
    data = _validated_card(payload, _node_ids(set_obj), loads(card.concepts_json, []))

    before = (card.type, card.q, card.a, card.options_json, card.correct, card.truth, card.yes)
    new = card_row(data, card.set_id)
    after = (new.type, new.q, new.a, new.options_json, new.correct, new.truth, new.yes)
    card.type, card.q, card.a, card.options_json = new.type, new.q, new.a, new.options_json
    card.correct, card.truth, card.yes, card.why = new.correct, new.truth, new.yes, new.why

    stat = await db.get(CardStat, card.id)
    if stat is not None and before != after:
        await db.delete(stat)
        stat = None
    await db.commit()
    return card_payload(card, stat)


@router.delete("/api/cards/{card_id}")
async def delete_card(card_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    card = await get_owned_card(db, card_id, user.id)
    await db.delete(card)
    await db.commit()
    return {"message": "Карточка удалена", "card_id": card_id}


@router.post("/api/cards/{card_id}/regenerate")
async def regenerate_card(card_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """Заменяет карточку новой того же вида по тому же конспекту. Прогресс по ней сбрасывается."""
    client = require_llm()
    card = await get_owned_card(db, card_id, user.id)
    set_obj = await get_owned_set(db, card.set_id, user.id)
    if not (set_obj.summary or "").strip():
        raise HTTPException(status_code=400, detail="У этой колоды нет сохранённого конспекта — перегенерировать не из чего.")
    enforce_limit("card_ai_user", user.id)

    nodes = loads(set_obj.graph_data, {}).get("nodes", [])
    questions = await _all_questions(db, set_obj.id)
    card_type, set_id, difficulty = card.type, set_obj.id, set_obj.difficulty
    strict = bool(set_obj.strict) and not _is_topic_source(set_obj)
    try:
        result = await generate_study_material(
            client, text=set_obj.summary, mode="text", strict=strict, difficulty=difficulty,
            counts={card_type: 1}, with_graph=False, nodes=nodes, existing_questions=questions,
        )
    except GenerationFailed as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)

    new = card_row(result.cards[0], set_id)
    card.q, card.a, card.options_json, card.correct = new.q, new.a, new.options_json, new.correct
    card.truth, card.yes, card.why, card.concepts_json = new.truth, new.yes, new.why, new.concepts_json
    stat = await db.get(CardStat, card.id)
    if stat is not None:
        await db.delete(stat)
    await db.commit()
    return card_payload(card)


@router.post("/api/sets/{set_id}/more")
async def generate_more(
    set_id: int, payload: MoreRequest, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
):
    """Догенерирует карточки по тому же конспекту, не повторяя уже имеющиеся вопросы."""
    client = require_llm()
    set_obj = await get_owned_set(db, set_id, user.id)
    if not (set_obj.summary or "").strip():
        raise HTTPException(status_code=400, detail="У этой колоды нет сохранённого конспекта — догенерировать не из чего.")
    questions = await _all_questions(db, set_id)
    if len(questions) + sum(payload.counts.values()) > MAX_CARDS_PER_SET:
        raise HTTPException(status_code=400, detail=f"В колоде не может быть больше {MAX_CARDS_PER_SET} карточек")
    enforce_limit("generate_user", user.id)

    nodes = loads(set_obj.graph_data, {}).get("nodes", [])
    strict = bool(set_obj.strict) and not _is_topic_source(set_obj)
    text, difficulty = set_obj.summary, set_obj.difficulty
    try:
        result = await generate_study_material(
            client, text=text, mode="text", strict=strict, difficulty=difficulty,
            counts=payload.counts, with_graph=False, nodes=nodes, existing_questions=questions,
        )
    except GenerationFailed as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)

    rows = [card_row(c, set_id) for c in result.cards]
    db.add_all(rows)
    await db.commit()
    return {"cards": [card_payload(r) for r in rows], "short": result.short, "partial": result.partial}


@router.post("/api/cards/{card_id}/grade")
async def grade_card_answer(
    card_id: int, payload: GradeRequest, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
):
    """Проверяет ответ на определение, введённый текстом: быстрые правила → ИИ → запасной вариант."""
    card = await get_owned_card(db, card_id, user.id)
    if card.type != "def" or not card.a:
        raise HTTPException(status_code=400, detail="Проверка текстом доступна только для определений")
    enforce_limit("grade_user", user.id)

    verdict = grading.quick_grade(card.a, payload.answer)
    if verdict is None and llm.configured:
        verdict = await grading.ai_grade(llm, card.q, card.a, payload.answer)
    if verdict is None:
        verdict = grading.fallback_grade(card.a, payload.answer)
    return verdict


# ------------------------------------------------------------------ поиск

@router.get("/api/search")
async def search(q: str, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """Поиск по вопросам, ответам и пояснениям карточек, а также по названиям и тегам колод."""
    needle = " ".join(q.split()).casefold()
    if len(needle) < 2 or len(needle) > 100:
        raise HTTPException(status_code=422, detail="Запрос должен содержать от 2 до 100 символов")

    sets = {s.id: s for s in (await db.execute(
        select(FlashcardSet).where(FlashcardSet.user_id == user.id)
    )).scalars()}
    # SQLite не умеет регистронезависимый поиск по кириллице, поэтому фильтруем в Python.
    # Для личных колод (сотни карточек) этого достаточно.
    rows = await db.execute(
        select(Card).join(FlashcardSet, FlashcardSet.id == Card.set_id)
        .where(FlashcardSet.user_id == user.id).order_by(Card.id.desc()).limit(20000)
    )
    cards = []
    for card in rows.scalars():
        haystack = " ".join(filter(None, [
            card.q, card.a, card.why, " ".join(loads(card.options_json, None) or []),
        ])).casefold()
        if needle in haystack:
            s = sets[card.set_id]
            cards.append({"card": card_payload(card), "set_id": s.id, "set_title": s.title, "subject": s.subject})
            if len(cards) >= 50:
                break
    decks = [
        {"id": s.id, "title": s.title}
        for s in sets.values()
        if needle in " ".join([s.title, s.subject or "", s.folder or "", *loads(s.tags_json, [])]).casefold()
    ]
    return {"cards": cards, "decks": decks}


# ----------------------------------------------------------------- экспорт

def _answer_text(c: Dict[str, Any]) -> str:
    if c["type"] == "def":
        return c["a"] or ""
    if c["type"] in ("choice", "stmt"):
        return (c["options"] or [""])[c["correct"] or 0]
    if c["type"] == "yn":   # старые карточки «Да/нет» (новые такого вида не создаются)
        return "Да" if c.get("yes") else "Нет"
    return "Верно" if c["truth"] else "Неверно"


def _export_csv(cards: List[Dict[str, Any]]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(["Вид", "Вопрос", "Ответ", "Варианты", "Пояснение"])
    for c in cards:
        writer.writerow([
            TYPE_LABEL[c["type"]], c["q"], _answer_text(c),
            " | ".join(c["options"]) if c["options"] else "", c["why"] or "",
        ])
    return "﻿" + out.getvalue()   # BOM: Excel сам определит UTF-8


def _anki_html(text: str) -> str:
    return html.escape(text).replace("\r", "").replace("\n", "<br>").replace("\t", " ")


def _export_anki(set_obj: FlashcardSet, cards: List[Dict[str, Any]]) -> str:
    """Текстовый файл для импорта в Anki (Файл → Импорт): поля через табуляцию, HTML, теги в 3-й колонке."""
    base_tags = [set_obj.subject, *loads(set_obj.tags_json, [])]
    deck = " ".join((set_obj.title or "Шалфей").split()).replace("\t", " ")
    lines = ["#separator:tab", "#html:true", "#notetype:Basic", f"#deck:{deck}", "#tags column:3"]
    for c in cards:
        front = f"<b>{_anki_html(c['q'])}</b>"
        if c["type"] in ("choice", "stmt"):
            front += "<br>" + "<br>".join(f"{i + 1}) {_anki_html(o)}" for i, o in enumerate(c["options"]))
        elif c["type"] == "tf":
            front = f"Верно или неверно?<br>{front}"
        back = f"<b>{_anki_html(_answer_text(c))}</b>" if c["type"] != "def" else _anki_html(c["a"] or "")
        if c["why"] and c["type"] != "def":
            back += f"<br><i>{_anki_html(c['why'])}</i>"
        tags = " ".join(t.replace(" ", "_") for t in [*base_tags, TYPE_LABEL[c["type"]]] if t)
        lines.append(f"{front}\t{back}\t{tags}")
    return "\n".join(lines) + "\n"


def _content_disposition(title: str, ext: str) -> str:
    safe = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", title).strip(" .") or "deck"
    return f"attachment; filename=\"deck.{ext}\"; filename*=UTF-8''{quote(safe[:80])}.{ext}"


@router.get("/api/sets/{set_id}/export")
async def export_set(
    set_id: int, format: Literal["csv", "anki", "json"] = "csv",
    db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user),
):
    set_obj = await get_owned_set(db, set_id, user.id)
    cards = [card_payload(c) for c in (await db.execute(
        select(Card).where(Card.set_id == set_id).order_by(Card.id)
    )).scalars()]
    title = set_obj.title
    if format == "csv":
        return Response(_export_csv(cards).encode("utf-8"), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": _content_disposition(title, "csv")})
    if format == "anki":
        return Response(_export_anki(set_obj, cards).encode("utf-8"), media_type="text/plain; charset=utf-8",
                        headers={"Content-Disposition": _content_disposition(title, "txt")})
    body = {
        "title": title, "subject": set_obj.subject, "source": set_obj.source, "difficulty": set_obj.difficulty,
        "folder": set_obj.folder, "tags": loads(set_obj.tags_json, []), "summary": set_obj.summary,
        "graph": loads(set_obj.graph_data, {"nodes": [], "edges": []}),
        "cards": [{k: c[k] for k in ("type", "q", "a", "options", "correct", "truth", "why", "concepts")}
                  for c in cards],
    }
    return JSONResponse(body, headers={"Content-Disposition": _content_disposition(title, "json")})


# ------------------------------------------------------ публичные ссылки

@router.post("/api/sets/{set_id}/share")
async def share_set(set_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """Включает публичную ссылку на колоду (только чтение). Прогресс владельца по ссылке не виден."""
    set_obj = await get_owned_set(db, set_id, user.id)
    if not set_obj.share_token:
        set_obj.share_token = new_secret_token(16)
        await db.commit()
    return {"token": set_obj.share_token, "path": f"#shared-{set_obj.share_token}"}


@router.delete("/api/sets/{set_id}/share")
async def unshare_set(set_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    set_obj = await get_owned_set(db, set_id, user.id)
    set_obj.share_token = None
    await db.commit()
    return {"message": "Публичная ссылка отключена"}


async def _shared_set(db: AsyncSession, token: str) -> FlashcardSet:
    set_obj = (await db.execute(
        select(FlashcardSet).where(FlashcardSet.share_token == token)
    )).scalar_one_or_none() if 10 <= len(token) <= 64 else None
    if not set_obj:
        raise HTTPException(status_code=404, detail="Колода не найдена или доступ по ссылке отключён")
    return set_obj


@router.get("/api/shared/{token}")
async def get_shared(token: str, request: Request, db: AsyncSession = Depends(get_db)):
    """Публичный просмотр колоды по ссылке (без входа). Владелец и чужой прогресс не раскрываются."""
    enforce_limit("shared_ip", client_ip(request))
    set_obj = await _shared_set(db, token)
    cards = (await db.execute(select(Card).where(Card.set_id == set_obj.id).order_by(Card.id))).scalars().all()
    keys = ("type", "q", "a", "options", "correct", "truth", "why", "concepts")
    return {
        "set": {
            "title": set_obj.title, "subject": set_obj.subject, "source": set_obj.source,
            "difficulty": set_obj.difficulty, "summary": set_obj.summary,
            "graph": loads(set_obj.graph_data, {"nodes": [], "edges": []}),
            "tags": loads(set_obj.tags_json, []), "created_at": iso(set_obj.created_at),
        },
        "cards": [{k: card_payload(c)[k] for k in keys} for c in cards],
    }


@router.post("/api/shared/{token}/copy")
async def copy_shared(token: str, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """Сохраняет себе копию общей колоды (без чужого прогресса)."""
    enforce_limit("copy_user", user.id)
    source = await _shared_set(db, token)
    user_id = user.id
    cards = (await db.execute(select(Card).where(Card.set_id == source.id).order_by(Card.id))).scalars().all()

    copy = FlashcardSet(
        user_id=user_id, title=f"{source.title} (копия)"[:200], subject=source.subject,
        source="Общая колода", difficulty=source.difficulty, strict=source.strict,
        graph_data=source.graph_data, summary=source.summary, tags_json=source.tags_json,
    )
    db.add(copy)
    await db.flush()
    for c in cards:
        db.add(Card(
            set_id=copy.id, type=c.type, q=c.q, a=c.a, options_json=c.options_json, correct=c.correct,
            truth=c.truth, yes=c.yes, why=c.why, concepts_json=c.concepts_json,
        ))
    await db.commit()
    return {"set_id": copy.id, "title": copy.title}
