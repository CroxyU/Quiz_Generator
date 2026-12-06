"""Генерация карты знаний и карточек: JSON Schema, проверка ответа модели, цикл запроса с повторной попыткой.

Вызов ИИ-сервиса — в ai/llm_client.py, тексты запросов — в prompts.py. Здесь — структура и проверка результата.
"""
import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Set, Tuple

from ai.llm_client import (
    LLMAccessDenied, LLMBadRequest, LLMClient, LLMError, LLMRateLimited, LLMTimeout, LLMUnavailable,
)
from .prompts import (
    CARD_TYPES, build_analysis_system_prompt, build_analysis_user_prompt, build_repair_suffix,
    build_system_prompt, build_user_prompt,
)

ALLOWED_CARD_TYPES = set(CARD_TYPES)
ALLOWED_NODE_TYPES = {"Concept", "Formula", "Quantity", "Definition"}
ALLOWED_EDGE_RELATIONS = {
    "RELATES_TO", "DEFINED_AS", "PART_OF", "MEASURED_IN", "EQUAL_TO", "CAUSES", "EXAMPLE_OF", "USED_IN",
}

MAX_TEXT_CHARS = 60_000
MAX_PER_TYPE = 50
MAX_TOTAL_CARDS = 250
MAX_SUMMARY_CHARS = 60_000
MAX_CONCEPTS_PER_CARD = 5
BATCH_SIZE = 10         # карточек за один запрос к модели: так готовую часть можно сохранить, если дальше будут сбои
MAX_BATCH_ERRORS = 2    # больше стольких неудачных запросов за генерацию — останавливаемся и отдаём то, что есть

WORDS_PER_CARD = 12     # примерно столько слов материала нужно на один хороший вопрос
MIN_CAPACITY = 8        # даже самый короткий материал позволяет сделать несколько карточек

ProgressCallback = Callable[[Dict[str, Any]], Awaitable[None]]


def material_capacity(text: str, node_count: int = 0) -> int:
    """Сколько карточек имеет смысл делать из материала: по объёму текста, но не меньше числа понятий графа.

    Больше этого лимита модель начнёт повторяться или придумывать факты, которых в тексте нет.
    """
    words = len((text or "").split())
    return max(MIN_CAPACITY, min(MAX_TOTAL_CARDS, max(words // WORDS_PER_CARD, node_count)))


class InvalidGenerationOutput(ValueError):
    """Ответ модели получен, но не прошёл прикладную проверку."""


class GenerationTooLong(ValueError):
    """Модель остановилась из-за ограничения выходных токенов."""


class GenerationFailed(Exception):
    """Итоговая ошибка генерации: код HTTP и безопасное для клиента сообщение.

    retryable=False — повтор запроса бессмыслен (квота, доступ, слишком большой запрос).
    """

    def __init__(self, status_code: int, detail: str, retryable: bool = True):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.retryable = retryable


@dataclass
class GenerationResult:
    graph: Optional[Dict[str, Any]]
    cards: List[Dict[str, Any]]
    summary: Optional[str]
    short: List[Dict[str, Any]] = field(default_factory=list)
    # Текст-предупреждение, если генерация остановилась из-за ошибок ИИ и вернулась только часть карточек.
    partial: Optional[str] = None


@dataclass
class AnalysisResult:
    graph: Dict[str, Any]
    summary: Optional[str]


# ------------------------------------------------------------------ JSON Schema

def _graph_schema() -> Dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "nodes": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "label": {"type": "string"},
                        "type": {"type": "string", "enum": sorted(ALLOWED_NODE_TYPES)},
                    },
                    "required": ["id", "label", "type"],
                    "additionalProperties": False,
                },
            },
            "edges": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "source": {"type": "string"},
                        "target": {"type": "string"},
                        "relation": {"type": "string", "enum": sorted(ALLOWED_EDGE_RELATIONS)},
                    },
                    "required": ["source", "target", "relation"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["nodes", "edges"],
        "additionalProperties": False,
    }


def build_analysis_schema(include_summary: bool) -> Dict[str, Any]:
    properties: Dict[str, Any] = {"graph": _graph_schema()}
    required = ["graph"]
    if include_summary:
        properties["summary"] = {"type": "string"}
        required.append("summary")
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def build_schema(include_summary: bool, include_graph: bool = True) -> Dict[str, Any]:
    nullable_string = {"anyOf": [{"type": "string"}, {"type": "null"}]}
    properties: Dict[str, Any] = {}
    required: List[str] = []
    if include_graph:
        properties["graph"] = _graph_schema()
        required.append("graph")
    properties["cards"] = {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "type": {"type": "string", "enum": list(CARD_TYPES)},
                "q": {"type": "string"},
                "a": nullable_string,
                "options": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}]},
                "correct": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
                "truth": {"anyOf": [{"type": "boolean"}, {"type": "null"}]},
                "why": nullable_string,
                "concepts": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["type", "q", "a", "options", "correct", "truth", "why", "concepts"],
            "additionalProperties": False,
        },
    }
    required.append("cards")
    if include_summary:
        properties["summary"] = {"type": "string"}
        required.append("summary")
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


# ---------------------------------------------------------------- проверка

def normalize_optional_bool(value, field_name: str):
    """Преобразует ответы модели вроде «Верно»/«Нет» в bool для SQLite."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().casefold()
        if normalized in {"да", "yes", "true", "1", "верно", "истина"}:
            return True
        if normalized in {"нет", "no", "false", "0", "неверно", "ложь"}:
            return False
    raise InvalidGenerationOutput(
        f"Поле {field_name} должно быть true/false, получено: {value!r}"
    )


def validate_graph(graph_data: Any) -> Dict[str, Any]:
    """Структурная проверка графа; ошибочные связи отбрасываются, а не валят всю генерацию."""
    if not isinstance(graph_data, dict):
        raise InvalidGenerationOutput("Поле graph отсутствует или не является объектом")
    nodes = graph_data.get("nodes")
    edges = graph_data.get("edges")
    if not isinstance(nodes, list):
        raise InvalidGenerationOutput("graph.nodes должен быть массивом")
    if not isinstance(edges, list):
        raise InvalidGenerationOutput("graph.edges должен быть массивом, даже если он пустой")

    clean_nodes, node_ids = [], set()
    for index, node in enumerate(nodes):
        if not isinstance(node, dict):
            raise InvalidGenerationOutput(f"Узел #{index + 1} должен быть объектом")
        node_id, label, node_type = node.get("id"), node.get("label"), node.get("type")
        if not isinstance(node_id, str) or not node_id.strip():
            raise InvalidGenerationOutput(f"У узла #{index + 1} отсутствует непустой id")
        if node_id in node_ids:
            raise InvalidGenerationOutput(f"Повторяется id узла: {node_id}")
        if not isinstance(label, str) or not label.strip():
            raise InvalidGenerationOutput(f"У узла {node_id} отсутствует label")
        if node_type not in ALLOWED_NODE_TYPES:
            raise InvalidGenerationOutput(f"Недопустимый type узла {node_id}: {node_type!r}")
        node_ids.add(node_id)
        clean_nodes.append({"id": node_id, "label": label.strip(), "type": node_type})

    clean_edges, seen = [], set()
    for edge in edges:
        if not isinstance(edge, dict):
            continue
        source, target, relation = edge.get("source"), edge.get("target"), edge.get("relation")
        if source not in node_ids or target not in node_ids or source == target:
            continue
        if relation not in ALLOWED_EDGE_RELATIONS:
            continue
        key = (source, target, relation)
        if key in seen:
            continue
        seen.add(key)
        clean_edges.append({"source": source, "target": target, "relation": relation})

    return {"nodes": clean_nodes, "edges": clean_edges}


def check_graph_density(graph: Dict[str, Any]) -> None:
    """Слишком разреженный граф (дерево, «звезда», россыпь узлов) — повод попросить модель переделать.

    Проверка мягкая: на последней попытке граф принимается как есть.
    """
    nodes, edges = graph["nodes"], graph["edges"]
    n = len(nodes)
    if n < 5:
        return
    wanted = int(n * 1.2)
    if len(edges) < wanted:
        raise InvalidGenerationOutput(
            f"Граф слишком разрежен: {len(edges)} связей на {n} понятий, нужно не меньше {int(n * 1.5)}. "
            "Где прямых связей не хватает, введи связующие обобщающие вершины (категории, процессы, контекст) "
            "и свяжи понятия через них; добавь перекрёстные связи между разными ветвями"
        )
    linked = {e["source"] for e in edges} | {e["target"] for e in edges}
    isolated = [x["label"] for x in nodes if x["id"] not in linked]
    if len(isolated) > max(1, n // 7):
        raise InvalidGenerationOutput(
            f"У понятий нет связей: {', '.join(isolated[:6])}. Свяжи каждое понятие минимум с двумя другими — "
            "если прямой связи нет, через добавленную связующую обобщающую вершину"
        )


def _clean_concepts(raw: Any, node_ids: Set[str]) -> List[str]:
    """Оставляет только id существующих узлов, без повторов."""
    if not isinstance(raw, list):
        return []
    out: List[str] = []
    for item in raw:
        if isinstance(item, str) and item in node_ids and item not in out:
            out.append(item)
    return out[:MAX_CONCEPTS_PER_CARD]


def validate_card(card: Any, index: int = 0, node_ids: Optional[Set[str]] = None) -> Dict[str, Any]:
    """Проверяет одну карточку и приводит её к единому виду (используется и для ручного ввода)."""
    n = index + 1
    if not isinstance(card, dict):
        raise InvalidGenerationOutput(f"Карточка #{n} должна быть объектом")

    card_type, question = card.get("type"), card.get("q")
    if card_type not in ALLOWED_CARD_TYPES:
        raise InvalidGenerationOutput(f"Недопустимый тип карточки #{n}: {card_type!r}")
    if not isinstance(question, str) or not question.strip():
        raise InvalidGenerationOutput(f"У карточки #{n} отсутствует вопрос q")
    for key in ("a", "why"):
        value = card.get(key)
        if value is not None and not isinstance(value, str):
            raise InvalidGenerationOutput(f"Поле {key} карточки #{n} должно быть строкой или null")

    clean: Dict[str, Any] = {
        "type": card_type, "q": question.strip(), "a": None, "options": None,
        "correct": None, "truth": None, "yes": None, "why": (card.get("why") or "").strip(),
        "concepts": _clean_concepts(card.get("concepts"), node_ids or set()),
    }

    if card_type == "def":
        answer = card.get("a")
        if not isinstance(answer, str) or not answer.strip():
            raise InvalidGenerationOutput(f"У карточки def #{n} отсутствует ответ a")
        clean["a"] = answer.strip()
        clean["why"] = clean["why"] or None
    elif card_type in ("choice", "stmt"):
        options, correct = card.get("options"), card.get("correct")
        if not isinstance(options, list) or len(options) < 2:
            raise InvalidGenerationOutput(f"У карточки {card_type} #{n} должно быть минимум 2 варианта")
        if not all(isinstance(o, str) and o.strip() for o in options):
            raise InvalidGenerationOutput(f"Варианты карточки {card_type} #{n} должны быть непустыми строками")
        if not isinstance(correct, int) or isinstance(correct, bool) or not 0 <= correct < len(options):
            raise InvalidGenerationOutput(
                f"Индекс correct карточки {card_type} #{n} выходит за границы options"
            )
        clean["options"] = [o.strip() for o in options]
        clean["correct"] = correct
        if card_type == "stmt" and not clean["why"]:
            raise InvalidGenerationOutput(f"У карточки stmt #{n} отсутствует пояснение why")
    elif card_type == "tf":
        clean["truth"] = normalize_optional_bool(card.get("truth"), "truth")
        if clean["truth"] is None:
            raise InvalidGenerationOutput(f"У карточки tf #{n} отсутствует truth")
    return clean


def validate_analysis_result(result: Any, *, require_summary: bool = False, enforce_density: bool = False):
    """Проверка ответа первого шага: граф (и конспект при генерации по теме)."""
    if not isinstance(result, dict):
        raise InvalidGenerationOutput("Корень ответа должен быть JSON-объектом")
    graph = validate_graph(result.get("graph"))
    if not graph["nodes"]:
        raise InvalidGenerationOutput("Граф пустой: выдели понятия материала")
    if enforce_density:
        check_graph_density(graph)
    summary = result.get("summary")
    if require_summary:
        if not isinstance(summary, str) or not summary.strip():
            raise InvalidGenerationOutput("Поле summary отсутствует или пустое")
        summary = summary.strip()[:MAX_SUMMARY_CHARS]
    else:
        summary = None
    return AnalysisResult(graph=graph, summary=summary)


def validate_generation_result(
    result: Any,
    expected_counts: Dict[str, int],
    *,
    allow_shortage: bool = False,
    require_summary: bool = False,
    require_graph: bool = True,
    known_node_ids: Optional[Iterable[str]] = None,
    enforce_density: bool = False,
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]], Optional[str], List[Dict[str, Any]]]:
    """Проверяет структуру ответа и приводит карточки к единому виду.

    Лишние карточки сверх запрошенного количества отбрасываются. Нехватку карточек считаем
    ошибкой (будет повторная попытка), кроме случая allow_shortage — тогда она возвращается
    в списке short как [{type, want, got}]. Если граф не запрашивался (require_graph=False),
    связи карточек проверяются по known_node_ids.
    """
    if not isinstance(result, dict):
        raise InvalidGenerationOutput("Корень ответа должен быть JSON-объектом")

    graph: Optional[Dict[str, Any]] = None
    if require_graph:
        graph = validate_graph(result.get("graph"))
        if enforce_density:
            check_graph_density(graph)
        node_ids = {n["id"] for n in graph["nodes"]}
    else:
        node_ids = set(known_node_ids or ())

    cards_data = result.get("cards")
    if not isinstance(cards_data, list):
        raise InvalidGenerationOutput("Поле cards отсутствует или не является массивом")
    valid_cards = [validate_card(card, i, node_ids) for i, card in enumerate(cards_data)]

    taken = {t: 0 for t in CARD_TYPES}
    cards: List[Dict[str, Any]] = []
    for card in valid_cards:
        t = card["type"]
        if t in taken and taken[t] < expected_counts.get(t, 0):
            cards.append(card)
            taken[t] += 1

    short = [
        {"type": t, "want": expected_counts.get(t, 0), "got": taken[t]}
        for t in CARD_TYPES if taken[t] < expected_counts.get(t, 0)
    ]
    if short and not allow_shortage:
        first = short[0]
        raise InvalidGenerationOutput(
            f"Ожидалось карточек {first['type']}: {first['want']}, получено: {first['got']}"
        )
    if not cards:
        raise InvalidGenerationOutput("Модель не вернула ни одной подходящей карточки")

    summary = result.get("summary")
    if require_summary:
        if not isinstance(summary, str) or not summary.strip():
            raise InvalidGenerationOutput("Поле summary отсутствует или пустое")
        summary = summary.strip()[:MAX_SUMMARY_CHARS]
    else:
        summary = None
    return graph, cards, summary, short


# --------------------------------------------------- прогресс по потоку ответа

_CARDS_MARK = re.compile(r'"cards"\s*:')
_Q_KEY = re.compile(r'"q"\s*:')


class ProgressTracker:
    """Определяет по частично полученному JSON, на каком этапе модель: граф или карточки."""

    def __init__(self, total_cards: int, with_graph: bool):
        self.total = total_cards
        self.with_graph = with_graph
        self.buffer = ""
        self.started = False
        self.graph_seen = False
        self.cards_pos: Optional[int] = None
        self.done = -1

    def feed(self, delta: str) -> List[Dict[str, Any]]:
        events: List[Dict[str, Any]] = []
        if not self.started:
            self.started = True
            events.append({"stage": "model"})
        self.buffer += delta
        if self.with_graph and not self.graph_seen and '"nodes"' in self.buffer:
            self.graph_seen = True
            events.append({"stage": "graph"})
        if self.total and self.cards_pos is None:
            match = _CARDS_MARK.search(self.buffer)
            if match:
                self.cards_pos = match.end()
        if self.cards_pos is not None:
            done = len(_Q_KEY.findall(self.buffer, self.cards_pos))
            if done != self.done:
                self.done = done
                events.append({"stage": "cards", "done": min(done, self.total), "total": self.total})
        return events


# ------------------------------------------------------------- запрос к модели

def _load_json(text: str) -> Any:
    """Разбирает ответ модели. В режиме json_object модели иногда оборачивают JSON в ```json … ``` или
    добавляют фразу до/после него — тогда берём фрагмент от первой «{» до последней «}»."""
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except json.JSONDecodeError:
                pass
        print(f"LLM: ответ не является JSON, начало ответа: {text[:200]!r}")
        raise exc


async def _ask_model(
    llm: LLMClient,
    *,
    system_prompt: str,
    user_prompt: str,
    schema: Dict[str, Any],
    schema_name: str,
    parse: Callable[[Any, bool], Any],
    tracker_factory: Optional[Callable[[], ProgressTracker]] = None,
    on_progress: Optional[ProgressCallback] = None,
):
    """Спрашивает модель и разбирает ответ функцией parse(data, is_last_attempt).

    Первая попытка — строгая JSON Schema. Если ответ не прошёл проверку, делается одна исправляющая
    попытка в режиме json_object (на ней parse смягчает требования). Ошибки квоты и доступа не повторяем.
    Бросает GenerationFailed.
    """
    max_attempts = 2
    repair_message = ""
    fallback = None   # результат, годный по структуре, но не прошедший мягкие проверки (например, плотность графа)

    for attempt in range(max_attempts):
        is_last = attempt == max_attempts - 1
        prompt = user_prompt
        if repair_message:
            prompt += build_repair_suffix(repair_message)
            if on_progress is not None:
                await on_progress({"stage": "retry"})

        on_delta = None
        if on_progress is not None and tracker_factory is not None:
            tracker = tracker_factory()

            async def on_delta(piece: str, tracker=tracker) -> None:
                for event in tracker.feed(piece):
                    await on_progress(event)

        try:
            completion = await llm.complete(
                [{"role": "system", "content": system_prompt}, {"role": "user", "content": prompt}],
                schema=schema if attempt == 0 else None, schema_name=schema_name,
                json_mode=attempt > 0, on_delta=on_delta,
            )
            if completion.truncated:
                raise GenerationTooLong("Ответ модели оказался слишком длинным.")
            if not completion.text.strip():
                raise InvalidGenerationOutput("Модель вернула пустой ответ")
            data = _load_json(completion.text)
            try:
                return parse(data, is_last)
            except InvalidGenerationOutput:
                if not is_last:
                    try:
                        fallback = parse(data, True)   # смягчённый разбор: запомним на случай, если повтор не удастся
                    except InvalidGenerationOutput:
                        pass
                raise

        except GenerationTooLong:
            raise GenerationFailed(
                422, "Материал или число карточек слишком велики. Сократите конспект или уменьшите количество карточек.",
                retryable=False,
            )
        except LLMRateLimited:
            raise GenerationFailed(429, "ИИ-сервис ограничил частоту или объём запросов. Повторите позже.", retryable=False)
        except LLMAccessDenied:
            raise GenerationFailed(
                502, "ИИ-сервис отклонил доступ. Проверьте API-ключ и права на модель.", retryable=False,
            )
        except LLMTimeout:
            raise GenerationFailed(504, "ИИ-сервис не ответил вовремя. Попробуйте ещё раз.")
        except LLMUnavailable:
            raise GenerationFailed(502, "Не удалось связаться с ИИ-сервисом. Попробуйте позже.")
        except Exception as exc:  # noqa: BLE001 — остальные ошибки запроса и формата разбираем ниже
            message = str(exc)
            is_format_problem = (
                isinstance(exc, (json.JSONDecodeError, InvalidGenerationOutput))
                or (isinstance(exc, LLMBadRequest) and exc.schema_rejected)
            )
            if is_format_problem and not is_last:
                repair_message = message[:500]
                print(f"LLM: ответ не прошёл проверку, исправляющая попытка {attempt + 2}/{max_attempts}. "
                      f"Причина: {message[:700]}")
                await asyncio.sleep(1.5)
                continue

            print(f"Ошибка генерации LLM: {exc!r}")
            if is_format_problem and fallback is not None:
                print("LLM: исправляющая попытка не удалась, используется результат первой попытки.")
                return fallback
            if isinstance(exc, (InvalidGenerationOutput, json.JSONDecodeError)):
                raise GenerationFailed(502, "ИИ дважды вернул результат неверной структуры. Попробуйте ещё раз.")
            if isinstance(exc, LLMBadRequest):
                raise GenerationFailed(502, "ИИ-сервис не принял запрос. Подробности в логах сервера.")
            raise GenerationFailed(502 if isinstance(exc, LLMError) else 500,
                                   "Ошибка генерации ИИ. Подробности — в логах сервера.")

    raise GenerationFailed(502, "Не удалось получить корректный результат от ИИ.")


async def analyze_material(
    llm: LLMClient, *, text: str, mode: str, on_progress: Optional[ProgressCallback] = None,
) -> AnalysisResult:
    """Первый шаг создания колоды: карта знаний (и конспект, если задана только тема) без карточек."""
    include_summary = mode == "topic"
    return await _ask_model(
        llm,
        system_prompt=build_analysis_system_prompt(mode),
        user_prompt=build_analysis_user_prompt(mode, text),
        schema=build_analysis_schema(include_summary), schema_name="knowledge_graph",
        parse=lambda data, is_last: validate_analysis_result(
            data, require_summary=include_summary, enforce_density=not is_last),
        tracker_factory=lambda: ProgressTracker(0, True),
        on_progress=on_progress,
    )


async def generate_study_material(
    llm: LLMClient,
    *,
    text: str,
    mode: str,
    strict: bool,
    difficulty: str,
    counts: Dict[str, int],
    with_graph: bool = True,
    nodes: Optional[List[Dict[str, Any]]] = None,
    existing_questions: Optional[List[str]] = None,
    on_progress: Optional[ProgressCallback] = None,
) -> GenerationResult:
    """Запрашивает у модели карточки (и граф, если with_graph) порциями по BATCH_SIZE штук.

    Готовые карточки копятся в списке. Если запросы к модели провалились больше MAX_BATCH_ERRORS раз
    (или ошибка неисправима — квота, доступ), цикл прерывается и возвращается то, что уже получено,
    с пояснением в GenerationResult.partial. GenerationFailed бросается, только если не получено ничего.

    on_progress получает события {"stage": "model" | "graph" | "cards" | "retry", ...}.
    nodes — понятия уже построенной карты: карточки привязываются к их id.
    """
    expected = {t: int(counts.get(t, 0)) for t in CARD_TYPES}
    total = sum(expected.values())
    batches = split_counts(expected) or [expected]

    cards: List[Dict[str, Any]] = []              # успешно сгенерированные карточки — копятся по мере получения
    asked: List[str] = list(existing_questions or [])
    graph: Optional[Dict[str, Any]] = None
    summary: Optional[str] = None
    errors = 0
    last_error: Optional[GenerationFailed] = None
    index = 0

    while index < len(batches):
        batch = batches[index]
        need_graph = with_graph and graph is None     # граф и конспект приходят с первой удавшейся порцией
        batch_nodes = graph["nodes"] if graph else nodes
        known_ids = [n["id"] for n in (batch_nodes or []) if isinstance(n, dict) and "id" in n]
        include_summary = mode == "topic" and need_graph
        offset = len(cards)

        def parse(data: Any, is_last: bool, batch=batch, need_graph=need_graph,
                  include_summary=include_summary, known_ids=known_ids) -> GenerationResult:
            g, part, s, short = validate_generation_result(
                data, batch, allow_shortage=is_last, require_summary=include_summary,
                require_graph=need_graph, known_node_ids=known_ids, enforce_density=not is_last,
            )
            return GenerationResult(graph=g, cards=part, summary=s, short=short)

        async def forward(event: Dict[str, Any], offset=offset, later=index > 0) -> None:
            stage = event.get("stage")
            if stage == "cards":     # прогресс по порции пересчитываем в прогресс по всей генерации
                event = {**event, "done": offset + event.get("done", 0), "total": total}
            elif later and stage in ("model", "graph"):
                return
            await on_progress(event)

        try:
            part = await _ask_model(
                llm,
                system_prompt=build_system_prompt(mode, strict, difficulty, with_graph=need_graph, nodes=batch_nodes),
                user_prompt=build_user_prompt(mode, text, batch, asked or None),
                schema=build_schema(include_summary=include_summary, include_graph=need_graph),
                schema_name="study_graph_and_flashcards",
                parse=parse,
                tracker_factory=lambda batch=batch, need_graph=need_graph: ProgressTracker(sum(batch.values()), need_graph),
                on_progress=forward if on_progress is not None else None,
            )
        except GenerationFailed as exc:
            errors += 1
            last_error = exc
            print(f"Генерация: порция {index + 1}/{len(batches)} не удалась ({errors}/{MAX_BATCH_ERRORS + 1}): {exc.detail}")
            if not exc.retryable or errors > MAX_BATCH_ERRORS:
                break
            continue    # та же порция ещё раз

        if need_graph:
            graph, summary = part.graph, part.summary
        cards.extend(part.cards)
        asked.extend(c["q"] for c in part.cards)
        index += 1

    if not cards:
        raise last_error or GenerationFailed(502, "Не удалось получить корректный результат от ИИ.")

    partial = None
    if index < len(batches):
        partial = (
            f"Генерация остановилась из-за ошибок ИИ: создано карточек {len(cards)} из {total}. "
            "Недостающие можно добавить кнопкой «Догенерировать» на странице колоды."
        )
    got = {t: sum(1 for c in cards if c["type"] == t) for t in CARD_TYPES}
    short = [{"type": t, "want": expected[t], "got": got[t]} for t in CARD_TYPES if got[t] < expected[t]]
    return GenerationResult(graph=graph, cards=cards, summary=summary, short=short, partial=partial)


def split_counts(counts: Dict[str, int], size: int = BATCH_SIZE) -> List[Dict[str, int]]:
    """Делит {тип: количество} на порции не больше size карточек: {"def": 12, "tf": 3} → [{"def": 10}, {"def": 2, "tf": 3}]."""
    batches: List[Dict[str, int]] = []
    current: Dict[str, int] = {}
    room = size
    for card_type in CARD_TYPES:
        left = counts.get(card_type, 0)
        while left > 0:
            take = min(left, room)
            current[card_type] = current.get(card_type, 0) + take
            left -= take
            room -= take
            if room == 0:
                batches.append(current)
                current, room = {}, size
    if current:
        batches.append(current)
    return batches
