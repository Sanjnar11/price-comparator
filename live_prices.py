"""Live shopping comparison. Runs on Python 3.10+ without extra packages."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import re
import sys
from statistics import median
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import urlopen

MARKETS = {
    "IN": ("India", "INR", r"₹|Rs\.?"),
    "US": ("United States", "USD", r"(?:US)?\$"),
    "AE": ("United Arab Emirates", "AED", r"د\.?\s*إ\.?|Dhs?\.?"),
    "GB": ("United Kingdom", "GBP", r"£"),
    "CA": ("Canada", "CAD", r"(?:CA|C)?\$"),
    "AU": ("Australia", "AUD", r"(?:AU|A)?\$"),
    "SG": ("Singapore", "SGD", r"(?:SG|S)?\$"),
    "JP": ("Japan", "JPY", r"[¥￥]|円"),
    "DE": ("Germany", "EUR", r"€"),
    "FR": ("France", "EUR", r"€"),
    "SA": ("Saudi Arabia", "SAR", r"ر\.?\s*س\.?|SR"),
    "QA": ("Qatar", "QAR", r"ر\.?\s*ق\.?|QR"),
    "PK": ("Pakistan", "PKR", r"₨|Rs\.?"),
    "BD": ("Bangladesh", "BDT", r"৳|Tk\.?"),
    "HK": ("Hong Kong", "HKD", r"(?:HK)?\$"),
    "CN": ("China", "CNY", r"[¥￥]|元|RMB"),
    "MY": ("Malaysia", "MYR", r"RM"),
    "TH": ("Thailand", "THB", r"฿|บาท"),
}

ROOT = Path(__file__).resolve().parent
PRODUCT_EXTRAS = re.compile(
    r"\b(?:compatible with|designed for|fits|case|cover|screen protector|replacement|"
    r"charger|cable|bundle|refurbished|renewed|pre-owned|used|open box)\b", re.I
)


PAYMENT_PLAN = re.compile(
    r"\b(?:leas(?:e|ing)|rent(?:al| to own)?|subscription|"
    r"install?ments?|down payment|deposit|monthly|per (?:month|week)|"
    r"\d+[- ]months? (?:plan|subscription|contract)|pay in \d+)\b|/\s*(?:mo\b|month\b|wk\b|week\b)",
    re.I,
)


@dataclass(frozen=True)
class Offer:
    country: str
    currency: str
    amount: Decimal
    title: str
    seller: str
    link: str


class RatesError(ValueError):
    pass


def api_key() -> str:
    key = os.getenv("SERPAPI_KEY", "").strip()
    if key:
        return key
    env_file = ROOT / ".env"
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8-sig").splitlines():
            name, _, value = line.partition("=")
            if name.strip() == "SERPAPI_KEY":
                return value.strip().strip("'\"")
    return ""


def get_json(url: str, params: dict | None = None) -> dict:
    if params:
        url += "?" + urlencode(params)
    with urlopen(url, timeout=25) as response:
        return json.load(response, parse_float=Decimal)


def words(value: str) -> set[str]:
    return set(re.findall(r"[^\W_]+", re.sub(r"(\d+)\s*(gb|tb)\b", r"\1\2", value.casefold())))


YEAR = re.compile(r"20[2-3]\d")
VARIANTS = {"pro", "max", "plus", "mini", "ultra", "lite", "air"}


def read_offer(item: dict, query: str, country: str) -> Offer | None:
    _, currency, symbol = MARKETS[country]
    title = item.get("title") or ""
    query_words = words(query)
    title_words = words(title)

    # A seller may omit the year, but a different year is a mismatch.
    query_years = set()
    for word in query_words:
        if YEAR.fullmatch(word):
            query_years.add(word)

    if query_years:
        for word in title_words:
            if YEAR.fullmatch(word) and word not in query_years:
                return None

    required_words = query_words - query_years
    missing_words = required_words - title_words
    if missing_words:
        return None

    extra_title_words = title_words - query_words
    unexpected_variants = extra_title_words.intersection(VARIANTS)
    if unexpected_variants:
        return None

    title_extras = set()
    for match in PRODUCT_EXTRAS.finditer(title):
        title_extras.add(match.group().lower())

    requested_extras = set()
    for match in PRODUCT_EXTRAS.finditer(query):
        requested_extras.add(match.group().lower())

    if title_extras - requested_extras:
        return None
    if item.get("second_hand_condition") and not requested_extras:
        return None

    for field in ("title", "price", "tag"):
        field_text = str(item.get(field) or "")
        if PAYMENT_PLAN.search(field_text):
            return None

    price = item.get("price") or ""
    number = r"[0-9][0-9.,'\s]*"
    marker = rf"(?:{currency}|{symbol})"
    price_pattern = rf"(?:{marker}\s*{number}|{number}\s*{marker})"
    if re.fullmatch(price_pattern, price.strip(), re.I) is None:
        return None

    try:
        amount = Decimal(str(item.get("extracted_price")))
    except InvalidOperation:
        return None

    if not amount.is_finite():
        return None
    if amount <= 0:
        return None

    installment = item.get("installment")
    if isinstance(installment, dict):
        installment_price = installment.get("extracted_price")
        if installment_price is not None:
            try:
                if amount == Decimal(str(installment_price)):
                    return None
            except InvalidOperation:
                pass

    link = item.get("link") or item.get("product_link") or ""
    parsed_link = urlsplit(link)
    if parsed_link.scheme not in ("https", "http"):
        return None
    if not parsed_link.hostname:
        return None

    seller = item.get("source") or "Seller unlisted"
    return Offer(country, currency, amount, title, seller, link)


def search_market(query: str, country: str, key: str) -> tuple[list[Offer], str]:
    try:
        result = get_json("https://serpapi.com/search.json", {
            "engine": "google_shopping", "q": query, "gl": country.lower(),
            "hl": "en", "api_key": key,
        })
        if result.get("error"):
            return [], "Search provider returned an error"
        offers = [
            offer for item in (result.get("shopping_results") or [])
            if (offer := read_offer(item, query, country)) is not None
        ]
    except HTTPError as error:
        why = {401: "SerpApi rejected the key", 429: "SerpApi quota or rate limit reached"}
        return [], why.get(error.code, f"Search request failed (HTTP {error.code})")
    except (OSError, ValueError):
        return [], "Search request failed or returned unreadable data"
    count = len(result.get("shopping_results") or [])
    return offers, f"Google returned {count} results; none matched the model, condition and currency"


def find_prices(
    query: str, home: str, countries: list[str], key: str, *, search=search_market
) -> tuple[list[tuple[Decimal, Offer]], list[tuple[str, str]]]:
    home_currency = MARKETS[home][1]
    try:
        rates = get_json(f"https://open.er-api.com/v6/latest/{home_currency}").get("rates")
    except (OSError, ValueError) as error:
        raise RatesError(f"Could not fetch exchange rates ({error}).") from error
    if not rates:
        raise RatesError("The exchange rate service returned no rates.")
    candidates = {}
    missing = []
    with ThreadPoolExecutor(max_workers=5) as pool:
        answers = pool.map(lambda code: search(query, code, key), countries)
        for country, (offers, reason) in zip(countries, answers):
            if not offers:
                missing.append((country, reason))
                continue
            currency = MARKETS[country][1]
            rate = Decimal(str(rates.get(currency, 0)))
            if not rate.is_finite() or rate <= 0:
                missing.append((country, f"Exchange rate unavailable for {currency}"))
                continue
            candidates[country] = [(offer.amount / rate, offer) for offer in offers]
    # Weight markets equally so one market with many listings cannot dominate the baseline.
    reference = median([median([total for total, _ in offers]) for offers in candidates.values()]) if candidates else Decimal(0)
    # Require broader evidence for the ordinary cutoff. With two markets, filter only
    # extreme gaps. One market alone cannot establish a cross-market baseline.
    fraction = {1: Decimal(0), 2: Decimal("0.10")}.get(len(candidates), Decimal("0.35"))
    floor = reference * fraction
    ranked = []
    for country, offers in candidates.items():
        eligible = [entry for entry in offers if entry[0] >= floor]
        if eligible:
            ranked.append(min(eligible, key=lambda entry: entry[0]))
        else:
            missing.append((country, "Listings were unusually low compared with other markets"))
    ranked.sort(key=lambda entry: entry[0])
    return ranked, missing


def compare(query: str, home: str, countries: list[str], key: str) -> tuple[str, bool]:
    return render_report(query, home, countries, *find_prices(query, home, countries, key))


def render_report(
    query: str, home: str, countries: list[str],
    ranked: list[tuple[Decimal, Offer]], missing: list[tuple[str, str]]
) -> tuple[str, bool]:
    home_currency = MARKETS[home][1]
    lines = [
        f"# Live price comparison for {query}",
        f"Home market {MARKETS[home][0]} ({home_currency}) | {datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC}",
        f"Comparable listings found in {len(ranked)} of {len(countries)} searched markets.",
        "",
    ]
    home_offer = next((total for total, offer in ranked if offer.country == home), None)
    if ranked:
        total, best = ranked[0]
        market = MARKETS[best.country][0]
        if best.country == home:
            lines.append(f"Recommended by listed price: buy locally from {best.seller} in {market}.")
        elif home_offer is None:
            lines.append(f"Lowest listed price: {best.seller} in {market}. A local price is needed to verify savings.")
        else:
            savings = home_offer - total
            lines.append(
                f"Buy from {best.seller} in {market} if the exact variant ships to you and "
                f"extra costs versus buying locally are below {home_currency} {savings:,.2f}."
            )
        lines.append("Check the exact variant, delivery, taxes, import duty, payment fees and warranty before buying.")
        lines.append("")
    else:
        lines.extend(["No comparable listings found. Try the exact make and model with fewer search words.", ""])
    for total, offer in ranked:
        price = f"{offer.currency} {offer.amount:,.2f}"
        if offer.currency != home_currency:
            price += f" (~{home_currency} {total:,.2f})"
        lines.extend([
            f"- {MARKETS[offer.country][0]} | {price} | {offer.seller} | {offer.title}",
            f"  {offer.link}",
        ])
    if missing:
        lines.extend(["", "Markets without a comparable price"])
        lines.extend(f"- {MARKETS[code][0]} | {reason}" for code, reason in missing)
    lines.extend(["", "Exchange rates by https://www.exchangerate-api.com/"])
    return "\n".join(lines), bool(ranked)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("product", nargs="*", help="Exact make, model and size or storage where relevant")
    parser.add_argument("--home", required=True, type=str.upper, choices=MARKETS)
    parser.add_argument("--countries", help="Comma-separated market codes. Defaults to all supported markets.")
    args = parser.parse_args()
    countries = dict.fromkeys(
        [args.home, *(code.strip().upper() for code in args.countries.split(","))]
        if args.countries else [args.home, *MARKETS]
    )
    invalid = countries.keys() - MARKETS.keys()
    if invalid:
        parser.error("Unknown markets: " + ", ".join(sorted(invalid)))
    try:
        query = " ".join(args.product).strip() or input("Product name and model: ").strip()
        if not words(query):
            parser.error("Enter a product name.")
        key = api_key()
        if not key:
            parser.error("Set SERPAPI_KEY in .env or in your environment.")
        report, found = compare(query, args.home, list(countries), key)
    except (OSError, ValueError, EOFError):
        print("Could not complete the comparison. Check your internet connection and try again.", file=sys.stderr)
        return 1
    print(report)
    try:
        reports = ROOT / "reports"
        reports.mkdir(exist_ok=True)
        with (reports / datetime.now(timezone.utc).strftime("live-%Y%m%d-%H%M%S-%f.md")).open("x", encoding="utf-8") as file:
            file.write(report + "\n")
        print(f"\nReport saved to {file.name}")
    except OSError:
        print("Could not save the report. Results are shown above.", file=sys.stderr)
    return 0 if found else 1


if __name__ == "__main__":
    raise SystemExit(main())