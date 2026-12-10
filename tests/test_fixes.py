import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import costs, live_prices, rag_store, verified_prices  # noqa: E401,E402


def item(title):
    return {"title": title, "price": "$999", "extracted_price": 999, "link": "https://shop.example/p"}


def test_storage_spacing_and_long_titles():
    assert live_prices.read_offer(item("Apple iPhone 17 256 GB Black"), "iPhone 17 256GB", "US")
    assert live_prices.read_offer(item("Apple iPhone 17 Pro 256GB"), "iPhone 17 256 GB", "US") is None
    meta = {"product_name": "iPad Pro 11-inch (M5)", "variant": "256GB"}
    assert rag_store._match_score("iPad Pro M5 11 256 GB", meta) > 0


def test_page_check_reasons():
    page = """<script type="application/ld+json">{"@type":"Product","name":"Sony WH-1000XM5 Wireless (Black)",
    "offers":{"priceCurrency":"USD","price":"399","availability":"https://schema.org/InStock"}}</script>"""
    check = lambda html: verified_prices.verify_page(html, "Sony WH-1000XM5", "USD", Decimal(399))
    assert check(page) == "Confirmed on retailer page"
    assert "No structured" in check("<html></html>")


def test_find_prices(monkeypatch):
    monkeypatch.setattr(live_prices, "get_json", lambda *a: {"rates": {"INR": 1, "USD": Decimal("0.01")}})
    offer = live_prices.Offer("US", "USD", Decimal(999), "x", "s", "https://a.example")
    ranked, missing = live_prices.find_prices("x", "IN", ["IN", "US"], "k",
                                             search=lambda q, c, k: ([offer], "") if c == "US" else ([], "none"))
    assert ranked[0][0] == Decimal(99900) and missing == [("IN", "none")]


def test_tax_and_duty():
    assert costs.with_tax(Decimal(100), "US", 8) == 108
    assert costs.after_duty(Decimal(85000), "US", "IN") == Decimal(88850)
    assert costs.after_duty(Decimal(85000), "IN", "IN") == 85000
