"""Безопасность: пароли, токены, ограничение частоты запросов, проверка файлов."""
import base64
import hashlib
import hmac
import os
import re
import secrets
import time
from collections import deque
from typing import Deque, Dict, Optional, Tuple

from passlib.context import CryptContext

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
# Хэш-пустышка: проверяем пароль даже для несуществующего логина, чтобы время ответа
# не выдавало, зарегистрирован ли такой пользователь.
DUMMY_PASSWORD_HASH = pwd_context.hash("dummy-password-for-timing")

MAX_PASSWORD_BYTES = 72  # ограничение bcrypt: всё, что дальше, молча отбрасывается

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
USERNAME_RE = re.compile(r"^[\w.\-]{3,50}$")

# ---------------------------------------------------------------- токены

AUTH_SECRET_KEY = os.getenv("AUTH_SECRET_KEY")
if not AUTH_SECRET_KEY:
    AUTH_SECRET_KEY = secrets.token_urlsafe(32)
    print(
        "ВНИМАНИЕ: AUTH_SECRET_KEY не задан. Создан временный ключ; "
        "после перезапуска сервера пользователям потребуется войти снова. "
        "Добавьте AUTH_SECRET_KEY в .env."
    )

ACCESS_TOKEN_TTL_SECONDS = 7 * 24 * 60 * 60  # 7 дней


def create_access_token(user_id: int, version: int = 0) -> str:
    """Подписанный токен «user_id:expires_at:версия» без сторонней JWT-зависимости.

    Версия берётся из users.token_version: после смены пароля она растёт, и старые токены
    перестают действовать.
    """
    expires_at = int(time.time()) + ACCESS_TOKEN_TTL_SECONDS
    payload = f"{user_id}:{expires_at}:{version}"
    payload_encoded = base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")
    signature = hmac.new(AUTH_SECRET_KEY.encode(), payload_encoded.encode(), hashlib.sha256).hexdigest()
    return f"{payload_encoded}.{signature}"


def parse_access_token(token: str) -> Optional[Tuple[int, int]]:
    """Проверяет подпись и срок действия; возвращает (user_id, версия) или None.

    Токены старого формата «user_id:expires_at» считаются версией 0.
    """
    try:
        payload_encoded, provided_signature = token.split(".", 1)
        expected_signature = hmac.new(
            AUTH_SECRET_KEY.encode(), payload_encoded.encode(), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(provided_signature, expected_signature):
            return None

        padding = "=" * (-len(payload_encoded) % 4)
        payload = base64.urlsafe_b64decode(payload_encoded + padding).decode()
        parts = payload.split(":")
        if len(parts) not in (2, 3):
            return None
        user_id, expires_at = int(parts[0]), int(parts[1])
        version = int(parts[2]) if len(parts) == 3 else 0
        if user_id <= 0 or version < 0 or expires_at <= int(time.time()):
            return None
        return user_id, version
    except (ValueError, TypeError, UnicodeDecodeError):
        return None


def get_user_id_from_token(token: str) -> Optional[int]:
    """Только ID пользователя (без проверки версии токена)."""
    parsed = parse_access_token(token)
    return parsed[0] if parsed else None


# ------------------------------------------- одноразовые токены и подписи

def hash_token(token: str) -> str:
    """SHA-256 токена: в БД лежит только хэш, поэтому утечка базы не раскрывает ссылки сброса."""
    return hashlib.sha256(token.encode()).hexdigest()


def new_secret_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def unsubscribe_signature(user_id: int) -> str:
    """Подпись ссылки «отписаться от напоминаний» — работает без входа в аккаунт."""
    return hmac.new(AUTH_SECRET_KEY.encode(), f"unsubscribe:{user_id}".encode(), hashlib.sha256).hexdigest()


def verify_unsubscribe_signature(user_id: int, signature: str) -> bool:
    return hmac.compare_digest(unsubscribe_signature(user_id), signature or "")


# ------------------------------------------------------- ограничение частоты

class RateLimiter:
    """Скользящее окно в памяти процесса.

    Достаточно для одного экземпляра сервера. При нескольких процессах/серверах
    счётчики нужно вынести в общее хранилище (например, Redis).
    """

    def __init__(self) -> None:
        self._hits: Dict[str, Tuple[float, Deque[float]]] = {}
        self._calls = 0

    def _trim(self, key: str, window: float, now: float) -> Deque[float]:
        _, queue = self._hits.setdefault(key, (window, deque()))
        self._hits[key] = (window, queue)
        while queue and queue[0] <= now - window:
            queue.popleft()
        return queue

    def _prune(self, now: float) -> None:
        self._calls += 1
        if self._calls % 500:
            return
        for key in [k for k, (w, q) in self._hits.items() if not q or q[-1] <= now - w]:
            del self._hits[key]

    def retry_after(self, key: str, limit: int, window: float) -> int:
        """Сколько секунд ждать до следующей попытки (0 — можно). Попытку не записывает."""
        now = time.monotonic()
        self._prune(now)
        queue = self._trim(key, window, now)
        if len(queue) >= limit:
            return max(1, int(queue[0] + window - now) + 1)
        return 0

    def record(self, key: str, window: float) -> None:
        now = time.monotonic()
        self._trim(key, window, now).append(now)

    def hit(self, key: str, limit: int, window: float) -> int:
        """Проверяет лимит и, если можно, записывает попытку. Возвращает retry_after."""
        wait = self.retry_after(key, limit, window)
        if not wait:
            self.record(key, window)
        return wait

    def clear(self, key: str) -> None:
        self._hits.pop(key, None)

    def reset(self) -> None:
        self._hits.clear()


limiter = RateLimiter()


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


# (число попыток, окно в секундах). Можно переопределить переменными окружения.
LIMITS = {
    "login_ip": (_int_env("LIMIT_LOGIN_IP", 30), 300),
    "login_fail": (_int_env("LIMIT_LOGIN_FAIL", 8), 300),
    "register_ip": (_int_env("LIMIT_REGISTER_IP", 10), 3600),
    "ocr_user": (_int_env("LIMIT_OCR_USER", 60), 600),
    "generate_user": (_int_env("LIMIT_GENERATE_USER", 20), 3600),
    "analyze_user": (_int_env("LIMIT_ANALYZE_USER", 40), 3600),      # построение карты знаний
    "card_ai_user": (_int_env("LIMIT_CARD_AI_USER", 60), 3600),      # перегенерация/догенерация карточек
    "grade_user": (_int_env("LIMIT_GRADE_USER", 120), 600),          # проверка ответов ИИ
    "pwchange_fail": (5, 900),                                       # неверный текущий пароль
    "forgot_ip": (_int_env("LIMIT_FORGOT_IP", 10), 3600),
    "forgot_email": (3, 3600),
    "shared_ip": (_int_env("LIMIT_SHARED_IP", 120), 600),            # просмотр публичных колод
    "copy_user": (30, 3600),                                         # копирование общих колод
    "avatar_user": (_int_env("LIMIT_AVATAR_USER", 30), 3600),        # загрузка фото профиля
}


def client_ip(request) -> str:
    """IP клиента. X-Forwarded-For учитывается только при TRUST_PROXY=1 (за обратным прокси)."""
    if os.getenv("TRUST_PROXY") == "1":
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


# ------------------------------------------------------------ файлы

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


HEIF_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1"}


def sniff_image(data: bytes) -> Optional[str]:
    """Определяет тип по содержимому, а не по имени файла: 'jpeg' | 'png' | 'webp' | 'heic' | None."""
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith(PNG_SIGNATURE):
        return "png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    # HEIC/HEIF (формат фото на iPhone): ISO-контейнер, «ftyp» + бренд в первых байтах
    if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in HEIF_BRANDS:
        return "heic"
    return None
