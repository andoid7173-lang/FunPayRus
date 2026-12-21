"""Private buyer notifications. Never infer payment from chat text."""

import re
from urllib.parse import urlsplit
from bot.orders import Order, order_button


def clean(text, limit):
    return " ".join(
        "".join(c for c in str(text) if c.isprintable() or c.isspace()).split()
    )[:limit]


def sales_page(web):
    page = web.page("orders/trade")
    cards = page.select("a.tc-item")
    if not cards:
        return None
    result = []
    for card in cards:

        def field(selector, limit=120):
            tag = card.select_one(selector)
            return clean(tag.get_text(" ", strip=True), limit) if tag else ""

        oid = field(".tc-order", 80).lstrip("#")
        if not order_button(oid):
            continue
        link = card.select_one('a[href*="/users/"], [data-href*="/users/"]')
        uid = None
        if link:
            path = urlsplit(link.get("data-href") or link.get("href")).path
            match = re.fullmatch(r"/users/([0-9]+)/?", path)
            if match:
                uid = int(match[1])
        buyer = field(".media-user-name", 80)
        if not buyer and not uid:
            continue
        classes = card.get("class", [])
        status = (
            "refunded"
            if "warning" in classes
            else (
                "paid"
                if "info" in classes
                else "closed" if "success" in classes else "unknown"
            )
        )
        result.append(
            (
                uid,
                Order(oid, status, field(".order-desc"), buyer, field(".tc-price", 45)),
            )
        )
    return result or None


def card(node, peer, name, text, sales):
    if type(node) is not int or type(peer) is not int or min(node, peer) <= 0:
        raise ValueError("Invalid private chat")
    name = clean(name, 70)
    lines = [f"💬 {name}  ·  Чат №{node}", f"Покупатель №{peer}", ""]
    rows = [
        [
            {"text": "💬 Открыть чат", "url": f"https://funpay.com/chat/?node={node}"},
            {"text": "👤 Профиль", "url": f"https://funpay.com/users/{peer}/"},
        ]
    ]
    matches = [
        (uid, o)
        for uid, o in sales or []
        if (
            uid == peer
            if uid is not None
            else name and o.buyer.casefold() == name.casefold()
        )
    ]
    paid = [(uid, o) for uid, o in matches if o.status == "paid"]
    if sales is None:
        lines.append("⚪ Статус заказа неизвестен. Проверь продажи.")
    elif paid:
        lines.append(
            f"🟢 Отмечено оплаченными на FunPay · {len(paid)}"
            if len(paid) > 1
            else "🟢 На FunPay отмечен оплаченный заказ"
        )
        lines.append("Перед выдачей проверь оплату в заказе.")
    elif not matches:
        lines.append("💭 Вопрос • на первой странице продаж заказ не найден.")
    else:
        lines.append("⚪ На первой странице нет явно оплаченного заказа.")
    for uid, order in (paid or matches)[:3]:
        label = {
            "refunded": "Возврат",
            "closed": "Закрыт",
            "paid": "Оплачен",
            "unknown": "Статус неясен",
        }[order.status]
        lines.append(
            f"#{order.order_id} · {label} · {order.price or 'сумма не указана'}"
        )
        lines.append(order.description or "Без описания")
        if uid is None:
            lines.append("Совпадение по нику")
        rows.append([order_button(order.order_id)])
    if not paid or len(paid) > 3:
        rows.append(
            [{"text": "📦 Все продажи", "url": "https://funpay.com/orders/trade"}]
        )
    rows.append(
        [
            {"text": "✍️ Ответить", "callback_data": f"ui:reply:{node}"},
            {"text": "🏠 Меню", "callback_data": "m:home"},
        ]
    )
    lines.extend(["", "Сообщение покупателя", "│ " + clean(text, 2300)])
    return "\n".join(lines), {"inline_keyboard": rows}
