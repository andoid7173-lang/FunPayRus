import json
import tempfile
import unittest
from unittest.mock import Mock
from pathlib import Path
import time

from bot.orders import OrderStore, Order
from bot.shop import Shop, validate, money

try:
    from bot.shop_api import Web, html
except ImportError:
    Web = None


class ShopTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.orders = OrderStore(Path(tmp.name) / "orders.db")
        self.orders.record([Order("TEST1", "paid", "key", "buyer")])
        self.cfg = json.loads(
            (Path(__file__).resolve().parents[1] / "shop.example.json").read_text()
        )
        self.cfg.update(chat=True, faq=True, delivery=True, prices=True)
        self.shop = Shop(self.orders, 42, Mock(), self.cfg)
        self.shop.web = self.web = Mock()
        self.web.recipient.return_value = 15
        self.shop.stock.add("GAMEKEY", "TEST-VALUE")

    def cmd(self, text, uid=42, kind="private"):
        return self.shop.command(
            {
                "chat": {"id": uid, "type": kind},
                "from": {"id": uid},
                "text": text,
                "date": int(time.time()),
            }
        )

    def test_roles(self):
        self.assertIsNone(self.cmd("/finance", 43))
        self.assertIsNone(self.cmd("/verify TEST1 GAMEKEY", kind="group"))
        self.assertIsNone(self.cmd("/verify TEST1"))
        self.assertTrue(self.shop.jobs.empty())

    def test_ledger(self):
        for _ in range(2):
            self.cmd("/sale TEST1 500 300 25,50")
        self.cmd("/expense ad 10")
        self.assertIn("Прибыль 164.50", self.cmd("/finance"))
        self.cmd("/reverse TEST1")
        self.assertIn("Прибыль -10.00", self.cmd("/finance"))
        for x in ("nan", "-1", "0.001", "1e3"):
            self.assertRaises(ValueError, money, x)

    def test_delivery(self):
        self.cmd("/verify TEST1 GAMEKEY")
        self.shop.execute(self.shop.jobs.get_nowait())
        self.shop.delivery("TEST1", "GAMEKEY")
        self.web.send.assert_called_once_with(15, "TEST-VALUE")
        self.assertNotIn("TEST-VALUE", str(self.shop.notify.call_args_list))
        self.assertIn("Прибыль 175.00", self.cmd("/finance"))
        self.assertEqual(self.shop.stock.reservation("TEST1")[1], "issued")

    def test_refund(self):
        self.orders.record([Order("TEST1", "refunded")])
        self.shop.delivery("TEST1", "GAMEKEY")
        self.web.send.assert_not_called()

    def test_uncertain_send(self):
        self.web.send.side_effect = TimeoutError()
        self.assertRaises(TimeoutError, self.shop.delivery, "TEST1", "GAMEKEY")
        self.shop.delivery("TEST1", "GAMEKEY")
        self.assertEqual(self.web.send.call_count, 1)
        self.assertEqual(self.shop.stock.reservation("TEST1")[1], "reserved")

    def test_prices(self):
        self.web.prices.return_value = ["420", "450"]
        self.assertIn("совет 450.00", self.shop.prices())
        self.web.prices.return_value = ["500"]
        self.assertIn("совет 499.00", self.shop.prices())

    def test_schedule(self):
        self.cfg.update({"raise": True, "stock": True, "chat": False})
        self.cfg["products"]["GAMEKEY"]["disable_empty"] = True
        self.web.raise_lot.return_value = 7200
        self.shop.scheduled(10000)
        self.web.disable.assert_not_called()
        self.shop.delivery("TEST1", "GAMEKEY")
        self.shop.scheduled(14000)
        self.web.disable.assert_called_once()
        self.web.raise_lot.assert_called_once()

    def test_options(self):
        self.cfg["delivery"] = False
        self.assertIn("выключен", self.cmd("/verify TEST1 GAMEKEY"))
        self.cfg["faq"] = "false"
        self.assertRaises(ValueError, validate, self.cfg)

    @unittest.skipUnless(Web, "Install optional shop dependencies")
    def test_chat(self):
        self.web.chats.return_value = [(15, "buyer")]
        msgs = [
            {"id": 1, "author": 12, "html": '<div class="message-text">привет</div>'}
        ]
        self.web.history.return_value = 12, msgs
        self.shop.chats(1000)
        self.shop.chats(1010)
        msgs.append(dict(msgs[0], id=2))
        self.shop.chats(1020)
        self.web.send.assert_called_once()
        self.cmd("/answer 15 Добрый день")
        self.shop.execute(self.shop.jobs.get_nowait())
        self.web.send.assert_called_with(15, "Добрый день")

    @unittest.skipUnless(Web, "Install optional shop dependencies")
    def test_recipient(self):
        web = Web.__new__(Web)
        web.seller = 42
        web.history = Mock(return_value=(12, []))
        markup = """
        <ul class="logged"><li class="active"><a>Продажи</a></li></ul>
        <h1>Заказ #TEST1 <span class="text-info">Оплачен</span></h1>
        <div class="chat-header"><div class="media-user-name"><a href="/users/12/">buyer</a></div></div>
        <div class="param-item"><h5>Краткое описание</h5><div>Ключ игры, 1 шт.</div></div>
        <div class="param-item"><h5>Сумма</h5><div>500 ₽</div></div>
        <div class="chat" data-id="15"></div>"""
        web.page = Mock(return_value=html(markup))
        args = self.orders.get_order("TEST1"), self.shop.products["GAMEKEY"]
        self.assertEqual(web.recipient(*args), 15)
        for old, new in [
            ("Оплачен", "Возврат"),
            ("500", "400"),
            ("buyer", "other"),
            ("TEST1", "TEST2"),
        ]:
            web.page.return_value = html(markup.replace(old, new))
            self.assertRaises(ValueError, web.recipient, *args)

    @unittest.skipUnless(Web, "Install optional shop dependencies")
    def test_form_preserves_fields(self):
        web = Web.__new__(Web)
        web.token = "test"
        form = """<input name="offer" value="111111"><input name="fields[summary][ru]" value="Ключ игры, 1 шт.">
        <input type="checkbox" name="active" checked><textarea name="info">test</textarea>"""
        web.request = Mock(
            side_effect=[
                {"html": form},
                {"error": False},
                {"html": form.replace(" checked", "")},
            ]
        )
        self.assertTrue(web.disable(self.shop.products["GAMEKEY"]))
        fields = dict(web.request.call_args_list[1].args[1])
        self.assertEqual(fields["info"], "test")
        self.assertEqual(fields["active"], "")

    @unittest.skipUnless(Web, "Install optional shop dependencies")
    def test_raise_cooldown(self):
        web = Web.__new__(Web)
        web.token = "test"
        web.request = Mock(
            return_value={"error": True, "msg": "Подождите 2 часа 10 минут"}
        )
        self.assertEqual(web.raise_lot(self.shop.products["GAMEKEY"]), 7860)

    @unittest.skipUnless(Web, "Install optional shop dependencies")
    def test_price_filter(self):
        web = Web.__new__(Web)

        def card(user, title):
            return f'<a class="tc-item" href="?id=123"><div class="media-user-name">{user}</div><div class="tc-desc-text">{title}</div><div class="tc-price" data-s="500">500 ₽</div></a>'

        web.page = Mock(
            return_value=html(
                '<div class="user-link-name">me</div>'
                + card("me", "Ключ игры")
                + card("x", "Ключ игры")
                + card("y", "Другое")
            )
        )
        self.assertEqual(list(web.prices(self.shop.products["GAMEKEY"])), ["500"])

    @unittest.skipUnless(Web, "Optional adapter")
    def test_lift_response_formats(self):
        web = Web.__new__(Web)
        web.token = "test"
        p = self.shop.products["GAMEKEY"]
        for msg, seconds in [
            ("Подождите <b>20 минут</b>", 1260),
            ("Please wait 1 hour 2 minutes 3 seconds", 3783),
            ("Подождите 25 секунд", 85),
        ]:
            web.request = Mock(return_value={"error": True, "msg": msg})
            self.assertEqual(web.raise_lot(p), seconds)
        for response in [
            {"error": True, "msg": "Подождите"},
            {"msg": "непонятный ответ"},
            {"error": True, "msg": "1 день 2 часа"},
            {"error": False, "html": "<form>"},
        ]:
            web.request = Mock(return_value=response)
            with self.assertRaises(ValueError):
                web.raise_lot(p)
        web.request = Mock(return_value={"error": False})
        self.assertEqual(web.raise_lot(p), 0)
