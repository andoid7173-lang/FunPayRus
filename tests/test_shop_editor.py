import os
import unittest
from unittest.mock import Mock, patch
from pathlib import Path
from tempfile import TemporaryDirectory
from bot.shop import Shop
from bot.panel import Panel
from bot.orders import OrderStore
from bot.settings import Settings

try:
    from bot.shop_api import Web, html
except ImportError:
    Web = None


def click_data(result):
    return result[1]["inline_keyboard"][0][0]["callback_data"]


class OwnerSettings(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.settings = Settings(10, self.root / "settings.json")
        self.settings.add(20, "admin")
        self.store = OrderStore(self.root / "orders.db")
        self.cfg = {"seller": 123, "products": {}, "chat": True}
        self.shop = Shop(self.store, 10, Mock(), self.cfg)
        self.panel = Panel(10, self.settings, self.store, self.shop, Mock(), None)

    def click(self, key, uid=10, kind="private"):
        return self.panel.callback(
            {
                "data": key if key.startswith("ui:") else "ui:cfg:" + key,
                "from": {"id": uid},
                "message": {"chat": {"type": kind, "id": uid}},
            }
        )

    def confirm(self, result):
        data = click_data(result)
        self.assertTrue(data.startswith("ui:ok:"), result)
        out = self.click(data)
        self.assertIn("Сохранено", out[0])
        return out

    def send(self, text):
        return self.panel.message(
            {"from": {"id": 10}, "chat": {"type": "private", "id": 10}, "text": text}
        )

    def test_owner_only(self):
        for key in [
            "account",
            "scan",
            "time:120",
            "toggle:raise",
            "stop",
            "products",
            "question",
        ]:
            self.assertIn("🔒", self.click(key, 20)[0])
            self.assertIsNone(self.click(key, 10, "group"))
            self.assertIsNone(self.click(key, 30))
        t = click_data(self.click("time:120"))
        self.assertIn("🔒", self.click(t, 20)[0])
        self.assertNotIn("interval", self.shop.cfg)

    def test_manual_schedule_without_stock(self):
        self.click("manual")
        self.confirm(self.send("456 789"))
        self.confirm(self.click("time:120"))
        self.assertFalse(self.shop.cfg.get("raise"))
        self.confirm(self.click("toggle:raise"))
        restored = Shop(self.store, 10, Mock(), {"seller": 999, "products": {}})
        self.assertEqual(restored.cfg["seller"], 123)
        self.assertEqual(restored.cfg["interval"], 7200)
        restored.web = Mock()
        restored.web.raise_lot.return_value = 9000
        restored.scheduled(100)
        restored.scheduled(7500)
        restored.web.raise_lot.assert_called_once_with({"game": 456, "node": 789})
        self.assertEqual(restored.state("raise:456:789"), 9100)
        self.confirm(self.click("stop"))
        self.assertFalse(self.shop.cfg["raise"])
        self.assertFalse(self.shop.cfg["chat"])

    def test_invalid_time_and_cancel(self):
        self.click("minutes")
        self.assertIn("Проверь", self.send("59")[0])
        result = self.send("90")
        self.click("ui:auto")
        self.assertIn("устарело", self.click(click_data(result))[0])
        self.assertNotIn("interval", self.shop.cfg)

    def test_queued_work_not_rebound(self):
        self.shop.jobs.put((0, "/answer 12 sample"))
        result = self.click("time:120")
        self.assertIn("очереди", self.click(click_data(result))[0])
        self.assertNotIn("interval", self.shop.cfg)

    def test_faq_and_persistence(self):
        self.click("question")
        self.send("Привет")
        self.confirm(self.send("Добрый день!"))
        self.confirm(self.click("toggle:faq"))
        restored = Shop(self.store, 10, Mock(), {})
        self.assertTrue(restored.cfg["faq"])
        self.assertEqual(restored.cfg["answers"]["привет"], "Добрый день!")

    def test_product_and_modules(self):
        self.click("add")
        for value in (
            "abc",
            "https://funpay.com/lots/offer?id=4321",
            "99",
            "10",
            "Товар",
            "100 ₽",
            "товар",
            "90",
            "100",
            "50",
            "5",
        ):
            result = self.send(value)
        self.confirm(result)
        self.assertEqual(self.shop.products["ABC"]["lot"], 4321)
        self.assertIn("карточке", self.click("toggle:stock")[0])
        self.confirm(self.click("toggle:prices"))
        self.assertTrue(self.shop.cfg["prices"])
        self.assertFalse(self.shop.cfg.get("delivery"))

    @unittest.skipUnless(Web, "adapter")
    def test_account_recovery(self):
        self.shop.cfg.update(delivery=True, seller=555)
        with patch("bot.shop_api.Web") as client:
            client.return_value.seller = 123
            client.return_value.username = "Example"
            res = self.click("account")
            self.assertIn("Example", res[0])
            self.assertEqual(self.shop.cfg["seller"], 555)
            self.confirm(res)
            client.assert_called_once_with(None)
        self.assertFalse(self.shop.cfg["delivery"])
        self.assertTrue(self.shop.cfg["chat"])
        self.assertEqual(self.shop.cfg["seller"], 123)

    @unittest.skipUnless(Web, "adapter")
    def test_discovery_uses_authenticated_profile(self):
        home = html(
            """<body data-app-data='{"userId":123,"csrf-token":"token"}'><div class="user-link-name">Example</div>
        <div class="promo-game-item"><div class="game-title" data-id="456"></div>
        <a href="/lots/789/">Лоты</a></div></body>"""
        )
        profile = html(
            """<body data-app-data='{"userId":123,"csrf-token":"token"}'><div class="user-link-name">Example</div>
        <div class="offer-list-title-container"><h3><a href="/lots/789/">Game</a></h3></div></body>"""
        )
        with patch.dict(os.environ, FUNPAY_GOLDEN_KEY="X" * 32), patch.object(
            Web, "request", side_effect=[home, profile]
        ) as req:
            result = self.click("scan")
            self.assertNotIn("X" * 32, str(result))
            self.assertIn("Game", str(result))
            self.assertEqual(req.call_args.args[0], "users/123/")
            self.click(click_data(result))
            self.confirm(self.click("selected"))
            self.assertIn((456, 789), self.shop.sections())
            self.assertFalse(self.shop.cfg.get("raise"))

    @unittest.skipUnless(Web, "adapter")
    def test_first_configuration(self):
        self.shop.cfg = {}
        with patch("bot.shop_api.Web") as client:
            client.return_value.seller = 321
            client.return_value.username = "Example"
            self.confirm(self.click("account"))
        self.assertEqual(self.shop.cfg["seller"], 321)
        self.assertEqual(self.shop.products, {})

    def test_cooldown_schedule(self):
        self.click("manual")
        self.confirm(self.send("456 789"))
        self.confirm(self.click("time:180"))
        self.confirm(self.click("toggle:raise"))
        self.assertIn("После КД", str(self.click("interval")))
        self.assertIn("🔒", self.click("cooldown", 20)[0])
        self.assertIn("После КД", self.confirm(self.click("cooldown"))[0])
        shop = self.shop
        shop.web = Mock()
        shop.web.raise_lot.side_effect = [0, 3660]
        shop.scheduled(100)
        self.assertEqual(shop.state("raise:456:789"), 3700)
        shop.scheduled(3700)
        self.assertEqual(shop.state("raise:456:789"), 7360)
        self.assertIn("МСК", shop.notify.call_args.args[0])
        restored = Shop(self.store, 10, Mock(), {})
        restored.web = Mock()
        restored.web.raise_lot.return_value = 0
        restored.scheduled(7359)
        restored.web.raise_lot.assert_not_called()
        restored.scheduled(7360)
        self.assertEqual(restored.state("raise:456:789"), 14620)
        self.confirm(self.click("time:180"))
        self.assertFalse(shop.cfg["after_cooldown"])
        self.assertEqual(shop.state("raise:456:789"), 14620)

    def test_independent_lift_timers_and_timeout(self):
        self.cfg.update(
            after_cooldown=True,
            interval=10800,
            sections=[dict(game=1, node=2), dict(game=1, node=3)],
            **{"raise": True}
        )
        self.shop.web = Mock()
        self.shop.web.raise_lot.side_effect = [1260, TimeoutError(), 0]
        self.shop.scheduled(1000)
        self.assertEqual(self.shop.state("raise:1:2"), 2260)
        self.assertEqual(self.shop.state("raise:1:3"), 11800)
        self.shop.scheduled(2260)
        self.assertEqual(self.shop.state("raise:1:2"), 5860)
        self.assertEqual(self.shop.web.raise_lot.call_count, 3)
