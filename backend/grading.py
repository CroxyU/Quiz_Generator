"""Проверка ответов, введённых текстом: быстрые правила без ИИ, затем ИИ, затем запасной вариант."""
import difflib
import json
import re
from typing import Any, Dict, Optional

from .prompts import GRADER_SYSTEM_PROMPT, build_grader_user_prompt

_WORD = re.compile(r"\w+", re.UNICODE)

MAX_ANSWER_CHARS = 1000


def normalize(text: str) -> str:
    """Нижний регистр, «ё» → «е», без знаков препинания, одинарные пробелы."""
    return " ".join(_WORD.findall((text or "").casefold().replace("ё", "е")))


def _stems(text: str) -> set:
    # Грубая «основа» слова — первые 5 букв: «силы» и «сила» совпадут. Короткие слова пропускаем.
    return {w[:5] for w in normalize(text).split() if len(w) >= 3}


def similarity(reference: str, answer: str) -> float:
    a, b = normalize(reference), normalize(answer)
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def overlap(reference: str, answer: str) -> float:
    """Какая доля основ слов эталона встречается в ответе."""
    ref = _stems(reference)
    if not ref:
        return 0.0
    return len(ref & _stems(answer)) / len(ref)


def quick_grade(reference: str, answer: str) -> Optional[Dict[str, Any]]:
    """Однозначные случаи решаем без ИИ: пустой ответ или почти дословное совпадение."""
    if not normalize(answer):
        return {"correct": False, "score": 0.0, "method": "empty", "feedback": "Ответ не введён."}
    sim = similarity(reference, answer)
    if sim >= 0.9:
        return {"correct": True, "score": round(sim, 2), "method": "exact", "feedback": "Совпадает с эталоном."}
    return None


def fallback_grade(reference: str, answer: str) -> Dict[str, Any]:
    """Когда ИИ недоступен: оценка по сходству строк и доле общих слов (грубая)."""
    score = max(similarity(reference, answer), overlap(reference, answer))
    correct = score >= 0.7
    return {
        "correct": correct, "score": round(score, 2), "method": "fallback",
        "feedback": ("Ответ близок к эталону." if correct else "Ответ заметно отличается от эталона.")
                    + " (проверка без ИИ — приблизительная)",
    }


async def ai_grade(llm, question: str, reference: str, answer: str) -> Optional[Dict[str, Any]]:
    """Оценка ИИ. Возвращает None при любой ошибке — вызывающий код применит запасной вариант."""
    try:
        completion = await llm.complete(
            [{"role": "system", "content": GRADER_SYSTEM_PROMPT},
             {"role": "user", "content": build_grader_user_prompt(question, reference, answer[:MAX_ANSWER_CHARS])}],
            json_mode=True,
        )
        data = json.loads(completion.text or "")
        if not isinstance(data, dict) or not isinstance(data.get("correct"), bool):
            return None
        feedback = data.get("feedback")
        return {
            "correct": data["correct"], "score": 1.0 if data["correct"] else 0.0, "method": "ai",
            "feedback": feedback.strip()[:400] if isinstance(feedback, str) else "",
        }
    except Exception as exc:  # noqa: BLE001
        print(f"Ошибка проверки ответа ИИ: {exc!r}")
        return None
