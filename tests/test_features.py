"""Тесты новых возможностей: фото и HEIC, аккаунт, правка колод, проверка ответов, поиск,
экспорт, публичные ссылки, потоковая генерация, очередь повторений, напоминания."""
import csv
import io
import json
import os
import re
import sqlite3
import unittest
from datetime import datetime, timedelta
from unittest import mock

from common import (  # noqa: F401  (первым: настраивает окружение и временную БД)
    COUNTS, DB_PATH, PNG, TMP_DIR, ApiTestCase, FakeLLM, backend_main, good_cards, good_result, make_image,
    fake_llm, ready_result, routes_decks,
)

from PIL import Image  # noqa: E402

from ai import llm_client  # noqa: E402
from ai.llm_client import LLMClient  # noqa: E402
from backend import grading, images, mailer, reminders, security  # noqa: E402
from backend.db import utcnow  # noqa: E402
from backend.llm import GenerationFailed, ProgressTracker  # noqa: E402


def exif_jpeg(orientation: int, size=(80, 40)) -> bytes:
    exif = Image.Exif()
    exif[0x0112] = orientation
    exif[0x010F] = "TestCamera"
    buffer = io.BytesIO()
    Image.new("RGB", size, (10, 120, 200)).save(buffer, format="JPEG", exif=exif.tobytes())
    return buffer.getvalue()


# ------------------------------------------------------------------ фото

class ImageTests(unittest.TestCase):
    def test_large_photo_is_shrunk_below_limit(self):
        noise = Image.frombytes("RGB", (3000, 2000), os.urandom(3000 * 2000 * 3))
        buffer = io.BytesIO()
        noise.save(buffer, format="PNG")
        out = images.normalize_for_ocr(buffer.getvalue(), max_side=2200, max_bytes=300_000)
        self.assertLessEqual(len(out), 300_000)
        self.assertEqual(security.sniff_image(out), "jpeg")
        self.assertLessEqual(max(Image.open(io.BytesIO(out)).size), 2200)

    def test_exif_orientation_is_applied_and_metadata_removed(self):
        out = images.normalize_for_ocr(exif_jpeg(orientation=6, size=(80, 40)))
        width, height = Image.open(io.BytesIO(out)).size
        self.assertEqual((width, height), (40, 80))                 # повёрнуто как на экране камеры
        self.assertEqual(len(Image.open(io.BytesIO(out)).getexif()), 0)   # EXIF (в т. ч. GPS) удалён

    def test_heic_is_converted_to_jpeg(self):
        heic = make_image("HEIF", size=(120, 90))
        self.assertEqual(security.sniff_image(heic), "heic")
        out = images.normalize_for_ocr(heic)
        self.assertEqual(security.sniff_image(out), "jpeg")
        self.assertEqual(Image.open(io.BytesIO(out)).size, (120, 90))

    def test_transparent_png_gets_white_background(self):
        buffer = io.BytesIO()
        Image.new("RGBA", (20, 20), (0, 0, 0, 0)).save(buffer, format="PNG")
        out = Image.open(io.BytesIO(images.normalize_for_ocr(buffer.getvalue()))).convert("RGB")
        self.assertGreater(min(out.getpixel((10, 10))), 240)

    def test_garbage_is_rejected(self):
        with self.assertRaises(images.ImageError):
            images.normalize_for_ocr(security.PNG_SIGNATURE + b"not really a png")

    def test_unsupported_signatures(self):
        self.assertIsNone(security.sniff_image(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 8))   # видео
        self.assertIsNone(security.sniff_image(b"GIF89a" + b"\x00" * 20))


class OcrPipelineTests(ApiTestCase):
    def upload(self, headers, data, name="scan.jpg", ctype="image/jpeg"):
        return self.client.post("/api/ocr", headers=headers, files={"file": (name, data, ctype)})

    def test_heic_upload_reaches_ocr_as_jpeg(self):
        _, headers = self.register()
        seen = {}

        def fake_ocr(path):
            with open(path, "rb") as f:
                seen["head"] = f.read(3)
            return "текст с айфона"

        with mock.patch.object(routes_decks, "OCR_API", fake_ocr):
            r = self.upload(headers, make_image("HEIF", size=(200, 150)), "IMG_0001.HEIC", "image/heic")
        self.assertEqual((r.status_code, r.json()), (200, {"text": "текст с айфона"}))
        self.assertEqual(seen["head"], b"\xff\xd8\xff")

    def test_oversized_photo_is_compressed_before_ocr(self):
        _, headers = self.register()
        noise = Image.frombytes("RGB", (2500, 1800), os.urandom(2500 * 1800 * 3))
        buffer = io.BytesIO()
        noise.save(buffer, format="PNG")
        sizes = []
        with mock.patch.object(routes_decks, "OCR_API", lambda p: sizes.append(os.path.getsize(p)) or "t"), \
                mock.patch.object(images, "MAX_BYTES", 400_000):
            r = self.upload(headers, buffer.getvalue(), "big.png", "image/png")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertLessEqual(sizes[0], 400_000)

    def test_broken_image_with_valid_signature(self):
        _, headers = self.register()
        with mock.patch.object(routes_decks, "OCR_API") as ocr:
            r = self.upload(headers, security.PNG_SIGNATURE + b"garbage", "x.png", "image/png")
        self.assertEqual(r.status_code, 400)
        self.assertIn("Не удалось прочитать", r.json()["detail"])
        ocr.assert_not_called()


# --------------------------------------------------------------- аккаунт

class AccountTests(ApiTestCase):
    def sent_mail(self):
        """Подменяет отправку писем и возвращает список (кому, тема, текст)."""
        outbox = []
        patcher = mock.patch.object(mailer, "send_email", lambda to, subject, text: outbox.append((to, subject, text)) or True)
        patcher.start()
        self.addCleanup(patcher.stop)
        return outbox

    def test_change_password_revokes_old_tokens(self):
        user, old = self.register("pwuser")
        r = self.client.post("/api/auth/change-password", headers=old,
                             json={"current_password": "wrong-pass", "new_password": "brand-new-1"})
        self.assertEqual(r.status_code, 403)   # неверный пароль — не 401, иначе интерфейс решит, что сессия истекла
        r = self.client.post("/api/auth/change-password", headers=old,
                             json={"current_password": "secret123", "new_password": "secret123"})
        self.assertEqual(r.status_code, 400)

        r = self.client.post("/api/auth/change-password", headers=old,
                             json={"current_password": "secret123", "new_password": "brand-new-1"})
        self.assertEqual(r.status_code, 200, r.text)
        new = {"Authorization": "Bearer " + r.json()["token"]}
        self.assertEqual(self.client.get("/api/me", headers=old).status_code, 401)   # старый вход отозван
        self.assertEqual(self.client.get("/api/me", headers=new).status_code, 200)
        self.assertEqual(self.client.post("/api/auth/login", json={"login": "pwuser", "password": "secret123"}).status_code, 401)
        self.assertEqual(self.client.post("/api/auth/login", json={"login": "pwuser", "password": "brand-new-1"}).status_code, 200)

    def test_change_password_lockout(self):
        _, headers = self.register()
        codes = [self.client.post("/api/auth/change-password", headers=headers,
                                  json={"current_password": "nope-nope", "new_password": "brand-new-1"}).status_code
                 for _ in range(6)]
        self.assertEqual(codes, [403] * 5 + [429])

    def test_forgot_and_reset_flow(self):
        outbox = self.sent_mail()
        user, headers = self.register("forgetful")
        r = self.client.post("/api/auth/forgot", json={"email": "Forgetful@Example.com"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(outbox), 1)
        to, subject, body = outbox[0]
        self.assertEqual(to, "forgetful@example.com")
        token = re.search(r"#reset-([\w\-]+)", body).group(1)
        self.assertNotIn(token, r.text)   # токен не отдаётся в ответе API — только в письме

        r = self.client.post("/api/auth/reset", json={"token": token, "new_password": "after-reset-9"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.client.get("/api/me", headers=headers).status_code, 401)
        self.assertEqual(self.client.get("/api/me", headers={"Authorization": "Bearer " + r.json()["token"]}).status_code, 200)
        self.assertEqual(self.client.post("/api/auth/login", json={"login": "forgetful", "password": "after-reset-9"}).status_code, 200)
        # ссылка одноразовая
        self.assertEqual(self.client.post("/api/auth/reset", json={"token": token, "new_password": "other-pass-1"}).status_code, 400)

    def test_forgot_is_uniform_and_only_latest_link_works(self):
        outbox = self.sent_mail()
        self.register("twice")
        unknown = self.client.post("/api/auth/forgot", json={"email": "nobody@example.com"})
        known = self.client.post("/api/auth/forgot", json={"email": "twice@example.com"})
        self.assertEqual(unknown.json(), known.json())      # нельзя выяснить, зарегистрирован ли email
        self.assertEqual(len(outbox), 1)

        self.client.post("/api/auth/forgot", json={"email": "twice@example.com"})
        first, second = (re.search(r"#reset-([\w\-]+)", m[2]).group(1) for m in outbox)
        self.assertEqual(self.client.post("/api/auth/reset", json={"token": first, "new_password": "newpass-123"}).status_code, 400)
        self.assertEqual(self.client.post("/api/auth/reset", json={"token": second, "new_password": "newpass-123"}).status_code, 200)

    def test_expired_reset_link(self):
        outbox = self.sent_mail()
        self.register("slowpoke")
        self.client.post("/api/auth/forgot", json={"email": "slowpoke@example.com"})
        token = re.search(r"#reset-([\w\-]+)", outbox[0][2]).group(1)
        db = sqlite3.connect(DB_PATH)
        db.execute("UPDATE password_resets SET expires_at = ?", ((utcnow() - timedelta(minutes=1)).isoformat(sep=" "),))
        db.commit()
        db.close()
        r = self.client.post("/api/auth/reset", json={"token": token, "new_password": "newpass-123"})
        self.assertEqual(r.status_code, 400)
        self.assertIsInstance(r.json()["detail"], str)

    def test_forgot_rate_limit_per_email(self):
        self.sent_mail()
        codes = [self.client.post("/api/auth/forgot", json={"email": "spam@example.com"}).status_code for _ in range(4)]
        self.assertEqual(codes, [200, 200, 200, 429])

    def test_delete_account_removes_everything(self):
        user, headers = self.register("leaving")
        sid = self.make_set(headers)["set_id"]
        cid = self.detail(headers, sid)["cards"][0]["id"]
        self.client.post("/api/sessions", headers=headers, json={"set_id": sid, "answers": [{"card_id": cid, "ok": True}]})

        self.assertEqual(self.client.request("DELETE", "/api/me", headers=headers, json={"password": "wrong"}).status_code, 403)
        r = self.client.request("DELETE", "/api/me", headers=headers, json={"password": "secret123"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.client.get("/api/me", headers=headers).status_code, 401)
        self.assertEqual(self.client.post("/api/auth/login", json={"login": "leaving", "password": "secret123"}).status_code, 401)

        db = sqlite3.connect(DB_PATH)
        try:
            for table, column in (("sets", "user_id"), ("study_sessions", "user_id"), ("answer_log", "user_id"), ("card_stats", "user_id")):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table} WHERE {column}=?", (user["id"],)).fetchone()[0], 0, table)
            self.assertEqual(db.execute("SELECT count(*) FROM cards WHERE set_id=?", (sid,)).fetchone()[0], 0)
        finally:
            db.close()

    def test_export_my_data(self):
        user, headers = self.register("exporter")
        sid = self.make_set(headers, title="Для экспорта")["set_id"]
        cid = self.cards_by_type(headers, sid)["def"]["id"]
        self.client.post("/api/sessions", headers=headers, json={"set_id": sid, "answers": [{"card_id": cid, "ok": True}]})
        r = self.client.get("/api/me/export", headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertIn("attachment", r.headers["content-disposition"])
        self.assertNotIn("password", r.text.lower())
        self.assertNotIn("$2b$", r.text)   # хэш bcrypt
        data = r.json()
        self.assertEqual(data["user"]["username"], "exporter")
        deck = data["decks"][0]
        self.assertEqual((deck["title"], len(deck["cards"])), ("Для экспорта", 5))
        self.assertEqual(deck["cards"][0]["progress"]["answered"], 1)
        self.assertEqual(data["sessions"][0]["answers"], 1)

    def test_unsubscribe_link(self):
        user, headers = self.register("subscriber")
        self.client.patch("/api/me", headers=headers, json={"settings": {"remind": True}})
        self.assertTrue(self.client.get("/api/me", headers=headers).json()["settings"]["remind"])
        bad = self.client.get(f"/api/unsubscribe?u={user['id']}&s=deadbeef")
        self.assertEqual(bad.status_code, 400)
        ok = self.client.get(f"/api/unsubscribe?u={user['id']}&s={security.unsubscribe_signature(user['id'])}")
        self.assertEqual(ok.status_code, 200)
        self.assertFalse(self.client.get("/api/me", headers=headers).json()["settings"]["remind"])

    def test_settings_validation(self):
        _, headers = self.register()
        r = self.client.patch("/api/me", headers=headers, json={"settings": {
            "typed": True, "remind": True, "remind_hour": 7, "tz_offset": 180}})
        s = r.json()["settings"]
        self.assertEqual((s["typed"], s["remind"], s["remind_hour"], s["tz_offset"]), (True, True, 7, 180))
        r = self.client.patch("/api/me", headers=headers, json={"settings": {"remind_hour": 99, "tz_offset": 9999, "typed": "yes"}})
        s = r.json()["settings"]
        self.assertEqual((s["typed"], s["remind_hour"], s["tz_offset"]), (True, 7, 180))   # мусор игнорируется

    def test_legacy_token_format_still_valid(self):
        import base64
        import hashlib
        import hmac
        import time
        user, _ = self.register()
        payload = base64.urlsafe_b64encode(f"{user['id']}:{int(time.time()) + 600}".encode()).decode().rstrip("=")
        sig = hmac.new(security.AUTH_SECRET_KEY.encode(), payload.encode(), hashlib.sha256).hexdigest()
        self.assertEqual(self.client.get("/api/me", headers={"Authorization": f"Bearer {payload}.{sig}"}).status_code, 200)


# ----------------------------------------------------- правка колод и карточек

class DeckEditTests(ApiTestCase):
    def test_patch_set_title_folder_tags(self):
        _, headers = self.register()
        sid = self.make_set(headers)["set_id"]
        r = self.client.patch(f"/api/sets/{sid}", headers=headers, json={
            "title": "  Новое название  ", "subject": "Биология", "folder": "  Школа   10 класс ",
            "tags": ["Экзамен", "экзамен", " ", "физика", 5, "x" * 50]})
        self.assertEqual(r.status_code, 422)    # число в списке строк — ошибка валидации
        r = self.client.patch(f"/api/sets/{sid}", headers=headers, json={
            "title": "  Новое название  ", "subject": "Биология", "folder": "  Школа   10 класс ",
            "tags": ["Экзамен", "экзамен", " ", "физика", "x" * 50]})
        self.assertEqual(r.status_code, 200, r.text)
        out = r.json()
        self.assertEqual((out["title"], out["subject"], out["folder"]), ("Новое название", "Биология", "Школа 10 класс"))
        self.assertEqual(out["tags"], ["Экзамен", "физика", "x" * 30])
        listed = self.client.get("/api/sets", headers=headers).json()[0]
        self.assertEqual((listed["folder"], listed["tags"][0]), ("Школа 10 класс", "Экзамен"))
        # folder: "" снимает папку; не переданные поля не меняются
        r = self.client.patch(f"/api/sets/{sid}", headers=headers, json={"folder": ""})
        self.assertEqual((r.json()["folder"], r.json()["title"]), (None, "Новое название"))
        self.assertEqual(self.client.patch(f"/api/sets/{sid}", headers=headers, json={"title": ""}).status_code, 422)

    def test_concepts_are_stored_and_filtered(self):
        _, headers = self.register()
        sid = self.make_set(headers)["set_id"]
        cards = self.cards_by_type(headers, sid)
        self.assertEqual(cards["def"]["concepts"], ["a"])
        self.assertEqual(cards["choice"]["concepts"], ["a"])    # несуществующий узел «zzz» отброшен
        self.assertEqual(cards["tf"]["concepts"], [])

    def test_add_manual_card(self):
        _, headers = self.register()
        sid = self.make_set(headers)["set_id"]
        bad = self.client.post(f"/api/sets/{sid}/cards", headers=headers, json={
            "type": "choice", "q": "Вопрос?", "options": ["a", "b"], "correct": 5})
        self.assertEqual(bad.status_code, 422)
        self.assertIsInstance(bad.json()["detail"], str)
        self.assertNotIn("#1", bad.json()["detail"])
        self.assertEqual(self.client.post(f"/api/sets/{sid}/cards", headers=headers, json={"type": "def", "q": "Только вопрос"}).status_code, 422)

        r = self.client.post(f"/api/sets/{sid}/cards", headers=headers, json={
            "type": "choice", "q": "Столица России?", "options": ["Москва", "Казань"], "correct": 0, "why": "Так сложилось"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["options"], ["Москва", "Казань"])
        self.assertEqual(self.client.get("/api/sets", headers=headers).json()[0]["card_count"], 6)

    def test_edit_card_resets_progress_only_when_answer_changes(self):
        _, headers = self.register()
        sid = self.make_set(headers)["set_id"]
        card = self.cards_by_type(headers, sid)["def"]
        self.client.post("/api/sessions", headers=headers, json={"set_id": sid, "answers": [{"card_id": card["id"], "ok": True}]})

        same = {"type": "def", "q": card["q"], "a": card["a"], "why": "Добавили пояснение"}
        r = self.client.patch(f"/api/cards/{card['id']}", headers=headers, json=same)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()["why"], r.json()["n"], r.json()["last"]), ("Добавили пояснение", 1, True))   # прогресс цел

        changed = {"type": "def", "q": card["q"], "a": "Совсем другой ответ"}
        r = self.client.patch(f"/api/cards/{card['id']}", headers=headers, json=changed)
        self.assertEqual((r.json()["a"], r.json()["n"], r.json()["last"]), ("Совсем другой ответ", 0, None))   # сброшен
        self.assertEqual(self.client.get("/api/sets", headers=headers).json()[0]["learned"], 0)

    def test_delete_card_and_ownership(self):
        _, mine = self.register()
        _, theirs = self.register()
        sid = self.make_set(mine)["set_id"]
        cid = self.cards_by_type(mine, sid)["tf"]["id"]
        body = {"type": "tf", "q": "Утверждение", "truth": True}
        self.assertEqual(self.client.patch(f"/api/cards/{cid}", headers=theirs, json=body).status_code, 404)
        self.assertEqual(self.client.delete(f"/api/cards/{cid}", headers=theirs).status_code, 404)
        self.assertEqual(self.client.post(f"/api/sets/{sid}/cards", headers=theirs, json=body).status_code, 404)
        self.assertEqual(self.client.delete(f"/api/cards/{cid}", headers=mine).status_code, 200)
        self.assertEqual(len(self.detail(mine, sid)["cards"]), 4)

    def test_regenerate_card(self):
        _, headers = self.register()
        sid = self.make_set(headers)["set_id"]
        card = self.cards_by_type(headers, sid)["choice"]
        self.client.post("/api/sessions", headers=headers, json={"set_id": sid, "answers": [{"card_id": card["id"], "ok": False}]})

        new_card = {"type": "choice", "q": "Совсем новый вопрос?", "options": ["1", "2", "3", "4"], "correct": 3,
                    "why": "новое", "concepts": []}
        result = ready_result(cards=[new_card], with_graph=False)
        fake = mock.AsyncMock(return_value=result)
        with mock.patch.object(routes_decks, "generate_study_material", fake):
            r = self.client.post(f"/api/cards/{card['id']}/regenerate", headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        out = r.json()
        self.assertEqual((out["id"], out["q"], out["correct"], out["n"]), (card["id"], "Совсем новый вопрос?", 3, 0))

        kwargs = fake.call_args.kwargs
        self.assertEqual((kwargs["counts"], kwargs["with_graph"], kwargs["mode"]), ({"choice": 1}, False, "text"))
        self.assertIn(card["q"], kwargs["existing_questions"])          # старый вопрос не должен повториться
        self.assertEqual([n["id"] for n in kwargs["nodes"]], ["a", "b"])  # связи берутся из графа колоды
        self.assertIn("Момент силы", kwargs["text"])

    def test_regenerate_and_more_errors(self):
        _, headers = self.register()
        sid = self.make_set(headers)["set_id"]
        cid = self.cards_by_type(headers, sid)["def"]["id"]
        fake = mock.AsyncMock(side_effect=GenerationFailed(502, "ИИ недоступен"))
        with mock.patch.object(routes_decks, "generate_study_material", fake):
            r = self.client.post(f"/api/cards/{cid}/regenerate", headers=headers)
            self.assertEqual((r.status_code, r.json()["detail"]), (502, "ИИ недоступен"))
            r = self.client.post(f"/api/sets/{sid}/more", headers=headers, json={"counts": {"def": 2}})
            self.assertEqual(r.status_code, 502)
        # у колоды без сохранённого конспекта перегенерировать не из чего
        db = sqlite3.connect(DB_PATH)
        db.execute("UPDATE sets SET summary = NULL WHERE id = ?", (sid,))
        db.commit()
        db.close()
        self.assertEqual(self.client.post(f"/api/cards/{cid}/regenerate", headers=headers).status_code, 400)
        self.assertEqual(self.client.post(f"/api/sets/{sid}/more", headers=headers, json={"counts": {"def": 1}}).status_code, 400)

    def test_generate_more_adds_cards_without_repeats(self):
        _, headers = self.register()
        sid = self.make_set(headers)["set_id"]
        extra = [
            {"type": "def", "q": "Что такое плечо силы?", "a": "Кратчайшее расстояние", "concepts": ["b"]},
            {"type": "tf", "q": "Плечо измеряется в метрах", "truth": True, "why": "СИ"},
        ]
        fake = mock.AsyncMock(return_value=ready_result(cards=extra, with_graph=False))
        with mock.patch.object(routes_decks, "generate_study_material", fake):
            r = self.client.post(f"/api/sets/{sid}/more", headers=headers, json={"counts": {"def": 1, "tf": 1}})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(len(r.json()["cards"]), 2)
        kwargs = fake.call_args.kwargs
        self.assertEqual((kwargs["counts"], kwargs["with_graph"]), ({"def": 1, "tf": 1}, False))
        self.assertEqual(len(kwargs["existing_questions"]), 5)
        self.assertEqual(self.client.get("/api/sets", headers=headers).json()[0]["card_count"], 7)

        with mock.patch.object(routes_decks, "MAX_CARDS_PER_SET", 8):    # в колоде уже 7 карточек
            too_many = self.client.post(f"/api/sets/{sid}/more", headers=headers, json={"counts": {"def": 2}})
        self.assertEqual(too_many.status_code, 400)
        self.assertEqual(self.client.post(f"/api/sets/{sid}/more", headers=headers, json={"counts": {"def": 0}}).status_code, 422)


# --------------------------------------------------- проверка ответов текстом

class GradingUnitTests(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(grading.normalize("  Момент СИЛЫ,  это… Ёлка!"), "момент силы это елка")

    def test_quick_grade(self):
        ref = "Произведение силы на её плечо"
        self.assertFalse(grading.quick_grade(ref, "   ")["correct"])
        self.assertEqual(grading.quick_grade(ref, "произведение силы на ее плечо!")["method"], "exact")
        self.assertIsNone(grading.quick_grade(ref, "это когда сила умножается на длину рычага"))

    def test_fallback_grade_uses_word_overlap(self):
        ref = "Произведение модуля силы на её плечо"
        self.assertTrue(grading.fallback_grade(ref, "модуль силы умноженный на плечо, произведение")["correct"])
        self.assertFalse(grading.fallback_grade(ref, "скорость изменения угла")["correct"])


class GradeApiTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        _, self.headers = self.register()
        self.sid = self.make_set(self.headers)["set_id"]
        cards = self.cards_by_type(self.headers, self.sid)
        self.def_id, self.tf_id = cards["def"]["id"], cards["tf"]["id"]

    def grade(self, answer, card_id=None):
        return self.client.post(f"/api/cards/{card_id or self.def_id}/grade", headers=self.headers, json={"answer": answer})

    def test_exact_and_empty_answers_do_not_call_ai(self):
        with mock.patch.object(grading, "ai_grade", mock.AsyncMock()) as ai:
            self.assertTrue(self.grade("произведение силы на плечо").json()["correct"])
            self.assertFalse(self.grade("   ").json()["correct"])
        ai.assert_not_called()

    def test_ai_verdict_is_used_for_paraphrase(self):
        verdict = {"correct": True, "score": 1.0, "method": "ai", "feedback": "Верно по смыслу"}
        with mock.patch.object(grading, "ai_grade", mock.AsyncMock(return_value=verdict)) as ai:
            r = self.grade("Сила, умноженная на длину рычага")
        self.assertEqual(r.json(), verdict)
        self.assertEqual(ai.call_args.args[1:], ("Что такое момент силы?", "Произведение силы на плечо", "Сила, умноженная на длину рычага"))

    def test_fallback_when_ai_fails(self):
        with mock.patch.object(grading, "ai_grade", mock.AsyncMock(return_value=None)):
            r = self.grade("совсем другое")
        self.assertEqual((r.status_code, r.json()["method"], r.json()["correct"]), (200, "fallback", False))

    def test_only_definitions_and_owners(self):
        self.assertEqual(self.grade("да", self.tf_id).status_code, 400)
        _, other = self.register()
        r = self.client.post(f"/api/cards/{self.def_id}/grade", headers=other, json={"answer": "x"})
        self.assertEqual(r.status_code, 404)

    def test_grade_rate_limit(self):
        with mock.patch.dict(security.LIMITS, {"grade_user": (2, 600)}):
            codes = [self.grade("   ").status_code for _ in range(3)]
        self.assertEqual(codes, [200, 200, 429])

    def test_ai_grader_parses_json_and_survives_garbage(self):
        import asyncio
        ok = FakeLLM(json.dumps({"correct": True, "feedback": " Всё верно "}))
        llm_ok = LLMClient(api_key="k", base_url="x", model="m", sdk=ok)
        out = asyncio.run(grading.ai_grade(llm_ok, "вопрос", "эталон", "ответ"))
        self.assertEqual((out["correct"], out["method"], out["feedback"]), (True, "ai", "Всё верно"))
        self.assertIn("<ответ_студента>", ok.calls[0]["messages"][1]["content"])
        for broken in ("не json", json.dumps({"correct": "yes"}), json.dumps([1])):
            self.assertIsNone(asyncio.run(grading.ai_grade(fake_llm(broken), "в", "э", "о")))
        self.assertIsNone(asyncio.run(grading.ai_grade(fake_llm(RuntimeError("boom")), "в", "э", "о")))


# ------------------------------------------------------------------ поиск

class SearchTests(ApiTestCase):
    def test_search_cards_and_decks(self):
        _, headers = self.register()
        sid = self.make_set(headers, title="Механика")["set_id"]
        self.client.patch(f"/api/sets/{sid}", headers=headers, json={"tags": ["Кинематика"], "folder": "Физика 10"})
        r = self.client.get("/api/search", headers=headers, params={"q": "МОМЕНТ"})   # регистр не важен, в т. ч. кириллица
        data = r.json()
        self.assertEqual(r.status_code, 200)
        self.assertEqual({c["card"]["type"] for c in data["cards"]}, {"def", "choice", "tf"})   # «момент», «момента»
        self.assertEqual((data["cards"][0]["set_id"], data["cards"][0]["set_title"]), (sid, "Механика"))
        self.assertEqual(self.client.get("/api/search", headers=headers, params={"q": "кинематик"}).json()["decks"], [{"id": sid, "title": "Механика"}])
        self.assertEqual(self.client.get("/api/search", headers=headers, params={"q": "физика 10"}).json()["decks"][0]["id"], sid)
        self.assertEqual(self.client.get("/api/search", headers=headers, params={"q": "нет такого слова"}).json(), {"cards": [], "decks": []})
        # поиск идёт и по вариантам ответа
        self.assertTrue(self.client.get("/api/search", headers=headers, params={"q": "Дж/с"}).json()["cards"])

    def test_search_is_private_and_validated(self):
        _, mine = self.register()
        _, theirs = self.register()
        self.make_set(mine)
        self.assertEqual(self.client.get("/api/search", headers=theirs, params={"q": "момент"}).json(), {"cards": [], "decks": []})
        self.assertEqual(self.client.get("/api/search", headers=mine, params={"q": "м"}).status_code, 422)
        self.assertEqual(self.client.get("/api/search", params={"q": "момент"}).status_code, 401)
        # спецсимволы SQL/LIKE не ломают поиск
        self.assertEqual(self.client.get("/api/search", headers=mine, params={"q": "100%_'; --"}).status_code, 200)


# ----------------------------------------------------------------- экспорт

class ExportTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        _, self.headers = self.register()
        cards = good_cards()
        cards[3]["q"] = "Момент <силы> & \"плечо\" — вектор"      # HTML-символы должны экранироваться
        self.sid = self.make_set(self.headers, cards=cards, title="Экспорт: механика/1")["set_id"]
        self.client.patch(f"/api/sets/{self.sid}", headers=self.headers, json={"tags": ["Физика 10"]})

    def export(self, fmt):
        return self.client.get(f"/api/sets/{self.sid}/export", headers=self.headers, params={"format": fmt})

    def test_csv(self):
        r = self.export("csv")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.content.startswith(b"\xef\xbb\xbf"))                     # BOM для Excel
        self.assertIn("filename*=UTF-8''", r.headers["content-disposition"])
        self.assertNotIn("/", r.headers["content-disposition"].split("filename*=")[1])   # имя файла очищено
        rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
        self.assertEqual(rows[0], ["Вид", "Вопрос", "Ответ", "Варианты", "Пояснение"])
        by_type = {row[0]: row for row in rows[1:]}
        self.assertEqual(len(rows), 6)
        self.assertEqual(by_type["Выбор ответа"][2:4], ["Н·м", "Н·м | Дж/с | Н/м | кг"])
        self.assertEqual(by_type["Верно или неверно"][2], "Верно")

    def test_anki(self):
        r = self.export("anki")
        lines = r.content.decode("utf-8").splitlines()
        self.assertEqual(lines[:5], ["#separator:tab", "#html:true", "#notetype:Basic",
                                     "#deck:Экспорт: механика/1", "#tags column:3"])
        rows = [line.split("\t") for line in lines[5:]]
        self.assertEqual(len(rows), 5)
        self.assertTrue(all(len(row) == 3 for row in rows))                          # поле, поле, теги
        tf_front = next(row[0] for row in rows if "вектор" in row[0])
        self.assertIn("&lt;силы&gt; &amp; &quot;плечо&quot;", tf_front)             # экранировано
        choice = next(row for row in rows if "Единица момента" in row[0])
        self.assertIn("1) Н·м<br>2) Дж/с", choice[0])
        self.assertIn("<b>Н·м</b>", choice[1])
        self.assertIn("Физика_10", choice[2])                                        # пробелы в тегах заменены

    def test_json(self):
        data = self.export("json").json()
        self.assertEqual((data["title"], len(data["cards"]), data["tags"]), ("Экспорт: механика/1", 5, ["Физика 10"]))
        self.assertEqual(len(data["graph"]["nodes"]), 2)
        self.assertNotIn("id", data["cards"][0])

    def test_access_and_format(self):
        self.assertEqual(self.export("pdf").status_code, 422)
        _, other = self.register()
        r = self.client.get(f"/api/sets/{self.sid}/export", headers=other, params={"format": "csv"})
        self.assertEqual(r.status_code, 404)
        self.assertEqual(self.client.get(f"/api/sets/{self.sid}/export").status_code, 401)


# --------------------------------------------------------- публичные ссылки

class ShareTests(ApiTestCase):
    def test_share_lifecycle(self):
        owner, mine = self.register("sharer")
        sid = self.make_set(mine, title="Общая колода")["set_id"]
        self.assertFalse(self.client.get("/api/sets", headers=mine).json()[0]["shared"])
        r = self.client.post(f"/api/sets/{sid}/share", headers=mine)
        token = r.json()["token"]
        self.assertGreaterEqual(len(token), 20)
        self.assertEqual(self.client.post(f"/api/sets/{sid}/share", headers=mine).json()["token"], token)   # токен стабилен
        self.assertTrue(self.client.get("/api/sets", headers=mine).json()[0]["shared"])
        self.assertEqual(self.detail(mine, sid)["set"]["share_token"], token)

        # публичный просмотр — без входа
        pub = self.client.get(f"/api/shared/{token}")
        self.assertEqual(pub.status_code, 200)
        data = pub.json()
        self.assertEqual((data["set"]["title"], len(data["cards"])), ("Общая колода", 5))
        self.assertEqual(len(data["set"]["graph"]["nodes"]), 2)
        self.assertNotIn("sharer", pub.text)                         # владелец не раскрывается
        self.assertNotIn("id", data["cards"][0])
        self.assertNotIn("last", data["cards"][0])                   # прогресс владельца не раскрывается

        self.client.delete(f"/api/sets/{sid}/share", headers=mine)
        self.assertEqual(self.client.get(f"/api/shared/{token}").status_code, 404)

    def test_bad_tokens_and_ownership(self):
        _, mine = self.register()
        _, theirs = self.register()
        sid = self.make_set(mine)["set_id"]
        for token in ("x", "a" * 30, "../etc/passwd", "a" * 100):
            self.assertEqual(self.client.get(f"/api/shared/{token}").status_code, 404, token)
        self.assertEqual(self.client.post(f"/api/sets/{sid}/share", headers=theirs).status_code, 404)
        self.assertEqual(self.client.delete(f"/api/sets/{sid}/share", headers=theirs).status_code, 404)

    def test_copy_shared_deck(self):
        _, mine = self.register()
        _, friend = self.register()
        sid = self.make_set(mine, title="Оригинал")["set_id"]
        self.client.post("/api/sessions", headers=mine, json={
            "set_id": sid, "answers": [{"card_id": self.cards_by_type(mine, sid)["def"]["id"], "ok": True}]})
        token = self.client.post(f"/api/sets/{sid}/share", headers=mine).json()["token"]

        self.assertEqual(self.client.post(f"/api/shared/{token}/copy").status_code, 401)   # копировать может только вошедший
        r = self.client.post(f"/api/shared/{token}/copy", headers=friend)
        self.assertEqual(r.status_code, 200, r.text)
        copy_id = r.json()["set_id"]
        copy = self.detail(friend, copy_id)
        self.assertEqual(copy["set"]["title"], "Оригинал (копия)")
        self.assertEqual(len(copy["cards"]), 5)
        self.assertEqual(copy["cards"][0]["n"], 0)                                           # чужой прогресс не копируется
        self.assertEqual(len(copy["set"]["graph"]["nodes"]), 2)
        self.assertIsNone(copy["set"]["share_token"])                                        # копия не публичная
        self.assertEqual(self.client.get(f"/api/sets/{copy_id}", headers=mine).status_code, 404)
        self.assertEqual(len(self.detail(mine, sid)["cards"]), 5)                            # оригинал не затронут

    def test_public_view_is_rate_limited(self):
        with mock.patch.dict(security.LIMITS, {"shared_ip": (2, 600)}):
            codes = [self.client.get("/api/shared/" + "z" * 22).status_code for _ in range(3)]
        self.assertEqual(codes, [404, 404, 429])


# ------------------------------------------------------ потоковая генерация

def stream_events(client, body, headers):
    with client.stream("POST", "/api/generate/stream", headers=headers, json=body) as response:
        status = response.status_code
        lines = [line for line in response.iter_lines() if line.strip()]
    return status, [json.loads(line) for line in lines]


class ProgressTrackerTests(unittest.TestCase):
    def test_stages_follow_the_json_stream(self):
        tracker = ProgressTracker(total_cards=3, with_graph=True)
        events = []
        for piece in ('{"graph": {"nod', 'es": [], "edges": []}, ', '"cards": [{"type": "def", "q": "A",',
                      ' "a": "b"}, {"type": "tf", "q"', ': "B"}]}'):
            events += tracker.feed(piece)
        stages = [e["stage"] for e in events]
        self.assertEqual(stages[0], "model")
        self.assertIn("graph", stages)
        cards = [e for e in events if e["stage"] == "cards"]
        done = [c["done"] for c in cards]
        self.assertEqual(done, sorted(set(done)))                          # без повторов, по возрастанию
        self.assertEqual(done[-1], 2)
        self.assertTrue(all(c["total"] == 3 for c in cards))
        self.assertLess(stages.index("graph"), stages.index("cards"))

    def test_done_never_exceeds_total(self):
        tracker = ProgressTracker(total_cards=1, with_graph=False)
        events = tracker.feed('{"cards": [{"q": "1"}, {"q": "2"}, {"q": "3"}]}')
        self.assertEqual(max(e["done"] for e in events if e["stage"] == "cards"), 1)


class StreamEndpointTests(ApiTestCase):
    def body(self, **extra):
        data = {"text": "Момент силы — это произведение силы на плечо.", "title": "Поток", "counts": COUNTS}
        data.update(extra)
        return data

    def test_progress_events_then_result(self):
        _, headers = self.register()
        fake = FakeLLM(json.dumps(good_result()))
        with mock.patch.object(llm_client.llm, "_sdk", fake):
            status, events = stream_events(self.client, self.body(), headers)
        self.assertEqual(status, 200)
        kinds = [e["event"] for e in events]
        self.assertEqual(kinds[-1], "result")
        self.assertEqual(set(kinds[:-1]), {"progress"})
        stages = [e["stage"] for e in events if e["event"] == "progress"]
        self.assertEqual(stages[0], "model")
        self.assertIn("graph", stages)
        self.assertEqual(stages[-1], "save")
        card_events = [e for e in events if e.get("stage") == "cards"]
        self.assertEqual(card_events[-1]["done"], 5)
        self.assertTrue(fake.calls[0]["stream"])

        result = events[-1]
        self.assertEqual(len(result["cards"]), 5)
        self.assertEqual(self.client.get("/api/sets", headers=headers).json()[0]["id"], result["set_id"])   # колода сохранена

    def test_falls_back_to_plain_request_when_streaming_unsupported(self):
        _, headers = self.register()
        fake = FakeLLM(json.dumps(good_result()), stream_unsupported=True)
        with mock.patch.object(llm_client.llm, "_sdk", fake):
            status, events = stream_events(self.client, self.body(), headers)
        self.assertEqual(events[-1]["event"], "result")
        self.assertEqual([bool(c.get("stream")) for c in fake.calls], [True, False])

    def test_error_event(self):
        _, headers = self.register()
        err = Exception("rate limited")
        err.status_code = 429
        with mock.patch.object(llm_client.llm, "_sdk", FakeLLM(err)):
            status, events = stream_events(self.client, self.body(), headers)
        self.assertEqual(status, 200)
        self.assertEqual((events[-1]["event"], events[-1]["status"]), ("error", 429))
        self.assertIsInstance(events[-1]["detail"], str)
        self.assertEqual(self.client.get("/api/sets", headers=headers).json(), [])

    def test_validation_and_auth_errors_are_plain_http_errors(self):
        _, headers = self.register()
        r = self.client.post("/api/generate/stream", headers=headers, json=self.body(text="  "))
        self.assertEqual((r.status_code, r.headers["content-type"].split(";")[0]), (400, "application/json"))
        r = self.client.post("/api/generate/stream", headers=headers, json=self.body(counts={"def": 999}))
        self.assertEqual(r.status_code, 422)
        self.assertEqual(self.client.post("/api/generate/stream", json=self.body()).status_code, 401)

    def test_topic_mode_streams_with_summary(self):
        _, headers = self.register()
        data = good_result()
        data["summary"] = "# Конспект"
        with mock.patch.object(llm_client.llm, "_sdk", FakeLLM(json.dumps(data))):
            _, events = stream_events(self.client, {"mode": "topic", "topic": "Механика", "counts": COUNTS}, headers)
        self.assertEqual((events[-1]["event"], events[-1]["summary"]), ("result", "# Конспект"))


# --------------------------------------------------- повторения и занятия

class ReviewAndSessionTests(ApiTestCase):
    def test_review_queue_spans_decks(self):
        _, headers = self.register()
        a = self.make_set(headers, title="Колода А")["set_id"]
        b = self.make_set(headers, title="Колода Б")["set_id"]
        ca, cb = self.cards_by_type(headers, a), self.cards_by_type(headers, b)
        self.client.post("/api/sessions", headers=headers, json={"set_id": a, "answers": [
            {"card_id": ca["def"]["id"], "ok": False}, {"card_id": ca["tf"]["id"], "ok": True}]})
        self.client.post("/api/sessions", headers=headers, json={"set_id": b, "answers": [
            {"card_id": cb["tf2"]["id"], "ok": False}]})

        r = self.client.get("/api/review/today", headers=headers)
        data = r.json()
        self.assertEqual(data["total_due"], 2)    # верный ответ откладывается на сутки, ошибки — к повторению
        self.assertEqual({(c["set_title"], c["type"]) for c in data["cards"]}, {("Колода А", "def"), ("Колода Б", "tf")})
        self.assertEqual({c["set_id"] for c in data["cards"]}, {a, b})
        self.assertEqual(len(self.client.get("/api/review/today?limit=1", headers=headers).json()["cards"]), 1)
        self.assertEqual(self.client.get("/api/review/today?limit=1", headers=headers).json()["total_due"], 2)
        self.assertEqual(self.client.get("/api/review/today").status_code, 401)

    def test_review_queue_is_private(self):
        _, mine = self.register()
        _, theirs = self.register()
        sid = self.make_set(mine)["set_id"]
        cid = self.cards_by_type(mine, sid)["def"]["id"]
        self.client.post("/api/sessions", headers=mine, json={"set_id": sid, "answers": [{"card_id": cid, "ok": False}]})
        self.assertEqual(self.client.get("/api/review/today", headers=theirs).json(), {"total_due": 0, "cards": []})

    def test_session_client_id_makes_resend_idempotent(self):
        _, headers = self.register()
        sid = self.make_set(headers)["set_id"]
        cid = self.cards_by_type(headers, sid)["def"]["id"]
        body = {"set_id": sid, "mode": "review", "client_id": "offline-1234abcd",
                "answers": [{"card_id": cid, "ok": True}]}
        first = self.client.post("/api/sessions", headers=headers, json=body)
        again = self.client.post("/api/sessions", headers=headers, json=body)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual((again.json()["session_id"], again.json().get("duplicate")), (first.json()["session_id"], True))
        stats = self.client.get("/api/stats", headers=headers).json()
        self.assertEqual((stats["totals"]["n"], len(stats["sessions"])), (1, 1))     # статистика не удвоилась
        self.assertEqual(stats["sessions"][0]["mode"], "review")
        self.assertEqual(self.cards_by_type(headers, sid)["def"]["n"], 1)
        bad = self.client.post("/api/sessions", headers=headers, json={**body, "client_id": "bad id!"})
        self.assertEqual(bad.status_code, 422)


# ---------------------------------------------------------------- напоминания

class ReminderTests(ApiTestCase):
    def prepare(self, name, *, remind=True, tz=180, studied_days_ago=1, wrong=True):
        """Пользователь с карточкой «к повторению»; занятие было studied_days_ago дней назад (None — не было)."""
        user, headers = self.register(name)
        sid = self.make_set(headers)["set_id"]
        if studied_days_ago is not None:
            cid = self.cards_by_type(headers, sid)["def"]["id"]
            day = (utcnow() + timedelta(minutes=tz) - timedelta(days=studied_days_ago)).date().isoformat()
            self.client.post("/api/sessions", headers=headers, json={
                "set_id": sid, "day": day, "answers": [{"card_id": cid, "ok": not wrong}]})
        now = utcnow()   # после занятий: срок повторения неверного ответа уже наступил
        local = now + timedelta(minutes=tz)
        self.client.patch("/api/me", headers=headers, json={"settings": {
            "remind": remind, "remind_hour": local.hour, "tz_offset": tz}})
        return user, headers, now

    def run_reminders(self, now):
        sent = []
        count = self.client.portal.call(
            lambda: reminders.send_due_reminders(now=now, send=lambda to, s, t: sent.append((to, s, t)) or True))
        return count, sent

    def test_sends_once_per_day_with_due_cards_and_streak(self):
        user, headers, now = self.prepare("remind1")
        count, sent = self.run_reminders(now)
        mine = [m for m in sent if m[0] == "remind1@example.com"]
        self.assertEqual(len(mine), 1)
        body = mine[0][2]
        self.assertIn("Пора повторить 1 карточку", body)
        self.assertIn("серия — 1 день", body)
        self.assertIn(f"/api/unsubscribe?u={user['id']}&s={security.unsubscribe_signature(user['id'])}", body)
        # повторный запуск в тот же день ничего не шлёт
        _, again = self.run_reminders(now)
        self.assertFalse([m for m in again if m[0] == "remind1@example.com"])
        # а на следующий день — шлёт снова
        _, tomorrow = self.run_reminders(now + timedelta(days=1))
        self.assertTrue([m for m in tomorrow if m[0] == "remind1@example.com"])

    def test_skips_when_not_needed(self):
        _, _, now = self.prepare("remind_off", remind=False)
        _, _, _ = self.prepare("remind_idle", studied_days_ago=None)   # нет ни карточек к повторению, ни серии
        _, _, _ = self.prepare("remind_done", studied_days_ago=0)       # уже занимался сегодня
        _, sent = self.run_reminders(now)
        recipients = {m[0] for m in sent}
        self.assertFalse(recipients & {"remind_off@example.com", "remind_idle@example.com", "remind_done@example.com"})

    def test_only_at_the_users_local_hour(self):
        _, _, now = self.prepare("remind_hour")
        _, sent = self.run_reminders(now + timedelta(hours=5))
        self.assertFalse([m for m in sent if m[0] == "remind_hour@example.com"])

    def test_streak_counting(self):
        today = datetime(2026, 6, 10).date()
        days = {"2026-06-09", "2026-06-08", "2026-06-07", "2026-06-05"}
        self.assertEqual(reminders.streak_before(days, today), 3)
        self.assertEqual(reminders.streak_before({"2026-06-08"}, today), 0)    # вчера не занимался — серии нет
        self.assertEqual(reminders.streak_before(set(), today), 0)


# ------------------------------------------------- миграция и отдача фронтенда

class MigrationExtraTests(unittest.TestCase):
    def test_old_database_gets_every_new_column_and_index(self):
        import asyncio
        from pathlib import Path
        from sqlalchemy.ext.asyncio import create_async_engine
        from backend.db import apply_migrations

        path = Path(TMP_DIR) / "old2.db"
        db = sqlite3.connect(path)
        db.executescript("""
            CREATE TABLE users (id INTEGER PRIMARY KEY, username VARCHAR(50), email VARCHAR(100),
                password_hash VARCHAR(255), name VARCHAR(100), directions TEXT, created_at DATETIME);
            CREATE TABLE sets (id INTEGER PRIMARY KEY, user_id INTEGER, title VARCHAR(200), subject VARCHAR(100),
                source VARCHAR(255), description TEXT, difficulty VARCHAR(10), graph_data TEXT, created_at DATETIME);
            CREATE TABLE cards (id INTEGER PRIMARY KEY, set_id INTEGER, type VARCHAR(20), q TEXT, a TEXT,
                options_json TEXT, correct INTEGER, truth BOOLEAN, yes BOOLEAN, why TEXT);
            CREATE TABLE study_sessions (id INTEGER PRIMARY KEY, user_id INTEGER, set_id INTEGER, title VARCHAR(200),
                mode VARCHAR(10), n INTEGER, ok INTEGER, duration_sec INTEGER, day VARCHAR(10), created_at DATETIME);
            INSERT INTO users (id, username, email, password_hash, directions) VALUES (1,'old','o@x.io','h','[]');
            INSERT INTO sets (id, user_id, title) VALUES (1, 1, 'Старая колода');
        """)
        db.commit()
        db.close()

        async def run():
            engine = create_async_engine(f"sqlite+aiosqlite:///{path.as_posix()}")
            async with engine.begin() as conn:
                await apply_migrations(conn)
                await apply_migrations(conn)
            await engine.dispose()

        asyncio.run(run())
        db = sqlite3.connect(path)
        cols = lambda t: {r[1] for r in db.execute(f"PRAGMA table_info({t})")}
        self.assertTrue({"settings", "token_version", "last_reminder_day"} <= cols("users"))
        self.assertTrue({"summary", "folder", "tags_json", "strict", "share_token"} <= cols("sets"))
        self.assertIn("concepts_json", cols("cards"))
        self.assertIn("client_id", cols("study_sessions"))
        indexes = {r[1] for r in db.execute("SELECT * FROM sqlite_master WHERE type='index'")}
        self.assertIn("ix_sets_share_token", indexes)
        self.assertEqual(db.execute("SELECT tags_json, strict, token_version FROM sets, users WHERE sets.id=1 AND users.id=1").fetchone(), ("[]", 1, 0))
        self.assertIn("password_resets", {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")})
        db.close()


class FrontendDeliveryTests(ApiTestCase):
    def test_index_has_versioned_assets_and_strict_csp(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("__V__", r.text)
        self.assertRegex(r.text, r'/static/app\.js\?v=[0-9a-f]{10}')
        self.assertRegex(r.text, r'/static/app\.css\?v=[0-9a-f]{10}')
        self.assertNotRegex(r.text, r"<script(?![^>]*\bsrc=)[^>]*>")             # ни одного inline-скрипта
        csp = r.headers["content-security-policy"]
        script_src = re.search(r"script-src ([^;]+)", csp).group(1)
        self.assertEqual(script_src, "'self'")
        self.assertNotIn("unsafe-inline", script_src)
        self.assertEqual(r.headers["cache-control"], "no-cache")

    def test_service_worker_and_manifest(self):
        sw = self.client.get("/sw.js")
        self.assertEqual(sw.status_code, 200)
        self.assertIn("javascript", sw.headers["content-type"])
        self.assertEqual(sw.headers["service-worker-allowed"], "/")
        self.assertNotIn("__V__", sw.text)
        manifest = self.client.get("/manifest.webmanifest")
        self.assertEqual(manifest.status_code, 200)
        data = manifest.json()
        self.assertEqual((data["start_url"], data["display"]), ("/", "standalone"))
        sizes = {icon["sizes"] for icon in data["icons"]}
        self.assertTrue({"192x192", "512x512"} <= sizes)
        for icon in data["icons"]:
            self.assertEqual(self.client.get(icon["src"]).status_code, 200, icon["src"])

    def test_static_assets_are_cached_only_when_versioned(self):
        versioned = self.client.get("/static/app.js?v=abc1234567")
        self.assertEqual(versioned.status_code, 200)
        self.assertIn("immutable", versioned.headers["cache-control"])
        self.assertEqual(self.client.get("/static/app.js").headers["cache-control"], "no-cache")


if __name__ == "__main__":
    unittest.main()
