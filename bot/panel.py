"""Private Telegram input flows. Drafts expire and never survive restarts."""

import secrets
from bot.shop_editor import Editor
from bot.shop import BuyerMessage
import time
from bot.commands import allowed, btn, keyboard, menu, reply_for, keyboard_for_command
from bot.orders import order_button, describe_order

PROMPTS = {
    "sale": (
        "ID продажи, сумма, закупка и комиссия через пробел. Например ABC123 500 300 25. Запись с таким ID будет заменена.",
        "/sale",
    ),
    "expense": (
        "ID расхода и сумма. Например ADS1 100. Запись с таким ID будет заменена.",
        "/expense",
    ),
    "reverse": ("ID записи для удаления из финансового журнала", "/reverse"),
    "threshold": ("Артикул и порог. Например GAMEKEY 3", "/lowstock set"),
    "viewer": ("Числовой Telegram ID нового зрителя", "/addadmin"),
    "admin": ("Числовой Telegram ID нового администратора", "/addadmin"),
    "remove": ("Числовой Telegram ID для отзыва доступа", "/removeadmin"),
    "lookup": ("Номер заказа без решётки", ""),
    "find": ("Ник, номер заказа или название товара", "/findorder"),
}
ACTIONS = {
    "verify": ("Я проверил оплату на FunPay. Только записать проверку", "/verify"),
    "issue": ("Отметить ручную выдачу без отправки товара", "/stock issue"),
    "void": ("Списать резерв навсегда", "/stock void"),
    "done": ("Отметить заявку выполненной без отправки", "/queue done"),
    "erase": ("Удалить заметку", "/note clear"),
}


class Panel:
    def __init__(self, owner, settings, orders, shop, plugins, started):
        self.owner, self.settings, self.orders, self.shop = (
            owner,
            settings,
            orders,
            shop,
        )
        self.plugins, self.started = plugins, started
        self.pending = {}
        self.editor = Editor(self)

    def execute(self, uid, command):
        msg = {
            "chat": {"id": uid, "type": "private"},
            "from": {"id": uid},
            "text": command,
            "date": int(time.time()),
        }
        result = self.shop.command(msg) if self.shop else None
        if result is None:
            result = reply_for(
                msg,
                self.owner,
                self.plugins,
                self.started,
                settings=self.settings,
                orders=self.orders,
            )
        return (
            result or "Раздел недоступен. Проверь настройки магазина.",
            keyboard_for_command(
                command, self.plugins, self.settings, uid, self.owner, self.orders
            ),
        )

    def prompt(self, uid, action, label, prefix):
        self.pending[uid] = (time.monotonic() + 180, action, prefix, None)
        return label + "\n\nПришли одним сообщением в течение 3 минут.", {
            "inline_keyboard": [[btn("Отмена", "m:home")]]
        }

    def confirm(self, uid, label, command):
        token = secrets.token_hex(8)
        self.pending[uid] = (time.monotonic() + 120, "confirm", command, token)
        yes = (
            "Отправить"
            if isinstance(command, BuyerMessage) or command.startswith("/answer ")
            else "Подтвердить"
        )
        return label, {
            "inline_keyboard": [[btn(yes, "ui:ok:" + token), btn("Отмена", "m:home")]]
        }

    def order(self, oid):
        item = self.orders.get_order(oid)
        if not item or len(oid) > 48:
            return "Заказ не найден в истории. Обнови продажи.", keyboard(
                [btn("Заказы", "m:orders")]
            )

        def b(label, key):
            return btn(label, "ui:" + key + ":" + oid)

        rows = [[order_button(oid)]]
        if item.status == "paid":
            rows.append([b("✍️ Написать покупателю", "contact")])
        reservation = self.shop.stock.reservation(oid) if self.shop else None
        if reservation and reservation[1] == "reserved":
            if item.status == "paid":
                rows.append([b("Выдан вручную", "issue")])
            rows.append([b("Списать резерв", "void")])
        elif not reservation and item.status == "paid":
            rows.append([b("Проверил оплату", "verify"), b("Резерв", "reserve")])
            if self.shop and self.shop.cfg.get("delivery"):
                rows.append([b("Отправить код", "deliver")])
            rows.append([b("Закрыть заявку", "done")])
        rows.append([b("Журнал", "audit"), b("Заметка", "note")])
        rows.append([btn("К очереди", "m:queue")])
        return describe_order(
            item
        ) + "\n\nСверь оплату на сайте перед выдачей.", keyboard(*rows)

    def message(self, msg):
        if not allowed(msg, self.owner, self.settings):
            return None
        uid = msg["from"]["id"]
        text = (msg.get("text") or "").strip()
        if text.startswith("/"):
            self.pending.pop(uid, None)
            return None
        if not text or uid not in self.pending:
            return None
        expires, key, prefix, token = self.pending[uid]
        role = self.settings.role(uid)
        if time.monotonic() > expires or (
            role != "owner" and not (key == "find" and role == "admin")
        ):
            self.pending.pop(uid, None)
            return "Ввод отменён.", menu(role)
        if key == "confirm":
            return (
                "Подтверди действие кнопкой в предыдущем сообщении или отмени.",
                keyboard(),
            )
        self.pending.pop(uid)
        if key == "settings" and uid == self.owner:
            return self.editor.input(prefix, text)
        if key == "lookup":
            return self.order(text.lstrip("#"))
        if key == "find":
            return self.execute(uid, prefix + " " + text)
        if key == "contact":
            if len(text) > 1400:
                return self.prompt(
                    uid, key, "До 1400 символов. Сократи сообщение.", prefix
                )
            return self.confirm(
                uid,
                f"Отправить · {prefix.buyer} · #{prefix.oid}?\n\n{text}",
                prefix._replace(text=text),
            )
        if key == "reply":
            if len(text) > 1400:
                return "Ответ слишком длинный. Максимум 1400 символов.", keyboard()
            node = prefix.split()[1]
            return self.confirm(
                uid,
                f"Отправить · {self.shop.chat_label(node)}?\n\n{text}",
                prefix + " " + text,
            )
        if key in ("reserve", "deliver"):
            if not self.shop or not self.shop.stock.valid_sku(text):
                return "Неверный артикул.", keyboard()
            label = (
                "Оплата проверена. Отправить один код покупателю"
                if key == "deliver"
                else "Создать резерв без отправки"
            )
            return self.confirm(
                uid, f"{label} · #{prefix.split()[-1]} · {text}?", prefix + " " + text
            )
        if key in ("viewer", "admin"):
            if not text.isascii() or not text.isdigit():
                return "Нужен числовой ID.", keyboard()
            text += " " + key
        if len(text) > 1000:
            return "Слишком длинное значение.", keyboard()
        question = (
            PROMPTS[key][0]
            if key in PROMPTS
            else f"Сохранить заметку к #{prefix.split()[-1]}?"
        )
        return self.confirm(uid, question + "\n\n" + text, prefix + " " + text)

    def chats(self, status=""):
        shop = self.shop
        on = shop.cfg.get("chat")
        title = "💬 Чаты покупателей\n" + (
            "🟢 Опрос включён" if on else "⏸ Опрос выключен"
        )
        if not shop.can_connect:
            title += "\nНет подключения. Проверь ключ и зависимости."
        elif on:
            title += (
                "\nПоследний опрос "
                + str(max(0, int(time.time() - shop.last_chat_poll)))
                + " с назад"
                if shop.last_chat_poll
                else "\nОжидаю первый опрос."
            )
        if shop.cfg.get("faq"):
            title += "\nПри включённых чатах работает автоответчик."
        rows = [
            [
                btn(
                    "🔕 Выключить" if on else "🔔 Включить уведомления",
                    "ui:off" if on else "ui:on",
                ),
            ]
        ]
        for node, name in shop.recent_chats():
            row = [
                {
                    "text": f"💬 {name[:32]}",
                    "url": f"https://funpay.com/chat/?node={node}",
                }
            ]
            if on:
                row.append(btn("Ответить", f"ui:reply:{node}"))
            rows.append(row)
        return (status + "\n" if status else "") + title, keyboard(*rows)

    def callback(self, query):
        msg = {
            "from": query.get("from"),
            "chat": (query.get("message") or {}).get("chat"),
        }
        if not allowed(msg, self.owner, self.settings):
            return None
        uid = msg["from"]["id"]
        role = self.settings.role(uid)
        data = query.get("data") or ""
        if not isinstance(data, str):
            return None
        if not data.startswith("ui:"):
            self.pending.pop(uid, None)
            return None
        action, _, arg = data[3:].partition(":")
        if role != "owner" and not (role == "admin" and action == "find"):
            return "🔒 Нет доступа.", menu(role)
        if action == "sku":
            token, _, sku = arg.partition(":")
            state = self.pending.get(uid)
            if not state or state[1] not in ("deliver", "reserve") or token != state[3]:
                return "Выбор устарел.", menu(role)
            return self.message({**msg, "text": sku})
        if action == "ok":
            state = self.pending.get(uid)
            if (
                not state
                or state[1] != "confirm"
                or state[3] != arg
                or time.monotonic() > state[0]
            ):
                return "Подтверждение устарело.", menu(role)
            self.pending.pop(uid)
            cmd = state[2]
            if isinstance(cmd, BuyerMessage):
                return self.shop.queue_contact(cmd), keyboard()
            if cmd.startswith("settings ") and uid == self.owner:
                return self.editor.commit(cmd.split()[1])
            if cmd == "chat-enable":
                return self.chats(self.shop.toggle_chat(True))
            if cmd.startswith("module "):
                flag = cmd.split()[1]
                self.shop.set_module(flag, True)
                return self.callback({**query, "data": "ui:auto"})
            return self.execute(uid, cmd)
        self.pending.pop(uid, None)
        if action == "cfg":
            if uid != self.owner:
                return "🔒 Только владелец.", menu(role)
            return self.editor.open(arg)
        if action in PROMPTS:
            return self.prompt(uid, action, *PROMPTS[action])
        if action == "contact":
            item = self.orders.get_order(arg)
            if not item or item.status != "paid" or not item.buyer:
                return (
                    "Не найден оплаченный заказ с указанным покупателем. Обнови продажи.",
                    keyboard(),
                )
            if (
                not self.shop
                or not self.shop.can_connect
                or not self.shop.cfg.get("seller")
            ):
                return "Проверь Golden Key и подтверди аккаунт магазина.", keyboard(
                    [btn("Определить аккаунт", "ui:cfg:account")]
                )
            draft = BuyerMessage(self.shop.cfg["seller"], arg, item.buyer, "")
            return self.prompt(
                uid,
                "contact",
                f"✍️ {item.buyer} · заказ #{arg}\nНапиши сообщение покупателю. Перед отправкой будет подтверждение.",
                draft,
            )
        if action == "order":
            return self.order(arg)
        if action in ACTIONS or action in ("note", "audit", "reserve", "deliver"):
            if not self.orders.get_order(arg):
                return "Заказ не найден.", keyboard()
            if action in ACTIONS:
                label, cmd = ACTIONS[action]
                return self.confirm(uid, f"{label} · #{arg}?", cmd + " " + arg)
            if action == "audit":
                return self.execute(uid, "/audit " + arg)
            if action == "note":
                note, _ = self.execute(uid, "/note " + arg)
                label, markup = self.prompt(
                    uid, action, note + "\nНовая заметка без секретов", "/note " + arg
                )
                if note.startswith("Заметка:"):
                    markup["inline_keyboard"][0].insert(
                        0, btn("Удалить заметку", "ui:erase:" + arg)
                    )
                return label, markup
            if not self.shop:
                return "Магазин недоступен.", keyboard()
            if action == "deliver" and not self.shop.cfg.get("delivery"):
                return "Выдача выключена. Открой «Автоматизация → Модули».", keyboard()
            prefix = ("/verify " if action == "deliver" else "/stock reserve ") + arg
            skus = [
                k
                for k, v in self.shop.stock.summary().items()
                if v["available"] and (action == "reserve" or k in self.shop.products)
            ]
            if not skus:
                return "Нет доступных кодов для этой операции.", keyboard()
            token = secrets.token_hex(5)
            self.pending[uid] = (time.monotonic() + 180, action, prefix, token)
            rows = [[btn(k, "ui:sku:" + token + ":" + k)] for k in skus[:20]]
            return (
                "Выбери товар для #" + arg + " или пришли артикул текстом.",
                keyboard(*rows),
            )
        if not self.shop:
            return "Магазин недоступен. Проверь настройки на VPS.", keyboard()
        if action == "store":
            return "🏪 Магазин", keyboard(
                [btn("📚 Склад", "m:stock"), btn("💰 Финансы", "ui:finance")],
                [btn("⚡ Автоматизация", "ui:auto")],
            )
        if action == "finance":
            return self.execute(uid, "/finance")[0], keyboard(
                [btn("➕ Продажа", "ui:sale"), btn("➖ Расход", "ui:expense")],
                [btn("Удалить запись", "ui:reverse"), btn("📈 Сводка", "m:stats")],
            )
        if action in ("auto", "pause", "resume"):
            if arg in self.shop.available:
                if action == "pause":
                    self.shop.set_module(arg, False)
                elif action == "resume":
                    return self.confirm(
                        uid, "Возобновить модуль " + arg + "?", "module " + arg
                    )
            return self.editor.home()
        if action == "prices":
            return self.execute(uid, "/prices")
        if action == "chats":
            return self.chats()
        if action == "on":
            return self.confirm(
                uid,
                "Пересылать в этот личный чат сообщения покупателей и проверять их заказы?"
                + (
                    " Будут включены настроенные автоответы."
                    if self.shop.cfg.get("faq")
                    else ""
                ),
                "chat-enable",
            )
        if action == "off":
            return self.chats(self.shop.toggle_chat(False))
        if (
            action == "reply"
            and arg.isascii()
            and arg.isdigit()
            and self.shop.state("peer:" + arg)
        ):
            if not self.shop.cfg.get("chat"):
                return self.chats("Сначала включи чаты.")
            return self.prompt(
                uid, "reply", f"Ответ · {self.shop.chat_label(arg)}", "/answer " + arg
            )
        return "Обнови меню.", menu(role)
