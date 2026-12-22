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
            **{"from": {"id": uid}},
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

    def test_paid_contact_alert(self):
        from bot.__main__ import flush_deliveries

        api = Mock()
        self.orders.record([])
        for uid in (10, 20):
            self.settings.toggle_order_alert(uid)
        self.orders.record(
            [Order("ORDER1", "paid", "game", "buyer")], recipients=[10, 20]
        )
        self.assertEqual(flush_deliveries(self.orders, self.settings, api), 2)
        for call in api.send.call_args_list:
            self.assertEqual(
                "ui:contact:ORDER1" in str(call.args[2]), call.args[0] == 10
            )
        self.assertIn("ui:contact:ORDER1", str(self.click("ui:order:ORDER1")))
        self.assertIn("🔒", self.click("ui:contact:ORDER1", 20)[0])
        self.assertIsNone(
            self.panel.callback(self.event("ui:contact:ORDER1", kind="group"))
        )

    def draft_job(self):
        self.orders.record([Order("ORDER1", "paid", "game", "buyer")])
        self.assertIn("buyer", self.click("ui:contact:ORDER1")[0])
        confirm = self.send("Привет!\nСпасибо за заказ.")
        self.assertIn("buyer", confirm[0])
        self.assertTrue(self.shop.jobs.empty())
        data = buttons(confirm)[0]["callback_data"]
        self.click(data)
        self.click(data)
        self.assertEqual(self.shop.jobs.qsize(), 1)
        return self.shop.jobs.get_nowait()

    @unittest.skipUnless(html, "Optional adapter")
    def test_paid_first_message(self):
        from bot.shop_api import Web

        self.cfg["chat"] = False
        web = self.shop.web = Web.__new__(Web)
        web.seller = self.cfg["seller"]
        web.page = Mock(return_value=html("""
        <ul class="logged"><li class="active"><a>Продажи</a></li></ul>
        <h1>Заказ #ORDER1 <span class="text-info">Оплачен</span></h1>
        <div class="chat-header"><div class="media-user-name"><a href="/users/12/">buyer</a></div></div>
        <div class="chat" data-id="15"></div>"""))
        web.history = Mock(return_value=(12, []))
        web.runner = Mock(
            return_value={
                "objects": [
                    {
                        "type": "chat_node",
                        "id": 15,
                        "data": {
                            "messages": [
                                dict(
                                    id=11,
                                    author=web.seller,
                                    text="Привет!\nСпасибо за заказ.",
                                )
                            ]
                        },
                    }
                ]
            }
        )
        self.shop.execute(self.draft_job())
        web.runner.assert_called_once()
        self.assertIn("отправлено", self.shop.notify.call_args.args[0])
        self.assertEqual(self.shop.state("peer:15"), 12)
        self.assertIsNone(self.shop.stock.reservation("ORDER1"))
        web.history.return_value = (99, [])
        self.shop.execute(self.draft_job())
        web.runner.assert_called_once()

    @unittest.skipUnless(html, "Optional adapter")
    def test_refund_during_draft(self):
        job = self.draft_job()
        self.orders.record([Order("ORDER1", "refunded", "game", "buyer")])
        self.shop.web.seller = self.cfg["seller"]
        self.shop.execute(job)
        self.shop.web.send.assert_not_called()
        self.assertNotIn("ui:contact:", str(self.click("ui:order:ORDER1")))
        self.assertIn("Обнови продажи", self.click("ui:contact:ORDER1")[0])

    def test_home(self):
        home = self.click("m:home")
        self.assertEqual(
            [b["callback_data"] for b in buttons(home)],
            ["ui:chats", "m:orders", "ui:store", "m:settings"],
        )
        self.assertIn("ui:finance", str(self.click("ui:store")))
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
        self.assertNotIn("https://funpay.com/users/12/", urls)
        self.assertIn("ui:reply:42", str(result[1]))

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

    def test_compact_chat_flow(self):
        self.shop.state("peer:42", 777)
        with self.shop.stock.connect() as db:
            db.execute("INSERT INTO shop_chats VALUES(42,777,'Buyer',10)")
        prompt = self.click("ui:reply:42")
        self.assertIn("Buyer", prompt[0])
        self.assertEqual([b["text"] for b in buttons(prompt)], ["Отмена"])
        confirm = self.send("test1")
        self.assertEqual([b["text"] for b in buttons(confirm)], ["Отправить", "Отмена"])
        queued = self.click(buttons(confirm)[0]["callback_data"])
        self.assertEqual(buttons(queued), [])
        for name in ("m:ping", "m:demo", "m:testalert"):
            self.assertNotIn(name, str(self.click("m:settings")))
        self.assertNotIn("Обновить", str(self.click("ui:chats")))

    @unittest.skipUnless(html, "Optional adapter")
    def test_unconfirmed_reply_has_link(self):
        from bot.shop_api import UnconfirmedSend

        self.shop.state("peer:42", 777)
        self.shop.web.history.return_value = (777, [])
        self.shop.web.send.side_effect = UnconfirmedSend()
        self.shop.execute((time.time(), "/answer 42 test1"))
        msg, markup = self.shop.notify.call_args.args
        self.assertIn("Не удалось подтвердить", msg)
        self.assertNotIn("/answer", msg)
        self.assertIn("chat/?node=42", str(markup))
        self.shop.web.send.assert_called_once()

    @unittest.skipUnless(html, "Optional adapter")
    def test_mismatch_blocks_reply(self):
        self.shop.state("peer:42", 777)
        self.shop.web.history.return_value = (888, [])
        self.shop.execute((time.time(), "/answer 42 test2"))
        self.shop.web.send.assert_not_called()


@unittest.skipUnless(html, "Optional adapter")
class DeliveryReceiptTests(unittest.TestCase):
    def setUp(self):
        from bot.shop_api import Web, UnconfirmedSend

        self.unknown = UnconfirmedSend
        self.web = Web.__new__(Web)
        self.web.seller = 123
        self.web.runner = Mock(return_value={"response": {}, "objects": []})
        self.web.history = Mock()
        sleeper = patch("bot.shop_api.time.sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)

    def msg(self, mid, author=123, body="test1"):
        return dict(
            id=mid, author=author, html=f'<div class="message-text">{body}</div>'
        )

    def test_missing_ack_then_new_reply(self):
        self.web.history.side_effect = [
            (77, [self.msg(6)]),
            (77, [self.msg(6)]),
            (77, [self.msg(6), self.msg(8)]),
        ]
        self.web.send(42, "test1")
        self.web.runner.assert_called_once()

    def test_duplicate_or_buyer_text_not_proof(self):
        self.web.history.side_effect = [(77, [self.msg(6)])] + [
            (77, [self.msg(6), self.msg(7, 77)])
        ] * 2
        with self.assertRaises(self.unknown):
            self.web.send(42, "test1")
        self.web.runner.assert_called_once()

    def test_timeout_after_write(self):
        import requests

        self.web.runner.side_effect = requests.Timeout()
        self.web.history.side_effect = [(77, []), (77, [self.msg(7)])]
        self.web.send(42, "test1")
        self.web.runner.assert_called_once()

    def test_direct_ack_with_line_break(self):
        self.web.history.return_value = 77, []
        self.web.runner.return_value = {
            "objects": [
                {
                    "type": "chat_node",
                    "id": "42",
                    "data": {"messages": [self.msg(9, body="a<br>b")]},
                }
            ]
        }
        self.web.send(42, "a\nb")
        self.web.history.assert_called_once()

    def test_changed_peer(self):
        self.web.history.side_effect = [(77, []), (99, [self.msg(7)])]
        with self.assertRaises(self.unknown):
            self.web.send(42, "test1")
        self.web.runner.assert_called_once()
