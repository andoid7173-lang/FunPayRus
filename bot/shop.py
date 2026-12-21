"""Owner-only shop worker. All remote writes are opt-in."""

import json
import os
import queue
import re
import threading
import time
from pathlib import Path

from bot.stock import StockStore
from bot.order_audit import AuditStore

HELP = (
    "/shop — состояние магазина\n/answer ЧАТ текст — ответ в FunPay\n"
    "/verify ЗАКАЗ SKU — подтверждаю оплату и отправку одного кода!\n"
    "/prices — рекомендации\n/finance — итог в рублях\n"
    "/sale ID сумма закупка комиссия — учесть или исправить продажу\n"
    "/expense ID сумма — расход\n/reverse ID — удалить запись"
)
FLAGS = ("chat", "faq", "delivery", "raise", "stock", "prices")


def money(value):
    raw = str(value).replace(",", ".")
    if not re.fullmatch(r"\d{1,9}(?:\.\d{1,2})?", raw):
        raise ValueError()
    rub, _, kop = raw.partition(".")
    return int(rub) * 100 + int(kop.ljust(2, "0"))


def rub(n):
    return f'{"-" if n < 0 else ""}{abs(n)//100}.{abs(n)%100:02d} ₽'


def validate(cfg):
    if not cfg:
        return
    if type(cfg["seller"]) is not int or cfg["seller"] <= 0:
        raise ValueError()
    if any(type(cfg.get(flag, False)) is not bool for flag in FLAGS):
        raise ValueError()
    if cfg.get("faq") and not cfg.get("chat"):
        raise ValueError()
    if not isinstance(cfg.get("answers", {}), dict):
        raise ValueError()
    for q, a in cfg.get("answers", {}).items():
        if not q.strip() or not isinstance(a, str) or not 1 <= len(a.strip()) <= 500:
            raise ValueError()
    lots = set()
    for sku, p in cfg["products"].items():
        if not StockStore.valid_sku(sku) or p["lot"] in lots:
            raise ValueError()
        lots.add(p["lot"])
        if any(type(p[k]) is not int or p[k] <= 0 for k in ("lot", "node", "game")):
            raise ValueError()
        if any(
            not isinstance(p[k], str) or not p[k].strip()
            for k in ("match", "title", "amount")
        ):
            raise ValueError()
        if not money(p["floor"]) or not money(p["gross"]):
            raise ValueError()
        money(p["cost"])
        money(p["fee"])
    if type(cfg.get("interval", 3600)) is not int or cfg.get("interval", 3600) < 3600:
        raise ValueError()


class Shop:
    def __init__(self, orders, owner, notify, cfg):
        validate(cfg)
        self.cfg, self.orders, self.owner, self.notify = cfg, orders, owner, notify
        self.stock = StockStore(orders.filename)
        self.jobs = queue.Queue(30)
        self.web = None
        self.refresh = 0
        self.products = cfg.get("products", {})
        self.errors = {}
        with self.stock.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS shop_state(k TEXT PRIMARY KEY, v INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS shop_ledger(
                  id TEXT PRIMARY KEY, gross INTEGER, cost INTEGER, fee INTEGER, expense INTEGER);
            """)

    def state(self, key, value=None):
        with self.stock.connect() as db:
            if value is not None:
                db.execute(
                    "INSERT OR REPLACE INTO shop_state VALUES(?,?)", (key, value)
                )
            row = db.execute("SELECT v FROM shop_state WHERE k=?", (key,)).fetchone()
            return row[0] if row else 0

    def ledger(self, cmd, args):
        with self.stock.connect() as db:
            if cmd == "/finance" and not args:
                g, c, f, e = (
                    v or 0
                    for v in db.execute(
                        "SELECT sum(gross),sum(cost),sum(fee),sum(expense) FROM shop_ledger"
                    ).fetchone()
                )
                return (
                    f"Оборот {rub(g)}\nЗакупка {rub(c)}\nКомиссии {rub(f)}\n"
                    f"Прочие расходы {rub(e)}\nПрибыль {rub(g-c-f-e)}"
                )
            if not args or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args[0]):
                raise ValueError()
            key = args[0]
            vals = list(map(money, args[1:]))
            if cmd == "/reverse" and not vals:
                return (
                    "Запись удалена."
                    if db.execute("DELETE FROM shop_ledger WHERE id=?", (key,)).rowcount
                    else "Запись не найдена."
                )
            if cmd == "/sale" and len(vals) == 3:
                row = [key, *vals, 0]
            elif cmd == "/expense" and len(vals) == 1:
                row = [key, 0, 0, 0, *vals]
            else:
                raise ValueError()
            db.execute("INSERT OR REPLACE INTO shop_ledger VALUES(?,?,?,?,?)", row)
            return "Записано. /finance"

    def command(self, message):
        text = (message.get("text") or "").strip()
        parts = text.split()
        cmd = parts[0] if parts else ""
        if cmd not in (
            "/shop",
            "/answer",
            "/prices",
            "/finance",
            "/sale",
            "/expense",
            "/reverse",
            "/verify",
        ):
            return None
        if cmd == "/verify" and len(parts) != 3:
            return None  # preserve existing manual verification
        chat = message.get("chat") or {}
        if (
            (message.get("from") or {}).get("id") != self.owner
            or chat.get("id") != self.owner
            or chat.get("type") != "private"
        ):
            return None
        try:
            if cmd == "/shop":
                flags = ", ".join(k for k in FLAGS if self.cfg.get(k)) or "выключены"
                return f"Настройки FunPay: {flags}\n" + HELP
            if cmd in ("/finance", "/sale", "/expense", "/reverse"):
                return self.ledger(cmd, parts[1:])
            flag = {"/answer": "chat", "/prices": "prices", "/verify": "delivery"}[cmd]
            if not self.cfg.get(flag):
                return "Модуль выключен на VPS: " + flag
            if cmd == "/answer":
                if len(parts) < 3 or not parts[1].isdigit() or len(text) > 1500:
                    raise ValueError()
                if not self.state("peer:" + parts[1]):
                    return "Нет входящих из этого чата."
            if cmd == "/verify":
                if parts[2] not in self.products or not self.stock.valid_order(
                    parts[1]
                ):
                    raise ValueError()
                if not 0 <= time.time() - message.get("date", 0) <= 120:
                    return "Устаревшая команда. Перепроверь заказ."
            self.jobs.put_nowait((time.time(), text))
            return "В очереди. Дождись результата."
        except (ValueError, queue.Full):
            return "Проверь параметры или очередь.\n" + HELP
        except Exception:
            return "Ошибка локального хранилища."

    def delivery(self, oid, sku):
        product = self.products[sku]
        order = self.orders.get_order(oid)
        if (
            not order
            or order.status != "paid"
            or not order.buyer
            or self.stock.reservation(oid)
        ):
            return "Нет активного заказа или уже есть резерв. Проверь /audit " + oid
        node = self.web.recipient(order, product)
        if AuditStore(self.orders.filename).verify(oid, self.owner) not in (
            "verified",
            "already",
        ):
            return "Проверка заблокирована."
        status = self.stock.reserve(oid, sku)
        if status != "reserved":
            return "Резерв не создан: " + status
        # A committed reservation is the durable send fence, even after a crash.
        with self.stock.connect() as db:
            row = db.execute(
                """SELECT s.value FROM stock_items s JOIN orders o ON o.id=s.order_id
                JOIN manual_verifications v ON v.order_id=o.id
                JOIN review_queue q ON q.order_id=o.id
                WHERE s.order_id=? AND s.state='reserved' AND o.status='paid'
                AND q.state='pending' AND v.verified_by=? AND o.buyer=?""",
                (oid, self.owner, order.buyer),
            ).fetchone()
        if not row:
            return "Состояние изменилось. Проверь резерв."
        self.web.send(node, row[0])
        if self.stock.complete(oid, self.owner) != "done":
            return "Сообщение отправлено. Проверь склад вручную!"
        with self.stock.connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO shop_ledger VALUES(?,?,?,?,0)",
                (
                    oid,
                    money(product["gross"]),
                    money(product["cost"]),
                    money(product["fee"]),
                ),
            )
        return f"Выдано #{oid} · {sku}. Сверь /finance."

    def prices(self):
        lines = []
        for sku, p in self.products.items():
            prices = [money(x) for x in self.web.prices(p) if money(x) > 0]
            if prices:
                low = min(prices)
                suggestion = max(money(p["floor"]), low - 100)
                lines.append(
                    f"{sku} · предложений {len(prices)}, минимум {rub(low)}, совет {rub(suggestion)}"
                )
            else:
                lines.append(sku + " · нет совпадений")
        return "\n".join(lines)[:3800] or "Нет товаров."

    def chats(self, now):
        from bot.shop_api import html

        answers = {
            k.casefold().strip(): v for k, v in self.cfg.get("answers", {}).items()
        }
        for node, name in self.web.chats():
            peer, messages = self.web.history(node)
            key = f"last:{node}"
            last = self.state(key)
            self.state(f"peer:{node}", peer)
            # Do not export chat archives on first sight.
            for msg in (messages if last else messages[-1:]):
                mid = int(msg["id"])
                if mid <= last:
                    continue
                if int(msg["author"]) == peer:
                    body = html(msg["html"]).select_one(".message-text")
                    text = body.get_text() if body else "[вложение]"
                    self.notify(
                        f"FunPay · {name[:60]} · {node}\n{text[:3000]}\n/answer {node} текст"
                    )
                    self.state(key, mid)
                    reply = answers.get(text.strip().casefold())
                    if (
                        self.cfg.get("faq")
                        and body
                        and reply
                        and msg is messages[-1]
                        and now - self.state(f"faq:{node}") >= 300
                    ):
                        self.state(f"faq:{node}", now)
                        self.web.send(node, reply)
                else:
                    self.state(key, mid)

    def scheduled(self, now):
        if self.cfg.get("chat"):
            self.attempt("Чаты", lambda: self.chats(now))
        for sku, p in self.products.items():
            if self.cfg.get("stock") and p.get("disable_empty") is True:
                key = "off:" + str(p["lot"])
                if now >= self.state(key):
                    self.state(key, now + 180)

                    def check():
                        counts = self.stock.summary().get(sku)
                        if (
                            counts is not None
                            and not counts["available"]
                            and self.web.disable(p)
                        ):
                            self.notify(
                                f'Остаток {sku} нулевой, лот {p["lot"]} отключён.'
                            )

                    self.attempt("Склад " + sku, check)
            if self.cfg.get("raise"):
                key = f"raise:{p['game']}:{p['node']}"
                if now >= self.state(key):
                    interval = self.cfg.get("interval", 3600)
                    self.state(key, now + interval)

                    def lift():
                        wait = self.web.raise_lot(p)
                        self.state(key, now + max(interval, wait))
                        self.notify(
                            f'Раздел {p["node"]}: '
                            + ("ожидание площадки" if wait else "поднят")
                        )

                    self.attempt("Поднятие " + sku, lift)

    def attempt(self, label, action, urgent=False):
        try:
            action()
        except Exception:
            if urgent or time.time() - self.errors.get(label, 0) > 600:
                self.errors[label] = time.time()
                try:
                    self.notify(
                        label
                        + " — ошибка. Проверь FunPay и резерв вручную перед повтором."
                    )
                except Exception:
                    pass

    def execute(self, job):
        created, text = job
        if time.time() - created > 120:
            self.notify("Команда просрочена.")
            return
        parts = text.split()
        if parts[0] == "/answer":
            node = int(parts[1])
            if self.web.history(node)[0] != self.state(f"peer:{node}"):
                raise ValueError()
            self.web.send(node, text.split(None, 2)[2])
            self.notify(f"Ответ отправлен в чат {node}.")
        elif parts[0] == "/verify":
            self.notify(self.delivery(*parts[1:]))
        else:
            self.notify(self.prices())

    def run(self, stop):
        from bot.shop_api import Web

        next_poll = 0
        while not stop.is_set():
            if time.time() >= self.refresh:

                def login():
                    self.web = Web(self.cfg["seller"])
                    self.refresh = time.time() + 1800

                self.attempt("Вход FunPay", login)
                if time.time() >= self.refresh:
                    stop.wait(60)
                    continue
            if time.time() >= next_poll:
                self.attempt(
                    "Проверка магазина", lambda: self.scheduled(int(time.time()))
                )
                next_poll = time.time() + 30
            try:
                job = self.jobs.get(timeout=1)
            except queue.Empty:
                continue
            self.attempt(" ".join(job[1].split()[:2]), lambda: self.execute(job), True)


def start(orders, owner, api, stop):
    def notify(text):
        api.send(owner, text)

    path = Path("/etc/funpayrus/shop.json")
    try:
        cfg = json.loads(path.read_text()) if path.exists() else {}
        shop = Shop(orders, owner, notify, cfg)
        if any(cfg.get(k) for k in FLAGS):
            from bot.shop_api import Web

            if not os.getenv("FUNPAY_GOLDEN_KEY"):
                raise ValueError()
            threading.Thread(
                target=shop.run, args=(stop,), daemon=True, name="shop"
            ).start()
        return shop
    except Exception:
        try:
            notify("Магазин выключен. Проверь shop.json, ключ, базу и зависимости.")
        except Exception:
            pass
        return None
