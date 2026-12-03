# OCR.py
"""
OCR-модуль проекта «Шалфей».
Разделён на два независимых этапа:
  1. ocr_raw()       — извлечение сырого текста (OCR.space / локальная модель)
  2. clean_ocr_text() — LLM-коррекция опечаток (SiliconFlow)

Каждый этап может быть вызван отдельно — это позволяет бэкенду
стримить статусы pipeline и корректно отображать прогресс во фронтенде.
"""
from __future__ import annotations

import os
from typing import Optional

import requests
from dotenv import load_dotenv, find_dotenv
from openai import OpenAI

load_dotenv(find_dotenv())

OCR_SPACE_API_KEY: Optional[str] = os.getenv("OCR_SPACE_API_KEY")
QWEN_API_KEY: Optional[str] = os.getenv("GROQ_API_KEY")


# ============================================================
# Типизированные исключения
# ============================================================
class OCRError(Exception):
    """Базовый класс ошибок OCR. Код используется во фронтенде."""
    code: str = "OCR_UNKNOWN"

    def __init__(self, message: str, code: Optional[str] = None):
        super().__init__(message)
        if code:
            self.code = code


class OCRInvalidFormatError(OCRError):
    code = "OCR_INVALID_FORMAT"


class OCRTimeoutError(OCRError):
    code = "OCR_TIMEOUT"


class OCREmptyError(OCRError):
    code = "OCR_EMPTY"


class OCRServiceError(OCRError):
    code = "OCR_SERVICE_ERROR"


class LLMCleanError(OCRError):
    code = "LLM_CLEAN_FAILED"


# ============================================================
# Этап 1: сырое распознавание текста
# ============================================================
def ocr_raw(file_path: str, language: str = "rus", timeout: float = 60.0) -> str:
    """
    Извлекает сырой текст из файла через OCR.space.
    Бросает типизированные исключения — бэкенд мапит их в коды ошибок.
    """
    if not OCR_SPACE_API_KEY:
        raise OCRServiceError("OCR_SPACE_API_KEY не задан в .env")

    if not os.path.exists(file_path):
        raise OCRInvalidFormatError(f"Файл не найден: {file_path}")

    payload = {
        "isOverlayRequired": False,
        "apikey": OCR_SPACE_API_KEY,
        "language": language,
        "OCREngine": 3,
    }

    try:
        with open(file_path, "rb") as f:
            response = requests.post(
                "https://api.ocr.space/parse/image",
                files={"filename": f},
                data=payload,
                timeout=timeout,
            )
    except requests.exceptions.Timeout:
        raise OCRTimeoutError("OCR.space не ответил в отведённое время")
    except requests.exceptions.RequestException as e:
        raise OCRServiceError(f"Сбой соединения с OCR.space: {e}")

    if response.status_code != 200:
        raise OCRServiceError(
            f"OCR.space вернул HTTP {response.status_code}: {response.text[:200]}"
        )

    try:
        data = response.json()
    except ValueError:
        raise OCRServiceError("OCR.space вернул не-JSON ответ")

    if data.get("IsErroredOnProcessing"):
        msgs = data.get("ErrorMessage") or []
        raise OCRServiceError(f"OCR.space: {', '.join(msgs) if isinstance(msgs, list) else msgs}")

    results = data.get("ParsedResults") or []
    if not results:
        raise OCREmptyError("OCR.space не вернул результатов")

    text = results[0].get("ParsedText") or ""
    if not text.strip():
        raise OCREmptyError("OCR вернул пустой текст — проверьте качество скана")

    return text


# ============================================================
# Этап 2: LLM-коррекция опечаток
# ============================================================
def clean_ocr_text(ocr_text: str) -> str:
    """
    Прогоняет сырой OCR-текст через LLM для исправления опечаток.
    При отсутствии ключа или сбое — возвращает исходный текст (graceful degradation).
    """
    if not QWEN_API_KEY:
        print("⚠️  Нет ключа Qwen — возвращаем сырой OCR-текст")
        return ocr_text

    try:
        client = OpenAI(
            api_key=QWEN_API_KEY,
            base_url="https://api.groq.com/openai/v1",
        )
        response = client.chat.completions.create(
            model="openai/gpt-oss-120b",
            messages=[
                {"role": "system", "content": "Исправь опечатки OCR. Верни только текст , без комментариев."},
                {"role": "user", "content": ocr_text},
            ],
            reasoning_effort="medium",
        )
        cleaned = response.choices[0].message.content or ""
        return cleaned.strip() or ocr_text
    except Exception as e:
        # Не фатально — возвращаем сырой текст, но логируем
        print(f"⚠️  Ошибка LLM-очистки: {e}")
        return ocr_text


# ============================================================
# Высокоуровневый API (для обратной совместимости)
# ============================================================
def OCR_API(file_path: str, language: str = "rus") -> str:
    """
    Полный цикл: сырой OCR → LLM-очистка.
    Для pipeline используйте ocr_raw() и clean_ocr_text() раздельно.
    """
    raw = ocr_raw(file_path, language=language)
    return clean_ocr_text(raw)