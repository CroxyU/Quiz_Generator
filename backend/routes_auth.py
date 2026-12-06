"""Аккаунт: регистрация, вход, профиль, смена и сброс пароля, удаление, экспорт, отписка от писем."""
import base64
import json
from datetime import timedelta
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from . import mailer
from .db import Card, CardStat, FlashcardSet, PasswordReset, StudySession, User, get_db, iso, utcnow
from .deps import (
    DEFAULT_SETTINGS, enforce_limit, get_current_user, loads, normalize_settings, user_payload,
)
from .images import ImageError, make_avatar
from .security import (
    DUMMY_PASSWORD_HASH, EMAIL_RE, LIMITS, MAX_PASSWORD_BYTES, USERNAME_RE, client_ip,
    create_access_token, hash_token, limiter, new_secret_token, pwd_context, sniff_image,
    verify_unsubscribe_signature,
)

router = APIRouter()

MAX_AVATAR_BYTES = 5 * 1024 * 1024
AVATAR_KINDS = ("jpeg", "png", "webp")

FORGOT_MESSAGE = "Если такой email зарегистрирован, мы отправили на него письмо со ссылкой для сброса пароля."


def _check_password_bytes(value: str) -> str:
    if len(value.encode("utf-8")) > MAX_PASSWORD_BYTES:
        raise ValueError(f"Пароль слишком длинный (максимум {MAX_PASSWORD_BYTES} байт)")
    return value


def _check_email(value: str) -> str:
    value = value.strip().lower()
    if len(value) > 100 or not EMAIL_RE.match(value):
        raise ValueError("Некорректный email")
    return value


class UserCreate(BaseModel):
    username: str
    email: str
    password: str = Field(min_length=6, max_length=128)
    name: Optional[str] = Field(None, max_length=100)

    @field_validator("username")
    @classmethod
    def _username(cls, v: str) -> str:
        v = v.strip()
        if not USERNAME_RE.match(v):
            raise ValueError("Имя пользователя: 3–50 символов — буквы, цифры, «_», «.» и «-»")
        return v

    @field_validator("email")
    @classmethod
    def _email(cls, v: str) -> str:
        return _check_email(v)

    @field_validator("password")
    @classmethod
    def _password(cls, v: str) -> str:
        return _check_password_bytes(v)


class UserLogin(BaseModel):
    login: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=128)


class UserResponse(BaseModel):
    id: int
    username: str
    email: str
    name: Optional[str]
    avatar: Optional[str] = None
    directions: List[str]
    settings: Dict[str, Any]


class TokenResponse(BaseModel):
    token: str
    user: UserResponse


class PatchMe(BaseModel):
    name: Optional[str] = Field(None, max_length=100)
    settings: Optional[Dict[str, Any]] = None


class ChangePassword(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=6, max_length=128)

    @field_validator("new_password")
    @classmethod
    def _new(cls, v: str) -> str:
        return _check_password_bytes(v)


class ForgotRequest(BaseModel):
    email: str

    @field_validator("email")
    @classmethod
    def _email(cls, v: str) -> str:
        return _check_email(v)


class ResetRequest(BaseModel):
    token: str = Field(min_length=10, max_length=200)
    new_password: str = Field(min_length=6, max_length=128)

    @field_validator("new_password")
    @classmethod
    def _new(cls, v: str) -> str:
        return _check_password_bytes(v)


class DeleteAccount(BaseModel):
    password: str = Field(min_length=1, max_length=128)


def _token_response(user: User) -> Dict[str, Any]:
    return {"token": create_access_token(user.id, user.token_version or 0), "user": user_payload(user)}


# -------------------------------------------------------------------- вход

@router.post("/api/auth/register", response_model=TokenResponse)
async def register(data: UserCreate, request: Request, db: AsyncSession = Depends(get_db)):
    enforce_limit("register_ip", client_ip(request))

    existing = await db.execute(
        select(User.id).where(
            (func.lower(User.email) == data.email) | (func.lower(User.username) == data.username.lower())
        )
    )
    if existing.first():
        raise HTTPException(status_code=400, detail="Пользователь с таким именем или email уже существует")

    password_hash = await run_in_threadpool(pwd_context.hash, data.password)
    new_user = User(
        username=data.username, email=data.email, password_hash=password_hash,
        name=(data.name or "").strip() or data.username,
        settings=json.dumps(DEFAULT_SETTINGS), token_version=0,
    )
    db.add(new_user)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=400, detail="Пользователь с таким именем или email уже существует")
    return _token_response(new_user)


@router.post("/api/auth/login", response_model=TokenResponse)
async def login(data: UserLogin, request: Request, db: AsyncSession = Depends(get_db)):
    enforce_limit("login_ip", client_ip(request))

    login_name = data.login.strip().lower()
    fail_key = f"login_fail:{login_name}"
    fail_limit, fail_window = LIMITS["login_fail"]
    wait = limiter.retry_after(fail_key, fail_limit, fail_window)
    if wait:
        raise HTTPException(
            status_code=429,
            detail=f"Слишком много неудачных попыток входа. Повторите через {wait} с.",
            headers={"Retry-After": str(wait)},
        )

    result = await db.execute(
        select(User).where((func.lower(User.username) == login_name) | (func.lower(User.email) == login_name))
    )
    user = result.scalars().first()
    # Хэш проверяем всегда (для несуществующего пользователя — пустышку), чтобы время ответа не выдавало логины.
    valid = await run_in_threadpool(
        pwd_context.verify, data.password, user.password_hash if user else DUMMY_PASSWORD_HASH
    )
    if not user or not valid:
        limiter.record(fail_key, fail_window)
        raise HTTPException(status_code=401, detail="Неверный логин или пароль")

    limiter.clear(fail_key)
    return _token_response(user)


# ----------------------------------------------------------------- профиль

@router.get("/api/me")
async def get_me(user: User = Depends(get_current_user)):
    return user_payload(user)


@router.patch("/api/me")
async def patch_me(payload: PatchMe, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    if payload.name is not None:
        user.name = payload.name.strip() or user.username
    if payload.settings is not None:
        current = normalize_settings(loads(user.settings, {}))
        user.settings = json.dumps(normalize_settings(payload.settings, current))
    await db.commit()
    return user_payload(user)


@router.post("/api/me/avatar")
async def upload_avatar(
    file: UploadFile = File(...), db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user),
):
    """Загружает или заменяет фото профиля. Принимаются JPG, PNG и WebP до 5 МБ; хранится квадрат 256×256."""
    enforce_limit("avatar_user", user.id)
    data = await file.read(MAX_AVATAR_BYTES + 1)
    if len(data) > MAX_AVATAR_BYTES:
        raise HTTPException(status_code=413, detail="Фото больше 5 МБ. Выберите файл поменьше.")
    # Тип определяем по содержимому: имя файла и Content-Type задаёт клиент.
    if sniff_image(data) not in AVATAR_KINDS:
        raise HTTPException(status_code=400, detail="Подходят только фото в формате JPG, PNG или WebP")
    try:
        jpeg = await run_in_threadpool(make_avatar, data)
    except ImageError:
        raise HTTPException(status_code=400, detail="Не удалось прочитать изображение. Возможно, файл повреждён.")
    user.avatar = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
    await db.commit()
    return user_payload(user)


@router.delete("/api/me/avatar")
async def delete_avatar(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """Удаляет фото профиля — снова показывается заглушка с первой буквой имени."""
    user.avatar = None
    await db.commit()
    return user_payload(user)


# ---------------------------------------------------- пароль и удаление

@router.post("/api/auth/change-password", response_model=TokenResponse)
async def change_password(
    payload: ChangePassword, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
):
    fail_key, (limit, window) = f"pwchange_fail:{user.id}", LIMITS["pwchange_fail"]
    wait = limiter.retry_after(fail_key, limit, window)
    if wait:
        raise HTTPException(429, f"Слишком много неудачных попыток. Повторите через {wait} с.",
                            headers={"Retry-After": str(wait)})
    if not await run_in_threadpool(pwd_context.verify, payload.current_password, user.password_hash):
        limiter.record(fail_key, window)
        raise HTTPException(status_code=403, detail="Неверный текущий пароль")   # не 401: это не «сессия истекла»
    if payload.new_password == payload.current_password:
        raise HTTPException(status_code=400, detail="Новый пароль совпадает с текущим")

    user.password_hash = await run_in_threadpool(pwd_context.hash, payload.new_password)
    user.token_version = (user.token_version or 0) + 1   # остальные устройства придётся авторизовать заново
    await db.commit()
    limiter.clear(fail_key)
    return _token_response(user)


def _send_reset_email(to: str, link: str) -> None:
    mailer.send_email(
        to, "Сброс пароля — Шалфей",
        "Вы (или кто-то другой) запросили сброс пароля в сервисе «Шалфей».\n\n"
        f"Чтобы задать новый пароль, откройте ссылку (действует 1 час):\n{link}\n\n"
        "Если вы не запрашивали сброс, просто проигнорируйте это письмо — пароль не изменится.",
    )


@router.post("/api/auth/forgot")
async def forgot_password(
    payload: ForgotRequest, request: Request, background: BackgroundTasks, db: AsyncSession = Depends(get_db)
):
    """Всегда отвечает одинаково, чтобы нельзя было выяснить, какие email зарегистрированы."""
    enforce_limit("forgot_ip", client_ip(request))
    enforce_limit("forgot_email", payload.email)

    user = (await db.execute(select(User).where(func.lower(User.email) == payload.email))).scalars().first()
    if user:
        # Одна действующая ссылка на пользователя: прежние неиспользованные отзываем.
        for old in (await db.execute(
            select(PasswordReset).where(PasswordReset.user_id == user.id, PasswordReset.used_at.is_(None))
        )).scalars():
            old.used_at = utcnow()
        token = new_secret_token()
        db.add(PasswordReset(user_id=user.id, token_hash=hash_token(token), expires_at=utcnow() + timedelta(hours=1)))
        await db.commit()
        # Токен в фрагменте URL (#...) не попадает ни в логи сервера, ни в заголовок Referer.
        background.add_task(_send_reset_email, user.email, f"{mailer.app_base_url()}/#reset-{token}")
    return {"ok": True, "message": FORGOT_MESSAGE}


@router.post("/api/auth/reset", response_model=TokenResponse)
async def reset_password(payload: ResetRequest, request: Request, db: AsyncSession = Depends(get_db)):
    enforce_limit("forgot_ip", client_ip(request))
    reset = (await db.execute(
        select(PasswordReset).where(PasswordReset.token_hash == hash_token(payload.token))
    )).scalar_one_or_none()
    if not reset or reset.used_at is not None or reset.expires_at < utcnow():
        raise HTTPException(status_code=400, detail="Ссылка недействительна или устарела. Запросите новую.")
    user = await db.get(User, reset.user_id)
    if not user:
        raise HTTPException(status_code=400, detail="Ссылка недействительна или устарела. Запросите новую.")

    user.password_hash = await run_in_threadpool(pwd_context.hash, payload.new_password)
    user.token_version = (user.token_version or 0) + 1
    reset.used_at = utcnow()
    await db.commit()
    return _token_response(user)


@router.delete("/api/me")
async def delete_account(
    payload: DeleteAccount, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
):
    fail_key, (limit, window) = f"pwchange_fail:{user.id}", LIMITS["pwchange_fail"]
    wait = limiter.retry_after(fail_key, limit, window)
    if wait:
        raise HTTPException(429, f"Слишком много неудачных попыток. Повторите через {wait} с.",
                            headers={"Retry-After": str(wait)})
    if not await run_in_threadpool(pwd_context.verify, payload.password, user.password_hash):
        limiter.record(fail_key, window)
        raise HTTPException(status_code=403, detail="Неверный пароль")
    # Наборы и карточки удаляются каскадом ORM; занятия, ответы и статистика — каскадом внешних ключей.
    await db.delete(user)
    await db.commit()
    return {"message": "Аккаунт и все данные удалены"}


# ----------------------------------------------------------------- экспорт

@router.get("/api/me/export")
async def export_my_data(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """Все данные пользователя одним JSON-файлом (без хэша пароля)."""
    sets = (await db.execute(
        select(FlashcardSet).where(FlashcardSet.user_id == user.id).order_by(FlashcardSet.id)
    )).scalars().all()
    by_set: Dict[int, List[Dict[str, Any]]] = {s.id: [] for s in sets}
    rows = await db.execute(
        select(Card, CardStat)
        .join(FlashcardSet, FlashcardSet.id == Card.set_id)
        .outerjoin(CardStat, (CardStat.card_id == Card.id) & (CardStat.user_id == user.id))
        .where(FlashcardSet.user_id == user.id).order_by(Card.id)
    )
    for card, stat in rows:
        by_set[card.set_id].append({
            "type": card.type, "q": card.q, "a": card.a, "options": loads(card.options_json, None),
            "correct": card.correct, "truth": card.truth, "why": card.why,
            "concepts": loads(card.concepts_json, []),
            "progress": {"answered": stat.n, "correct": stat.ok, "last_correct": stat.last,
                         "next_review": iso(stat.due_at)} if stat else None,
        })
    sessions = (await db.execute(
        select(StudySession).where(StudySession.user_id == user.id).order_by(StudySession.id)
    )).scalars().all()

    data = {
        "exported_at": iso(utcnow()),
        "user": {"username": user.username, "email": user.email, "name": user.name, "avatar": user.avatar,
                 "settings": normalize_settings(loads(user.settings, {})), "created_at": iso(user.created_at)},
        "decks": [{
            "title": s.title, "subject": s.subject, "source": s.source, "difficulty": s.difficulty,
            "folder": s.folder, "tags": loads(s.tags_json, []), "summary": s.summary,
            "graph": loads(s.graph_data, {"nodes": [], "edges": []}), "created_at": iso(s.created_at),
            "cards": by_set[s.id],
        } for s in sets],
        "sessions": [{
            "deck": x.title, "mode": x.mode, "answers": x.n, "correct": x.ok,
            "duration_sec": x.duration_sec, "day": x.day, "at": iso(x.created_at),
        } for x in sessions],
    }
    return JSONResponse(
        data, headers={"Content-Disposition": 'attachment; filename="shalfey-export.json"'}
    )


# --------------------------------------------------------------- отписка

@router.get("/api/unsubscribe", response_class=HTMLResponse)
async def unsubscribe(u: int, s: str, db: AsyncSession = Depends(get_db)):
    """Ссылка из письма-напоминания: отключает напоминания без входа в аккаунт."""
    if not verify_unsubscribe_signature(u, s):
        return HTMLResponse("<p>Ссылка недействительна.</p>", status_code=400)
    user = await db.get(User, u)
    if user:
        settings = normalize_settings(loads(user.settings, {}))
        settings["remind"] = False
        user.settings = json.dumps(settings)
        await db.commit()
    return HTMLResponse(
        "<!doctype html><meta charset=utf-8><title>Шалфей</title>"
        "<body style='font-family:system-ui;max-width:32rem;margin:15vh auto;padding:0 1rem'>"
        "<h2>Напоминания отключены</h2><p>Вы больше не будете получать письма-напоминания. "
        "Включить их снова можно в личном кабинете.</p></body>"
    )
