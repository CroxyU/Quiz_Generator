"""Backend «Шалфей»: FastAPI + SQLite.

Запуск из корня проекта:  uvicorn backend.main:app --reload
"""
import asyncio
import hashlib
import os
from contextlib import asynccontextmanager

from dotenv import find_dotenv, load_dotenv

load_dotenv(find_dotenv())  # до импорта модулей, читающих переменные окружения

from fastapi import FastAPI, Request  # noqa: E402
from fastapi.exceptions import RequestValidationError  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse, Response  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from starlette.datastructures import MutableHeaders  # noqa: E402

from . import mailer, reminders, routes_auth, routes_decks, routes_study  # noqa: E402
from .db import ROOT_DIR, engine, init_db  # noqa: E402

FRONTEND_DIR = ROOT_DIR / "frontend"
OCR_BODY_LIMIT = 21 * 1024 * 1024   # одно фото до 20 МБ + служебные поля формы
AVATAR_BODY_LIMIT = 6 * 1024 * 1024  # фото профиля до 5 МБ + служебные поля формы
JSON_BODY_LIMIT = 1024 * 1024       # все остальные запросы


# ------------------------------------------------------------- приложение

@asynccontextmanager
async def lifespan(_app: FastAPI):
    await init_db()
    reminder_task = None
    if mailer.is_configured() and os.getenv("REMINDERS", "1") != "0":
        reminder_task = asyncio.create_task(reminders.reminder_loop())
        print("[reminders] фоновые напоминания включены")
    yield
    if reminder_task:
        reminder_task.cancel()
    await engine.dispose()


app = FastAPI(title="Education Backend", lifespan=lifespan)


class PayloadTooLarge(Exception):
    pass


class BodySizeLimitMiddleware:
    """Отклоняет слишком большие тела запросов ещё до разбора файла/JSON."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in ("POST", "PUT", "PATCH", "DELETE"):
            return await self.app(scope, receive, send)

        path = scope["path"]
        limit = (OCR_BODY_LIMIT if path == "/api/ocr"
                 else AVATAR_BODY_LIMIT if path == "/api/me/avatar" else JSON_BODY_LIMIT)
        declared = dict(scope["headers"]).get(b"content-length")
        if declared and declared.isdigit() and int(declared) > limit:
            return await self._reject(scope, receive, send, limit)

        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise PayloadTooLarge()
            return message

        try:
            await self.app(scope, limited_receive, send)
        except PayloadTooLarge:
            await self._reject(scope, receive, send, limit)

    @staticmethod
    async def _reject(scope, receive, send, limit):
        mb = max(1, limit // (1024 * 1024))
        response = JSONResponse({"detail": f"Запрос слишком большой (максимум {mb} МБ)."}, status_code=413)
        await response(scope, receive, send)


# Скрипты — только свои файлы (без inline). Inline-стили разрешены: интерфейс использует атрибуты style.
CSP = (
    "default-src 'self'; script-src 'self'; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src https://fonts.gstatic.com; img-src 'self' data: blob:; connect-src 'self'; "
    "worker-src 'self'; manifest-src 'self'; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)


class SecurityHeadersMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.setdefault("X-Content-Type-Options", "nosniff")
                headers.setdefault("X-Frame-Options", "DENY")
                headers.setdefault("Referrer-Policy", "no-referrer")
                if scope["path"] in ("/", "/api/unsubscribe"):
                    headers.setdefault("Content-Security-Policy", CSP)
                if scope["path"].startswith("/static/"):
                    # Файлы подключаются с ?v=<хэш>: пока содержимое не изменилось, браузеру не нужно спрашивать сервер.
                    if b"v=" in scope.get("query_string", b""):
                        headers["Cache-Control"] = "public, max-age=31536000, immutable"
                    else:
                        headers.setdefault("Cache-Control", "no-cache")
            await send(message)

        await self.app(scope, receive, send_with_headers)


# Порядок важен: последним добавленный — самый внешний. CORS снаружи, чтобы и 413 получал его заголовки.
app.add_middleware(BodySizeLimitMiddleware)
app.add_middleware(SecurityHeadersMiddleware)

ALLOWED_ORIGINS = [
    o.strip() for o in os.getenv(
        "ALLOWED_ORIGINS",
        "http://localhost:8000,http://127.0.0.1:8000,http://localhost:5500,http://127.0.0.1:5500",
    ).split(",") if o.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,  # авторизация через заголовок Authorization, куки не используются
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
)

FIELD_NAMES = {
    "username": "имя пользователя", "email": "email", "password": "пароль", "name": "имя",
    "login": "логин", "text": "текст", "topic": "тема", "title": "название", "counts": "количество карточек",
    "new_password": "новый пароль", "current_password": "текущий пароль", "token": "ссылка",
    "q": "вопрос", "a": "ответ", "options": "варианты", "answer": "ответ", "folder": "папка",
    "tags": "теги", "subject": "предмет", "why": "пояснение",
}


@app.exception_handler(RequestValidationError)
async def validation_error_handler(_request: Request, exc: RequestValidationError):
    """Сводит ошибки валидации к одной понятной строке — фронтенд показывает detail как текст."""
    error = exc.errors()[0] if exc.errors() else {}
    loc = [str(p) for p in error.get("loc", []) if p not in ("body", "query", "path")]
    field = FIELD_NAMES.get(loc[-1], loc[-1]) if loc else "запрос"
    msg, kind, ctx = error.get("msg", ""), error.get("type", ""), error.get("ctx", {})
    if msg.startswith("Value error, "):
        detail = msg[len("Value error, "):]
    elif kind == "string_too_short":
        detail = f"Поле «{field}» слишком короткое (минимум {ctx.get('min_length')} симв.)"
    elif kind == "string_too_long":
        detail = f"Поле «{field}» слишком длинное (максимум {ctx.get('max_length')} симв.)"
    elif kind == "missing":
        detail = f"Не заполнено поле «{field}»"
    else:
        detail = f"Некорректное значение поля «{field}»"
    return JSONResponse({"detail": detail}, status_code=422)


@app.get("/api/health")
async def health():
    return {"status": "ok"}


app.include_router(routes_auth.router)
app.include_router(routes_decks.router)
app.include_router(routes_study.router)


# ----------------------------------------------------------------- фронтенд

def build_version() -> str:
    """Короткий хэш содержимого фронтенда: меняется при любой правке — так обновляются кэш и service worker."""
    digest = hashlib.sha1()
    for name in ("app.js", "app.css", "index.html", "sw.js"):
        path = FRONTEND_DIR / name
        if path.exists():
            digest.update(path.read_bytes())
    return digest.hexdigest()[:10]


app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


@app.get("/")
async def root():
    html = (FRONTEND_DIR / "index.html").read_text(encoding="utf-8").replace("__V__", build_version())
    return Response(html, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})


@app.get("/sw.js")
async def service_worker():
    """Service worker отдаётся из корня, чтобы управлять всем сайтом (область действия «/»)."""
    js = (FRONTEND_DIR / "sw.js").read_text(encoding="utf-8").replace("__V__", build_version())
    return Response(js, media_type="application/javascript; charset=utf-8",
                    headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@app.get("/manifest.webmanifest")
async def manifest():
    return FileResponse(FRONTEND_DIR / "manifest.webmanifest", media_type="application/manifest+json",
                        headers={"Cache-Control": "no-cache"})
