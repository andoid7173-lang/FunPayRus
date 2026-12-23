"""Small, non-executable templates and buyer-triggered rules."""

from typing import NamedTuple
from datetime import datetime, timezone, timedelta
import re
from urllib.parse import urlsplit
from bot.inbox import clean
from bot.orders import Order, order_url

MOSCOW = timezone(timedelta(hours=3))
TOKEN = re.compile(r"\{([\w]+)\}|\(([\w]+)\)|\[([\w]+)\]|\$([\w]+)")
ALIASES = {
    "username": "user",
    "buyer": "user",
    "юзер": "user",
    "пользователь": "user",
    "order_name": "product",
    "order_title": "product",
    "order_price": "price",
    "order_status": "status",
    "shop": "seller",
    "имя": "user",
    "ник": "user",
    "buyer_id": "user_id",
    "id": "user_id",
    "заказ": "order",
    "товар": "product",
    "title": "product",
    "цена": "price",
    "сумма": "price",
    "amount": "price",
    "статус": "status",
    "link": "order_url",
    "order_link": "order_url",
    "дата": "date",
    "время": "time",
    "магазин": "seller",
}
ORDER_FIELDS = {"order", "order_id", "order_url", "price", "product", "status"}
STATES = {
    "paid": "отмечен оплаченным на FunPay",
    "closed": "закрыт",
    "refunded": "возврат",
    "unknown": "уточняется",
}
EXAMPLES = {
    "Приветствие": (
        "@first",
        "{hello}, {user}! Вы в магазине {seller}. Чем могу помочь?",
    ),
    "Статус заказа": (
        "!заказ | !order | *статус заказа",
        "{user}, заказ {order} — {status}.\n{product} · {price}\n{order_url}",
    ),
    "Вопрос о наличии": (
        "*в наличии | *есть в продаже",
        "Привет, {user}! Какой именно лот вас интересует?",
    ),
    "Как получить": (
        "*как получить | *где товар",
        "{user}, проверьте переписку и страницу покупки. Если товара нет, пришлите номер заказа.",
    ),
    "Любой другой вопрос": (
        "@any",
        "{user}, спасибо за сообщение! Если вопрос о покупке, укажите номер заказа.",
    ),
    "Помощь": (
        "!помощь | !help",
        "{user}, опишите вопрос здесь. Если он о покупке, укажите номер заказа на FunPay.",
    ),
}


ORDER_REQUEST = re.compile(r"!(заказ|order)\s+#?([a-z0-9_-]{4,64})[.!?]?", re.I)


def normalized(text):
    return " ".join(text.casefold().replace("ё", "е").split()).strip(" .,!?:;…")


def valid_trigger(key):
    if not isinstance(key, str) or not key.strip() or len(key) > 500:
        return False
    if key in ("@first", "@any"):
        return True
    parts = key.split("|")
    return len(parts) <= 20 and all(
        normalized(p.strip().lstrip("*")) and p.strip() not in ("@first", "@any")
        for p in parts
    )


def match_rule(cfg, text, first=False):
    """Exact match, longest keyword phrase, then optional first-contact greeting."""
    specific = ORDER_REQUEST.fullmatch(text.strip())
    norm = normalized(text)
    if not norm:
        return None
    best = None
    rank = (-1, -1)
    disabled = set(cfg.get("faq_disabled", []))
    for key, template in cfg.get("answers", {}).items():
        if key in disabled:
            continue
        if key == "@any":
            if best is None:
                best = (key, template)
            continue
        if key == "@first":
            if first and rank < (0, 0):
                best, rank = (key, template), (0, 0)
            continue
        for part in key.split("|"):
            part = part.strip()
            phrase = part.startswith("*")
            pattern = normalized(part[1:] if phrase else part)
            if not pattern:
                continue
            if phrase:
                if not re.search(r"(?<!\w)" + re.escape(pattern) + r"(?!\w)", norm):
                    continue
            elif norm != pattern and not (
                specific and part.casefold() == "!" + specific[1].casefold()
            ):
                continue
            score = (1 if phrase else 2, len(pattern))
            if score > rank:
                best, rank = (key, template), score
    return best


def token_name(m):
    key = next(x for x in m.groups() if x is not None).casefold()
    return ALIASES.get(key, key)


def resolve_order(sales, peer, name, web=None):
    """Do not disclose purchase data on a nickname match alone."""
    if sales is None:
        return None, "unknown"
    matches = [
        (uid, o)
        for uid, o in sales
        if (
            uid == peer
            if uid is not None
            else name and name.strip().casefold() == o.buyer.strip().casefold()
        )
        and order_url(o.order_id)
    ]
    if not matches:
        return None, "missing"
    paid = [pair for pair in matches if pair[1].status == "paid"]
    if len(paid or matches) != 1:
        return None, "many"
    uid, order = (paid or matches)[0]
    if uid is None:
        try:
            page = web.page("orders/" + order.order_id + "/")
            buyer = page.select_one(".chat-header .media-user-name a[href]")
            if not re.fullmatch(rf"/users/{peer}/?", urlsplit(buyer["href"]).path):
                return None, "unknown"
            if buyer.get_text(strip=True).casefold() != name.strip().casefold():
                return None, "unknown"
        except Exception:
            return None, "unknown"
    return order, "ok"


def render(
    template, *, name, peer, node, seller, message, sales, now, web=None, seller_id=None
):
    """Single pass. Never execute expressions, expand user text or read secrets."""
    dt = datetime.fromtimestamp(now, MOSCOW)
    nickname = clean(name, 70) or "покупатель"
    values = {
        "user": nickname,
        "user_id": str(peer),
        "chat_id": str(node),
        "seller": (
            clean(seller, 70) if isinstance(seller, str) and seller else "магазин"
        ),
        "date": dt.strftime("%d.%m.%Y"),
        "time": dt.strftime("%H:%M"),
        "hello": (
            "Доброе утро"
            if 5 <= dt.hour < 12
            else (
                "Добрый день"
                if 12 <= dt.hour < 18
                else "Добрый вечер" if 18 <= dt.hour < 23 else "Доброй ночи"
            )
        ),
        "message": clean(message, 250),
        "profile": f"https://funpay.com/users/{peer}/",
        "seller_url": (
            f"https://funpay.com/users/{seller_id}/"
            if seller_id
            else "профиль продавца"
        ),
        "chat_url": f"https://funpay.com/chat/?node={node}",
    }
    if any(token_name(m) in ORDER_FIELDS for m in TOKEN.finditer(template)):
        requested = ORDER_REQUEST.fullmatch(message.strip())
        if requested and sales is not None:
            sales = [
                (uid, o)
                for uid, o in sales
                if o.order_id.casefold() == requested[2].casefold()
            ]
        o, reason = resolve_order(sales, peer, name, web)
        if not o:
            why = {
                "many": "вижу несколько заказов",
                "missing": "не вижу заказа на первой странице продаж",
                "unknown": "пока не могу уточнить статус заказа",
            }[reason]
            return f"{nickname}, {why}. Уточните номер заказа в чате FunPay."
        values.update(
            order="#" + o.order_id,
            order_id=o.order_id,
            order_url=order_url(o.order_id),
            price=clean(o.price, 60) or "сумма не указана",
            product=clean(o.description, 180) or "товар не указан",
            status=STATES.get(o.status, "уточняется"),
        )
    template = re.sub(r"#(?=\{order\}|\(order\)|\[order\])", "", template, flags=re.I)
    result = TOKEN.sub(lambda m: values.get(token_name(m), m[0]), template).strip()
    if not result or len(result) > 1500:
        raise ValueError("Reply length")
    return result


def preview(template, message="Тест", paid=True):
    sales = (
        [(42, Order("DEMO1234", "paid", "Ключ игры", "Player", "500 ₽"))]
        if paid
        else []
    )
    return render(
        template,
        name="Player",
        peer=42,
        node=77,
        seller="DemoShop",
        seller_id=99,
        message=message,
        sales=sales,
        now=datetime.now(MOSCOW).timestamp(),
    )


MENU_DEFAULTS = {
    "night": "🌙 {user}, сейчас продавец отдыхает. Оставьте вопрос в чате, чтобы он мог ответить позже.",
    "welcome": "👋 {hello}, {user}! Добро пожаловать в {seller}.",
    "call": "🔔 {user}, вызов принят. Опишите вопрос в этом чате, чтобы продавец мог помочь.",
}
CALL = "menu:call"
COMMANDS = {
    "товары": (
        "Ассортимент",
        "Актуальные предложения — {seller_url} Если ищете конкретный товар, напишите !продавец.",
    ),
    "цены": (
        "Актуальные цены",
        "Цена указана на странице каждого предложения. Для уточнения напишите !продавец.",
    ),
    "инструкция": (
        "Как получить товар",
        "Откройте покупку на FunPay и проверьте описание и чат заказа. Нужна помощь? Напишите !продавец.",
    ),
    "гарантия": (
        "Условия гарантии",
        "Условия зависят от предложения. Проверьте описание лота или уточните условия до оплаты через !продавец.",
    ),
    "график": (
        "Время работы",
        "Оставьте вопрос в чате. Чтобы позвать продавца, отправьте !продавец.",
    ),
    "скидка": (
        "Акции",
        "Уточнить наличие скидки на конкретный товар можно через !продавец.",
    ),
}
RESERVED = {
    "помощь",
    "меню",
    "help",
    "заказ",
    "order",
    "продавец",
    "оператор",
    "seller",
    "статус",
}
STATES_SELLER = {
    "online": "🟢 Работаю",
    "vacation": "🏖 В отпуске",
    "away": "🟡 Отошёл",
    "sleep": "🌙 Сплю",
    "auto": "По расписанию",
    "unset": "Статус не указан",
}
ALERTS = {"smart": "Только важное", "all": "Все сообщения", "calls": "Вызовы и диалоги"}


def alert_mode(cfg):
    return cfg.get("chat_alerts") or (
        "calls"
        if cfg.get("calls_only")
        else "smart" if cfg.get("buyer_menu") else "all"
    )


def commands(cfg):
    return {**COMMANDS, **cfg.get("commands", {})}


def validate_options(cfg):
    until = cfg.get("busy_until", 0)
    if type(until) is not int or not 0 <= until <= 4102444800:
        raise ValueError()
    if (
        cfg.get("seller_status", "unset") not in STATES_SELLER
        or cfg.get("chat_alerts", "smart") not in ALERTS
    ):
        raise ValueError()
    if "work_hours" in cfg:
        bounds = cfg["work_hours"]
        if (
            not isinstance(bounds, list)
            or len(bounds) != 2
            or bounds[0] == bounds[1]
            or any(type(v) is not int or not 0 <= v < 1440 for v in bounds)
        ):
            raise ValueError()
    reminder = cfg.get("reminder", 0)
    if type(reminder) is not int or reminder not in (0, 5, 10, 15):
        raise ValueError()
    hours = cfg.get("night_hours", [23, 9])
    if (
        not isinstance(hours, list)
        or len(hours) != 2
        or hours[0] == hours[1]
        or any(type(h) is not int or not 0 <= h <= 23 for h in hours)
    ):
        raise ValueError()
    if not isinstance(cfg.get("commands", {}), dict) or len(commands(cfg)) > 14:
        raise ValueError()
    for name, pair in commands(cfg).items():
        if (
            not re.fullmatch(r"[а-яёa-z0-9_]{1,16}", name)
            or name in RESERVED
            or not isinstance(pair, (tuple, list))
            or len(pair) != 2
        ):
            raise ValueError()
        title, body = pair
        if (
            not isinstance(title, str)
            or not 1 <= len(title.strip()) <= 32
            or "\n" in title
            or not isinstance(body, str)
            or not 1 <= len(body.strip()) <= 1200
        ):
            raise ValueError()
    hidden = cfg.get("hidden", [])
    if not isinstance(hidden, list) or any(x not in commands(cfg) for x in hidden):
        raise ValueError()
    if "order_reply" in cfg and not (
        isinstance(cfg["order_reply"], str)
        and 1 <= len(cfg["order_reply"].strip()) <= 1200
    ):
        raise ValueError()


def busy(cfg, now=None):
    until = cfg.get("busy_until", 0)
    return bool(
        until and until > (datetime.now(MOSCOW).timestamp() if now is None else now)
    )


def is_night(cfg, now=None):
    if busy(cfg, now):
        return False
    state = cfg.get("seller_status", "unset")
    if state != "auto":
        return state == "sleep"
    dt = datetime.now(MOSCOW) if now is None else datetime.fromtimestamp(now, MOSCOW)
    if "work_hours" in cfg:
        opening, closing = cfg["work_hours"]
        return (dt.hour * 60 + dt.minute - opening) % 1440 >= (closing - opening) % 1440
    start, end = cfg.get("night_hours", [23, 9])
    hour = dt.hour
    return start <= hour < end if start < end else hour >= start or hour < end


def seller_status(cfg, now=None):
    state = cfg.get("seller_status", "unset")
    if busy(cfg, now):
        state = "busy"
        label = (
            "🟠 Занят до "
            + datetime.fromtimestamp(cfg["busy_until"], MOSCOW).strftime("%H:%M")
            + " МСК"
        )
    elif state == "vacation":
        return STATES_SELLER[state]
    elif state != "auto":
        label = STATES_SELLER[state]
    elif "work_hours" in cfg:
        label = "🌙 Вне рабочих часов" if is_night(cfg, now) else "🟢 Рабочее время"
    if "work_hours" in cfg:
        hours = "–".join(f"{m//60:02}:{m%60:02}" for m in cfg["work_hours"])
        schedule = f"🕐 Ежедневно {hours} МСК"
        if cfg["work_hours"][1] < cfg["work_hours"][0]:
            schedule += (
                " (до полуночи)" if not cfg["work_hours"][1] else " (до следующего дня)"
            )
        return schedule if state == "unset" else schedule + " · " + label
    if state != "auto":
        return label
    start, end = cfg.get("night_hours", [23, 9])
    night = is_night(cfg, now)
    return (
        "🌙 Ночной режим" if night else "☀️ Дневной режим"
    ) + f" · ночные часы {start:02}:00–{end:02}:00 МСК"


class MenuRule(NamedTuple):
    trigger: str
    template: str


def valid_menu_text(text):
    return (
        isinstance(text, str)
        and 1 <= len(text.strip()) <= 800
        and not any(token_name(m) in ORDER_FIELDS for m in TOKEN.finditer(text))
    )


def menu_active(cfg, node):
    target = cfg.get("buyer_menu", 0)
    return target == -1 or (target > 0 and target == node)


def menu_text(cfg, key, now=None):
    if key == "welcome" and is_night(cfg, now):
        key = "night"
    body = cfg.get("menu_" + key, MENU_DEFAULTS[key])
    if key == "welcome" and (busy(cfg, now) or cfg.get("seller_status") == "vacation"):
        body = "👋 {user}, оставьте вопрос в чате. Ответ может занять больше времени."
    status = seller_status(cfg, now)
    if key in ("welcome", "night"):
        # Old greetings sometimes contain an entire manually pasted command list.
        if len(set(re.findall(r"![а-яёa-z0-9_]+", body.casefold()))) >= 2:
            body = MENU_DEFAULTS[key]
        rows = ["!помощь — меню", "!заказ — статус заказа"]
        rows.extend(
            f"!{name} — {title}"
            for name, (title, _) in commands(cfg).items()
            if name not in cfg.get("hidden", [])
        )
        rows.append("!статус — статус продавца")
        rows.append("!продавец — позвать продавца")
        listing = "\n".join(rows)
        if len(body) + len(listing) + len(status) > 1440:
            body = MENU_DEFAULTS[key]
        body += "\n\n" + listing
    if (
        busy(cfg, now)
        or cfg.get("work_hours")
        or cfg.get("seller_status", "unset") != "unset"
    ):
        body += "\n\n" + status
    return body


def buyer_rule(cfg, node, text, first, now=None):
    if menu_active(cfg, node):
        command = text.strip().casefold().rstrip(".!?")
        if command in ("!продавец", "!оператор", "!seller"):
            return MenuRule(CALL, menu_text(cfg, "call", now))
        if command in ("!заказ", "!order") or ORDER_REQUEST.fullmatch(text.strip()):
            return MenuRule(
                "menu:order", cfg.get("order_reply", EXAMPLES["Статус заказа"][1])
            )
        if command in ("!помощь", "!меню", "!help", "помощь", "меню"):
            return MenuRule("menu:help", menu_text(cfg, "welcome", now))
        if command == "!статус":
            return MenuRule("menu:status", seller_status(cfg, now))
        if command.startswith("!"):
            name = command[1:]
            if name in commands(cfg) and name not in cfg.get("hidden", []):
                template = commands(cfg)[name][1]
                if name == "график" and (
                    busy(cfg, now)
                    or cfg.get("work_hours")
                    or cfg.get("seller_status", "unset") != "unset"
                ):
                    template = seller_status(cfg, now) + "\n" + template
                return MenuRule("cmd:" + name, template)
            legacy = match_rule(cfg, text, False)
            if legacy and legacy[0] != "@any" and name not in cfg.get("hidden", []):
                return legacy
            return MenuRule(
                "menu:unknown",
                "Команда не найдена. Напишите !помощь, чтобы увидеть список.",
            )
        if first or cfg["buyer_menu"] > 0:
            return MenuRule("menu:welcome", menu_text(cfg, "welcome", now))
    return match_rule(cfg, text, first)
