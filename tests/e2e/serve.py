"""Тестовый сервер для e2e: настоящий backend, но ИИ, OCR и почта подменены заглушками.

Запуск делает run.py:  serve.py <корень проекта> <порт> <рабочая папка>
В рабочей папке лежат: база SQLite, фикстуры-картинки и outbox.jsonl (перехваченные письма).
"""
import asyncio
import itertools
import json
import os
import sys
from pathlib import Path

ROOT, PORT, WORK = Path(sys.argv[1]), int(sys.argv[2]), Path(sys.argv[3])
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{(WORK / 'e2e.db').as_posix()}"
os.environ["AUTH_SECRET_KEY"] = "e2e-secret"
os.environ["LLM_API_KEY"] = "stub"
os.environ.pop("SMTP_HOST", None)
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

import uvicorn  # noqa: E402

import backend.main as bm  # noqa: E402
from backend import grading, mailer, routes_decks  # noqa: E402
from backend.llm import AnalysisResult, CARD_TYPES, GenerationFailed, GenerationResult  # noqa: E402

BASE_NODES = [
    {"id": "m", "label": "Момент силы", "type": "Concept"},
    {"id": "f", "label": "Сила", "type": "Quantity"},
    {"id": "d", "label": "Плечо", "type": "Quantity"},
    {"id": "nm", "label": "Ньютон-метр", "type": "Concept"},
    {"id": "form", "label": "M = F · d", "type": "Formula"},
    {"id": "def", "label": "Определение момента силы", "type": "Definition"},
]
BASE_EDGES = [
    {"source": "m", "target": "f", "relation": "RELATES_TO"},
    {"source": "m", "target": "d", "relation": "RELATES_TO"},
    {"source": "m", "target": "nm", "relation": "MEASURED_IN"},
    {"source": "m", "target": "form", "relation": "EQUAL_TO"},
    {"source": "m", "target": "def", "relation": "DEFINED_AS"},
    {"source": "d", "target": "f", "relation": "PART_OF"},
]
EXTRA = [(f"x{i}", f"Вспомогательное понятие номер {i}") for i in range(1, 19)]


def graph_for(text: str) -> dict:
    """Плотный граф из 24 понятий (25, если в тексте есть «ДОБАВКА»): так проверяется отбор подписей без наложений."""
    nodes = list(BASE_NODES) + [{"id": k, "label": v, "type": "Concept"} for k, v in EXTRA]
    edges = list(BASE_EDGES)
    for i in range(len(EXTRA)):
        edges.append({"source": EXTRA[i][0], "target": EXTRA[(i + 1) % len(EXTRA)][0], "relation": "RELATES_TO"})
    for i in range(0, len(EXTRA), 3):
        edges.append({"source": EXTRA[i][0], "target": "m", "relation": "CAUSES"})
    for i in range(0, len(EXTRA) - 4, 2):
        edges.append({"source": EXTRA[i][0], "target": EXTRA[i + 4][0], "relation": "USED_IN"})
    if "ДОБАВКА" in text:
        nodes.append({"id": "extra", "label": "Добавленное понятие про рычаг", "type": "Concept"})
        edges += [{"source": "extra", "target": "d", "relation": "PART_OF"}, {"source": "extra", "target": "m", "relation": "RELATES_TO"}]
    return {"nodes": nodes, "edges": edges}


CONCEPTS = {"def": ["m"], "choice": ["m"], "stmt": ["d"], "tf": ["f"]}
counter = itertools.count(1)
SENTENCE = "Момент силы — физическая величина, равная произведению силы на плечо. "


def make_card(kind, n, known):
    base = {"type": kind, "q": "", "a": None, "options": None, "correct": None, "truth": None, "yes": None,
            "why": "", "concepts": [c for c in CONCEPTS[kind] if c in known]}
    if kind == "def":
        return {**base, "q": f"Что такое момент силы? ({n})", "a": "Произведение силы на её плечо", "why": None}
    if kind == "choice":
        return {**base, "q": f"Единица момента силы? ({n})", "options": ["Н·м", "Дж/с", "Н/м", "кг"], "correct": 0, "why": "M = F · d"}
    if kind == "stmt":
        return {**base, "q": f"Выберите верное утверждение о плече ({n})",
                "options": ["Плечо — кратчайшее расстояние до линии силы", "Плечо измеряется в Н", "Плечо равно силе", "Плеча нет"],
                "correct": 0, "why": "Плечо — перпендикуляр от оси к линии действия силы."}
    return {**base, "q": f"Момент силы зависит от плеча ({n})", "truth": True, "why": "M = F · d"}


async def fake_analyze(client, *, text, mode, on_progress=None):
    if "FAILMAP" in text:
        raise GenerationFailed(502, "ИИ дважды вернул результат неверной структуры. Попробуйте ещё раз.")
    await asyncio.sleep(1.2)   # настоящая модель думает секундами
    summary = None
    if mode == "topic":
        summary = "# Момент силы\n\n- **Момент силы** — произведение силы на плечо.\n- Единица: Н·м.\n\n" + SENTENCE * 28
    print(f"[stub LLM] analyze mode={mode} words={len((summary or text).split())}", flush=True)
    return AnalysisResult(graph=graph_for(summary or text), summary=summary)


async def fake_generate(client, **kw):
    if "FAIL" in kw["text"]:
        raise GenerationFailed(502, "ИИ дважды вернул результат неверной структуры. Попробуйте ещё раз.")
    with_graph = kw.get("with_graph", True)
    nodes = kw.get("nodes") or (graph_for(kw["text"])["nodes"] if with_graph else [])
    known = {n["id"] for n in nodes}
    progress = kw.get("on_progress")
    if progress:
        await progress({"stage": "model"}); await asyncio.sleep(1.5)   # настоящая модель думает секундами
    total, done, cards = sum(kw["counts"].values()), 0, []
    for kind in CARD_TYPES:
        for _ in range(kw["counts"].get(kind, 0)):
            cards.append(make_card(kind, next(counter), known))
            done += 1
            if progress:
                await progress({"stage": "cards", "done": done, "total": total}); await asyncio.sleep(0.05)
    print(f"[stub LLM] cards graph={with_graph} strict={kw['strict']} difficulty={kw['difficulty']} counts={kw['counts']}", flush=True)
    return GenerationResult(graph=graph_for(kw["text"]) if with_graph else None, cards=cards, summary=None, short=[])


OCR_LOG = []


def fake_ocr(path):
    with open(path, "rb") as f:
        head = f.read(3)
    OCR_LOG.append({"size": os.path.getsize(path), "jpeg": head == b"\xff\xd8\xff"})
    return (SENTENCE * 11).strip()


async def fake_ai_grade(client, question, reference, answer):
    ok = "плеч" in answer.lower()
    return {"correct": ok, "score": 1.0 if ok else 0.0, "method": "ai",
            "feedback": "Ключевой факт про плечо есть." if ok else "Не хватает плеча силы."}


def fake_send_email(to, subject, text):
    with open(WORK / "outbox.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"to": to, "subject": subject, "text": text}, ensure_ascii=False) + "\n")
    return True


routes_decks.analyze_material = fake_analyze
routes_decks.generate_study_material = fake_generate
routes_decks.OCR_API = fake_ocr
grading.ai_grade = fake_ai_grade
mailer.send_email = fake_send_email
bm.app.add_api_route("/__e2e/ocr-log", lambda: OCR_LOG, methods=["GET"])
bm.app.add_api_route(
    "/__e2e/graph-size",
    lambda extra: (lambda g: {"nodes": len(g["nodes"]), "edges": len(g["edges"])})(graph_for("ДОБАВКА" if extra == "1" else "")),
    methods=["GET"])


def write_fixtures():
    """Файлы для проверки загрузки: HEIC с iPhone и тяжёлое фото, которое браузер должен уменьшить."""
    from PIL import Image
    import pillow_heif
    pillow_heif.register_heif_opener()
    folder = WORK / "fixtures"
    folder.mkdir(exist_ok=True)
    Image.new("RGB", (400, 300), (30, 120, 200)).save(folder / "iphone.heic", format="HEIF")
    base = Image.linear_gradient("L").resize((4000, 3000)).convert("RGB")
    noise = Image.effect_noise((4000, 3000), 40).convert("RGB")
    Image.blend(base, noise, 0.2).save(folder / "big_photo.jpg", quality=97)
    (folder / "notes.txt").write_text("просто текст", encoding="utf-8")
    (folder / "fake.png").write_text("это не картинка", encoding="utf-8")


if not (WORK / "fixtures").exists():
    write_fixtures()
uvicorn.run(bm.app, host="127.0.0.1", port=PORT, log_level="warning")
