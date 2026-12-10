"""Offline tests: no Ollama, no internet. The LLM chains, the RAG store and the MCP tools are
replaced by fakes so the LangGraph routing and retry loop can be checked in seconds.

Run from the project folder:
    pip install pytest
    python -m pytest tests -q
"""
from __future__ import annotations

import asyncio
import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import graph_app  # noqa: E402
import rag_store  # noqa: E402
from graph_app import ParsedQuery, build_graph, money, tool_json  # noqa: E402

RECORDS = [
    {"country": "India", "currency": "INR", "price": "99900", "tax_included": True,
     "price_basis": "MRP incl. 18% GST", "source_note": "test", "as_of": "2025-10"},
    {"country": "US", "currency": "USD", "price": "999", "tax_included": False,
     "price_basis": "before sales tax", "source_note": "test", "as_of": "2025-10"},
    {"country": "UAE", "currency": "AED", "price": "4199", "tax_included": True,
     "price_basis": "incl. 5% VAT", "source_note": "test", "as_of": "2025-10"},
]
NOTES = [{"country": "India", "topic": "GST", "text": "18 percent GST is included in the MRP."}]
RATES_INR = {"INR": 1, "USD": 0.01111, "AED": 0.0408}


# ----------------------------------------------------------------------------- fakes
class FakeChain:
    def __init__(self, outputs):
        self.outputs, self.calls = list(outputs), []

    async def ainvoke(self, inputs):
        self.calls.append(inputs)
        out = self.outputs.pop(0) if len(self.outputs) > 1 else self.outputs[0]
        if isinstance(out, Exception):
            raise out
        return out


class FakeTool:
    def __init__(self, fn):
        self.fn, self.calls = fn, []

    async def ainvoke(self, args):
        self.calls.append(args)
        return self.fn(args)


def fx_ok(args):
    base = args["base_currency"]
    if base != "INR":
        return json.dumps({"ok": False, "error_type": "invalid_currency_code", "error": "bad"})
    wanted = args.get("target_currencies") or list(RATES_INR)
    return json.dumps({"ok": True, "base": base, "rates": {c: RATES_INR[c] for c in wanted if c in RATES_INR},
                       "missing_targets": [], "source": "live", "fetched_at": "now",
                       "last_update_utc": "x", "next_update_utc": "y"})


def save_ok(args):
    return json.dumps({"ok": True, "path": "/tmp/report.md", "bytes": len(args["content"])})


@pytest.fixture(autouse=True)
def _no_sleep_and_fake_rag(monkeypatch):
    async def instant(_):
        return None
    monkeypatch.setattr(graph_app.asyncio, "sleep", instant)
    monkeypatch.setattr(rag_store, "retrieve", lambda q, k=8: {
        "product_id": "ipad", "product_name": "iPad Pro 11-inch (M5) (256GB, Wi-Fi)",
        "match_score": 1.0, "price_records": RECORDS, "notes": NOTES})


def run_graph(query, parse_outputs, fx=fx_ok, save=save_ok):
    tools = {"get_fx_rates": FakeTool(fx), "save_comparison_report": FakeTool(save)}
    app = build_graph(tools, FakeChain(parse_outputs), FakeChain(["Short commentary."]))
    state = asyncio.run(app.ainvoke(
        {"user_query": query, "retries": 0, "attempt_log": [], "warnings": []}, config={"recursion_limit": 60}))
    return state, tools


# ----------------------------------------------------------------------------- unit tests
def test_money_formats_indian_grouping_and_sign():
    assert money(Decimal("123456.789"), "INR") == "INR 1,23,456.79"
    assert money(Decimal("-4.5"), "USD") == "-USD 4.50"


def test_tool_json_handles_content_blocks_and_wrapped_strings():
    assert tool_json([{"type": "text", "text": '{"ok": true}'}]) == {"ok": True}
    assert tool_json({"result": '{"ok": true}'}) == {"ok": True}


# ----------------------------------------------------------------------------- graph tests
def test_happy_path_ranks_and_computes_exact_savings():
    state, tools = run_graph("11-inch M5 iPad Pro, I live in India", [ParsedQuery(product="11-inch M5 iPad Pro", home_country="India")])
    assert state["status"] == "success" and state["retries"] == 0
    rows = state["comparison"]["rows"]
    assert [r["country"] for r in rows] == ["US", "India", "UAE"]
    us = rows[0]
    assert us["savings"] == Decimal("99900") - Decimal("999") / Decimal("0.01111")
    assert "Report saved to: /tmp/report.md" in state["final_message"]
    assert tools["save_comparison_report"].calls, "report tool must be called"


def test_dubai_maps_to_uae_and_aed():
    state, _ = run_graph("iPad Pro 11 M5, home base Dubai", [ParsedQuery(product="iPad Pro 11 M5", home_country="Dubai")])
    assert state["home_country"] == "UAE" and state["home_currency"] == "AED"


def test_invalid_currency_is_dropped_and_default_used():
    # fx_ok only accepts INR, so the user's bogus "XYZ" must be rejected, then replaced by the country default.
    state, _ = run_graph("iPad Pro M5 11-inch, I live in India, currency XYZ",
                         [ParsedQuery(product="iPad Pro M5 11-inch", home_country="India", home_currency="XYZ")])
    assert state["status"] == "success"
    assert state["retries"] == 1 and state["home_currency"] == "INR"


def test_network_error_retries_then_succeeds():
    n = {"i": 0}

    def flaky(args):
        n["i"] += 1
        if n["i"] <= 2:
            return json.dumps({"ok": False, "error_type": "network_error", "error": "down"})
        return fx_ok(args)

    state, _ = run_graph("11-inch M5 iPad Pro, I live in India", [ParsedQuery(product="x", home_country="India")], fx=flaky)
    assert state["status"] == "success" and state["retries"] == 2


def test_gives_up_after_three_retries_with_clear_message():
    def missing(_q, _k=8):
        raise rag_store.ProductNotFoundError("Galaxy Tab", ["iPad Pro 11-inch (M5) (256GB, Wi-Fi)"])

    rag_store.retrieve = missing  # overrides the fixture fake for this test only (monkeypatch restores it)
    state, tools = run_graph("Galaxy Tab, I live in India", [ParsedQuery(product="Galaxy Tab", home_country="India")])
    assert state["status"] == "failed" and state["retries"] == 0
    assert "could not finish" in state["final_message"] and "prices.json" in state["final_message"]
    assert not tools["get_fx_rates"].calls


def test_report_write_failure_is_retried():
    n = {"i": 0}

    def flaky_save(args):
        n["i"] += 1
        if n["i"] == 1:
            return json.dumps({"ok": False, "error_type": "write_failed", "error": "disk"})
        return save_ok(args)

    state, _ = run_graph("11-inch M5 iPad Pro, I live in India", [ParsedQuery(product="x", home_country="India")], save=flaky_save)
    assert state["status"] == "success" and state["retries"] == 1
