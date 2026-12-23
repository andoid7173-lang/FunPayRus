"""Owner-only shop worker. All remote writes are opt-in."""

from datetime import datetime
import json
import os
import queue
import re
import threading
import time
from typing import NamedTuple
from pathlib import Path

from bot.stock import StockStore
from bot.inbox import card, sales_page
from bot.replies import (
    MOSCOW,
    alert_mode,
    validate_options,
    CALL,
    MenuRule,
    valid_menu_text,
    buyer_rule,
    menu_active,
    render,
)
from bot.order_audit import AuditStore

HELP = (
    "/shop — состояние магазина\n/answer ЧАТ текст — ответ в FunPay\n"
    "/verify ЗАКАЗ SKU — подтверждаю оплату и отправку одного кода!\n"
    "/prices — рекомендации\n/finance — итог в рублях\n"
    "/sale ID сумма закупка комиссия — учесть или исправить продажу\n"
    "/expense ID сумма — расход\n/reverse ID — удалить запись"
)
FLAGS = ("chat", "faq", "delivery", "raise", "stock", "prices")


def next_lift_text(due):
    return datetime.fromtimestamp(due, MOSCOW).strftime("%d.%m в %H:%M:%S МСК")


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
    for section in cfg.get("sections", []):
        if any(
            type(section[k]) is not int or section[k] <= 0 for k in ("game", "node")
        ):
            raise ValueError()
    if not isinstance(cfg.get("answers", {}), dict):
        raise ValueError()
    validate_options(cfg)
    target = cfg.get("buyer_menu", 0)
    if (
        type(target) is not int
        or target < -1
        or type(cfg.get("calls_only", False)) is not bool
    ):
        raise ValueError()
    for field in ("menu_welcome", "menu_call", "menu_night"):
        if field in cfg and not valid_menu_text(cfg[field]):
            raise ValueError()
    delay = cfg.get("faq_delay", 300)
    muted = cfg.get("faq_disabled", [])
    if (
        type(delay) is not int
        or not 10 <= delay <= 86400
        or not isinstance(muted, list)
        or not all(isinstance(k, str) for k in muted)
    ):
        raise ValueError()
    for q, a in cfg.get("answers", {}).items():
        if not q.strip() or not isinstance(a, str) or not 1 <= len(a.strip()) <= 1500:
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
    if type(cfg.get("after_cooldown", False)) is not bool:
        raise ValueError()
    if type(cfg.get("interval", 3600)) is not int or cfg.get("interval", 3600) < 3600:
        raise ValueError()


class BuyerMessage(NamedTuple):
    seller: int
    oid: str
    buyer: str
    text: str


class Shop:
    def __init__(self, orders, owner, notify, cfg):
        self.cfg, self.orders, self.owner, self.notify = cfg, orders, owner, notify
        self.stock = StockStore(orders.filename)
        self.jobs = queue.Queue(30)
        self.dialogs = None
        self.web = None
        self.refresh = 0
        self.operation_lock = threading.Lock()
        self.generation = 0
        self.changed = threading.Event()
        self.inbox_changed = threading.Event()
        self.errors = {}
        self.last_chat_poll = 0
        self.chat_delay = 8
        self.failed_nodes = {}
        self.can_connect = True
        with self.stock.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS shop_preferences(
                  owner INTEGER PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS shop_chats(
                  node INTEGER PRIMARY KEY, peer INTEGER, name TEXT, seen INTEGER);
                CREATE TABLE IF NOT EXISTS shop_state(k TEXT PRIMARY KEY, v INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS shop_reminders(
                  node INTEGER PRIMARY KEY, peer INTEGER, mid INTEGER, due INTEGER, ack INTEGER);
                CREATE TABLE IF NOT EXISTS shop_ledger(
                  id TEXT PRIMARY KEY, gross INTEGER, cost INTEGER, fee INTEGER, expense INTEGER);
            """)

            saved = db.execute(
                "SELECT payload FROM shop_preferences WHERE owner=?", (owner,)
            ).fetchone()
        if saved:
            cfg = self.cfg = json.loads(saved[0])
        validate(cfg)
        self.available = {k for k in FLAGS if k != "chat" and cfg.get(k)}
        for flag in self.available:
            if self.state("paused:" + flag):
                self.cfg[flag] = False
        override = self.state("inbox:enabled")
        if override:
            self.cfg["chat"] = override == 1

    @property
    def products(self):
        return self.cfg.get("products", {})

    def sections(self):
        items = self.cfg.get("sections", self.products.values())
        return {(p["game"], p["node"]): p for p in items}

    def save_preferences(self, candidate):
        if not self.operation_lock.acquire(blocking=False):
            raise RuntimeError("Operation in progress")
        try:
            self._save(candidate)
        finally:
            self.operation_lock.release()

    def _save(self, candidate):
        """Apply a complete validated snapshot. Do not copy unknown file fields."""
        cfg = {
            k: v
            for k, v in candidate.items()
            if k
            in (
                *FLAGS,
                "seller",
                "sections",
                "products",
                "interval",
                "after_cooldown",
                "answers",
                "faq_disabled",
                "faq_delay",
                "buyer_menu",
                "calls_only",
                "menu_welcome",
                "menu_call",
                "menu_night",
                "commands",
                "hidden",
                "night_hours",
                "work_hours",
                "seller_status",
                "busy_until",
                "chat_alerts",
                "reminder",
                "order_reply",
            )
        }
        validate(cfg)
        if cfg.get("raise") and not cfg.get("sections", cfg["products"]):
            raise ValueError("No sections")
        if not self.jobs.empty():
            raise RuntimeError("Jobs pending")
        with self.stock.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT OR REPLACE INTO shop_preferences VALUES(?,?)",
                (self.owner, json.dumps(cfg, ensure_ascii=False)),
            )
            db.execute(
                "DELETE FROM shop_state WHERE k LIKE 'paused:%' OR k='inbox:enabled'"
            )
            if (
                not cfg.get("reminder")
                or cfg.get("reminder") != self.cfg.get("reminder")
                or any(
                    cfg.get(k) != self.cfg.get(k)
                    for k in ("buyer_menu", "chat", "faq", "seller")
                )
            ):
                db.execute("DELETE FROM shop_reminders")
        self.cfg = cfg
        self.available = {k for k in FLAGS if k != "chat" and cfg.get(k)}
        self.generation += 1
        self.refresh = 0
        self.chat_delay = 8
        self.changed.set()
        self.inbox_changed.set()

    def set_module(self, flag, enabled):
        if flag not in self.available:
            raise ValueError()
        self.state("paused:" + flag, int(not enabled))
        self.cfg[flag] = enabled
        self.changed.set()

    def toggle_chat(self, enabled):
        if enabled and not self.can_connect:
            return (
                "Проверь Golden Key и установку python3-bs4 и python3-requests на VPS."
            )
        self.state("inbox:enabled", 1 if enabled else 2)
        self.cfg["chat"] = enabled
        self.inbox_changed.set()
        return (
            "Уведомления о чатах включены."
            if enabled
            else "Чаты и автоответы приостановлены."
        )

    def chat_notice(self, node, text, markup=None):
        if self.dialogs:
            self.dialogs.send(node, text, markup)
        else:
            self.notify(text, markup)

    def recent_chats(self):
        with self.stock.connect() as db:
            return db.execute(
                "SELECT node,name FROM shop_chats ORDER BY seen DESC LIMIT 8"
            ).fetchall()

    def chat_label(self, node):
        with self.stock.connect() as db:
            row = db.execute(
                "SELECT name FROM shop_chats WHERE node=?", (node,)
            ).fetchone()
        name = " ".join(row[0].split())[:48] if row else ""
        return f"{name} · №{node}" if name else f"чат №{node}"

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
            if not self.can_connect:
                return "Проверь подключение магазина на VPS."
            if not self.cfg.get(flag):
                return "Модуль выключен. Открой «Магазин → Автоматизация». " + flag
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

    def auto_reply(
        self, web, node, peer, name, text, snapshot, rule, now, mid, generation
    ):
        cfg = self.cfg
        if not (cfg.get("chat") and cfg.get("faq") and text):
            return False, ""
        if not rule:
            return False, ""
        trigger, template = rule
        built_in = isinstance(rule, MenuRule)
        key = f"builtin:{node}:{trigger}" if built_in else f"rule:{node}:{trigger}"
        last = self.state(key)
        global_last = self.state(f"faq:{node}")
        if self.state(f"autoreplied:{node}") >= mid:
            return True, "Автоответ уже обработан."
        if built_in:
            # A buyer can choose a command immediately after the greeting.
            if last and now - last < 10:
                return True, "Меню · пауза повтора 10 с."
        elif (last and now - last < cfg.get("faq_delay", 300)) or (
            global_last and now - global_last < 10
        ):
            return True, "Автоответ пропущен · пауза между ответами."
        try:
            reply = render(
                template,
                name=name,
                peer=peer,
                node=node,
                seller=getattr(web, "username", ""),
                seller_id=cfg["seller"],
                message=text,
                sales=snapshot,
                now=now,
                web=web,
            )
        except ValueError:
            return False, "Автоответ пропущен · проверь длину шаблона."
        if self.generation != generation or not cfg.get("chat") or not cfg.get("faq"):
            return False, ""
        # Reserve the message ID before the network write. A failed Telegram
        # notification or a crash cannot trigger the same buyer reply again.
        self.state(f"autoreplied:{node}", mid)
        self.state(key, now)
        self.state(f"faq:{node}", now)
        try:
            receipt = web.send(node, reply)
        except Exception:
            return False, "🟡 Отправка автоответа не подтверждена. Проверь чат."
        if trigger == CALL and type(receipt) is int:
            with self.stock.connect() as db:
                db.execute(
                    "UPDATE shop_reminders SET ack=? WHERE node=? AND mid=?",
                    (receipt, node, mid),
                )
        return True, "🤖 Отправлено · " + reply[:420]

    def remind(self, now, web):
        if not (
            self.cfg.get("reminder") and self.cfg.get("faq") and self.cfg.get("chat")
        ):
            return
        with self.stock.connect() as db:
            pending = db.execute(
                "SELECT node,peer,mid,ack FROM shop_reminders WHERE due<=? ORDER BY due LIMIT 5",
                (now,),
            ).fetchall()
        for node, peer, mid, ack in pending:
            if not menu_active(self.cfg, node):
                continue
            try:
                actual, history = web.history(node)
                if actual != peer:
                    with self.stock.connect() as db:
                        db.execute(
                            "DELETE FROM shop_reminders WHERE node=? AND mid=?",
                            (node, mid),
                        )
                    continue
                answered = any(
                    int(m["author"]) == self.cfg["seller"]
                    and int(m["id"]) > mid
                    and int(m["id"]) != ack
                    for m in history
                )
                with self.stock.connect() as db:
                    if not db.execute(
                        "SELECT 1 FROM shop_reminders WHERE node=? AND mid=?",
                        (node, mid),
                    ).fetchone():
                        continue
                if not answered:
                    self.chat_notice(
                        node,
                        f"⏰ {self.chat_label(node)} · проверь вызов, ответа продавца пока не видно.",
                        {
                            "inline_keyboard": [
                                [
                                    {
                                        "text": "Открыть чат",
                                        "url": f"https://funpay.com/chat/?node={node}",
                                    },
                                    {
                                        "text": "Ответить",
                                        "callback_data": f"ui:reply:{node}",
                                    },
                                ]
                            ]
                        },
                    )
                with self.stock.connect() as db:
                    db.execute(
                        "DELETE FROM shop_reminders WHERE node=? AND mid=?", (node, mid)
                    )
            except Exception:
                with self.stock.connect() as db:
                    db.execute(
                        "UPDATE shop_reminders SET due=? WHERE node=? AND mid=?",
                        (now + 60, node, mid),
                    )

    def chats(self, now, web=None):
        from bot.shop_api import message_body

        generation = self.generation
        web = web or self.web
        nodes = dict(web.chats())
        nodes.update(self.failed_nodes)
        snapshot = False
        for node, name in nodes.items():
            if generation != self.generation or not self.cfg.get("chat"):
                return
            try:
                peer, messages = web.history(node)
                key = f"last:{node}"
                last = self.state(key)
                if self.state(f"peer:{node}") not in (0, peer):
                    raise ValueError("Peer changed")
                self.state(f"peer:{node}", peer)
                initial = not last
                if not last and messages:
                    last = max(0, int(messages[-1]["id"]) - 1)
                    if last:
                        self.state(key, last)
                for msg in messages:
                    mid = int(msg["id"])
                    if mid <= last:
                        continue
                    if int(msg["author"]) != peer:
                        self.state(key, mid)
                        continue
                    body, media = message_body(msg)
                    text = body or (
                        "📎 Вложение"
                        if media
                        else "⚠️ Не удалось прочитать текст. Открой чат на FunPay."
                    )
                    if not body and not media and msg is messages[-1]:
                        previews = getattr(web, "previews", {})
                        excerpt = (
                            previews.get(node) if isinstance(previews, dict) else None
                        )
                        if excerpt:
                            text = "Из списка чатов · " + excerpt
                    if body and media:
                        text += "\n📎 Есть вложение"
                    if snapshot is False:
                        try:
                            snapshot = sales_page(web)
                        except Exception:
                            snapshot = None
                    if generation != self.generation or not self.cfg.get("chat"):
                        return
                    with self.stock.connect() as db:
                        db.execute(
                            "INSERT OR REPLACE INTO shop_chats VALUES(?,?,?,?)",
                            (node, peer, name[:70], now),
                        )
                    details, markup = card(node, peer, name, text, snapshot)
                    cfg = self.cfg
                    active = cfg.get("faq") and menu_active(cfg, node)
                    handover = active and self.state(f"operator:{node}") > now
                    first = initial and not any(
                        int(m["author"]) > 0
                        and (not active or int(m["author"]) != peer)
                        for m in messages[:-1]
                    )
                    rule = (
                        buyer_rule(cfg, node, body, first, now)
                        if cfg.get("faq") and body and not media
                        else None
                    )
                    calling = (
                        active and isinstance(rule, MenuRule) and rule.trigger == CALL
                    )
                    if calling:
                        details = (
                            "🔔 Вызов продавца · 15 мин без автоответов\n" + details
                        )
                        self.state(f"operator:{node}", now + 900)
                        if cfg.get("reminder"):
                            with self.stock.connect() as db:
                                db.execute(
                                    "INSERT OR IGNORE INTO shop_reminders VALUES(?,?,?,?,0)",
                                    (node, peer, mid, now + 60 * cfg["reminder"]),
                                )
                    elif handover:
                        details = "💬 Диалог с продавцом\n" + details
                    handled, result = False, ""
                    if msg is messages[-1] and body and not media and not handover:
                        handled, result = self.auto_reply(
                            web,
                            node,
                            peer,
                            name,
                            body,
                            snapshot,
                            rule,
                            now,
                            mid,
                            generation,
                        )
                    mode = alert_mode(cfg) if cfg.get("faq") else "all"
                    if mode == "calls" and not active:
                        mode = "smart"
                    failed = bool(result) and not handled
                    important = calling or handover or failed
                    # A greeting alone does not solve a real first question.
                    if (
                        active
                        and cfg.get("buyer_menu") == -1
                        and isinstance(rule, MenuRule)
                        and rule.trigger == "menu:welcome"
                        and body.casefold().strip(" .!?")
                        not in (
                            "привет",
                            "здравствуйте",
                            "добрый день",
                            "добрый вечер",
                            "ку",
                            "hello",
                            "hi",
                        )
                    ):
                        handled = False
                    if mode == "all" or important or (mode == "smart" and not handled):
                        if result and (failed or mode == "all"):
                            details = details[:3400] + "\n\n" + result
                        markup["inline_keyboard"].append(
                            [
                                {
                                    "text": "📖 История",
                                    "callback_data": f"ui:history:{node}",
                                }
                            ]
                        )
                        self.chat_notice(node, details, markup)
                    self.state(key, mid)
                self.failed_nodes.pop(node, None)
            except Exception:
                self.failed_nodes[node] = name
        self.remind(now, web)
        if self.failed_nodes:
            raise ValueError("Some chats unavailable")
        self.last_chat_poll = now
        self.chat_delay = 5 if self.cfg.get("faq") else 8

    def scheduled(self, now):
        cycle_start = time.monotonic()
        generation = self.generation
        for sku, p in self.products.items():
            if self.generation != generation:
                return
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
        if self.cfg.get("seller_status") == "vacation":
            return
        for p in self.sections().values():
            if self.generation != generation or not self.cfg.get("raise"):
                return
            key = f"raise:{p['game']}:{p['node']}"
            current = now + int(time.monotonic() - cycle_start)
            if current < self.state(key):
                continue
            self.attempt(
                "Поднятие раздела " + str(p["node"]),
                lambda: self.lift_section(p, key, current, generation),
            )

    def lift_section(self, p, key, now, generation):
        cfg = self.cfg
        auto = cfg.get("after_cooldown", False)
        interval = cfg.get("interval", 3600)
        scope = f"{cfg['seller']}:{key}"
        estimate = "estimate:" + scope
        last = "success:" + scope
        learned = self.state(estimate)
        # Reserve a conservative retry even on a timeout or interrupted write.
        self.state(key, now + max(interval, learned if auto else 0))
        if self.generation != generation or not cfg.get("raise"):
            return
        started = time.monotonic()
        wait = self.web.raise_lot(p)
        finished = now + int(time.monotonic() - started)
        if wait:
            delay = wait if auto else max(interval, wait)
            # Learn from a single early attempt following a confirmed raise.
            # Do not keep extending the estimate on repeated refusals.
            success = self.state(last)
            if auto and success and 0 < finished - success <= max(3600, learned) + 180:
                period = finished - success + wait
                if 3600 <= period <= 86400:
                    self.state(estimate, period)
            self.state(last, 0)
            outcome = f"⏳ КД FunPay · ожидание с запасом {(wait+59)//60} мин."
        else:
            delay = (learned or 3600) if auto else interval
            self.state(last, finished if auto else 0)
            outcome = "✅ Поднят"
        due = finished + delay
        self.state(key, due)
        name = p.get("name") or "Раздел"
        self.notify(
            f"{name} №{p['node']}\n{outcome}\nСледующая попытка · {next_lift_text(due)}"
        )

    def attempt(self, label, action, urgent=False):
        try:
            action()
        except Exception:
            if urgent or time.time() - self.errors.get(label, 0) > 600:
                self.errors[label] = time.time()
                try:
                    if label.startswith(("/answer ", "/contact ")):
                        # A failure to notify Telegram is not a failed FunPay write.
                        return
                    if label == "Чаты":
                        self.notify(
                            "Ошибка опроса чатов. Проверь аккаунт в «Магазин → Автоматизация». Повторю автоматически."
                        )
                    elif label == "Вход FunPay":
                        self.notify(
                            "Ошибка входа магазина. Выбери «Магазин → Автоматизация → Определить аккаунт»."
                        )
                    else:
                        self.notify(
                            label
                            + " — ошибка. Проверь результат в FunPay перед повтором."
                        )
                except Exception:
                    pass

    def queue_contact(self, draft):
        if (
            not self.can_connect
            or not draft.seller
            or draft.seller != self.cfg.get("seller")
        ):
            return "Проверь подключение и аккаунт магазина. Сообщение не отправлено."
        try:
            self.jobs.put_nowait((time.time(), "/contact " + draft.oid, draft))
        except queue.Full:
            return "Очередь заполнена. Сообщение не отправлено."
        return "Проверяю заказ и получателя. Дождись результата."

    def contact(self, draft):
        from bot.shop_api import UnconfirmedSend
        from bot.orders import order_button

        item = self.orders.get_order(draft.oid)
        label = f"{draft.buyer} · #{draft.oid}"
        buttons = {"inline_keyboard": [[order_button(draft.oid)]]}
        if (
            not item
            or item.status != "paid"
            or not item.buyer
            or item.buyer != draft.buyer
            or self.cfg.get("seller") != draft.seller
            or self.web.seller != draft.seller
        ):
            self.notify(
                f"Заказ или аккаунт изменился · {label}. Сообщение не отправлено.",
                buttons,
            )
            return
        try:
            node, peer, _ = self.web.paid_chat(item)
            if self.state(f"peer:{node}") not in (0, peer):
                raise ValueError("Peer changed")
            self.web.send(node, draft.text, expected_peer=peer)
        except UnconfirmedSend:
            self.notify(
                f"🟡 {label} · Отправка не подтверждена. Проверь чат перед повтором.",
                buttons,
            )
            return
        except Exception:
            self.notify(
                f"⚠️ {label} · Не удалось проверить заказ или чат. Проверь переписку перед повтором.",
                buttons,
            )
            return
        with self.stock.connect() as db:
            db.execute("DELETE FROM shop_reminders WHERE node=?", (node,))
            db.execute(
                "INSERT OR REPLACE INTO shop_chats VALUES(?,?,?,?)",
                (node, peer, item.buyer, int(time.time())),
            )
        self.state(f"peer:{node}", peer)
        if self.cfg.get("chat"):
            buttons["inline_keyboard"].insert(
                0, [{"text": "✍️ Ответить", "callback_data": f"ui:reply:{node}"}]
            )
        self.chat_notice(node, f"✅ Сообщение отправлено · {label}", buttons)

    def execute(self, job):
        created, text = job[:2]
        if time.time() - created > 120:
            self.notify("Команда просрочена.")
            return
        if len(job) == 3 and isinstance(job[2], BuyerMessage):
            return self.contact(job[2])
        parts = text.split()
        flag = {"/verify": "delivery", "/prices": "prices", "/answer": "chat"}[parts[0]]
        if not self.cfg.get(flag):
            self.notify("Операция отменена. Модуль приостановлен.")
            return
        if parts[0] == "/answer":
            node = int(parts[1])
            from bot.shop_api import UnconfirmedSend

            label = self.chat_label(node)
            try:
                if self.web.history(node)[0] != self.state(f"peer:{node}"):
                    self.notify("Получатель изменился. Ответ не отправлен.")
                    return
                if not self.cfg.get("chat"):
                    self.notify("Чаты выключены. Ответ не отправлен.")
                    return
                self.web.send(node, text.split(None, 2)[2])
            except UnconfirmedSend:
                self.notify(
                    f"🟡 {label} · Не удалось подтвердить отправку. Сначала проверь переписку. Повтора не было.",
                    {
                        "inline_keyboard": [
                            [
                                {
                                    "text": "Открыть чат",
                                    "url": f"https://funpay.com/chat/?node={node}",
                                }
                            ]
                        ]
                    },
                )
                return
            except Exception:
                self.notify(
                    f"⚠️ {label} · Не удалось проверить чат. Проверь переписку перед повтором."
                )
                return
            with self.stock.connect() as db:
                db.execute("DELETE FROM shop_reminders WHERE node=?", (node,))
            self.chat_notice(
                node,
                f"✅ Ответ отправлен · {label}",
                {
                    "inline_keyboard": [
                        [{"text": "📖 История", "callback_data": f"ui:history:{node}"}]
                    ]
                },
            )
        elif parts[0] == "/verify":
            self.notify(self.delivery(*parts[1:]))
        else:
            self.notify(self.prices())

    def run_inbox(self, stop):
        """Use a separate session so price lookups cannot stall notifications."""
        from bot.shop_api import Web

        web = None
        refresh = 0
        version = -1
        while not stop.is_set():
            self.inbox_changed.clear()
            if not self.cfg.get("chat"):
                stop.wait(1)
                continue

            def check():
                nonlocal web, refresh, version
                if time.monotonic() >= refresh or version != self.generation:
                    version = self.generation
                    refresh = 0
                    web = Web(self.cfg.get("seller"))
                    refresh = time.monotonic() + 1800
                if version == self.generation:
                    self.chats(int(time.time()), web)

            self.chat_delay = min(120, self.chat_delay * 2)
            self.attempt("Чаты", check)
            self.inbox_changed.wait(self.chat_delay)

    def run(self, stop):
        from bot.shop_api import Web

        next_poll = 0
        version = -1
        while not stop.is_set():
            if self.changed.is_set():
                self.changed.clear()
                next_poll = 0
            if self.jobs.empty() and not (
                self.cfg.get("stock") or self.cfg.get("raise")
            ):
                stop.wait(1)
                continue
            if time.time() >= self.refresh or version != self.generation:
                version = self.generation
                self.refresh = 0

                def login():
                    self.web = Web(self.cfg.get("seller"))
                    self.refresh = time.time() + 1800

                self.attempt("Вход FunPay", login)
                if time.time() >= self.refresh:
                    self.changed.wait(60)
                    continue
            if version != self.generation:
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
            with self.operation_lock:
                if version != self.generation:
                    self.attempt(
                        "Смена настроек",
                        lambda: self.notify(
                            "Настройки изменились. Операция отменена, проверь заказ."
                        ),
                    )
                    continue
                self.attempt(
                    " ".join(job[1].split()[:2]), lambda: self.execute(job), True
                )


def start(orders, owner, api, stop, bot_id=None):
    def notify(text, buttons=None):
        api.send(owner, text, buttons)

    path = Path("/etc/funpayrus/shop.json")
    try:
        try:
            cfg = json.loads(path.read_text()) if path.exists() else {}
            if not isinstance(cfg, dict):
                raise ValueError()
            validate(cfg)
        except (ValueError, KeyError, TypeError, OSError, AttributeError):
            cfg = {}
        shop = Shop(orders, owner, notify, cfg)
        if bot_id:
            from bot.dialogs import Dialogs

            shop.dialogs = Dialogs(shop, api, bot_id)
        try:
            from bot.shop_api import Web

            shop.can_connect = bool(os.getenv("FUNPAY_GOLDEN_KEY"))
        except ImportError:
            shop.can_connect = False
        if shop.can_connect:
            threading.Thread(
                target=shop.run_inbox, args=(stop,), daemon=True, name="inbox"
            ).start()
            threading.Thread(
                target=shop.run, args=(stop,), daemon=True, name="shop"
            ).start()
        elif any(shop.cfg.get(k) for k in FLAGS):
            notify(
                "Нет подключения магазина. Проверь Golden Key и пакеты python3-bs4, python3-requests."
            )
        return shop
    except Exception:
        try:
            notify("Магазин выключен. Проверь shop.json, ключ, базу и зависимости.")
        except Exception:
            pass
        return None
