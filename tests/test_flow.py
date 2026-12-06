"""Тесты нового порядка создания колоды (карта → настройка → карточки), случайного квиза,
прогресса по примерам в аккаунте и отказа от вида «Да/нет»."""
import json
import unittest
from unittest import mock

from common import (  # noqa: F401  (первым: настраивает окружение и временную БД)
    COUNTS, ApiTestCase, FakeLLM, good_cards, good_result, ready_result, routes_decks,
)

from ai import llm_client  # noqa: E402
from backend import prompts, security  # noqa: E402
from backend.llm import (  # noqa: E402
    InvalidGenerationOutput, MIN_CAPACITY, check_graph_density, material_capacity, validate_graph,
)

LONG_TEXT = ("Момент силы — физическая величина, равная произведению силы на её плечо. " * 40).strip()   # ~480 слов


def graph(n_nodes, n_edges):
    """Граф из n_nodes понятий; связи — цепочка с перекрёстными ссылками."""
    nodes = [{"id": f"n{i}", "label": f"Понятие {i}", "type": "Concept"} for i in range(n_nodes)]
    edges = []
    for step in range(1, n_nodes):                 # сначала цепочка, потом перекрёстные связи всё дальше «через узлы»
        for a in range(n_nodes):
            if len(edges) < n_edges:
                edges.append({"source": f"n{a}", "target": f"n{(a + step) % n_nodes}", "relation": "RELATES_TO"})
    return {"nodes": nodes, "edges": edges}


class CapacityTests(unittest.TestCase):
    def test_capacity_follows_text_size_with_a_floor(self):
        self.assertEqual(material_capacity("слово " * 5), MIN_CAPACITY)
        self.assertEqual(material_capacity("слово " * 240), 20)
        self.assertEqual(material_capacity("слово " * 10000), 250)       # не больше общего максимума
        self.assertEqual(material_capacity("слово " * 120, node_count=30), 30)   # каждому понятию — хотя бы карточка

    def test_density_check(self):
        check_graph_density(graph(4, 0))                  # маленький граф не проверяется
        check_graph_density(graph(10, 14))
        with self.assertRaises(InvalidGenerationOutput) as ctx:
            check_graph_density(graph(10, 9))             # дерево: связей меньше, чем нужно
        self.assertIn("разрежен", str(ctx.exception))
        sparse_isolated = graph(10, 12)
        sparse_isolated["nodes"] += [{"id": f"x{i}", "label": f"Одинокое {i}", "type": "Concept"} for i in range(4)]
        with self.assertRaises(InvalidGenerationOutput):
            check_graph_density(sparse_isolated)

    def test_new_relations_are_accepted(self):
        g = validate_graph({"nodes": [{"id": "a", "label": "A", "type": "Concept"}, {"id": "b", "label": "B", "type": "Concept"}],
                            "edges": [{"source": "a", "target": "b", "relation": rel} for rel in ("CAUSES", "EXAMPLE_OF", "USED_IN")]})
        self.assertEqual(len(g["edges"]), 3)


class PromptContentTests(unittest.TestCase):
    def test_graph_rules_ask_for_dense_cross_linked_graph(self):
        text = prompts.build_analysis_system_prompt("text")
        for phrase in ("ПРОМЕЖУТОЧНЫЕ", "ПЕРЕКРЁСТНЫЕ", "1,5 × числа узлов", "CAUSES"):
            self.assertIn(phrase, text)
        self.assertNotIn("cards", text.split("Структура JSON")[1].split("Граф (карта")[0])   # на этом шаге карточек нет
        self.assertIn("summary", prompts.build_analysis_system_prompt("topic"))

    def test_graph_rules_forbid_refusal_and_require_bridge_nodes(self):
        for text in (prompts.build_analysis_system_prompt("text"), prompts.build_analysis_system_prompt("topic"),
                     prompts.build_system_prompt("text", True, "mid", with_graph=True)):
            self.assertIn("Граф строится ВСЕГДА", text)
            self.assertIn("Никогда не отказывайся", text)
            self.assertIn("ОБЯЗАН сам ввести", text)
            self.assertIn("СВЯЗНЫМ", text)
        self.assertIn("связующие обобщающие вершины", prompts.build_analysis_user_prompt("text", "конспект"))

    def test_yes_no_type_is_gone(self):
        self.assertNotIn("yn", prompts.CARD_TYPES)
        self.assertNotIn("«да» или «нет»", prompts.build_system_prompt("text", True, "mid"))


class AnalyzeApiTests(ApiTestCase):
    def analyze(self, headers, body, *answers):
        sdk = FakeLLM(*[json.dumps(a) if not isinstance(a, (str, Exception)) else a for a in answers])
        with mock.patch.object(llm_client.llm, "_sdk", sdk), mock.patch("backend.llm.asyncio.sleep", new=mock.AsyncMock()):
            return self.client.post("/api/analyze", headers=headers, json=body), sdk

    def test_returns_graph_text_and_capacity(self):
        _, headers = self.register()
        r, sdk = self.analyze(headers, {"text": LONG_TEXT}, {"graph": graph(12, 20)})
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertEqual((len(data["graph"]["nodes"]), len(data["graph"]["edges"])), (12, 20))
        self.assertEqual(data["text"], LONG_TEXT)
        expected = len(LONG_TEXT.split()) // 12                            # одна карточка на ~12 слов
        self.assertEqual(data["capacity"], {"total": expected, "per_type": expected})
        self.assertEqual(data["words"], len(LONG_TEXT.split()))
        fmt = sdk.calls[0]["response_format"]["json_schema"]
        self.assertEqual(fmt["name"], "knowledge_graph")
        self.assertNotIn("cards", fmt["schema"]["properties"])
        self.assertIn("<материал>", sdk.calls[0]["messages"][1]["content"])
        self.assertEqual(self.client.get("/api/sets", headers=headers).json(), [])   # ничего не сохраняется

    def test_sparse_graph_triggers_one_repair_attempt(self):
        _, headers = self.register()
        r, sdk = self.analyze(headers, {"text": LONG_TEXT}, {"graph": graph(10, 8)}, {"graph": graph(10, 16)})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(len(r.json()["graph"]["edges"]), 16)
        self.assertEqual(len(sdk.calls), 2)
        self.assertIn("разрежен", sdk.calls[1]["messages"][1]["content"])
        self.assertEqual(sdk.calls[1]["response_format"], {"type": "json_object"})

    def test_sparse_graph_is_accepted_on_the_last_attempt(self):
        _, headers = self.register()
        r, sdk = self.analyze(headers, {"text": LONG_TEXT}, {"graph": graph(10, 8)}, {"graph": graph(10, 8)})
        self.assertEqual((r.status_code, len(r.json()["graph"]["edges"])), (200, 8))   # лучше такой граф, чем ошибка

    def test_sparse_graph_is_kept_when_repair_attempt_returns_garbage(self):
        """Валидный, но разреженный граф первой попытки не пропадает, если исправляющая попытка не вернула JSON."""
        _, headers = self.register()
        r, sdk = self.analyze(headers, {"text": LONG_TEXT}, {"graph": graph(10, 8)}, "Вот исправленный граф без JSON")
        self.assertEqual((r.status_code, len(r.json()["graph"]["edges"])), (200, 8))
        self.assertEqual(len(sdk.calls), 2)

    def test_repair_attempt_may_wrap_json_in_fences_or_prose(self):
        _, headers = self.register()
        fenced = "```json\n" + json.dumps({"graph": graph(10, 16)}) + "\n```"
        r, _ = self.analyze(headers, {"text": LONG_TEXT}, {"graph": graph(10, 8)}, fenced)
        self.assertEqual((r.status_code, len(r.json()["graph"]["edges"])), (200, 16))
        chatty = "Конечно! Вот граф:\n" + json.dumps({"graph": graph(10, 17)}) + "\nНадеюсь, подойдёт."
        r, _ = self.analyze(headers, {"text": LONG_TEXT}, {"graph": graph(10, 8)}, chatty)
        self.assertEqual((r.status_code, len(r.json()["graph"]["edges"])), (200, 17))

    def test_broken_structure_twice_still_fails(self):
        _, headers = self.register()
        r, _ = self.analyze(headers, {"text": LONG_TEXT}, {"graph": {"nodes": [], "edges": []}}, "не JSON")
        self.assertEqual(r.status_code, 502)

    def test_topic_mode_returns_generated_summary_as_text(self):
        _, headers = self.register()
        summary = "# Механика\n" + "слово " * 300
        r, sdk = self.analyze(headers, {"mode": "topic", "topic": "Механика"}, {"graph": graph(8, 12), "summary": summary})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["text"], summary.strip())
        self.assertEqual(r.json()["capacity"]["total"], 25)
        self.assertIn("Тема: Механика", sdk.calls[0]["messages"][1]["content"])

    def test_input_errors_and_auth(self):
        _, headers = self.register()
        self.assertEqual(self.client.post("/api/analyze", headers=headers, json={"text": "  "}).status_code, 400)
        self.assertEqual(self.client.post("/api/analyze", headers=headers, json={"mode": "topic", "topic": "a"}).status_code, 400)
        self.assertEqual(self.client.post("/api/analyze", json={"text": LONG_TEXT}).status_code, 401)
        self.assertEqual(self.client.post("/api/analyze", headers=headers, json={"text": "x" * 70000}).status_code, 422)

    def test_unconfigured_and_failures(self):
        _, headers = self.register()
        with mock.patch.object(llm_client.llm, "_sdk", None):
            self.assertEqual(self.client.post("/api/analyze", headers=headers, json={"text": LONG_TEXT}).status_code, 503)
        error = Exception("slow down")
        error.status_code = 429
        r, _ = self.analyze(headers, {"text": LONG_TEXT}, error)
        self.assertEqual(r.status_code, 429)

    def test_rate_limit(self):
        _, headers = self.register()
        with mock.patch.dict(security.LIMITS, {"analyze_user": (1, 3600)}):
            first, _ = self.analyze(headers, {"text": LONG_TEXT}, {"graph": graph(6, 9)})
            second, _ = self.analyze(headers, {"text": LONG_TEXT}, {"graph": graph(6, 9)})
        self.assertEqual((first.status_code, second.status_code), (200, 429))


class GenerateWithGraphTests(ApiTestCase):
    def body(self, **extra):
        data = {"text": LONG_TEXT, "title": "С картой", "counts": {"def": 3, "choice": 2}, "graph": graph(8, 12)}
        data.update(extra)
        return data

    def test_cards_are_made_for_the_given_graph_and_it_is_saved_as_is(self):
        _, headers = self.register()
        given = graph(8, 12)
        card = dict(good_cards()[0], concepts=["n2"])
        fake = mock.AsyncMock(return_value=ready_result(cards=[card, dict(good_cards()[1], concepts=["n3"])], with_graph=False))
        with mock.patch.object(routes_decks, "generate_study_material", fake):
            r = self.client.post("/api/generate", headers=headers, json=self.body(graph=given))
        self.assertEqual(r.status_code, 200, r.text)
        kwargs = fake.call_args.kwargs
        self.assertIs(kwargs["with_graph"], False)                                   # карту заново не строим
        self.assertEqual([n["id"] for n in kwargs["nodes"]], [f"n{i}" for i in range(8)])
        detail = self.detail(headers, r.json()["set_id"])
        self.assertEqual(detail["set"]["graph"], given)
        self.assertEqual(detail["set"]["summary"], LONG_TEXT)
        self.assertEqual(r.json()["graph"], given)

    def test_count_above_material_capacity_is_rejected_with_a_clear_message(self):
        _, headers = self.register()
        short = "Короткий конспект из нескольких слов о силе и плече рычага. " * 3     # ~30 слов → потолок 8
        gen = mock.AsyncMock(return_value=ready_result())
        with mock.patch.object(routes_decks, "generate_study_material", gen):
            r = self.client.post("/api/generate", headers=headers, json=self.body(
                text=short, counts={"def": 6, "choice": 6}, graph=None))
            self.assertEqual(r.status_code, 422)
            self.assertIn(f"не более {MIN_CAPACITY}", r.json()["detail"])
            self.assertIn("просите 12", r.json()["detail"])
            gen.assert_not_called()
            ok = self.client.post("/api/generate", headers=headers, json=self.body(text=short, counts={"def": 4, "choice": 4}, graph=None))
        self.assertEqual(ok.status_code, 200, ok.text)

    def test_graph_size_raises_capacity(self):
        _, headers = self.register()
        short = "Короткий конспект. " * 6
        fake = mock.AsyncMock(return_value=ready_result())
        with mock.patch.object(routes_decks, "generate_study_material", fake):
            r = self.client.post("/api/generate", headers=headers, json=self.body(
                text=short, counts={"def": 12}, graph=graph(14, 20)))
        self.assertEqual(r.status_code, 200, r.text)   # 14 понятий → потолок не меньше 14

    def test_topic_mode_is_not_limited_by_the_topic_length(self):
        _, headers = self.register()
        with mock.patch.object(routes_decks, "generate_study_material", mock.AsyncMock(return_value=ready_result(summary="# К"))):
            r = self.client.post("/api/generate", headers=headers, json={
                "mode": "topic", "topic": "Механика", "counts": {"def": 20, "choice": 20}})
        self.assertEqual(r.status_code, 200, r.text)

    def test_broken_graph_is_rejected_or_cleaned(self):
        _, headers = self.register()
        dup = {"nodes": [{"id": "a", "label": "A", "type": "Concept"}, {"id": "a", "label": "B", "type": "Concept"}], "edges": []}
        with mock.patch.object(routes_decks, "generate_study_material", mock.AsyncMock()):
            r = self.client.post("/api/generate", headers=headers, json=self.body(graph=dup))
        self.assertEqual(r.status_code, 422)
        self.assertIn("карт", r.json()["detail"])
        dirty = {"nodes": [{"id": "a", "label": "A", "type": "Concept"}, {"id": "b", "label": "B", "type": "Concept"}],
                 "edges": [{"source": "a", "target": "zzz", "relation": "RELATES_TO"},
                           {"source": "a", "target": "b", "relation": "CAUSES"}]}
        with mock.patch.object(routes_decks, "generate_study_material", mock.AsyncMock(return_value=ready_result())):
            r = self.client.post("/api/generate", headers=headers, json=self.body(graph=dirty, counts={"def": 1}))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.detail(headers, r.json()["set_id"])["set"]["graph"]["edges"],
                         [{"source": "a", "target": "b", "relation": "CAUSES"}])   # висячая связь отброшена

    def test_stream_endpoint_uses_the_same_graph_path(self):
        _, headers = self.register()
        fake = mock.AsyncMock(return_value=ready_result(with_graph=False))
        with mock.patch.object(routes_decks, "generate_study_material", fake):
            with self.client.stream("POST", "/api/generate/stream", headers=headers, json=self.body(counts={"def": 1})) as response:
                lines = [json.loads(l) for l in response.iter_lines() if l.strip()]
        self.assertEqual(lines[-1]["event"], "result", lines[-1])
        self.assertIs(fake.call_args.kwargs["with_graph"], False)
        self.assertEqual(len(lines[-1]["graph"]["nodes"]), 8)

    def test_yes_no_type_is_rejected(self):
        _, headers = self.register()
        r = self.client.post("/api/generate", headers=headers, json={"text": LONG_TEXT, "counts": {"def": 1, "yn": 2}})
        self.assertEqual(r.status_code, 422)
        self.assertIsInstance(r.json()["detail"], str)
        sid = self.make_set(headers)["set_id"]
        r = self.client.post(f"/api/sets/{sid}/cards", headers=headers, json={"type": "yn", "q": "Вопрос?", "yes": True})
        self.assertEqual(r.status_code, 422)


class LegacyYesNoTests(ApiTestCase):
    """Карточки «Да/нет» больше не создаются, но уже существующие в базе должны открываться и экспортироваться."""

    def test_old_cards_are_still_readable_and_exportable_but_not_editable(self):
        import sqlite3
        from common import DB_PATH
        _, headers = self.register()
        sid = self.make_set(headers)["set_id"]
        db = sqlite3.connect(DB_PATH)
        db.execute("INSERT INTO cards (set_id, type, q, yes, why) VALUES (?, 'yn', 'Растёт ли момент с плечом?', 1, 'Да')", (sid,))
        db.commit()
        db.close()
        cards = self.detail(headers, sid)["cards"]
        legacy = next(c for c in cards if c["type"] == "yn")
        self.assertIs(legacy["yes"], True)
        csv_text = self.client.get(f"/api/sets/{sid}/export", headers=headers, params={"format": "csv"}).content.decode("utf-8-sig")
        self.assertIn("Растёт ли момент с плечом?", csv_text)
        edit = self.client.patch(f"/api/cards/{legacy['id']}", headers=headers, json={"type": "yn", "q": "Новый вопрос?", "yes": True})
        self.assertEqual(edit.status_code, 422)                                   # править вид «Да/нет» нельзя
        self.assertEqual(self.client.delete(f"/api/cards/{legacy['id']}", headers=headers).status_code, 200)   # удалить можно


class RandomQuizTests(ApiTestCase):
    def deck(self, headers, n=8):
        cards = [{"type": "tf", "q": f"Утверждение номер {i}", "truth": i % 2 == 0, "why": "потому что"} for i in range(n)]
        return self.make_set(headers, cards=cards)["set_id"]

    def quiz(self, headers, sid, **body):
        r = self.client.post(f"/api/sets/{sid}/quiz", headers=headers, json=body)
        self.assertEqual(r.status_code, 200, r.text)
        return [c["id"] for c in r.json()["cards"]]

    def test_limit_takes_only_part_of_the_deck(self):
        _, headers = self.register()
        self.client.patch("/api/me", headers=headers, json={"settings": {"shuffle": False}})
        sid = self.deck(headers)
        everything = self.quiz(headers, sid)
        first_three = self.quiz(headers, sid, limit=3)
        self.assertEqual((len(everything), len(first_three)), (8, 3))
        self.assertEqual(first_three, everything[:3])        # без случайности — по приоритету, как обычно
        self.assertEqual(len(self.quiz(headers, sid, limit=50)), 8)

    def test_random_selection_varies_and_has_no_repeats(self):
        _, headers = self.register()
        self.client.patch("/api/me", headers=headers, json={"settings": {"shuffle": False}})
        sid = self.deck(headers, 10)
        picks = [tuple(sorted(self.quiz(headers, sid, random=True, limit=4))) for _ in range(12)]
        self.assertTrue(all(len(set(p)) == 4 for p in picks))
        self.assertGreater(len(set(picks)), 3, "случайная выборка не должна быть одной и той же")
        orders = {tuple(self.quiz(headers, sid, random=True)) for _ in range(8)}
        self.assertGreater(len(orders), 3)                    # и порядок при random тоже случайный

    def test_random_respects_type_counts_and_validation(self):
        _, headers = self.register()
        sid = self.make_set(headers)["set_id"]              # def, choice, stmt и два tf
        picked = self.client.post(f"/api/sets/{sid}/quiz", headers=headers, json={"counts": {"tf": 2, "def": 1}, "random": True, "limit": 2}).json()["cards"]
        self.assertEqual(len(picked), 2)
        self.assertTrue({c["type"] for c in picked} <= {"tf", "def"})
        for bad in ({"limit": 0}, {"limit": -3}, {"limit": 5000}, {"limit": "много"}):
            self.assertEqual(self.client.post(f"/api/sets/{sid}/quiz", headers=headers, json=bad).status_code, 422, bad)


class ExampleProgressTests(ApiTestCase):
    def session(self, headers, answers, **extra):
        body = {"deck_id": "physics", "title": "Динамика вращения", "mode": "cards", "duration_sec": 40, "answers": answers}
        body.update(extra)
        return self.client.post("/api/sessions/example", headers=headers, json=body)

    def test_example_session_feeds_stats_and_progress(self):
        _, headers = self.register()
        r = self.session(headers, [{"card_key": "p1", "type": "def", "ok": True}, {"card_key": "p2", "type": "choice", "ok": False},
                                   {"card_key": "p3", "type": "tf", "ok": True}])
        self.assertEqual((r.status_code, r.json()["n"], r.json()["ok"]), (200, 3, 2))
        self.session(headers, [{"card_key": "p1", "type": "def", "ok": False}])
        progress = self.client.get("/api/examples/progress", headers=headers).json()["cards"]
        self.assertEqual((progress["p1"]["n"], progress["p1"]["ok"], progress["p1"]["last"]), (2, 1, False))
        self.assertEqual((progress["p2"]["last"], progress["p3"]["last"]), (False, True))
        self.assertTrue(progress["p1"]["at"].endswith("Z"))

        stats = self.client.get("/api/stats", headers=headers).json()
        self.assertEqual(stats["totals"], {"n": 4, "ok": 2})                     # примеры идут в общую статистику
        self.assertEqual(stats["types"]["def"], {"n": 2, "ok": 1})
        self.assertEqual(len(stats["days"]), 1)
        self.assertEqual(stats["time_spent_sec"], 80)
        titles = {s["title"] for s in stats["sessions"]}
        self.assertEqual(titles, {"Динамика вращения"})
        self.assertIsNone(stats["sessions"][0]["set_id"])

    def test_progress_is_private_and_global_per_account(self):
        _, mine = self.register()
        _, theirs = self.register()
        self.session(mine, [{"card_key": "p1", "type": "def", "ok": True}])
        self.assertEqual(self.client.get("/api/examples/progress", headers=theirs).json(), {"cards": {}})
        # «на другом устройстве» тот же аккаунт видит тот же прогресс — он хранится на сервере
        self.assertIn("p1", self.client.get("/api/examples/progress", headers=mine).json()["cards"])
        self.assertEqual(self.client.get("/api/examples/progress").status_code, 401)

    def test_resend_is_idempotent_and_input_is_validated(self):
        _, headers = self.register()
        answers = [{"card_key": "p1", "type": "def", "ok": True}]
        first = self.session(headers, answers, client_id="example-12345678")
        again = self.session(headers, answers, client_id="example-12345678")
        self.assertEqual(again.json().get("duplicate"), True)
        self.assertEqual(again.json()["session_id"], first.json()["session_id"])
        self.assertEqual(self.client.get("/api/stats", headers=headers).json()["totals"]["n"], 1)
        for bad in ({"answers": []}, {"answers": [{"card_key": "../x", "type": "def", "ok": True}]},
                    {"answers": [{"card_key": "p1", "type": "yn", "ok": True}]}, {"deck_id": "a b"}):
            body = {"deck_id": "physics", "title": "t", "answers": answers}
            body.update(bad)
            self.assertEqual(self.client.post("/api/sessions/example", headers=headers, json=body).status_code, 422, bad)

    def test_deleting_the_account_removes_example_progress(self):
        import sqlite3
        from common import DB_PATH
        user, headers = self.register("examplesgone")
        self.session(headers, [{"card_key": "p1", "type": "def", "ok": True}])
        self.client.request("DELETE", "/api/me", headers=headers, json={"password": "secret123"})
        db = sqlite3.connect(DB_PATH)
        try:
            self.assertEqual(db.execute("SELECT count(*) FROM example_progress WHERE user_id=?", (user["id"],)).fetchone()[0], 0)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
