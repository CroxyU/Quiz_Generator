"""Единственное место проекта, которое знает, какому ИИ-сервису мы звоним и как.

Остальной код (генерация карточек, проверка ответов, правка опечаток OCR) вызывает только
`llm.complete(...)` / `llm.complete_sync(...)` и ловит наши ошибки LLMError — про SDK `openai`,
формат запроса и коды ответов он ничего не знает. Чтобы перейти на другого провайдера, правьте
этот файл (и тексты в prompts.py); остальное менять не нужно.

Настройка — переменные окружения (.env):
    LLM_API_KEY / CLAUDE_API_KEY   ключ (LLM_API_KEY главнее; CLAUDE_API_KEY оставлен для совместимости)
    LLM_BASE_URL                   адрес OpenAI-совместимого API
    LLM_MODEL                      имя модели
    LLM_TIMEOUT                    таймаут запроса в секундах (по умолчанию 120)
    LLM_JSON_SCHEMA=0              не использовать строгую JSON Schema (если провайдер её не поддерживает —
                                   тогда запрашивается обычный JSON-режим)
    LLM_STREAMING=0                не использовать потоковые ответы (прогресс генерации тогда не показывается)
"""
import os
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional

import openai
from openai import AsyncOpenAI, OpenAI

Messages = List[Dict[str, str]]
DeltaCallback = Callable[[str], Awaitable[None]]


# ----------------------------------------------------------------- ошибки

class LLMError(Exception):
    """Любая ошибка обращения к ИИ-сервису (сообщение — для логов, не для пользователя)."""


class LLMNotConfigured(LLMError):
    """Не задан API-ключ."""


class LLMRateLimited(LLMError):
    """Превышена квота или частота запросов (HTTP 429)."""


class LLMAccessDenied(LLMError):
    """Ключ или модель отклонены (HTTP 401/403)."""


class LLMTimeout(LLMError):
    """Сервис не ответил за отведённое время."""


class LLMUnavailable(LLMError):
    """Нет соединения с сервисом."""


class LLMBadRequest(LLMError):
    """Сервис отклонил запрос (HTTP 400). schema_rejected — не принята строгая JSON Schema."""

    def __init__(self, message: str, schema_rejected: bool = False):
        super().__init__(message)
        self.schema_rejected = schema_rejected


@dataclass
class Completion:
    text: str
    truncated: bool = False   # модель упёрлась в лимит длины ответа — JSON, скорее всего, обрезан


def error_message(exc: Exception) -> str:
    """Короткое описание ошибки API, включая тело ответа, если оно есть."""
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        error = body.get("error", body)
        if isinstance(error, dict):
            message = error.get("message") or error.get("code")
            if message:
                return str(message)
    return str(exc)


def translate(exc: Exception) -> LLMError:
    """Переводит исключение SDK в наше. Здесь же — всё, что зависит от формата ошибок провайдера."""
    if isinstance(exc, LLMError):
        return exc
    message = error_message(exc)
    status = getattr(exc, "status_code", None)
    if status == 429:
        return LLMRateLimited(message)
    if status in (401, 403):
        return LLMAccessDenied(message)
    if isinstance(exc, openai.APITimeoutError):      # проверяем раньше APIConnectionError: он его родитель
        return LLMTimeout(message)
    if isinstance(exc, openai.APIConnectionError):
        return LLMUnavailable(message)
    if status == 400:
        return LLMBadRequest(message, schema_rejected="failed to validate json" in message.casefold())
    return LLMError(message)


# Эти ошибки не лечатся повтором другим способом (другим форматом запроса), поэтому наружу идут сразу.
_FATAL = (LLMRateLimited, LLMAccessDenied, LLMTimeout, LLMUnavailable)


def _flag(name: str, default: bool = True) -> bool:
    return os.getenv(name, "1" if default else "0").strip().lower() not in ("0", "false", "no", "off")


# ----------------------------------------------------------------- клиент

class LLMClient:
    def __init__(
        self, *, api_key: Optional[str], base_url: str, model: str, timeout: float = 120.0,
        use_json_schema: bool = True, use_streaming: bool = True, sdk: Any = None, sync_sdk: Any = None,
    ):
        """sdk / sync_sdk — готовые объекты вместо создаваемых из api_key (для тестов)."""
        self.model = model
        self.base_url = base_url
        self.use_json_schema = use_json_schema
        self.use_streaming = use_streaming
        self._api_key, self._timeout = api_key, timeout
        self._sdk = sdk if sdk is not None else (
            AsyncOpenAI(api_key=api_key, base_url=base_url, timeout=timeout, max_retries=0) if api_key else None)
        self._sync_sdk = sync_sdk

    @classmethod
    def from_env(cls) -> "LLMClient":
        key = os.getenv("LLM_API_KEY") or os.getenv("CLAUDE_API_KEY")
        client = cls(
            api_key=key or None,
            base_url=os.getenv("LLM_BASE_URL", "https://vclaude.ru/v1"),
            model=os.getenv("LLM_MODEL", "claude-sonnet-5"),
            timeout=float(os.getenv("LLM_TIMEOUT", "120")),
            use_json_schema=_flag("LLM_JSON_SCHEMA"),
            use_streaming=_flag("LLM_STREAMING"),
        )
        if not client.configured:
            print("\nВНИМАНИЕ: ключ ИИ-сервиса (LLM_API_KEY или CLAUDE_API_KEY) не найден в .env!")
            print("Генерация карточек работать не будет.\n")
        return client

    @property
    def configured(self) -> bool:
        return self._sdk is not None

    # ---- формат запроса

    def _request(
        self, messages: Messages, schema: Optional[Dict[str, Any]], schema_name: str, json_mode: bool,
        temperature: float, extra: Dict[str, Any],
    ) -> Dict[str, Any]:
        kwargs: Dict[str, Any] = dict(model=self.model, messages=messages, temperature=temperature, **extra)
        if schema is not None and self.use_json_schema:
            kwargs["response_format"] = {
                "type": "json_schema", "json_schema": {"name": schema_name, "strict": True, "schema": schema}}
        elif schema is not None or json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        return kwargs

    # ---- асинхронный вызов (обработчики запросов)

    async def complete(
        self, messages: Messages, *, schema: Optional[Dict[str, Any]] = None, schema_name: str = "response",
        json_mode: bool = False, temperature: float = 0, on_delta: Optional[DeltaCallback] = None,
        **extra: Any,
    ) -> Completion:
        """Один запрос к модели.

        schema    — JSON Schema ответа (строгий режим, если провайдер его поддерживает и не отключён);
        json_mode — просто потребовать JSON без схемы;
        on_delta  — получать текст по мере генерации (потоковый режим); если поток недоступен,
                    запрос прозрачно повторяется обычным способом.
        Бросает подклассы LLMError.
        """
        if not self.configured:
            raise LLMNotConfigured("ИИ-сервис не настроен: нет API-ключа")
        kwargs = self._request(messages, schema, schema_name, json_mode, temperature, extra)

        if on_delta is not None and self.use_streaming:
            try:
                stream = await self._sdk.chat.completions.create(stream=True, **kwargs)
                parts: List[str] = []
                finish = None
                async for chunk in stream:
                    choices = getattr(chunk, "choices", None) or []
                    if not choices:
                        continue
                    delta = getattr(choices[0], "delta", None)
                    piece = getattr(delta, "content", None) if delta is not None else None
                    if piece:
                        parts.append(piece)
                        await on_delta(piece)
                    if getattr(choices[0], "finish_reason", None):
                        finish = choices[0].finish_reason
                text = "".join(parts)
                if text.strip():
                    return Completion(text, truncated=(finish == "length"))
            except Exception as exc:  # noqa: BLE001
                error = translate(exc)
                if isinstance(error, _FATAL):
                    raise error from exc
                print(f"LLM: потоковый режим недоступен, обычный запрос. Причина: {str(error)[:200]}")

        try:
            response = await self._sdk.chat.completions.create(**kwargs)
        except Exception as exc:  # noqa: BLE001
            raise translate(exc) from exc
        choice = response.choices[0]
        return Completion(choice.message.content or "", truncated=(choice.finish_reason == "length"))

    # ---- синхронный вызов (код, который уже выполняется в потоке, например правка OCR)

    def complete_sync(
        self, messages: Messages, *, json_mode: bool = False, temperature: float = 0, **extra: Any,
    ) -> Completion:
        if not self.configured:
            raise LLMNotConfigured("ИИ-сервис не настроен: нет API-ключа")
        if self._sync_sdk is None:
            self._sync_sdk = OpenAI(api_key=self._api_key, base_url=self.base_url, timeout=self._timeout, max_retries=0)
        kwargs = self._request(messages, None, "response", json_mode, temperature, extra)
        try:
            response = self._sync_sdk.chat.completions.create(**kwargs)
        except Exception as exc:  # noqa: BLE001
            raise translate(exc) from exc
        choice = response.choices[0]
        return Completion(choice.message.content or "", truncated=(choice.finish_reason == "length"))


# Общий клиент приложения. Тесты подменяют его атрибут `_sdk`, не трогая остальной код.
llm = LLMClient.from_env()
