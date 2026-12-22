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


def render(template, *, name, peer, node, seller, message, sales, now, web=None):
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
        message=message,
        sales=sales,
        now=datetime.now(MOSCOW).timestamp(),
    )


MENU_DEFAULTS = {
    "welcome": "👋 {hello}, {user}! Добро пожаловать в {seller}.",
    "call": "🔔 {user}, вызов принят. Опишите вопрос в этом чате, чтобы продавец мог помочь.",
}
MENU_COMMANDS = (
    "💬 Отправьте одну из команд отдельным сообщением\n"
    "!помощь — показать меню\n"
    "!заказ — проверить свой заказ\n"
    "!продавец — позвать продавца"
)
CALL = "menu:call"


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


def menu_text(cfg, key):
    body = cfg.get("menu_" + key, MENU_DEFAULTS[key])
    return body + "\n\n" + MENU_COMMANDS if key == "welcome" else body


def buyer_rule(cfg, node, text, first):
    if menu_active(cfg, node):
        command = text.strip().casefold().rstrip(".!?")
        if command in ("!продавец", "!оператор", "!seller"):
            return MenuRule(CALL, menu_text(cfg, "call"))
        if command in ("!заказ", "!order") or ORDER_REQUEST.fullmatch(text.strip()):
            return MenuRule("menu:order", EXAMPLES["Статус заказа"][1])
        if command in ("!помощь", "!меню", "!help", "помощь", "меню"):
            return MenuRule("menu:help", menu_text(cfg, "welcome"))
        if first or cfg["buyer_menu"] > 0:
            return MenuRule("menu:welcome", menu_text(cfg, "welcome"))
    return match_rule(cfg, text, first)
