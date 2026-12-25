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
                                                        CHAT_ID="test", BOT_TOKEN="test")))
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
