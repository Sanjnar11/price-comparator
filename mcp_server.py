"""FastMCP server (stdio) exposing two local tools:

* get_fx_rates            - live FX rates from ExchangeRate-API with an on-disk JSON cache
* save_comparison_report  - write a readable report into ./reports

It is started automatically by graph_app.py (MultiServerMCPClient, stdio transport).
Never print to stdout in this file: stdout is the MCP protocol channel.
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from pathlib import Path

import httpx
from fastmcp import FastMCP

from dataclasses import asdict

from live_prices import MARKETS, api_key, find_prices
from config import ATTRIBUTION, FX_CACHE_FILE, FX_CACHE_TTL_SECONDS, REPORTS_DIR

mcp = FastMCP("price-comparator-tools")

OPEN_URL = "https://open.er-api.com/v6/latest/{base}"                  # free, no key
KEYED_URL = "https://v6.exchangerate-api.com/v6/{key}/latest/{base}"   # free key via env var


class FxApiError(Exception):
    def __init__(self, error_type: str, message: str):
        super().__init__(message)
        self.error_type = error_type


def _reply(**payload) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _error(error_type: str, message: str) -> str:
    return _reply(ok=False, error_type=error_type, error=message)


# --------------------------------------------------------------------------- cache
def _load_cache() -> dict:
    try:
        return json.loads(FX_CACHE_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def _save_cache(cache: dict) -> None:
    FX_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = FX_CACHE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache, indent=2), encoding="utf-8")
    os.replace(tmp, FX_CACHE_FILE)  # atomic: a crash never leaves a half-written cache


# --------------------------------------------------------------------------- live fetch
def _fetch_live(base: str) -> dict:
    key = os.getenv("EXCHANGERATE_API_KEY", "").strip()
    url = KEYED_URL.format(key=key, base=base) if key else OPEN_URL.format(base=base)
    try:
        with httpx.Client(timeout=15, follow_redirects=True) as client:
            response = client.get(url)
    except httpx.HTTPError as exc:  # message deliberately omits the URL (it may contain the API key)
        raise FxApiError("network_error", f"Could not reach ExchangeRate-API ({type(exc).__name__}).") from exc

    try:
        data = response.json()
    except ValueError as exc:
        raise FxApiError("bad_response", f"Non-JSON response from ExchangeRate-API (HTTP {response.status_code}).") from exc

    if data.get("result") != "success":
        api_type = str(data.get("error-type", f"http_{response.status_code}"))
        mapped = "invalid_currency_code" if api_type == "unsupported-code" else api_type
        raise FxApiError(mapped, f"ExchangeRate-API returned an error: {api_type}.")

    rates = data.get("rates") or data.get("conversion_rates")  # open vs keyed endpoint
    if not isinstance(rates, dict) or not rates:
        raise FxApiError("bad_response", "ExchangeRate-API response contained no rates.")

    return {
        "fetched_at": time.time(),
        "rates": rates,
        "last_update_utc": data.get("time_last_update_utc"),
        "next_update_utc": data.get("time_next_update_utc"),
        "endpoint": "keyed" if key else "open",
    }


def _clean_code(code: str) -> str:
    code = (code or "").strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", code):
        raise ValueError(f"'{code}' is not a 3-letter currency code.")
    return code


# --------------------------------------------------------------------------- tools
@mcp.tool()
def get_fx_rates(
    base_currency: str,
    target_currencies: list[str] | None = None,
    force_refresh: bool = False,
) -> str:
    """Get live exchange rates for a base currency (ExchangeRate-API, cached on disk).

    Returns JSON. On success: {"ok": true, "base": "INR", "rates": {"USD": 0.0111, ...}, ...}
    where rates[X] = how many units of X equal 1 unit of the base currency.
    Pass target_currencies (e.g. ["USD", "AED"]) to return only those rates; codes that
    are unknown are listed in "missing_targets". On failure: {"ok": false, "error_type", "error"}.
    """
    try:
        base = _clean_code(base_currency)
    except ValueError as exc:
        return _error("invalid_currency_code", str(exc))

    cache = _load_cache()
    entry = cache.get(base)
    if not isinstance(entry, dict) or not isinstance(entry.get("rates"), dict):
        entry = None  # ignore a damaged cache entry
    fresh = entry is not None and (time.time() - float(entry.get("fetched_at", 0))) < FX_CACHE_TTL_SECONDS
    source = "cache"

    if force_refresh or not fresh:
        try:
            entry = _fetch_live(base)
            cache[base] = entry
            _save_cache(cache)
            source = "live"
        except FxApiError as exc:
            # A stale cache is better than nothing for transient problems, never for a bad code.
            if entry and exc.error_type != "invalid_currency_code":
                source = "stale-cache"
            else:
                return _error(exc.error_type, str(exc))

    all_rates: dict = entry["rates"]
    missing: list[str] = []
    if target_currencies:
        rates: dict = {}
        for raw in target_currencies:
            try:
                code = _clean_code(raw)
            except ValueError:
                missing.append(str(raw))
                continue
            if code in all_rates:
                rates[code] = all_rates[code]
            else:
                missing.append(code)
    else:
        rates = all_rates

    return _reply(
        ok=True,
        base=base,
        rates=rates,
        missing_targets=missing,
        source=source,
        fetched_at=datetime.fromtimestamp(entry["fetched_at"]).isoformat(timespec="seconds"),
        last_update_utc=entry.get("last_update_utc"),
        next_update_utc=entry.get("next_update_utc"),
        attribution=ATTRIBUTION,
    )


@mcp.tool()
def save_comparison_report(title: str, content: str, filename_hint: str = "") -> str:
    """Save a readable Markdown report into the local reports/ folder.

    Returns JSON: {"ok": true, "path": "<absolute path>", "bytes": N} or {"ok": false, ...}.
    """
    if not content or not content.strip():
        return _error("empty_content", "Report content is empty.")
    try:
        slug = re.sub(r"[^a-z0-9]+", "-", (filename_hint or title or "report").lower()).strip("-")[:60] or "report"
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        path: Path = REPORTS_DIR / f"{datetime.now():%Y%m%d-%H%M%S}_{slug}.md"
        body = content if content.lstrip().startswith("#") else f"# {title}\n\n{content}"
        path.write_text(body.rstrip() + "\n", encoding="utf-8")
        return _reply(ok=True, path=str(path), bytes=path.stat().st_size)
    except OSError as exc:
        return _error("write_failed", f"Could not write the report ({type(exc).__name__}: {exc}).")


@mcp.tool()
def search_live_prices(product: str, home: str = "IN", markets: list[str] | None = None) -> str:
    """Search live shopping listings. Markets are codes such as IN, US, AE."""
    codes = list(dict.fromkeys([home, *(markets or ["IN", "US", "AE"])]))
    if not api_key() or any(code not in MARKETS for code in codes):
        return _error("bad_request", "Set SERPAPI_KEY and use supported market codes.")
    try:
        ranked, missing = find_prices(product, home, codes, api_key())
    except (OSError, ValueError) as exc:
        return _error("search_failed", str(exc))
    offers = [{**{k: str(v) for k, v in asdict(o).items()}, "converted": str(t)} for t, o in ranked]
    return _reply(ok=True, offers=offers, missing=missing)


if __name__ == "__main__":
    try:
        mcp.run(transport="stdio", show_banner=False, log_level="WARNING")  # keep the console clean
    except TypeError:  # older FastMCP versions without these options
        mcp.run(transport="stdio")
