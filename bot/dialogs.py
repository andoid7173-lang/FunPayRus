"""Private seller topics and on-demand FunPay history. No message archive on disk."""

import threading

from bot.commands import btn
from bot.telegram_api import TelegramError


class Dialogs:
    def __init__(self, shop, api, bot_id):
        self.shop, self.api = shop, api
        self.key = f"dialogs:{shop.owner}:{bot_id}"
        self.lock = threading.Lock()

    @property
    def enabled(self):
        return bool(self.shop.state(self.key))

    def enable(self, on):
        if on:
            me = self.api.call("getMe")
            if not me.get("has_topics_enabled"):
                self.api.call(
                    "setMySettings",
                    {
                        "has_topics_enabled": True,
                        "allows_users_to_create_topics": False,
                        "has_topic_sidebar": True,
                    },
                )
        self.shop.state(self.key, int(on))

    def topic(self, node):
        seller = self.shop.cfg.get("seller")
        peer = self.shop.state(f"peer:{node}")
        if not seller or not peer:
            return None
        key = f"{self.key}:{seller}:{node}:{peer}"
        with self.lock:
            thread = self.shop.state(key)
            if thread:
                return thread
            result = self.api.call(
                "createForumTopic",
                {"chat_id": self.shop.owner, "name": self.shop.chat_label(node)[:128]},
            )
            thread = (
                result.get("message_thread_id") if isinstance(result, dict) else None
            )
            if type(thread) is not int or thread <= 0:
                raise TelegramError("Тема не создана")
            self.shop.state(key, thread)
            return thread

    def node_for(self, thread):
        seller = self.shop.cfg.get("seller")
        if not seller or not thread or not self.enabled:
            return None
        prefix = f"{self.key}:{seller}:"
        with self.shop.stock.connect() as db:
            rows = db.execute(
                "SELECT k FROM shop_state WHERE k LIKE ? AND v=?",
                (prefix + "%", thread),
            ).fetchall()
        if len(rows) != 1:
            return None
        node, peer = map(int, rows[0][0][len(prefix) :].split(":"))
        return node if self.shop.state(f"peer:{node}") == peer else None

    def send(self, node, text, markup):
        if self.enabled:
            thread = None
            try:
                thread = self.topic(node)
                if thread:
                    self.api.send(self.shop.owner, text, markup, thread=thread)
                    return
            except TelegramError as exc:
                if thread and str(exc) == "Telegram API HTTP 400":
                    with self.shop.stock.connect() as db:
                        db.execute(
                            "DELETE FROM shop_state WHERE k LIKE ? AND v=?",
                            (f"{self.key}:%", thread),
                        )
                # A missing topic must not swallow a buyer notification.
                text = "⚠️ Тема недоступна · сообщение в общем чате\n" + text
        self.shop.notify(text, markup)


def history(shop, node, offset):
    from bot.shop_api import Web, message_body

    if not shop.can_connect or not shop.cfg.get("seller"):
        raise ValueError()
    peer = shop.state(f"peer:{node}")
    if not peer:
        raise ValueError()
    seller = shop.cfg["seller"]
    actual, messages = Web(seller).history(node)
    if actual != peer or shop.cfg.get("seller") != seller:
        raise ValueError()
    lines = []
    # Number pages from the latest message. Older messages are shown above newer ones.
    for msg in reversed(messages[-30:]):
        try:
            author = int(msg.get("author"))
        except (ValueError, TypeError):
            continue
        if author not in (peer, seller):
            continue
        name = "Вы" if author == seller else "Покупатель"
        body, media = message_body(msg)
        if media:
            body = (body + " 📎 Вложение").strip()
        body = body or "Текст недоступен"
        if len(body) > 3000:
            body = body[:2950] + "… (полный текст на FunPay)"
        quoted = body.replace("\n", "\n│ ")
        if len(quoted) > 3100:
            quoted = quoted[:3000] + "… (полный текст на FunPay)"
        lines.append(name + "\n│ " + quoted)
    pages = [[]]
    used = 0
    for line in lines:
        if len(pages[-1]) >= 10 or used + len(line) > 3500:
            pages.append([])
            used = 0
        pages[-1].append(line)
        used += len(line) + 2
    offset = min(offset, len(pages) - 1)
    content = (
        "\n\n".join(reversed(pages[offset]))
        or "В доступной истории пока нет сообщений."
    )
    nav = []
    if offset + 1 < len(pages):
        nav.append(btn("‹ Раньше", f"ui:pagechat:{node}:{offset+1}"))
    nav.append(btn("Обновить", f"ui:pagechat:{node}:0"))
    if offset:
        nav.append(btn("Позже ›", f"ui:pagechat:{node}:{offset-1}"))
    actions = [{"text": "Открыть чат", "url": f"https://funpay.com/chat/?node={node}"}]
    if shop.cfg.get("chat"):
        actions.append(btn("✍️ Ответить", f"ui:reply:{node}"))
    return f"💬 {shop.chat_label(node)} · {offset+1}/{len(pages)}\n\n" + content, {
        "inline_keyboard": [nav, actions]
    }
