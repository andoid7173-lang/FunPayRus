"""Owner-only, staged Telegram settings for the shop."""

from copy import deepcopy
import re
import secrets
import time

from bot.commands import btn
from bot.shop import validate, money, next_lift_text
from bot.replies import (
    ALERTS,
    COMMANDS,
    RESERVED,
    STATES_SELLER,
    alert_mode,
    commands,
    seller_status,
    EXAMPLES,
    preview,
    valid_trigger,
    buyer_rule,
    menu_text,
    valid_menu_text,
    MenuRule,
)
from bot.stock import StockError, StockStore

MODULES = {
    "raise": "Автоподнятие",
    "faq": "Автоответчик",
    "prices": "Сравнение цен",
    "stock": "Отключение пустых лотов",
    "delivery": "Выдача после проверки",
}
FIELDS = [
    (
        "sku",
        "Артикул из 2–40 символов A–Z, цифр, дефиса и подчёркивания. Например GAMEKEY",
    ),
    ("lot", "ID своего лота или его ссылка на FunPay"),
    ("node", "Номер раздела или ссылка вида https://funpay.com/lots/123/"),
    ("game", "ID игры (game_id)"),
    ("title", "Краткое описание товара в точности как в заказе"),
    ("amount", "Сумма из заказа вместе с валютой, например 500 ₽"),
    ("match", "Фраза для сравнения с предложениями других продавцов"),
    ("floor", "Нижняя граница рекомендуемой цены в рублях"),
    ("gross", "Сумма продажи в рублях"),
    ("cost", "Закупка в рублях"),
    ("fee", "Комиссия в рублях"),
]


def button(label, key):
    return btn(label, "ui:cfg:" + key)


def screen(text, rows=(), back="auto"):
    end = (
        btn("‹ Автоматизация", "ui:auto") if back == "auto" else button("‹ Назад", back)
    )
    return text[:3900], {"inline_keyboard": [*rows, [end]]}


def number(raw, kind=""):
    if kind == "lot":
        raw = re.sub(r"^https://funpay\.com/lots/offer\?id=", "", raw)
    elif kind == "node":
        raw = re.sub(r"^https://funpay\.com/lots/([0-9]+)/?$", r"\1", raw)
    if not re.fullmatch(r"[1-9][0-9]{0,11}", raw):
        raise ValueError()
    return int(raw)


class Editor:
    def __init__(self, panel):
        self.panel = panel
        self.shop = panel.shop
        self.uid = panel.owner
        self.choice = None
        self.found = []
        self.bound = None
        self.product = None
        self.question = None
        self.page = 0

    def snapshot(self):
        cfg = deepcopy(self.shop.cfg)
        cfg.setdefault("products", {})
        cfg.setdefault("answers", {})
        cfg.setdefault("interval", 3600)
        if "sections" not in cfg:
            cfg["sections"] = [
                {"game": game, "node": node} for game, node in self.shop.sections()
            ]
        return cfg

    def suggest(self, cfg, label, destination):
        validate(cfg)
        token = secrets.token_hex(8)
        self.choice = (token, self.shop.generation, cfg, destination)
        return self.panel.confirm(self.uid, label, "settings " + token)

    def commit(self, token):
        choice, self.choice = self.choice, None
        if not choice or token != choice[0] or choice[1] != self.shop.generation:
            return screen("Настройки изменились. Открой раздел заново.")
        try:
            self.shop.save_preferences(choice[2])
        except RuntimeError:
            return screen(
                "В очереди или в обработке есть операции. Дождись их завершения и повтори настройку."
            )
        except (ValueError, StockError):
            return screen("Настройки не сохранены. Проверь значения и доступ к базе.")
        text, markup = self.open(choice[3])
        return "✅ Сохранено.\n" + text, markup

    def ask(self, key, text):
        return self.panel.prompt(self.uid, "settings", text, key)

    def home(self):
        cfg = self.shop.cfg
        seller = cfg.get("seller") or "не задан"
        rows = [
            [button("🔎 Определить аккаунт", "account")],
            [button("📈 Автоподнятие", "raise"), button("💬 Автоответы", "faq")],
            [button("📦 Товары", "products"), button("⚙️ Модули", "modules")],
        ]
        active = [
            v
            for k, v in MODULES.items()
            if cfg.get(k) and (k != "faq" or cfg.get("chat"))
        ]
        return (
            "⚡ Автоматизация\nАккаунт FunPay · "
            + str(seller)
            + "\nАктивно · "
            + (", ".join(active) or "нет активных модулей"),
            {
                "inline_keyboard": rows
                + [[btn("‹ Магазин", "ui:store"), btn("🏠 Меню", "m:home")]]
            },
        )

    def account(self, cfg):
        from bot.shop_api import Web

        web = Web(None)
        old = cfg.get("seller")
        cfg["seller"] = web.seller
        self.bound = None
        if old != web.seller:
            for flag in MODULES:
                cfg[flag] = False
            cfg["sections"] = []
        label = f"👤 {web.username} · ID {web.seller}\nСейчас указан ID {old or '—'}.\nИспользовать аккаунт текущего Golden Key?"
        if old != web.seller:
            label += "\nПри смене ID список разделов очистится, автоматические действия приостановятся. Проверь старые товары перед включением. Чаты сохранят свой режим."
        elif cfg.get("raise") and not cfg["sections"]:
            cfg["raise"] = False
            label += "\nБез разделов поднятие будет приостановлено."
        return self.suggest(cfg, label, "home")

    def lifting(self, cfg):
        now = int(time.time())
        lines = [
            "📈 Автоподнятие · " + ("включено" if cfg.get("raise") else "выключено"),
            (
                "После КД FunPay"
                if cfg.get("after_cooldown")
                else f"Интервал {cfg['interval']//60} мин."
            )
            + f" · разделов {len(cfg['sections'])}",
        ]
        for p in cfg["sections"][:20]:
            due = self.shop.state(f"raise:{p['game']}:{p['node']}")
            wait = next_lift_text(due) if due > now else "готов"
            lines.append(f"• {p.get('name') or 'Раздел'} №{p['node']} · {wait}")
        rows = [
            [button("🔎 Найти мои разделы", "scan")],
            [button("✍️ Добавить вручную", "manual"), button("⏱ Интервал", "interval")],
        ]
        if cfg["sections"]:
            rows.append([button("Выбрать разделы", "pick")])
            rows.append(
                [
                    button(
                        "⏸ Остановить" if cfg.get("raise") else "▶️ Включить",
                        "toggle:raise",
                    )
                ]
            )
        return screen("\n".join(lines), rows)

    def pick(self, index=0):
        if (
            not self.bound
            or self.bound[0] != self.shop.cfg.get("seller")
            or self.bound[1] < time.monotonic()
        ):
            return screen("Список устарел. Повтори поиск.", back="raise")
        self.page = index
        rows = []
        for i, p in enumerate(self.found[index : index + 7], index):
            label = (
                ("✅ " if p["chosen"] else "▫️ ")
                + (p.get("name") or "Раздел")
                + f" · {p['node']}"
            )
            rows.append([button(label[:60], f"choose:{self.bound[2]}:{i}")])
        pager = []
        if index:
            pager.append(button("‹", f"page:{index-7}"))
        if index + 7 < len(self.found):
            pager.append(button("›", f"page:{index+7}"))
        if pager:
            rows.append(pager)
        rows.extend(
            [
                [button("Все", "all"), button("Снять выбор", "none")],
                [button("Сохранить выбор", "selected")],
            ]
        )
        return screen(
            f"Выбрано {sum(int(x['chosen']) for x in self.found)} из {len(self.found)}. Поднятие действует на весь раздел.",
            rows,
            "raise",
        )

    def listing(self, cfg, kind, offset):
        items = cfg[kind]
        title = "Товары" if kind == "products" else "Автоответчик"
        rows = [[button("➕ Добавить", "add" if kind == "products" else "question")]]
        if kind == "answers":
            title += " · " + (
                "включён" if cfg.get("faq") and cfg.get("chat") else "неактивен"
            )
            rows.append([button("💬 Меню покупателя", "buyer")])
            if items or cfg.get("buyer_menu"):
                rows.append(
                    [
                        button(
                            "Выключить" if cfg.get("faq") else "Включить", "toggle:faq"
                        )
                    ]
                )
            rows.extend(
                [
                    [
                        button("🎯 Готовые правила", "samples"),
                        button("🔤 Переменные", "variables"),
                    ],
                    [button("🧪 Проверить", "simulate"), button("⏱ Пауза", "delay")],
                ]
            )
            title += f" · пауза {cfg.get('faq_delay',300)} с"
        self.keys = list(items)
        self.list_id = secrets.token_hex(4)
        self.kind = kind
        for i, key in enumerate(self.keys[offset : offset + 8], offset):
            prefix = (
                "⏸ " if kind == "answers" and key in cfg.get("faq_disabled", []) else ""
            )
            rows.append([button(prefix + key[:50], f"item:{self.list_id}:{i}")])
        pages = []
        if offset:
            pages.append(button("‹", f"list:{kind}:{offset-8}"))
        if offset + 8 < len(items):
            pages.append(button("›", f"list:{kind}:{offset+8}"))
        if pages:
            rows.append(pages)
        return screen(title + f" · {len(items)}", rows)

    def toggle(self, cfg, flag):
        if flag not in MODULES:
            raise ValueError()
        enable = not cfg.get(flag)
        dest = {"raise": "raise", "faq": "faq"}.get(flag, "modules")
        if enable:
            if not self.shop.can_connect:
                return screen(
                    "Нет подключения магазина. Проверь Golden Key и зависимости."
                )
            if flag == "raise" and not cfg["sections"]:
                return screen("Сначала выбери разделы.", back="raise")
            if flag == "faq" and (
                not (cfg["answers"] or cfg.get("buyer_menu")) or not cfg.get("chat")
            ):
                return screen(
                    "Добавь вопрос и ответ, затем включи чаты в главном меню.",
                    back="faq",
                )
            if flag in ("stock", "prices", "delivery") and not cfg["products"]:
                return screen("Сначала добавь товар.", back="products")
            if flag == "stock" and not any(
                p.get("disable_empty") for p in cfg["products"].values()
            ):
                return screen(
                    "В карточке товара разреши отключение пустого лота.",
                    back="products",
                )
        cfg[flag] = enable
        extra = {
            "raise": "Первая попытка для доступных разделов начнётся автоматически.",
            "faq": "Бот начнёт отвечать на входящие сообщения по активным правилам.",
            "stock": "Лоты с нулевым остатком могут быть отключены сразу.",
            "delivery": "Отправка кода требует отдельного подтверждения оплаты владельцем.",
        }
        return self.suggest(
            cfg,
            ("Включить " if enable else "Выключить ")
            + MODULES[flag]
            + "?\n"
            + (extra.get(flag, "") if enable else ""),
            dest,
        )

    def open(self, key):
        if not self.shop:
            return screen("Магазин недоступен. Проверь журнал службы.")
        try:
            return self.route(key)
        except (
            ValueError,
            KeyError,
            IndexError,
            TypeError,
            AttributeError,
            ImportError,
            OSError,
            StockError,
        ):
            return screen(
                "Не удалось проверить настройки. Проверь подключение FunPay и повтори действие."
            )
        except Exception:
            return screen("FunPay не ответил. Изменения не внесены.")

    def route(self, key):
        cfg = self.snapshot()
        action, _, arg = key.partition(":")
        if action == "home":
            return self.home()
        if action == "account":
            if not self.shop.can_connect:
                return screen(
                    "Для входа нужен настроенный Golden Key и зависимости магазина."
                )
            return self.account(cfg)
        if not cfg.get("seller"):
            return screen(
                "Сначала подтверди аккаунт FunPay.",
                [[button("Определить аккаунт", "account")]],
            )
        if action == "raise":
            return self.lifting(cfg)
        if action == "cooldown":
            cfg["after_cooldown"] = True
            return self.suggest(
                cfg,
                "Поднимать после КД FunPay? Первая проверка после успеха — через час, затем по оценке для раздела. При ответе с КД ждём указанное время плюс минуту. Текущая пауза сохранится.",
                "raise",
            )
        if action == "interval":
            return screen(
                "Выбери режим. Фиксированный интервал отключает режим после КД. Уже назначенные паузы сохраняются.",
                [
                    [button("⚡ После КД FunPay", "cooldown")],
                    [button(f"{n} ч", f"time:{n*60}") for n in (1, 2, 3, 6)],
                    [button("Свой интервал", "minutes")],
                ],
                "raise",
            )
        if action == "minutes":
            return self.ask("minutes", "Сколько минут между попытками? От 60 до 10080.")
        if action == "time":
            return self.input("minutes", arg)
        if action == "manual":
            return self.ask(
                "section",
                "Пришли ссылку на раздел FunPay или два числа через пробел — game_id и node_id.",
            )
        if action in ("scan", "pick"):
            found = []
            if action == "scan":
                from bot.shop_api import Web

                found = Web(cfg["seller"]).my_sections()
                if not found:
                    return screen(
                        "Разделы с лотами не распознаны. Добавь раздел вручную.",
                        [[button("Добавить", "manual")]],
                        "raise",
                    )
            current = {p["node"]: p for p in cfg["sections"]}
            options = {p["node"]: p for p in found} if found else current
            self.found = [
                dict(p, chosen=node in current) for node, p in options.items()
            ]
            self.bound = (cfg["seller"], time.monotonic() + 600, secrets.token_hex(4))
            return self.pick()
        if action in ("choose", "all", "none", "page", "selected"):
            if (
                not self.bound
                or self.bound[0] != cfg["seller"]
                or self.bound[1] < time.monotonic()
            ):
                return screen("Повтори поиск разделов.", back="raise")
            if action == "choose":
                token, idx = arg.split(":")
                if token != self.bound[2]:
                    raise ValueError()
                opt = self.found[int(idx)]
                opt["chosen"] = not opt["chosen"]
            if action in ("all", "none"):
                for opt in self.found:
                    opt["chosen"] = action == "all"
            if action == "selected":
                cfg["sections"] = [
                    {k: v for k, v in p.items() if k != "chosen"}
                    for p in self.found
                    if p["chosen"]
                ]
                if not cfg["sections"]:
                    cfg["raise"] = False
                names = ", ".join(str(p["node"]) for p in cfg["sections"])
                return self.suggest(
                    cfg,
                    "Сохранить разделы "
                    + (names[:1500] or "—")
                    + "?\n"
                    + (
                        "Поднятие включено."
                        if cfg.get("raise")
                        else "Поднятие выключено."
                    ),
                    "raise",
                )
            return self.pick(int(arg) if action == "page" else self.page)
        if action == "toggle":
            return self.toggle(cfg, arg)
        if action == "modules":
            rows = [
                [button(("🟢 " if cfg.get(k) else "⚪ ") + MODULES[k], "toggle:" + k)]
                for k in ("prices", "delivery", "stock")
            ]
            if cfg.get("prices"):
                rows.append([btn("Сравнить цены", "ui:prices")])
            rows.append([button("⏸ Приостановить все модули магазина", "stop")])
            return screen("Нажми на модуль, чтобы изменить режим.", rows)
        if action == "stop":
            for flag in MODULES:
                cfg[flag] = False
            cfg["chat"] = False
            return self.suggest(
                cfg,
                "Приостановить чаты, автоответы, выдачу, цены, контроль лотов и поднятие? Мониторинг заказов управляется отдельно.",
                "home",
            )
        if action in ("products", "faq", "list"):
            kind, offset = (
                arg.split(":")
                if action == "list"
                else ("products" if action == "products" else "answers", "0")
            )
            if kind not in ("products", "answers"):
                raise ValueError()
            return self.listing(cfg, kind, int(offset))
        if action == "cmds":
            rows = [
                [
                    button("➕ Создать команду", "newcmd"),
                    button("📦 !заказ", "ordercopy"),
                ]
            ]
            buttons = [
                button(
                    ("⏸ " if name in cfg.get("hidden", []) else "") + "!" + name,
                    "cmd:" + name,
                )
                for name in commands(cfg)
            ]
            rows.extend(buttons[i : i + 2] for i in range(0, len(buttons), 2))
            return screen(
                "Команды покупателя. Нажми команду для настройки. Приветствие и вызов меняются в меню покупателя.",
                rows,
                "buyer",
            )
        if action == "newcmd":
            if len(commands(cfg)) >= 14:
                return screen(
                    "Лимит 14 команд. Удали одну из своих команд.", back="cmds"
                )
            return self.ask("newcmd", "Введи название команды. Например !доставка")
        if action == "ordercopy":
            return self.ask(
                "ordercopy",
                "Ответ на !заказ. Проверка покупателя сохраняется для данных заказа.\n\n"
                + cfg.get("order_reply", EXAMPLES["Статус заказа"][1]),
            )
        if action in (
            "cmd",
            "renamecmd",
            "replycmd",
            "hidecmd",
            "delcmd",
        ) and arg in commands(cfg):
            title, answer = commands(cfg)[arg]
            hidden = set(cfg.get("hidden", []))
            if action == "cmd":
                rows = [
                    [
                        button("Текст ответа", "replycmd:" + arg),
                        button("Описание", "renamecmd:" + arg),
                    ],
                    [
                        button(
                            "Включить" if arg in hidden else "Отключить",
                            "hidecmd:" + arg,
                        )
                    ],
                ]
                if arg in cfg.get("commands", {}):
                    rows.append(
                        [
                            button(
                                "Сбросить" if arg in COMMANDS else "Удалить",
                                "delcmd:" + arg,
                            )
                        ]
                    )
                hint = (
                    "\nСтатус продавца добавляется автоматически."
                    if arg == "график"
                    else ""
                )
                return screen(f"!{arg} — {title}\n\n{answer}" + hint, rows, "cmds")
            if action == "hidecmd":
                hidden.symmetric_difference_update([arg])
                cfg["hidden"] = sorted(hidden)
                return self.suggest(
                    cfg,
                    ("Отключить" if arg in hidden else "Включить") + f" !{arg}?",
                    "cmds",
                )
            if action == "delcmd":
                del cfg["commands"][arg]
                cfg["hidden"] = sorted(hidden - {arg})
                return self.suggest(
                    cfg,
                    ("Сбросить" if arg in COMMANDS else "Удалить") + f" !{arg}?",
                    "cmds",
                )
            return self.ask(
                action + ":" + arg,
                (
                    "Описание для меню до 32 символов."
                    if action == "renamecmd"
                    else "Новый ответ до 1200 символов. Можно использовать {user}, {seller}, {time}."
                ),
            )
        if action == "work":
            return self.ask(
                "work",
                "Введи ежедневные часы работы по Москве. 15–24 до полуночи, 15–12 до полудня следующего дня. Можно с минутами, например 15:30–23:00. Вне этого времени действует ночное приветствие.",
            )
        if action == "clearwork":
            cfg.pop("work_hours", None)
            if cfg.get("seller_status") == "auto":
                cfg["seller_status"] = "unset"
            return self.suggest(
                cfg, "Убрать часы работы и выключить автоматический график?", "buyer"
            )
        if action == "presence":
            rows = [
                [button(STATES_SELLER[x], "presence_set:" + x) for x in pair]
                for pair in (
                    ("online", "away"),
                    ("sleep", "vacation"),
                    ("auto", "unset"),
                )
            ]
            rows.append(
                [
                    button("🌙 Часы ночи", "hours"),
                    button("Ночной текст", "copy:night"),
                ]
            )
            rows.insert(0, [button("🕐 Часы работы", "work")])
            rows.insert(
                1,
                [button("Занят · " + str(n) + " м", f"busy:{n}") for n in (15, 30, 60)],
            )
            if cfg.get("busy_until", 0) > time.time():
                rows.insert(0, [button("Завершить паузу", "busy:0")])
            if cfg.get("work_hours"):
                rows.append([button("Убрать часы работы", "clearwork")])
            return screen(
                "Статус в ответах бота · "
                + seller_status(cfg)
                + "\nПосле таймера вернётся прежний режим. Отпуск приостанавливает только автоподнятие. Для показа статуса нужны чаты, автоответы и меню покупателя. Профиль FunPay не меняется.",
                rows,
                "buyer",
            )
        if action == "busy" and arg in ("0", "15", "30", "60"):
            if arg == "0":
                cfg.pop("busy_until", None)
            else:
                cfg["busy_until"] = int(time.time()) + 60 * int(arg)
            return self.suggest(
                cfg, "Показывать в ответах бота? " + seller_status(cfg), "presence"
            )
        if action == "presence_set" and arg in STATES_SELLER:
            cfg.pop("busy_until", None)
            cfg["seller_status"] = arg
            return self.suggest(
                cfg, "Показывать в ответах бота? " + seller_status(cfg), "presence"
            )
        if action == "hours":
            return self.ask(
                "hours",
                "Введи начало и конец ночного режима по Москве в целых часах. Например 23-9. Днём бот покажет дневной режим.",
            )
        if action == "alerts":
            return screen(
                "Выбери уведомления. «Только важное» скрывает успешные автоответы. Вызовы, диалоги с продавцом и ошибки останутся.",
                [
                    [button(label, "alertset:" + value)]
                    for value, label in ALERTS.items()
                ],
                "buyer",
            )
        if action == "alertset" and arg in ALERTS:
            cfg["chat_alerts"] = arg
            cfg["calls_only"] = arg == "calls"
            return self.suggest(cfg, "Уведомления · " + ALERTS[arg] + "?", "buyer")
        if action == "reminders":
            return screen(
                "Одно напоминание после !продавец, если ответа продавца ещё нет. Смена интервала отменяет ожидающие напоминания.",
                [
                    [button(str(i) + " мин", "remind:" + str(i)) for i in (5, 10, 15)],
                    [button("Отключить", "remind:0")],
                ],
                "buyer",
            )
        if action == "remind":
            cfg["reminder"] = int(arg)
            return self.suggest(
                cfg,
                (
                    "Напоминать через " + arg + " мин?"
                    if int(arg)
                    else "Отключить напоминания?"
                ),
                "buyer",
            )
        if action == "buyer":
            target = cfg.get("buyer_menu", 0)
            mode = (
                "Все чаты"
                if target == -1
                else (
                    "Тест · " + self.shop.chat_label(target) if target else "Выключено"
                )
            )
            if target and not (cfg.get("chat") and cfg.get("faq")):
                mode += " · на паузе, включи чаты и автоответчик"
            status = ALERTS[alert_mode(cfg)]
            rows = [
                [
                    button("🧪 Тест в чате", "testchat"),
                    button("Все чаты", "audience:-1"),
                ],
                [
                    button("✏️ Приветствие", "copy:welcome"),
                    button("✏️ Вызов", "copy:call"),
                ],
            ]
            rows.extend(
                [
                    [button("🧩 Команды", "cmds"), button("🌙 Статус", "presence")],
                    [
                        button("🔔 Уведомления", "alerts"),
                        button("⏰ Напоминания", "reminders"),
                    ],
                ]
            )
            delay = cfg.get("reminder", 0)
            reminder = str(delay) + " мин" if delay else "выкл."
            if target:
                rows.append([button("Отключить меню", "audience:0")])
            return screen(
                f"💬 Меню покупателя · {mode}\nУведомления · {status}\nНапоминание · {reminder}\n"
                "В тестовом чате меню приходит на любой обычный текст. Во всех чатах — при первом обращении или по !помощь. После вызова бот молчит 15 минут.\n\n"
                + preview(menu_text(cfg, "welcome"))
                + "\n\nОтвет на !продавец\n"
                + preview(menu_text(cfg, "call")),
                rows,
                "faq",
            )
        if action == "testchat":
            rows = [
                [button(f"{name[:40]} · {node}", f"audience:{node}")]
                for node, name in self.shop.recent_chats()
            ]
            return screen(
                "Выбери чат для настоящей отправки. Если список пуст, включи чаты и напиши с аккаунта покупателя.",
                rows,
                "buyer",
            )
        if action == "audience":
            target = int(arg)
            if target not in (-1, 0) and target not in dict(self.shop.recent_chats()):
                return screen("Выбери чат заново.", back="buyer")
            cfg["buyer_menu"] = target
            if not target:
                cfg["calls_only"] = False
                cfg.pop("chat_alerts", None)
            if target:
                if not self.shop.can_connect:
                    return screen("Проверь подключение FunPay.", back="buyer")
                mode = (
                    "во всех чатах при первом обращении"
                    if target == -1
                    else "на любой обычный текст в чате " + self.shop.chat_label(target)
                )
                label = f"Включить чаты, автоответчик и меню {mode}? Покупатели получат реальные ответы. Активные правила включатся. Уведомления · {ALERTS[alert_mode(cfg)]}."
                cfg.update(chat=True, faq=True)
            else:
                label = (
                    "Отключить меню? Обычные правила и пересылка сообщений останутся."
                )
                if not cfg["answers"]:
                    cfg["faq"] = False
            return self.suggest(cfg, label, "buyer")
        if action == "copy" and arg in ("welcome", "call", "night"):
            return self.ask(
                "copy:" + arg,
                "Введи текст до 800 символов. Можно использовать {hello}, {user}, {seller}. Поля заказа доступны отдельно по !заказ."
                + (" Список команд добавится автоматически." if arg != "call" else ""),
            )
        if action == "variables":
            return screen(
                "🔤 Переменные шаблона\n\n"
                "{user} — ник, {user_id} — ID\n{seller} — твой ник\n"
                "{order} — номер с #, {order_id} — без #\n{order_url} — ссылка на заказ\n"
                "{product} — товар, {price} — сумма\n{status} — статус на сайте\n"
                "{seller_url} — профиль продавца\n{profile} — профиль покупателя\n{chat_id} и {chat_url} — чат\n"
                "{hello} — приветствие по времени\n{date} и {time} — дата и время МСК\n{message} — до 250 символов вопроса\n\n"
                "Также работают (user), [user], (юзер), $username.\n"
                "Пример: {hello}, {user}! Заказ {order} — {status}.\n"
                "Если заказ не определён, вместо шаблона с данными заказа бот попросит его номер.",
                [[button("Добавить правило", "question")]],
                "faq",
            )
        if action == "samples":
            return screen(
                "Готовые правила. Выбери пример для предпросмотра. Покупателю ничего не отправится.",
                [[button(label, f"sample:{i}")] for i, label in enumerate(EXAMPLES)],
                "faq",
            )
        if action == "sample":
            self.question, answer = list(EXAMPLES.values())[int(arg)]
            return self.input("answer", answer)
        if action == "delay":
            return screen(
                "Повтор одного правила в одном чате. Между разными правилами минимум 10 секунд.",
                [
                    [
                        button("30 с", "cool:30"),
                        button("1 мин", "cool:60"),
                        button("5 мин", "cool:300"),
                    ],
                    [button("Свой интервал", "coolinput")],
                ],
                "faq",
            )
        if action == "cool":
            return self.input("seconds", arg)
        if action == "coolinput":
            return self.ask("seconds", "Пауза в секундах от 10 до 86400.")
        if action == "simulate":
            return self.ask(
                "simulate",
                "Введи первое сообщение покупателя. Покажу пример с вымышленным заказом и без него. Покупателю ничего не уйдёт.",
            )
        if action == "question":
            return self.ask(
                "question",
                "Введи фразы через |. Например: привет | здравствуйте | добрый день\n"
                "Для поиска внутри сообщения поставь * перед фразой: *в наличии | *есть в продаже\n"
                "@first — первое обращение. @any — любой другой текст без совпадений.",
            )
        if action == "add":
            self.product = {}
            return self.next_field()
        if action in ("item", "delete", "edit", "empty", "mute", "viewdemo"):
            token, idx = arg.split(":")
            if token != self.list_id:
                raise ValueError()
            name = self.keys[int(idx)]
            item = cfg[self.kind][name]
            dest = "products" if self.kind == "products" else "faq"
            if self.kind == "answers" and action == "mute":
                disabled = set(cfg.get("faq_disabled", []))
                disabled.symmetric_difference_update([name])
                cfg["faq_disabled"] = sorted(disabled)
                return self.suggest(
                    cfg,
                    ("Приостановить " if name in disabled else "Возобновить ")
                    + name
                    + "?",
                    "faq",
                )
            if self.kind == "answers" and action == "viewdemo":
                return self.demo(item, name)
            if action == "delete":
                if self.kind == "answers":
                    cfg["faq_disabled"] = [
                        x for x in cfg.get("faq_disabled", []) if x != name
                    ]
                del cfg[self.kind][name]
                if not cfg[self.kind] and not (dest == "faq" and cfg.get("buyer_menu")):
                    for flag in (
                        ("stock", "prices", "delivery")
                        if dest == "products"
                        else ("faq",)
                    ):
                        cfg[flag] = False
                return self.suggest(
                    cfg,
                    f"Удалить настройку «{name}»? Остатки и история сохранятся.",
                    dest,
                )
            if action == "edit":
                if dest == "faq":
                    self.question = name
                    return self.ask(
                        "answer",
                        "Пришли новый ответ до 1500 символов. Например: Привет, {user}! Твой заказ {order}.",
                    )
                self.product = {"sku": name}
                return self.next_field()
            rows = [
                [button("Изменить", "edit:" + arg), button("Удалить", "delete:" + arg)]
            ]
            if dest == "faq":
                rows.insert(
                    0,
                    [
                        button("Предпросмотр", "viewdemo:" + arg),
                        button(
                            (
                                "Возобновить"
                                if name in cfg.get("faq_disabled", [])
                                else "Пауза"
                            ),
                            "mute:" + arg,
                        ),
                    ],
                )
                return screen(f"{name}\n\n{item}", rows, dest)
            if action == "empty":
                item["disable_empty"] = not item.get("disable_empty")
                return self.suggest(
                    cfg,
                    ("Разрешить" if item["disable_empty"] else "Запретить")
                    + f" отключение лота {name} при нулевом остатке?",
                    dest,
                )
            rows.append(
                [
                    button(
                        ("✅ " if item.get("disable_empty") else "⚪ ")
                        + "Отключать при нуле",
                        "empty:" + arg,
                    )
                ]
            )
            return screen(
                f"{name} · {item['title']}\nЛот {item['lot']} · Раздел {item['node']} · Игра {item['game']}\nСумма {item['amount']} · Поиск {item['match']}\nМинимум {item['floor']} ₽ · Продажа {item['gross']} ₽\nЗакупка {item['cost']} ₽ · Комиссия {item['fee']} ₽",
                rows,
                dest,
            )
        raise ValueError()

    def next_field(self):
        for i, (k, label) in enumerate(FIELDS):
            if k not in self.product:
                return self.ask("field:" + k, f"Товар · {i+1}/{len(FIELDS)}\n{label}")
        cfg = self.snapshot()
        p = self.product.copy()
        sku = p.pop("sku")
        p["disable_empty"] = cfg["products"].get(sku, {}).get("disable_empty", False)
        cfg["products"][sku] = p
        if len({v["lot"] for v in cfg["products"].values()}) != len(cfg["products"]):
            return screen("Лот уже привязан к другому товару.", back="products")
        return self.suggest(
            cfg,
            f"Сохранить {sku} · {p['title']}?\nЛот {p['lot']} · {p['amount']}\nПродажа {p['gross']} ₽ · Закупка {p['cost']} ₽ · Комиссия {p['fee']} ₽",
            "products",
        )

    def demo(self, template, message):
        try:
            paid = preview(template, message)
            missing = preview(template, message, False)
        except ValueError:
            return screen(
                "Ответ после подстановки слишком длинный. Сократи шаблон.", (), "faq"
            )
        text = "🧪 Пример для Player · отправки нет\n\n" + paid
        if paid != missing:
            text += "\n\nБез найденного заказа\n" + missing
        return screen(text, [[button("Ещё проверка", "simulate")]], "faq")

    def input(self, key, text):
        cfg = self.snapshot()
        try:
            if key == "work":
                match = re.fullmatch(
                    r"([01]?\d|2[0-3])(?::([0-5]\d))?\s*[-–—]\s*([01]?\d|2[0-4])(?::([0-5]\d))?",
                    text.strip(),
                )
                if match:
                    h, m, h2, m2 = map(int, match.groups("0"))
                    if (h2 < 24 or m2 == 0) and (h, m) != (h2 % 24, m2):
                        h2 %= 24
                        cfg.pop("busy_until", None)
                        cfg.update(
                            work_hours=[60 * h + m, 60 * h2 + m2], seller_status="auto"
                        )
                        return self.suggest(
                            cfg,
                            "Показывать график и автоматически переключать приветствие?\n"
                            + seller_status(cfg)
                            + "\nДля показа покупателям включи меню покупателя.",
                            "buyer",
                        )
                return self.ask(
                    "work",
                    "Введи разное время начала и конца, например 10:30–22:00 МСК.",
                )
            if key == "hours":
                m = re.fullmatch(r"(\d{1,2})\s*[-– ]\s*(\d{1,2})", text.strip())
                if not m or max(map(int, m.groups())) > 23 or int(m[1]) == int(m[2]):
                    return self.ask(key, "Введи разные часы от 0 до 23, например 23-9.")
                cfg.pop("work_hours", None)
                cfg.pop("busy_until", None)
                cfg.update(seller_status="auto", night_hours=list(map(int, m.groups())))
                return self.suggest(
                    cfg,
                    "Заменить график работы ночными часами? " + seller_status(cfg),
                    "buyer",
                )
            if key == "newcmd":
                name = text.strip().casefold().removeprefix("!")
                if (
                    not re.fullmatch(r"[а-яёa-z0-9_]{1,16}", name)
                    or name in commands(cfg)
                    or name in RESERVED
                ):
                    return self.ask(
                        key,
                        "Имя занято или неверно. До 16 букв, цифр или знаков _. Например !доставка",
                    )
                return self.ask(
                    "title:" + name,
                    "Краткое описание команды для меню, до 32 символов.",
                )
            if key == "ordercopy" or key.startswith(
                ("title:", "create:", "renamecmd:", "replycmd:")
            ):
                action, _, name = key.partition(":")
                if action in ("title", "renamecmd"):
                    if (
                        not 1 <= len(text) <= 32
                        or "\n" in text
                        or "!" in text
                        or any(c in text for c in "{}$[]()")
                    ):
                        return self.ask(
                            key,
                            "Введи простое описание без команд и переменных до 32 символов.",
                        )
                    if action == "title":
                        return self.ask(
                            "create:" + name + ":" + text,
                            "Ответ покупателю до 1200 символов. Можно использовать {user}, {seller}, {time}.",
                        )
                elif not 1 <= len(text) <= 1200:
                    return self.ask(key, "Введи ответ до 1200 символов.")
                if key == "ordercopy":
                    cfg["order_reply"] = text
                    return self.suggest(
                        cfg, "Сохранить ответ на !заказ?\n" + preview(text), "cmds"
                    )
                if action == "create":
                    name, title = name.split(":", 1)
                    if name in commands(cfg):
                        return screen("Команда уже существует.", back="cmds")
                    answer = text
                else:
                    title, answer = commands(cfg)[name]
                    if action == "renamecmd":
                        title = text
                    else:
                        answer = text
                cfg.setdefault("commands", {})[name] = [title, answer]
                preview(menu_text(cfg, "welcome"))
                return self.suggest(
                    cfg, f"Сохранить !{name} — {title}?\n\n" + preview(answer), "cmds"
                )
            if key in ("copy:welcome", "copy:call", "copy:night"):
                if (
                    key != "copy:call"
                    and len(set(re.findall(r"![а-яёa-z0-9_]+", text.casefold()))) >= 2
                ):
                    return self.ask(
                        key,
                        "Пришли только приветствие. Список бот собирает из раздела «Команды».",
                    )
                if not valid_menu_text(text):
                    return self.ask(
                        key, "Нужен текст до 800 символов без переменных заказа."
                    )
                field = key.split(":")[1]
                cfg["menu_" + field] = text
                return self.suggest(
                    cfg,
                    "Сохранить текст?\n\n"
                    + preview(
                        menu_text(
                            (
                                dict(cfg, seller_status="unset")
                                if field == "welcome"
                                else cfg
                            ),
                            field,
                        )
                    ),
                    "buyer",
                )
            if key == "simulate":
                rule = buyer_rule(cfg, cfg.get("buyer_menu", 0), text, True)
                if not rule:
                    return screen(
                        "Совпадений нет.", [[button("Ещё проверка", "simulate")]], "faq"
                    )
                out, kb = self.demo(rule[1], text)
                return (
                    "Меню покупателя"
                    if isinstance(rule, MenuRule)
                    else "Правило · " + rule[0][:80]
                ) + "\n" + out, kb
            if key == "seconds":
                if (
                    not text.isascii()
                    or not text.isdigit()
                    or len(text) > 5
                    or not 10 <= int(text) <= 86400
                ):
                    return self.ask("seconds", "Введи число от 10 до 86400 секунд.")
                cfg["faq_delay"] = int(text)
                return self.suggest(
                    cfg, f"Пауза повтора одного правила · {text} с?", "faq"
                )
            if not 1 <= len(text) <= (1500 if key == "answer" else 500):
                raise ValueError()
            if key == "minutes":
                m = number(text)
                if not 60 <= m <= 10080:
                    raise ValueError()
                cfg["after_cooldown"] = False
                cfg["interval"] = m * 60
                return self.suggest(
                    cfg,
                    f"Установить интервал {m} мин.? Текущая пауза сохранится.",
                    "raise",
                )
            if key == "section":
                parts = text.split()
                if len(parts) == 2:
                    game, node = map(number, parts)
                else:
                    node = number(text, "node")
                    from bot.shop_api import Web

                    game = Web(cfg["seller"]).games[node]
                if any(p["node"] == node for p in cfg["sections"]):
                    return screen("Этот раздел уже добавлен.", back="raise")
                cfg["sections"].append(dict(node=node, game=game))
                return self.suggest(
                    cfg,
                    f"Добавить раздел №{node} игры №{game}? "
                    + (
                        "Поднятие уже включено."
                        if cfg.get("raise")
                        else "Поднятие пока выключено."
                    ),
                    "raise",
                )
            if key == "question":
                if not valid_trigger(text.casefold()):
                    return self.ask(
                        "question",
                        "Проверь фразы. Укажи до 20 вариантов через | без пустых частей.",
                    )
                self.question = text.casefold()
                return self.ask(
                    "answer",
                    "Введи ответ до 1500 символов. Например:\n{hello}, (user)! Заказ {order} — {status}.\n\nДругие поля: {seller}, {product}, {price}, {order_url}, {time}, {date}.",
                )
            if key == "answer":
                try:
                    demo = preview(text)
                except ValueError:
                    return self.ask(
                        "answer",
                        "После подстановки ответ длиннее 1500 символов. Сократи его.",
                    )
                existing = next(
                    (
                        k
                        for k in cfg["answers"]
                        if k.strip().casefold() == self.question.strip().casefold()
                    ),
                    None,
                )
                keyname = existing or self.question
                cfg["answers"][keyname] = text
                title = "Заменить правило" if existing else "Добавить правило"
                return self.suggest(
                    cfg,
                    f"{title} «{keyname}»?\n\n{text}\n\n🧪 Пример · без отправки\n{demo}",
                    "faq",
                )
            if key.startswith("field:"):
                field = key.split(":")[1]
                if field == "sku":
                    text = text.upper()
                    if not StockStore.valid_sku(text) or text in cfg["products"]:
                        raise ValueError()
                if field in ("game", "node", "lot"):
                    text = number(text, field)
                if field in ("floor", "gross", "cost", "fee"):
                    if not money(text) and field in ("floor", "gross"):
                        raise ValueError()
                self.product[field] = text
                if field == "node":
                    for section in cfg["sections"]:
                        if section["node"] == text:
                            self.product["game"] = section["game"]
                return self.next_field()
        except (KeyError, TypeError, ValueError, ImportError, OSError):
            if key.startswith("field:"):
                label, markup = self.next_field()
                return (
                    "Проверь значение. Артикул должен быть уникальным.\n" + label,
                    markup,
                )
            return self.ask(
                key,
                (
                    "Не удалось распознать значение. Для раздела можно ввести game_id и node_id через пробел."
                    if key == "section"
                    else "Проверь значение и введи ещё раз."
                ),
            )
        return screen("Начни настройку заново.")
