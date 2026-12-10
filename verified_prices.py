"""Optional, generic check of a listing against the retailer page's structured data."""
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
import json
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from live_prices import words


class StructuredData(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts, self.current = [], None

    def handle_starttag(self, tag, attrs):
        if tag == "script" and (dict(attrs).get("type") or "").lower() == "application/ld+json":
            self.current = []

    def handle_data(self, data):
        if self.current is not None:
            self.current.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self.current is not None:
            try:
                self.scripts.append(json.loads("".join(self.current)))
            except ValueError:
                pass
            self.current = None


def nodes(data):
    if isinstance(data, list):
        for item in data:
            yield from nodes(item)
    elif isinstance(data, dict):
        yield data
        for key in ("@graph", "mainEntity", "hasVariant"):
            yield from nodes(data.get(key))


def verify_page(html, query, currency, amount):
    parser = StructuredData()
    parser.feed(html)
    products = [n for n in nodes(parser.scripts) if "Product" in str(n.get("@type"))]
    if not products:
        return "No structured price data on the page"
    matches = [p for p in products if words(query) <= words(str(p.get("name")))]
    if not matches:
        return "Page shows a different product or variant"
    for product in matches:
        for offer in nodes(product.get("offers")):
            state = str(offer.get("availability"))
            condition = str(offer.get("itemCondition") or "NewCondition")
            if offer.get("priceCurrency") != currency or not state.endswith("InStock") or not condition.endswith("NewCondition"):
                continue
            try:
                price = Decimal(str(offer.get("price")))
            except InvalidOperation:
                continue
            return "Confirmed on retailer page" if price == amount else f"Retailer page shows {currency} {price}"
    return "Page does not show it as new and in stock"


def check_page(offer, query):
    url = urlsplit(offer.link)
    if url.scheme != "https" or (url.hostname or "").endswith("google.com"):
        return "No direct retailer link to check"
    try:
        with urlopen(Request(offer.link, headers={"User-Agent": "Mozilla/5.0 PriceScope"}), timeout=6) as page:
            html = page.read(2_000_000).decode("utf-8", errors="replace")
    except HTTPError as error:
        return f"Retailer blocked the check (HTTP {error.code})"
    except TimeoutError:
        return "Retailer page timed out"
    except (OSError, ValueError):
        return "Could not reach the retailer page"
    return verify_page(html, query, offer.currency, offer.amount)
