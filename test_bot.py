import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import bot


def project(key="1", **changes):
    p = dict(id=key, title="Бот", price=1000, hire=60, description="API",
             active=9900, expires=30000)
    p.update(changes)
    return p


class Monitor(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = tmp.name
        self.clock = self.enterContext(patch("bot.time.time", return_value=10000))
        self.enterContext(patch("bot.time.sleep"))
        self.enterContext(patch.dict(bot.os.environ, dict(STATE_DIR="", GEMINI_API_KEY="test",
                                                        CHAT_ID="test", BOT_TOKEN="test", GROQ_API_KEY="")))
        self.page = self.enterContext(patch("bot.load_page"))
        self.send = self.enterContext(patch("bot.send"))
        self.ai = self.enterContext(patch("bot.evaluate", side_effect=lambda batch: {
            p["id"]: dict(can_do=True, score=7, reason="test", proposal="private draft")
            for p in batch}))
        self.store().save(dict(last=9700, items={}, cooldown={}))

    def store(self):
        store = bot.Store("dummy")
        store.path = Path(self.directory) / "queue.enc"
        return store

    def run_poll(self, *rows):
        self.page.return_value = {p["id"]: p for p in rows}
        bot.poll(self.store())

    def test_batch_and_filters(self):
        self.run_poll(project(), project("2", active=8199), project("3", hire=59),
                      project("4", price=999), project("5", active=None), project("6", expires=9999))
        self.ai.assert_called_once()
        self.assertEqual([p["id"] for p in self.ai.call_args.args[0]], ["1", "5"])
        self.assertEqual(self.send.call_count, 2)
        self.run_poll(project())
        self.ai.assert_called_once()
        self.assertEqual(self.send.call_count, 2)

    def test_baselines(self):
        self.store().path.unlink()
        self.run_poll(project())
        self.clock.return_value += 1801
        self.run_poll(project("2", active=None))
        self.ai.assert_not_called()
        self.send.assert_not_called()

    def test_retry_429(self):
        response = Mock(status_code=429, headers={"Retry-After": "400"})
        response.json.return_value = {"error": {}}
        with patch("bot.requests.post", return_value=response):
            with self.assertRaises(bot.Retry) as raised:
                bot.post("gemini", "test", {})
        original = self.ai.side_effect
        self.ai.side_effect = raised.exception
        with self.assertRaises(RuntimeError):
            self.run_poll(project())
        self.ai.side_effect = original
        self.clock.return_value += 300
        self.run_poll(project())
        self.ai.assert_called_once()
        self.clock.return_value += 120
        self.run_poll(project())
        self.send.assert_called_once()

    def test_telegram_restart(self):
        self.send.side_effect = bot.Retry(70)
        with self.assertRaises(RuntimeError):
            self.run_poll(project())
        self.assertNotIn(b"private draft", self.store().path.read_bytes())
        self.assertEqual(self.store().read()["items"]["1"]["status"], "evaluated")
        self.send.side_effect = None
        self.clock.return_value += 300
        self.run_poll(project())
        self.run_poll(project())
        self.assertEqual(self.send.call_count, 2)
        self.ai.assert_called_once()
        self.assertEqual(self.store().read()["items"]["1"]["status"], "sent")

    def test_removed_before_send(self):
        self.page.side_effect = [{"1": project()}, {"2": project("2")}]
        self.run_poll()
        self.send.assert_not_called()

    def test_aging_before_delivery(self):
        def slow(batch):
            self.clock.return_value += 20
            return {"1": dict(can_do=True, score=8)}
        self.ai.side_effect = slow
        self.run_poll(project(active=8210))
        self.send.assert_not_called()

    def test_low_score(self):
        self.ai.side_effect = lambda _: {"1": dict(can_do=True, score=6)}
        self.run_poll(project())
        self.send.assert_not_called()

    def test_invalid_json(self):
        for raw in ("oops", '{"results":[]}', '{"results":[{"id":"1","can_do":"false"}]}'):
            with self.assertRaises(ValueError):
                bot.validate(raw, {"1"})

    def test_network(self):
        with patch("bot.requests.post", side_effect=bot.requests.Timeout):
            with self.assertRaises(bot.Retry):
                bot.post("telegram", "test", {})

    def test_failed_scrape(self):
        self.page.side_effect = ValueError
        with self.assertRaises(ValueError):
            self.run_poll()
        self.assertEqual(self.store().read()["last"], 9700)

    def test_optional_groq_and_cooldown(self):
        self.ai.side_effect = bot.Retry(420)
        with patch.dict(bot.os.environ, GROQ_API_KEY="test"), patch("bot.post") as post:
            post.return_value = {"choices": [{"message": {"content": bot.json.dumps({
                "results": [dict(id="1", score=9, can_do=True, reason="r", proposal="p")]
            })}}]}
            self.run_poll(project())
            self.assertEqual(post.call_args.args[0], "groq")
        self.send.assert_called_once()
        self.assertGreaterEqual(self.store().read()["cooldown"]["gemini"], 10420)

    def test_daily_cap(self):
        state = self.store().read()
        state["calls"] = [9000] * 500
        self.store().save(state)
        self.run_poll(project())
        self.ai.assert_not_called()
        self.assertEqual(self.store().read()["items"]["1"]["status"], "pending")

    def test_unknown_age_bounded_by_previous_check(self):
        self.ai.side_effect = bot.Retry()
        with self.assertRaises(RuntimeError):
            self.run_poll(project(active=None))
        self.clock.return_value += 1501
        self.run_poll(project(active=None))
        self.ai.assert_called_once()
        self.send.assert_not_called()

    def test_restart_after_uncompressed_checkpoint(self):
        store = self.store()
        store.path.write_bytes(store.cipher.encrypt(b'{"last":9700,"items":{},"cooldown":{}}'))
        self.run_poll(project())
        self.send.assert_called_once()

    def test_bad_key_fails_closed(self):
        from cryptography.fernet import InvalidToken
        other = bot.Store("different")
        other.path = self.store().path
        with self.assertRaises(InvalidToken):
            other.read()

    def test_kwork_fields(self):
        row = dict(id=42, category_id="41", isWantActive=True, name="Test", description="test",
                   date_create="2026-01-01 10:00:00", date_active="2026-01-01 11:00:00",
                   date_expire="2026-01-04 11:00:00", timeLeft="3 д.", priceLimit="1200.00",
                   user=dict(data=dict(wants_hired_percent="62")))
        page = dict(categoriesWithFavoritesList={"11": {"cats": [{"id": 41}]}},
                    wantsListData=dict(pagination=dict(data=[row, dict(row, id=43, category_id=99)])))
        parsed = bot.parse(bot.json.dumps(page))
        self.assertEqual(list(parsed), ["42"])
        self.assertEqual(parsed["42"]["active"], bot.timestamp(row["date_active"]))
        self.assertEqual(parsed["42"]["price"], 1200)
        self.assertEqual(parsed["42"]["hire"], 62)

class Interfaces(unittest.TestCase):
    @patch.dict(bot.os.environ, BOT_TOKEN="dummy", CHAT_ID="dummy", GEMINI_API_KEY="dummy")
    @patch("bot.requests.post")
    def test_api_round_trip(self, post):
        result = dict(id="1", score=8, can_do=True, reason="API", proposal="<test>&")
        response = Mock(status_code=200)
        response.json.side_effect = [
            {"candidates": [{"content": {"parts": [{"text": bot.json.dumps({"results": [result]})}]}}]},
            {"ok": True}]
        post.return_value = response
        p = project(active=None)
        assessed = bot.evaluate([p])
        bot.send(p, dict(found=10000, result=assessed["1"]))
        self.assertIn("gemini-3.5-flash-lite", post.call_args_list[0].args[0])
        payload = post.call_args.kwargs["json"]
        self.assertIn("публикация неизвестна", payload["text"])
        self.assertIn("<code>&lt;test&gt;&amp;</code>", payload["text"])
        self.assertIn("/projects/1/view", payload["reply_markup"]["inline_keyboard"][0][0]["url"])

    @patch("bot.requests.post")
    def test_telegram_retry_after(self, post):
        post.return_value = Mock(status_code=429, headers={})
        post.return_value.json.return_value = {"ok": False, "parameters": {"retry_after": 375}}
        with self.assertRaises(bot.Retry) as retry:
            bot.post("telegram", "test", {})
        self.assertEqual(retry.exception.delay, 375)
