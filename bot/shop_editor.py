"""Owner-only, staged Telegram settings for the shop."""

from copy import deepcopy
import re
import secrets
import time

from bot.commands import btn
from bot.shop import validate, money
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
            f"Интервал {cfg['interval']//60} мин. · разделов {len(cfg['sections'])}",
        ]
        for p in cfg["sections"][:20]:
            due = self.shop.state(f"raise:{p['game']}:{p['node']}")
            wait = f"через {(due-now+59)//60} мин." if due > now else "готов"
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
            if items:
                rows.append(
                    [
                        button(
                            "Выключить" if cfg.get("faq") else "Включить", "toggle:faq"
                        )
                    ]
                )
        self.keys = list(items)
        self.list_id = secrets.token_hex(4)
        self.kind = kind
        for i, key in enumerate(self.keys[offset : offset + 8], offset):
            rows.append([button(key[:50], f"item:{self.list_id}:{i}")])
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
            if flag == "faq" and (not cfg["answers"] or not cfg.get("chat")):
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
            "faq": "Бот будет писать покупателям при точном совпадении вопроса.",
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
        if action == "interval":
            return screen(
                "Интервал между попытками. Минимум 60 минут. Уже назначенные паузы сохраняются.",
                [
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
        if action == "question":
            return self.ask(
                "question",
                "Введи вопрос покупателя. Бот сравнит фразу целиком без учёта регистра.",
            )
        if action == "add":
            self.product = {}
            return self.next_field()
        if action in ("item", "delete", "edit", "empty"):
            token, idx = arg.split(":")
            if token != self.list_id:
                raise ValueError()
            name = self.keys[int(idx)]
            item = cfg[self.kind][name]
            dest = "products" if self.kind == "products" else "faq"
            if action == "delete":
                del cfg[self.kind][name]
                if not cfg[self.kind]:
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
                    return self.ask("answer", "Пришли новый ответ.")
                self.product = {"sku": name}
                return self.next_field()
            rows = [
                [button("Изменить", "edit:" + arg), button("Удалить", "delete:" + arg)]
            ]
            if dest == "faq":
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

    def input(self, key, text):
        cfg = self.snapshot()
        try:
            if not 1 <= len(text) <= 500:
                raise ValueError()
            if key == "minutes":
                m = number(text)
                if not 60 <= m <= 10080:
                    raise ValueError()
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
                self.question = text.casefold()
                return self.ask("answer", "Каким текстом отвечать покупателю?")
            if key == "answer":
                for existing in list(cfg["answers"]):
                    if existing.casefold().strip() == self.question.casefold().strip():
                        del cfg["answers"][existing]
                cfg["answers"][self.question] = text
                return self.suggest(
                    cfg, f"Сохранить автоответ?\n{self.question}\n{text}", "faq"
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
