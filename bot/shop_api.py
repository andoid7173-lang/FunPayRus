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
            yield int(link["data-id"]), link.select_one(".media-user-name").get_text(
                strip=True
            )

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
                body = html(msg["html"]).select_one(".message-text")
                if body is None:
                    continue
                for br in body.find_all("br"):
                    br.replace_with("\n")
                if canonical(body.get_text()) == canonical(text):
                    return True
            except (TypeError, KeyError, ValueError):
                continue
        return False

    def send(self, node, text):
        # Establish the boundary BEFORE the only write. A prior identical reply
        # must never count as confirmation of the current attempt.
        peer, before = self.history(node)
        after = max((int(m["id"]) for m in before), default=0)
        data = dict(node=node, last_message=-1, content="")
        try:
            result = self.runner(
                dict(type="chat_node", id=node, tag="00000000", data=data),
                dict(action="chat_message", data=dict(data, content=text)),
            )
            for obj in result.get("objects", []):
                if obj.get("type") == "chat_node" and str(obj.get("id")) == str(node):
                    if self._matches(obj["data"]["messages"], after, text):
                        return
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
                if self._matches(messages, after, text):
                    return
            except (
                requests.RequestException,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
            ):
                continue
        raise UnconfirmedSend()

    def recipient(self, order, product):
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
        params = {
            p.h5.get_text(strip=True): p for p in page.select(".param-item") if p.h5
        }
        require(params["Краткое описание"].div.get_text(strip=True) == product["title"])
        require(params["Сумма"].div.get_text(" ", strip=True) == product["amount"])
        require(
            "Количество" not in params
            or params["Количество"].div.get_text(strip=True) == "1"
        )
        node = int(
            page.select_one(
                ".chat[data-id], .chat-root[data-id], .chat.chat-float[data-id]"
            )["data-id"]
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
        if result.get("error"):
            # Never shorten the configured interval on an unknown cooldown.
            msg = str(result.get("msg", ""))
            delays = re.findall(r"(\d+)\s*(час|мин|сек)", msg)
            require(delays)
            return (
                sum(
                    int(n) * {"час": 3600, "мин": 60, "сек": 1}[unit]
                    for n, unit in delays
                )
                + 60
            )
        require(
            isinstance(result, dict)
            and ("error" in result or result.get("success") or result.get("msg"))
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
