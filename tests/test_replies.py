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
        self.confirm(self.click("alertset:calls"))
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
        self.confirm(self.click("alertset:all"))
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

    def test_command_editor(self):
        self.confirm(self.click("audience:-1"))
        self.assertIn("!график", str(self.click("cmds")))
        self.click("newcmd")
        self.assertIn("занято", self.send("!заказ")[0])
        self.assertIn("описание", self.send("!оплата")[0])
        self.send("Как оплатить")
        self.confirm(self.send("Привет, {user}! Оплата на FunPay."))
        self.click("simulate")
        self.assertIn("Привет, Player!", self.send("!ОПЛАТА")[0])
        self.click("renamecmd:оплата")
        self.confirm(self.send("Оплата товара"))
        self.assertIn("!оплата — Оплата товара", self.click("buyer")[0])
        self.click("replycmd:оплата")
        self.confirm(self.send("Новый ответ"))
        self.assertEqual(
            Shop(self.store, 10, Mock(), {}).cfg["commands"]["оплата"][1], "Новый ответ"
        )
        self.confirm(self.click("hidecmd:оплата"))
        self.assertNotIn("!оплата", self.click("buyer")[0])
        self.click("simulate")
        self.assertIn("не найдена", self.send("!оплата")[0])
        self.confirm(self.click("delcmd:оплата"))
        self.assertNotIn("оплата", self.shop.cfg["commands"])

    def test_night_schedule(self):
        from bot.replies import seller_status, menu_text

        self.click("hours")
        self.assertIn("разные", self.send("25-25")[0])
        self.confirm(self.send("23-9"))
        self.click("copy:night")
        self.confirm(self.send("Доброй ночи, {user}"))
        cfg = Shop(self.store, 10, Mock(), {}).cfg
        self.assertIn("Доброй ночи", menu_text(cfg, "welcome", 20 * 3600))
        self.assertIn("Ночной режим", seller_status(cfg, 0))
        self.assertIn("Дневной режим", seller_status(cfg, 6 * 3600))
        self.assertNotIn("Доброй ночи", menu_text(cfg, "welcome", 6 * 3600))
        self.confirm(self.click("presence_set:away"))
        self.assertIn("Отошёл", seller_status(self.shop.cfg, 0))

    @unittest.skipUnless(Web, "adapter")
    def test_pasted_menu_smart(self):
        self.shop.cfg.update(
            buyer_menu=33,
            menu_welcome="Навигация !товары !цены !заказ !график !продавец",
        )
        self.click("replycmd:график")
        self.confirm(self.send("Работаю с 10 до 18 МСК"))
        self.shop.chats(1000, self.web)
        msg = self.web.send.call_args.args[1]
        for name in (
            "заказ",
            "продавец",
            "график",
            "цены",
            "скидка",
            "товары",
            "гарантия",
            "инструкция",
        ):
            self.assertEqual(msg.count("!" + name), 1)
        self.incoming("!график", 1001)
        answer = self.web.send.call_args.args[1]
        self.assertIn("с 10 до 18", answer)
        self.assertNotIn("!помощь", answer)
        self.shop.notify.assert_not_called()
        self.web.send.side_effect = TimeoutError()
        self.incoming("!цены", 1002)
        self.assertIn("не подтверждена", self.shop.notify.call_args.args[0])

    @unittest.skipUnless(Web, "adapter")
    def test_smart_unanswered(self):
        self.shop.cfg.update(buyer_menu=-1)
        self.messages[0] = dict(id=10, author=20, text="Мне не пришёл товар")
        self.shop.chats(1000, self.web)
        self.assertIn("не пришёл", self.shop.notify.call_args.args[0])
        self.assertNotIn("🤖", self.shop.notify.call_args.args[0])
        self.incoming("!цены", 1001)
        self.shop.notify.assert_called_once()
        self.incoming("Другое сообщение", 1002)
        self.assertEqual(self.shop.notify.call_count, 2)

    @unittest.skipUnless(Web, "adapter")
    def test_call_reminder(self):
        self.confirm(self.click("audience:-1"))
        self.confirm(self.click("remind:5"))
        self.messages[0] = dict(id=10, author=20, text="!продавец")
        self.web.send.return_value = 11
        self.shop.chats(1000, self.web)
        self.messages.append(dict(id=11, author=100, text="Вызов принят"))
        self.web.chats.return_value = []
        self.shop.chats(1299, self.web)
        self.shop.notify.assert_called_once()
        self.shop = Shop(self.store, 10, self.shop.notify, {})
        self.shop.chats(1300, self.web)
        self.shop.chats(1310, self.web)
        self.assertEqual(self.shop.notify.call_count, 2)
        self.assertIn("⏰", self.shop.notify.call_args.args[0])
        self.assertIn("ui:reply:33", str(self.shop.notify.call_args))

    @unittest.skipUnless(Web, "adapter")
    def test_call_answered_on_site(self):
        self.shop.cfg.update(buyer_menu=-1, reminder=5)
        self.messages[0] = dict(id=10, author=20, text="!продавец")
        self.web.send.return_value = 11
        self.shop.chats(1000, self.web)
        self.messages.append(dict(id=12, author=100, text="Помогу"))
        self.web.chats.return_value = []
        self.shop.chats(1300, self.web)
        self.shop.notify.assert_called_once()

    def test_no_double_order_prefix(self):
        self.assertEqual(preview("#{order}"), "#DEMO1234")

    def test_business_hours(self):
        from bot.replies import seller_status, menu_text, buyer_rule, is_night

        self.confirm(self.click("audience:-1"))
        self.assertIn("Часы работы", str(self.click("presence")))
        self.click("work")
        for value in ("24:01-08:00", "10:00-10:00", "10:70-12:30"):
            self.assertIn("разное", self.send(value)[0])
        self.confirm(self.send("10:30–22:00"))
        cfg = Shop(self.store, 10, Mock(), {}).cfg
        self.assertTrue(is_night(cfg, 7 * 3600 + 29 * 60))
        self.assertFalse(is_night(cfg, 7 * 3600 + 30 * 60))
        self.assertTrue(is_night(cfg, 19 * 3600))
        for command in ("!статус", "!график", "!помощь", "!продавец"):
            self.assertIn("10:30–22:00 МСК", buyer_rule(cfg, 33, command, False, 0)[1])
        self.click("work")
        self.confirm(self.send("18:00-02:00"))
        self.assertFalse(is_night(self.shop.cfg, 21 * 3600))
        self.assertTrue(is_night(self.shop.cfg, 23 * 3600))
        self.confirm(self.click("presence_set:away"))
        self.assertIn("18:00–02:00", seller_status(self.shop.cfg))
        self.confirm(self.click("clearwork"))
        self.assertNotIn("18:00", menu_text(self.shop.cfg, "welcome"))

    def test_short_schedule_and_modes(self):
        from bot.replies import seller_status, is_night, buyer_rule

        for hours, closing in (("15–24", 0), ("15-00", 0), ("15-12", 720)):
            self.click("work")
            self.confirm(self.send(hours))
            self.assertEqual(self.shop.cfg["work_hours"], [900, closing])
            self.assertFalse(is_night(self.shop.cfg, 12 * 3600))
            self.assertTrue(is_night(self.shop.cfg, ((closing - 180) % 1440) * 60))
        self.click("work")
        for value in ("0–24", "15–24:01", "24–12"):
            self.assertIn("разное", self.send(value)[0])
        self.confirm(self.click("audience:-1"))
        self.confirm(self.click("busy:30"))
        cfg = Shop(self.store, 10, Mock(), {}).cfg
        until = cfg["busy_until"]
        self.assertIn("Занят до", buyer_rule(cfg, 33, "!график", False, until - 1)[1])
        self.assertEqual(
            seller_status(cfg, until), seller_status(dict(cfg, busy_until=0), until)
        )
        self.confirm(self.click("presence_set:vacation"))
        self.assertIn("отпуске", buyer_rule(self.shop.cfg, 33, "Hello", True)[1])
        self.shop.sections = Mock()
        self.shop.scheduled(100)
        self.shop.sections.assert_not_called()
        self.confirm(self.click("presence_set:auto"))
        self.assertIn("15:00–12:00", seller_status(self.shop.cfg))

    def topics(self):
        from bot.dialogs import Dialogs

        self.shop.can_connect = True
        api = Mock()
        self.shop.dialogs = Dialogs(self.shop, api, 99)
        self.shop.state("peer:33", 20)
        api.call.side_effect = [
            {},
            True,
            {"message_thread_id": 80},
            {"message_thread_id": 81},
        ]
        self.confirm(self.click("ui:topics"))
        self.assertTrue(self.shop.dialogs.enabled)
        self.assertEqual(api.call.call_args_list[1].args[0], "setMySettings")
        return api

    def test_topic_restart_and_fallback(self):
        from bot.dialogs import Dialogs
        from bot.telegram_api import TelegramError

        api = self.topics()
        self.shop.chat_notice(33, "hello")
        api.send.assert_called_once_with(10, "hello", None, thread=80)
        dialogs = Dialogs(self.shop, api, 99)
        self.assertEqual(dialogs.topic(33), 80)
        self.assertEqual(dialogs.node_for(80), 33)
        self.assertIsNone(Dialogs(self.shop, api, 100).node_for(80))
        api.send.side_effect = TelegramError("Telegram API HTTP 400")
        dialogs.send(33, "buyer", None)
        self.assertIn("buyer", self.shop.notify.call_args.args[0])
        self.assertEqual(dialogs.topic(33), 81)
        self.shop.state("peer:33", 44)
        self.assertIsNone(dialogs.node_for(81))
        self.confirm(self.click("ui:topics"))
        self.assertFalse(dialogs.enabled)

    def test_isolated_drafts(self):
        self.topics()
        self.shop.state("peer:34", 21)
        self.shop.dialogs.topic(33)
        self.shop.dialogs.topic(34)

        def msg(thread):
            return {
                "from": {"id": 10},
                "chat": {"id": 10, "type": "private"},
                "message_thread_id": thread,
                "text": "Hi",
            }

        def approve(thread, token):
            return self.panel.callback(
                {"from": {"id": 10}, "message": msg(thread), "data": token}
            )

        tokens = [
            self.panel.message(msg(t))[1]["inline_keyboard"][0][0]["callback_data"]
            for t in (80, 81)
        ]
        self.assertIn("устарело", approve(81, tokens[0])[0])
        self.assertTrue(self.shop.jobs.empty())
        approve(80, tokens[0])
        self.assertEqual(self.shop.jobs.get_nowait()[1], "/answer 33 Hi")
        self.shop.state("peer:34", 88)
        approve(81, tokens[1])
        self.assertTrue(self.shop.jobs.empty())

    @unittest.skipUnless(Web, "adapter")
    def test_private_history(self):
        from unittest.mock import patch

        api = self.topics()
        messages = [
            {"author": 20 if i % 2 else 100, "text": f"Question {i}!"}
            for i in range(32)
        ]
        with patch("bot.shop_api.Web") as web:
            web.return_value.history.return_value = (20, messages)
            self.click("ui:history:33")
            page = api.send.call_args.args[1]
            self.assertIn("Покупатель\n│ Question 31!", page)
            self.assertLess(
                page.index("Вы\n│ Question 30!"), page.index("Question 31!")
            )
            self.assertNotIn("Question 21!", page)
            self.confirm(self.click("ui:topics"))
            page = self.click("ui:pagechat:33:2")[0]
            self.assertIn("Question 2!", page)
            self.assertNotIn("Question 1!", page)
            web.return_value.history.return_value = (22, messages)
            self.assertIn("Не удалось", self.click("ui:history:33")[0])
            self.assertIsNone(
                self.panel.callback(
                    {
                        "from": {"id": 10},
                        "message": {"chat": {"id": -5, "type": "group"}},
                        "data": "ui:history:33",
                    }
                )
            )
