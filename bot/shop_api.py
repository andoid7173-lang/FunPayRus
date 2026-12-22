"""Small, opt-in adapter for the Russian FunPay web interface."""

import json
import os
import re
import secrets
import time
from urllib.parse import urlsplit, parse_qs

import requests
from bs4 import BeautifulSoup


def require(condition):
    if not condition:
        raise ValueError("Unexpected FunPay response")


def html(raw):
    return BeautifulSoup(raw, "html.parser")


def message_body(msg):
    """Return text and the presence of actual media, never the chat header."""
    raw = msg.get("html")
    soup = html(raw if isinstance(raw, str) else "")
    media = bool(
        soup.select_one(
            ".chat-img-link, .chat-msg-image, .chat-file-link, .chat-msg-file, .chat-attachment, video, audio"
        )
        or msg.get("image")
        or msg.get("file")
    )
    body = soup.select_one(
        ".chat-msg-text, .message-text, .chat-message-text, [data-role='message-text']"
    )
    if body is None:
        body = soup.select_one(".chat-msg-body")
    if body is not None:
        for junk in body.select(
            ".media-user-name, .chat-msg-author, .chat-msg-date, .chat-msg-time, .chat-img-link, .chat-file-link, time, script, style, .chat-msg-quote, .quote, .badge"
        ):
            junk.decompose()
        for br in body.find_all("br"):
            br.replace_with("\n")
        for img in body.find_all("img"):
            if img.get("alt") and not media:
                img.replace_with(img["alt"])
        text = body.get_text().strip()
        if text:
            return text, media
    for field in ("text", "message_text", "content"):
        value = msg.get(field)
        if (
            isinstance(value, str)
            and value.strip()
            and not re.search(r"<[a-zA-Z/][^>]*>", value)
        ):
            return value.strip(), media
    return "", media


class UnconfirmedSend(Exception):
    """The write may have succeeded. Never retry automatically."""


class Web:
    def __init__(self, seller):
        self.seller = seller
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.cookies.set(
            "golden_key", os.environ["FUNPAY_GOLDEN_KEY"], domain="funpay.com", path="/"
        )
        if os.getenv("FUNPAY_USER_AGENT"):
            self.session.headers["User-Agent"] = os.environ["FUNPAY_USER_AGENT"]
        page = self.page("")
        self.username = page.select_one(".user-link-name").get_text(strip=True)[:60]
        self.games = {}
        for item in page.select(".promo-game-item"):
            title = item.select_one(".game-title[data-id]")
            if not title or not title["data-id"].isdigit():
                continue
            for link in item.select("a[href]"):
                node = self.node_id(link["href"])
                if node:
                    self.games[node] = int(title["data-id"])

    @staticmethod
    def node_id(link):
        path = urlsplit(link).path
        match = re.fullmatch(r"/(?:[a-z]{2}/)?lots/([1-9][0-9]{0,11})/?", path)
        return int(match[1]) if match else None

    def my_sections(self):
        page = self.page(f"users/{self.seller}/")
        found = {}
        for link in page.select(".offer-list-title-container h3 a[href]"):
            node = self.node_id(link["href"])
            if node and self.games.get(node):
                found[node] = {
                    "node": node,
                    "game": self.games[node],
                    "name": " ".join(link.stripped_strings)[:55],
                }
        return list(found.values())

    def request(self, path, data=None, ajax=True):
        headers = {"X-Requested-With": "XMLHttpRequest"} if ajax else {}
        res = self.session.request(
            "GET" if data is None else "POST",
            "https://funpay.com/" + path,
            data=data,
            headers=headers,
            timeout=12,
            allow_redirects=False,
        )
        require(res.status_code == 200)
        return res.json() if ajax else html(res.content.decode())

    def page(self, path):
        page = self.request(path, ajax=False)
        app = json.loads(page.body["data-app-data"])
        uid = int(app["userId"])
        require(uid > 0 and page.select_one(".user-link-name"))
        if self.seller is None:
            self.seller = uid
        require(uid == self.seller)
        self.token = app["csrf-token"]
        require(self.token)
        return page

    def runner(self, obj, action=None):
        data = {
            "objects": json.dumps([obj]),
            "csrf_token": self.token,
            "request": json.dumps(action) if action else "false",
        }
        result = self.request("runner/", data)
        require(not result.get("error"))
        return result

    def chats(self):
        self.previews = {}
        result = self.runner(
            dict(
                type="chat_bookmarks",
                id=self.seller,
                tag=secrets.token_hex(4),
                data=False,
            )
        )
        block = next(
            (o for o in result["objects"] if o["type"] == "chat_bookmarks"), None
        )
        if not block:
            return
        for link in html(block["data"]["html"]).select("a.contact-item.unread"):
            node = int(link["data-id"])
            name = link.select_one(".media-user-name")
            if not name or node <= 0:
                continue
            preview = link.select_one(".contact-item-message")
            if preview:
                self.previews[node] = preview.get_text(" ", strip=True)[:250]
            yield node, name.get_text(strip=True)

    def history(self, node):
        chat = self.request(
            f"chat/history?node={node}&last_message=999999999999999999"
        )["chat"]
        name = chat["node"]["name"]
        require(re.fullmatch(r"users-\d+-\d+", name))
        users = set(map(int, name.split("-")[1:]))
        require(self.seller in users and len(users) == 2)
        return (users - {self.seller}).pop(), sorted(
            chat["messages"], key=lambda m: int(m["id"])
        )

    def _matches(self, messages, after, text):
        """Require a new seller message, even when the response repeats history."""

        def canonical(value):
            return value.replace("\r\n", "\n").replace("\xa0", " ").strip()

        for msg in messages:
            try:
                if int(msg["id"]) <= after or int(msg["author"]) != self.seller:
                    continue
                value, _ = message_body(msg)
                if value and canonical(value) == canonical(text):
                    return int(msg["id"])
            except (TypeError, KeyError, ValueError):
                continue
        return False

    def send(self, node, text, expected_peer=None):
        # Establish the boundary BEFORE the only write. A prior identical reply
        # must never count as confirmation of the current attempt.
        peer, before = self.history(node)
        require(expected_peer is None or peer == expected_peer)
        after = max((int(m["id"]) for m in before), default=0)
        data = dict(node=node, last_message=-1, content="")
        try:
            result = self.runner(
                dict(type="chat_node", id=node, tag="00000000", data=data),
                dict(action="chat_message", data=dict(data, content=text)),
            )
            for obj in result.get("objects", []):
                if obj.get("type") == "chat_node" and str(obj.get("id")) == str(node):
                    receipt = self._matches(obj["data"]["messages"], after, text)
                    if receipt:
                        return receipt
        except (
            requests.RequestException,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
        ):
            # A timeout or incomplete response can occur after acceptance.
            pass
        for delay in (0.4, 1.2):
            time.sleep(delay)
            try:
                actual, messages = self.history(node)
                if actual != peer:
                    break
                receipt = self._matches(messages, after, text)
                if receipt:
                    return receipt
            except (
                requests.RequestException,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
            ):
                continue
        raise UnconfirmedSend()

    def paid_chat(self, order):
        from bot.orders import order_url

        require(order_url(order.order_id) and order.status == "paid" and order.buyer)
        page = self.page(f"orders/{order.order_id}/")
        require(
            any("Продажи" in a.get_text() for a in page.select("ul.logged li.active a"))
        )
        require(
            page.select_one("h1")
            and re.search(
                r"#" + re.escape(order.order_id) + r"(?![A-Za-z0-9_-])",
                page.h1.get_text(),
            )
        )
        require(
            any(
                s.get_text(strip=True) in ("Оплачен", "Оплачено")
                for s in page.select(
                    "h1 .text-info, .order-status, .order-header .text-info"
                )
            )
        )
        require(
            not page.select_one(
                ".order-status.text-warning, h1 .text-warning, h1 .text-success, .order-status.text-success"
            )
        )
        buyer = page.select_one(".chat-header .media-user-name a")
        require(buyer.get_text(strip=True) == order.buyer)
        uid = int(re.fullmatch(r"/users/(\d+)/?", urlsplit(buyer["href"]).path)[1])
        require(uid != self.seller and uid > 0)
        node = int(
            page.select_one(
                ".chat[data-id], .chat-root[data-id], .chat.chat-float[data-id]"
            )["data-id"]
        )
        require(node > 0)
        return node, uid, page

    def recipient(self, order, product):
        node, uid, page = self.paid_chat(order)
        params = {
            p.h5.get_text(strip=True): p for p in page.select(".param-item") if p.h5
        }
        require(params["Краткое описание"].div.get_text(strip=True) == product["title"])
        require(params["Сумма"].div.get_text(" ", strip=True) == product["amount"])
        require(
            "Количество" not in params
            or params["Количество"].div.get_text(strip=True) == "1"
        )
        require(self.history(node)[0] == uid)
        return node

    def raise_lot(self, product):
        node = product["node"]
        result = self.request(
            "lots/raise",
            {
                "game_id": product["game"],
                "node_id": node,
                "node_ids[]": [node],
                "csrf_token": self.token,
            },
        )
        require(isinstance(result, dict))
        msg = html(str(result.get("msg") or "")).get_text(" ", strip=True).casefold()
        if result.get("error") or re.search(
            r"подождите|через|please wait|зачекайте", msg
        ):
            # An ambiguous response must never produce a short retry.
            require(not re.search(r"\d[.,]\d|\d+\s*(?:дн|день|сут|day)", msg))
            units = (
                (3600, r"час(?:а|ов)?|годин(?:а|и|у)?|hours?|hrs?"),
                (60, r"мин(?:ут(?:а|у|ы)?)?|хвилин(?:а|и|у)?|min(?:utes?|s)?"),
                (1, r"сек(?:унд(?:а|у|ы|и)?)?|sec(?:onds?|s)?"),
            )
            total = 0
            for scale, pattern in units:
                parts = re.findall(r"(?<![\d.,])(\d+)\s*(?:" + pattern + r")\b", msg)
                require(len(parts) <= 1)
                if parts:
                    total += int(parts[0]) * scale
            require(0 < total <= 7 * 86400)
            return total + 60
        require(not result.get("modal") and not result.get("html"))
        require(
            result.get("success")
            or result.get("error") is False
            or result.get("error") == 0
            or re.search(r"подняты|подняли|поднято|successfully raised", msg)
        )
        return 0

    def prices(self, product):
        page = self.page(f"lots/{product['node']}/")
        for a in page.select("a.tc-item[href]"):
            seller = a.select_one(".media-user-name")
            title = a.select_one(".tc-desc-text")
            price = a.select_one(".tc-price[data-s]")
            if not (seller and title and price):
                continue
            if seller.get_text(strip=True) == page.select_one(
                ".user-link-name"
            ).get_text(strip=True):
                continue
            if str(product["lot"]) in parse_qs(urlsplit(a["href"]).query).get("id", []):
                continue
            if (
                product["match"].casefold() in title.get_text().casefold()
                and "₽" in price.get_text()
            ):
                yield price["data-s"]

    def disable(self, product):
        lot = str(product["lot"])
        form = html(self.request("lots/offerEdit?offer=" + lot)["html"])
        require(form.select_one("[name=offer]")["value"] == lot)
        title = form.find(attrs={"name": "fields[summary][ru]"})
        require(title and title.get("value", title.text) == product["title"])
        require(not form.select_one("input[type=file], [name=auto_delivery][checked]"))
        active = form.select_one("input[type=checkbox][name=active]")
        require(active is not None)
        if not active.has_attr("checked"):
            return False
        fields = []
        for tag in form.select("input[name], textarea[name], select[name]"):
            name = tag["name"]
            if name in ("active", "csrf_token", "location") or tag.has_attr("disabled"):
                continue
            if tag.get("type") in ("checkbox", "radio") and not tag.has_attr("checked"):
                continue
            if tag.name == "select":
                options = tag.select("option[selected]") or tag.select("option")[:1]
                fields.extend((name, opt["value"]) for opt in options)
            else:
                fields.append(
                    (
                        name,
                        (
                            tag.text
                            if tag.name == "textarea"
                            else tag.get(
                                "value", "on" if tag.get("type") == "checkbox" else ""
                            )
                        ),
                    )
                )
        fields.extend(
            [("active", ""), ("location", "trade"), ("csrf_token", self.token)]
        )
        result = self.request("lots/offerSave", fields)
        require(result and not result.get("error"))
        check = html(self.request("lots/offerEdit?offer=" + lot)["html"])
        box = check.select_one("input[type=checkbox][name=active]")
        require(box is not None and not box.has_attr("checked"))
        return True
