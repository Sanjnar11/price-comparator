"""Shared settings, paths and small lookup tables used by every module."""
from __future__ import annotations

import os
import re
from pathlib import Path

from dotenv import load_dotenv

from live_prices import MARKETS

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")  # optional; real environment variables win

# ---- paths -----------------------------------------------------------------
DATA_DIR = BASE_DIR / "data"
PRICES_FILE = DATA_DIR / "prices.json"
NOTES_FILE = DATA_DIR / "regional_notes.md"
CHROMA_DIR = BASE_DIR / "chroma_db"      # created on first run
CACHE_DIR = BASE_DIR / "cache"           # created on first run
FX_CACHE_FILE = CACHE_DIR / "fx_cache.json"
REPORTS_DIR = BASE_DIR / "reports"       # created on first run

# ---- local models (Ollama) ---------------------------------------------------
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
LLM_MODEL = os.getenv("LLM_MODEL", "qwen3:8b")
EMBED_MODEL = os.getenv("EMBED_MODEL", "nomic-embed-text")

# ---- behaviour -----------------------------------------------------------------
MAX_RETRIES = 3
DEFAULT_PRODUCT = "11-inch M5 iPad Pro"
FX_CACHE_TTL_SECONDS = int(float(os.getenv("FX_CACHE_TTL_HOURS", "6")) * 3600)
ATTRIBUTION = "Rates by Exchange Rate API - https://www.exchangerate-api.com"

# ---- country / currency helpers ------------------------------------------------
# Canonical country names MUST match prices.json and the '## Country' headings in regional_notes.md.
_SHORT = {"United States": "US", "United Arab Emirates": "UAE", "United Kingdom": "UK"}
COUNTRY_CURRENCY: dict[str, str] = {_SHORT.get(n, n): c for n, c, _ in MARKETS.values()}

_EXTRA_ALIASES: dict[str, str] = {
    "dubai": "UAE",
    "abu dhabi": "UAE",
    "sharjah": "UAE",
    "united arab emirates": "UAE",
    "emirates": "UAE",
    "usa": "US",
    "u.s.": "US",
    "u.s.a.": "US",
    "united states": "US",
    "united states of america": "US",
    "america": "US",
    "bharat": "India",
    "united kingdom": "UK",
    "britain": "UK",
    "great britain": "UK",
    "england": "UK",
    "ksa": "Saudi Arabia",
}

_ALIASES: dict[str, str] = {name.lower(): name for name in COUNTRY_CURRENCY}
_ALIASES.update(_EXTRA_ALIASES)

# Currency -> country, only where the mapping is unambiguous (EUR is not).
_cur_counts: dict[str, list[str]] = {}
for _country, _cur in COUNTRY_CURRENCY.items():
    _cur_counts.setdefault(_cur, []).append(_country)
CURRENCY_COUNTRY: dict[str, str] = {c: v[0] for c, v in _cur_counts.items() if len(v) == 1}


def resolve_country(text: str | None, scan: bool = False) -> str | None:
    """Map free text ('Dubai', 'united states', 'IN') to a canonical country name.

    scan=False: the whole string must be an alias (use for an LLM-extracted field).
    scan=True : look for an alias inside a longer sentence (safety net on the raw query).
                Short aliases (US, UK, UAE) must be written in capitals so that the
                word 'us' in 'tell us the price' is not mistaken for the country.
    """
    if not text:
        return None
    cleaned = text.strip()
    if cleaned.lower() in _ALIASES:
        return _ALIASES[cleaned.lower()]
    if cleaned.upper() in ("IN",):
        return "India"
    if not scan:
        return None
    for alias in sorted(_ALIASES, key=len, reverse=True):
        if len(alias) <= 3:
            pattern = rf"(?<![A-Za-z]){re.escape(alias.upper())}(?![A-Za-z])"
            if re.search(pattern, text):
                return _ALIASES[alias]
        else:
            pattern = rf"(?<![a-z]){re.escape(alias)}(?![a-z])"
            if re.search(pattern, text.lower()):
                return _ALIASES[alias]
    return None
