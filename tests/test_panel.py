import json
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from bot.commands import menu, callback_for
from bot.inbox import card, sales_page
from bot.orders import OrderStore, Order
from bot.panel import Panel
from bot.settings import Settings
from bot.shop import Shop

try:
    from bot.shop_api import html
except ImportError:
    html = None


def buttons(result):
    return [b for row in result[1]["inline_keyboard"] for b in row]


class PanelTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.settings = Settings(10, base / "settings.json")
        self.settings.add(20, "admin")
        self.orders = OrderStore(base / "orders.db")
        self.cfg = json.loads(
            (Path(__file__).resolve().parents[1] / "shop.example.json").read_text()
        )
        self.cfg.update(chat=True, prices=True, delivery=True)
        self.shop = Shop(self.orders, 10, Mock(), self.cfg)
        self.shop.web = Mock()
        self.panel = Panel(
            10,
            self.settings,
            self.orders,
            self.shop,
            Mock(),
            datetime.now(timezone.utc),
        )

    def event(self, data, uid=10, kind="private"):
        return dict(
            data=data,
            message={"chat": {"type": kind, "id": uid}},
            **{"from": {"id": uid}}
        )

    def click(self, data, uid=10):
        event = self.event(data, uid)
        return self.panel.callback(event) or callback_for(
            event,
            10,
            self.panel.plugins,
            self.panel.started,
            settings=self.settings,
            orders=self.orders,
        )

    def send(self, text):
        return self.panel.message(
            {"from": {"id": 10}, "chat": {"id": 10, "type": "private"}, "text": text}
        )

    def test_home(self):
        home = self.click("m:home")
        self.assertEqual(len(buttons(home)), 6)
        self.assertNotIn("/status", home[0])
        for b in buttons(home):
            self.assertTrue(self.click(b["callback_data"])[0])
        self.assertNotIn("ui:chats", str(menu("admin")))

    def test_restricted(self):
        self.assertIsNone(self.panel.callback(self.event("ui:chats", kind="group")))
        self.assertIn("🔒", self.click("ui:finance", 20)[0])
        self.assertIn("🔒", self.click("ui:reply:1", 20)[0])
        self.assertTrue(self.shop.jobs.empty())

    def test_reply_requires_confirmation(self):
        self.shop.state("peer:42", 777)
        self.click("ui:reply:42")
        response = self.send("Да, есть!")
        self.assertTrue(self.shop.jobs.empty())
        token = buttons(response)[0]["callback_data"]
        self.click(token)
        self.click(token)
        self.assertEqual(self.shop.jobs.qsize(), 1)
        self.assertEqual(self.shop.jobs.get()[1], "/answer 42 Да, есть!")

    def test_cancel_and_expiry(self):
        self.click("ui:expense")
        token = buttons(self.send("A1 250"))[0]["callback_data"]
        self.click("m:home")
        self.assertIn("устарело", self.click(token)[0])
        self.click("ui:expense")
        with patch("bot.panel.time.monotonic", return_value=time.monotonic() + 500):
            self.assertIn("отменён", self.send("A1 250")[0])
        self.assertNotIn("250", self.click("ui:finance")[0])

    def test_idempotent_toggle(self):
        self.click("ui:off")
        self.assertFalse(Shop(self.orders, 10, Mock(), {}).cfg["chat"])
        self.click(buttons(self.click("ui:on"))[0]["callback_data"])
        self.assertTrue(Shop(self.orders, 10, Mock(), {}).cfg["chat"])

    def test_module_pause(self):
        self.click("ui:pause:prices")
        self.assertFalse(self.shop.cfg["prices"])
        self.click(buttons(self.click("ui:resume:prices"))[0]["callback_data"])
        self.assertTrue(self.shop.cfg["prices"])
        self.click("ui:resume:raise")
        self.assertFalse(self.shop.cfg["raise"])

    def test_stock_picker(self):
        self.orders.record([Order("TEST1", "paid", "game", "buyer")])
        self.shop.stock.add("GAMEKEY", "secret")
        result = self.click("ui:deliver:TEST1")
        self.assertNotIn("secret", str(result))
        confirm = self.click(buttons(result)[0]["callback_data"])
        self.assertTrue(self.shop.jobs.empty())
        self.click(buttons(confirm)[0]["callback_data"])
        self.assertEqual(self.shop.jobs.get_nowait()[1], "/verify TEST1 GAMEKEY")

    def test_paid_and_ambiguous(self):
        sales = [
            (12, Order("PAID1", "paid", "game", "buyer", "500 ₽")),
            (None, Order("PAID2", "paid", "pack", "buyer", "100 ₽")),
            (99, Order("OTHER", "paid", "wrong", "buyer", "1 ₽")),
        ]
        result = card(42, 12, "buyer", "hello", sales)
        self.assertIn("Оплачен", result[0])
        self.assertNotIn("OTHER", str(result))
        self.assertIn("500 ₽", result[0])
        self.assertIn("Совпадение по нику", result[0])
        urls = [b.get("url") for b in buttons(result)]
        self.assertIn("https://funpay.com/orders/PAID2/", urls)
        self.assertIn("https://funpay.com/chat/?node=42", urls)
        self.assertIn("https://funpay.com/users/12/", urls)

    def test_unavailable_and_question(self):
        self.assertIn("неизвестен", card(42, 12, "buyer", "test", None)[0])
        result = card(
            42, 12, "buyer", "я оплатил #FAKE", [(42, Order("OTHER", "paid"))]
        )
        self.assertIn("не найден", result[0])
        self.assertNotIn("orders/FAKE", str(result[1]))
        self.assertNotIn("OTHER", str(result))
        refunded = card(42, 12, "buyer", "test", [(12, Order("TEST1", "refunded"))])
        self.assertIn("Возврат", refunded[0])
        self.assertNotIn("🟢", refunded[0])

    @unittest.skipUnless(html, "Optional adapter")
    def test_incoming_retry(self):
        web = self.shop.web
        web.chats.side_effect = [[(42, "buyer")], [], [(42, "buyer")]]
        web.history.return_value = 12, [
            {"id": 7, "author": 12, "html": '<div class="message-text">hello</div>'}
        ]
        web.page.return_value = html(
            '<a class="tc-item info"><span class="tc-order">#ABCD</span><div class="media-user-name">buyer</div><div class="tc-price">123 ₽</div></a>'
        )
        self.shop.notify.side_effect = [TimeoutError(), None]
        self.assertRaises(ValueError, self.shop.chats, 1000)
        self.shop.chats(1010)
        self.shop.chats(1020)
        self.assertEqual(self.shop.notify.call_count, 2)
        text, markup = self.shop.notify.call_args.args
        self.assertIn("#ABCD", text)
        self.assertIn("ui:reply:42", str(markup))
        self.assertIn(
            "buyer", self.click("ui:chats")[1]["inline_keyboard"][1][0]["text"]
        )
