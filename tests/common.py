"""Общая подготовка для тестов backend: окружение, временная БД, заглушки LLM, базовый класс API-тестов.

Окружение задаётся ДО импорта backend: подключение к БД и ключи читаются при импорте.
"""
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TMP_DIR = tempfile.mkdtemp(prefix="quiz_tests_")
DB_PATH = Path(TMP_DIR) / "test.db"
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{DB_PATH.as_posix()}"
os.environ["AUTH_SECRET_KEY"] = "test-secret-key"
os.environ["CLAUDE_API_KEY"] = "test-llm-key"
os.environ.pop("SMTP_HOST", None)   # письма в тестах перехватываются, реальная отправка исключена

from fastapi.testclient import TestClient  # noqa: E402
from PIL import Image  # noqa: E402

from backend import main as backend_main  # noqa: E402
from ai import llm_client  # noqa: E402
from ai.llm_client import LLMClient  # noqa: E402
from backend import routes_decks, security  # noqa: E402
from backend.llm import GenerationResult, validate_generation_result  # noqa: E402

COUNTS = {"def": 1, "choice": 1, "stmt": 1, "tf": 2}


def make_image(fmt="PNG", size=(64, 48), color=(240, 240, 240), **save_kwargs) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format=fmt, **save_kwargs)
    return buffer.getvalue()


PNG = make_image("PNG")


def good_cards():
    return [
        {"type": "def", "q": "Что такое момент силы?", "a": "Произведение силы на плечо", "why": None,
         "concepts": ["a"]},
        {"type": "choice", "q": "Единица момента силы?", "options": ["Н·м", "Дж/с", "Н/м", "кг"], "correct": 0,
         "why": "M=F·d", "concepts": ["a", "zzz"]},
        {"type": "stmt", "q": "Выберите верное утверждение", "options": ["А", "Б", "В", "Г"], "correct": 2,
         "why": "Потому что"},
        {"type": "tf", "q": "Момент силы — вектор", "truth": "Да", "why": "Так и есть"},
        {"type": "tf", "q": "Момент силы растёт с увеличением плеча", "truth": True, "why": "M = F · d"},
    ]


def good_result(cards=None, edges=None):
    return {
        "graph": {
            "nodes": [{"id": "a", "label": "Момент силы", "type": "Concept"},
                      {"id": "b", "label": "Плечо", "type": "Quantity"}],
            "edges": edges if edges is not None else [{"source": "a", "target": "b", "relation": "RELATES_TO"}],
        },
        "cards": cards if cards is not None else good_cards(),
    }


def ready_result(cards=None, summary=None, with_graph=True) -> GenerationResult:
    """Готовый (уже проверенный) результат генерации — для подмены generate_study_material."""
    counts = COUNTS if cards is None else {t: sum(1 for c in cards if c["type"] == t) for t in COUNTS}
    graph, valid, _, _ = validate_generation_result(good_result(cards), counts)
    return GenerationResult(graph=graph if with_graph else None, cards=valid, summary=summary, short=[])


class FakeLLM:
    """Заглушка AsyncOpenAI: отдаёт заранее заданные ответы по очереди (в том числе потоком)."""

    def __init__(self, *contents, stream_unsupported=False):
        self.contents = list(contents)
        self.calls = []
        self.stream_unsupported = stream_unsupported
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs.get("stream") and self.stream_unsupported:
            error = Exception("stream is not supported")
            error.status_code = 400
            raise error
        content = self.contents.pop(0)
        if isinstance(content, Exception):
            raise content
        if kwargs.get("stream"):
            async def chunks():
                for i in range(0, len(content), 40):
                    yield SimpleNamespace(choices=[SimpleNamespace(
                        delta=SimpleNamespace(content=content[i:i + 40]), finish_reason=None)])
                yield SimpleNamespace(choices=[SimpleNamespace(
                    delta=SimpleNamespace(content=None), finish_reason="stop")])
            return chunks()
        return SimpleNamespace(choices=[SimpleNamespace(
            finish_reason="stop", message=SimpleNamespace(content=content))])


def fake_llm(*contents, **kw) -> LLMClient:
    """Настоящий LLMClient поверх заглушки SDK: проверяется и сам клиент, и всё, что над ним."""
    return LLMClient(api_key="k", base_url="http://llm.invalid/v1", model="m", sdk=FakeLLM(*contents, **kw))


def use_fake_llm(*contents, **kw):
    """Контекст: общий клиент приложения отвечает по заготовленному сценарию. Возвращает заглушку SDK."""
    sdk = FakeLLM(*contents, **kw)
    return sdk, mock.patch.object(llm_client.llm, "_sdk", sdk)


class ApiTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._ctx = TestClient(backend_main.app)
        cls.client = cls._ctx.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls._ctx.__exit__(None, None, None)

    def setUp(self):
        security.limiter.reset()

    n = 0

    def register(self, name=None, password="secret123"):
        ApiTestCase.n += 1
        name = name or f"user{ApiTestCase.n}"
        r = self.client.post("/api/auth/register", json={
            "username": name, "email": f"{name}@example.com", "password": password, "name": "Тест"})
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        return data["user"], {"Authorization": "Bearer " + data["token"]}

    def make_set(self, headers, cards=None, title="Колода", extra=None):
        fake = mock.AsyncMock(return_value=ready_result(cards))
        body = {"text": "Момент силы — это произведение силы на плечо.", "title": title,
                "subject": "Физика", "counts": COUNTS, "source": "фото1.jpg, фото2.jpg"}
        body.update(extra or {})
        with mock.patch.object(routes_decks, "generate_study_material", fake):
            r = self.client.post("/api/generate", headers=headers, json=body)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def detail(self, headers, set_id):
        r = self.client.get(f"/api/sets/{set_id}", headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def cards_by_type(self, headers, set_id):
        """Карточки колоды по видам; повторы одного вида получают ключи «tf2», «tf3»…"""
        out, seen = {}, {}
        for c in self.detail(headers, set_id)["cards"]:
            seen[c["type"]] = seen.get(c["type"], 0) + 1
            out[c["type"] if seen[c["type"]] == 1 else f'{c["type"]}{seen[c["type"]]}'] = c
        return out
