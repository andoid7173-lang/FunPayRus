import unittest
from unittest.mock import Mock
from pathlib import Path
from tempfile import TemporaryDirectory
from bot.replies import preview, render, match_rule, valid_trigger
from bot.shop import Shop
from bot.orders import OrderStore, Order
from bot.panel import Panel
from bot.settings import Settings

try:
    from bot.shop_api import message_body, html, Web
except ImportError:
    Web = None


class Templates(unittest.TestCase):
    def setUp(self):
        self.data = dict(
            name="Buyer",
            peer=20,
            node=98,
            seller="Store",
            message="test",
            now=0,
            sales=[(20, Order("ABCD12", "paid", "Game", "Buyer", "500 ₽"))],
        )

    def test_syntax(self):
        self.assertEqual(
            render("(user) {user} [юзер] $username {seller} {time}", **self.data),
            "Buyer Buyer Buyer Buyer Store 03:00",
        )
        self.assertEqual(
            render("{order} · (товар) [цена] {order_url}", **self.data),
            "#ABCD12 · Game 500 ₽ https://funpay.com/orders/ABCD12/",
        )

    def test_nonrecursive(self):
        self.data["message"] = "{order} $username {secret}"
        self.assertEqual(render("{message}", **self.data), self.data["message"])
        self.assertRaises(ValueError, preview, "x" * 1501)

    def test_no_other_buyer(self):
        self.data["peer"] = 33
        for sales in (self.data["sales"], None, [], [(None, self.data["sales"][0][1])]):
            self.data["sales"] = sales
            answer = render("{order} {product}", **self.data)
            self.assertNotIn("Game", answer)
            self.assertNotIn("ABCD12", answer)

    def test_specific_order(self):
        self.data["sales"].append(
            (20, Order("XYZ123", "paid", "Item", "Buyer", "100 ₽"))
        )
        self.assertIn("несколько", render("{order}", **self.data))
        self.data["message"] = "!заказ #xyz123"
        self.assertEqual(render("{order}", **self.data), "#XYZ123")
        self.assertTrue(
            match_rule({"answers": {"!заказ | !order": "x"}}, self.data["message"])
        )

    def test_greeting_fallback_priority(self):
        cfg = {"answers": {"@any": "default", "@first": "intro", "тест": "special"}}
        self.assertEqual(match_rule(cfg, "тест", True)[1], "special")
        self.assertEqual(match_rule(cfg, "вопрос", True)[1], "intro")
        self.assertEqual(match_rule(cfg, "вопрос")[1], "default")

    def test_matching(self):
        cfg = {
            "answers": {
                "@first": "intro",
                "*ключ": "short",
                "*нужен ключ": "long",
                "нужен ключ | ключик": "exact",
            }
        }
        self.assertEqual(match_rule(cfg, "КЛЮЧИК!", True)[1], "exact")
        self.assertEqual(match_rule(cfg, "мне нужен ключ!")[1], "long")
        self.assertIsNone(match_rule(cfg, "включить"))
        self.assertEqual(match_rule(cfg, "включить", True)[1], "intro")
        cfg["faq_disabled"] = ["@first"]
        self.assertIsNone(match_rule(cfg, "включить", True))
        self.assertFalse(valid_trigger("*"))
        self.assertFalse(valid_trigger("x||y"))


class Rules(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.store = OrderStore(root / "orders.db")
        self.cfg = {
            "seller": 100,
            "chat": True,
            "faq": True,
            "products": {},
            "answers": {
                "тест | test": "Привет, (user)!",
                "*где товар": "Проверю, {user}.",
            },
        }
        self.shop = Shop(self.store, 10, Mock(), self.cfg)
        self.panel = Panel(
            10, Settings(10, root / "settings"), self.store, self.shop, Mock(), None
        )
        self.web = Mock()
        self.web.chats.return_value = [(33, "Buyer")]
        self.web.username = "Store"
        self.web.page.side_effect = TimeoutError()
        self.messages = [
            dict(id=10, author=20, html='<div class="chat-msg-text">ТЕСТ</div>')
        ]
        self.web.history.return_value = 20, self.messages

    def click(self, key):
        return self.panel.callback(
            {
                "from": {"id": 10},
                "message": {"chat": {"type": "private", "id": 10}},
                "data": key if key.startswith("ui:") else "ui:cfg:" + key,
            }
        )

    def send(self, text):
        return self.panel.message(
            {"from": {"id": 10}, "chat": {"type": "private", "id": 10}, "text": text}
        )

    def confirm(self, r):
        return self.click(r[1]["inline_keyboard"][0][0]["callback_data"])

    def test_editor(self):
        self.assertIn("Переменные", str(self.click("faq")))
        result = self.click("sample:1")
        self.assertIn("DEMO1234", result[0])
        self.assertIn("Сохранено", self.confirm(result)[0])
        self.click("simulate")
        result = self.send("!заказ")
        self.assertIn("Player", result[0])
        self.assertIn("Без найденного заказа", result[0])
        self.assertFalse(self.shop.notify.called)
        self.confirm(self.click("cool:30"))
        self.assertEqual(Shop(self.store, 10, Mock(), {}).cfg["faq_delay"], 30)

    def test_muting(self):
        listing = self.click("faq")
        key = next(
            b["callback_data"]
            for row in listing[1]["inline_keyboard"]
            for b in row
            if "тест" in b["text"]
        )
        result = self.click(key)
        mute = next(
            b["callback_data"]
            for row in result[1]["inline_keyboard"]
            for b in row
            if b["text"] == "Пауза"
        )
        self.confirm(self.click(mute))
        self.assertIsNone(match_rule(Shop(self.store, 10, Mock(), {}).cfg, "тест"))

    @unittest.skipUnless(Web, "adapter")
    def test_telegram_and_auto(self):
        self.shop.chats(1000, self.web)
        msg = self.shop.notify.call_args.args[0]
        self.assertIn("ТЕСТ", msg)
        self.assertNotIn("вложение", msg.lower())
        self.web.send.assert_called_once_with(33, "Привет, Buyer!")
        self.messages.append(dict(id=11, author=20, text="тест"))
        self.shop.chats(1020, self.web)
        self.assertEqual(self.web.send.call_count, 1)
        self.messages.append(dict(id=12, author=20, text="Где товар?"))
        self.shop.chats(1040, self.web)
        self.web.send.assert_called_with(33, "Проверю, Buyer.")
        self.assertEqual(self.shop.chat_delay, 5)

    @unittest.skipUnless(Web, "adapter")
    def test_media_and_unrecognized(self):
        self.messages[0]["html"] = '<a class="chat-img-link">test</a>'
        self.shop.chats(1000, self.web)
        self.assertIn("Вложение", self.shop.notify.call_args.args[0])
        self.messages.append(dict(id=12, author=20, html="<div>???</div>"))
        self.web.previews = {33: "тест"}
        self.shop.chats(1020, self.web)
        self.assertIn("Из списка чатов · тест", self.shop.notify.call_args.args[0])
        self.web.send.assert_not_called()

    @unittest.skipUnless(Web, "adapter")
    def test_telegram_retry(self):
        self.shop.notify.side_effect = [TimeoutError(), None]
        self.assertRaises(ValueError, self.shop.chats, 1000, self.web)
        self.messages.append(dict(id=11, author=100, text="Привет, Buyer!"))
        self.web.chats.return_value = []
        self.shop.chats(1010, self.web)
        self.assertIn("ТЕСТ", self.shop.notify.call_args.args[0])
        self.web.send.assert_called_once()

    @unittest.skipUnless(Web, "adapter")
    def test_receipt_html(self):
        raw = '<div class="chat-msg-body"><span class="chat-msg-date">12:00</span><div class="chat-msg-text">А<br>Б &amp; В</div></div>'
        self.assertEqual(message_body({"html": raw}), ("А\nБ & В", False))
        web = Web.__new__(Web)
        web.seller = 123
        self.assertTrue(web._matches([dict(author=123, id=7, html=raw)], 6, "А\nБ & В"))

    @unittest.skipUnless(Web, "adapter")
    def test_identity_verification(self):
        data = dict(
            name="Buyer",
            peer=20,
            node=33,
            seller="Store",
            message="test",
            now=0,
            sales=[(None, Order("SAME12", "paid", "Game", "Buyer", "500 ₽"))],
            web=self.web,
        )
        self.web.page.side_effect = None
        for uid in (30, 20):
            self.web.page.return_value = html(
                f'<div class="chat-header"><div class="media-user-name"><a href="/users/{uid}/">Buyer</a></div></div>'
            )
            self.assertEqual("SAME12" in render("{order}", **data), uid == 20)

    def test_buyer_settings(self):
        self.assertIn("Меню покупателя", str(self.click("faq")))
        self.assertIn("Выбери чат заново", self.click("audience:123")[0])
        self.click("copy:welcome")
        self.assertIn("без переменных", self.send("{order}")[0])
        self.confirm(self.send("Здравствуйте, {user}"))
        self.confirm(self.click("audience:-1"))
        self.assertIn("Здравствуйте, Player", self.click("buyer")[0])
        self.confirm(self.click("alerts"))
        saved = Shop(self.store, 10, Mock(), {}).cfg
        self.assertEqual(saved["buyer_menu"], -1)
        self.assertTrue(saved["calls_only"])
        self.assertIn("!продавец", self.click("buyer")[0])
        self.click("simulate")
        self.assertIn("вызов принят", self.send("!продавец")[0])
        self.confirm(self.click("audience:0"))
        self.assertFalse(self.shop.cfg["buyer_menu"])
        self.assertFalse(self.shop.cfg["calls_only"])
        self.assertTrue(self.shop.cfg["faq"])
        self.web.send.assert_not_called()

    def incoming(self, text, now):
        self.messages.append(dict(id=self.messages[-1]["id"] + 1, author=20, text=text))
        self.shop.chats(now, self.web)

    @unittest.skipUnless(Web, "adapter")
    def test_existing_chat_test_only(self):
        self.shop.chats(1000, self.web)
        self.assertIn("Buyer", str(self.click("testchat")))
        self.confirm(self.click("audience:33"))
        self.incoming("проверка", 1001)
        self.assertIn("!продавец", self.web.send.call_args.args[1])
        self.assertIn("проверка", self.shop.notify.call_args.args[0])
        self.incoming("ещё", 1003)
        self.assertEqual(self.web.send.call_count, 2)
        self.incoming("ещё", 1011)
        self.assertEqual(self.web.send.call_count, 3)
        self.web.chats.return_value = [(34, "Other")]
        self.incoming("обычный текст", 1020)
        self.assertEqual(self.web.send.call_count, 3)
        self.incoming("test", 1030)
        self.web.send.assert_called_with(34, "Привет, Other!")

    @unittest.skipUnless(Web, "adapter")
    def test_handover_quiet(self):
        self.shop.cfg.update(buyer_menu=-1, calls_only=True)
        self.shop.chats(1000, self.web)
        self.assertIn("!заказ", self.web.send.call_args.args[1])
        self.incoming("!помощь", 1001)
        self.incoming("!заказ", 1002)
        self.assertIn("номер заказа", self.web.send.call_args.args[1])
        self.shop.notify.assert_not_called()
        self.incoming("!продавец", 1003)
        self.assertEqual(self.web.send.call_count, 4)
        self.assertIn("вызов принят", self.web.send.call_args.args[1])
        details, kb = self.shop.notify.call_args.args
        self.assertIn("Вызов продавца", details)
        self.assertIn("ui:reply:33", str(kb))
        self.incoming("test", 1030)
        self.assertEqual(self.shop.notify.call_count, 2)
        self.assertEqual(self.web.send.call_count, 4)
        self.incoming("test", 1904)
        self.web.send.assert_called_with(33, "Привет, Buyer!")
        self.assertEqual(self.shop.notify.call_count, 2)

    @unittest.skipUnless(Web, "adapter")
    def test_call_retry(self):
        self.shop.cfg.update(buyer_menu=-1, calls_only=True)
        self.messages.clear()
        self.messages.append(dict(id=30, author=20, text="!продавец"))
        self.shop.notify.side_effect = [TimeoutError(), None]
        self.assertRaises(ValueError, self.shop.chats, 1000, self.web)
        self.shop.chats(1005, self.web)
        self.web.send.assert_called_once()
        self.assertEqual(self.shop.notify.call_count, 2)
        self.assertIn("Вызов продавца", self.shop.notify.call_args.args[0])

    @unittest.skipUnless(Web, "adapter")
    def test_old_chat_and_disabled(self):
        self.shop.cfg.update(buyer_menu=-1, calls_only=True)
        self.messages.insert(0, dict(id=9, author=100, text="Здравствуйте"))
        self.shop.chats(1000, self.web)
        self.web.send.assert_called_with(33, "Привет, Buyer!")
        self.shop.cfg["faq"] = False
        self.incoming("!продавец", 1040)
        self.web.send.assert_called_once()
        self.shop.notify.assert_called_once()
        self.assertNotIn("Вызов продавца", self.shop.notify.call_args.args[0])
