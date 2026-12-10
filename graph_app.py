"""Global Price & Home-Country Savings Comparator - LangGraph workflow.

Flow (every arrow can divert to `recover`, which retries up to MAX_RETRIES times):

    parse_query -> retrieve_context -> fetch_fx -> compute_comparison -> summarize -> save_report -> finalize
          ^               ^                ^                                              ^
          +---------------+----------------+------------ recover -----------------------+
                                                             |
                                                         give_up (clear message) after MAX_RETRIES

Design rule: the local LLM only (1) extracts the product / home base from the request and
(2) writes a short commentary. All money maths is done in Python with Decimal, never by the LLM.

Usage (live search is in cli.py):
    python graph_app.py --demo "Compare the 11-inch M5 iPad Pro prices. I live in India"
    python graph_app.py --demo     # interactive demo prompt
"""
from __future__ import annotations

import argparse
import asyncio
import json
import operator
import os
import re
import sys
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any, TypedDict

from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import ChatPromptTemplate
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.tools import load_mcp_tools
from langchain_ollama import ChatOllama
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field

import rag_store
from costs import after_duty, with_tax
from config import (
    ATTRIBUTION,
    BASE_DIR,
    COUNTRY_CURRENCY,
    CURRENCY_COUNTRY,
    DEFAULT_PRODUCT,
    LLM_MODEL,
    MAX_RETRIES,
    OLLAMA_BASE_URL,
    resolve_country,
)

# =========================================================================== state
class State(TypedDict, total=False):
    user_query: str
    # parsed inputs
    product_query: str
    home_country: str
    home_currency: str
    us_sales_tax: float
    bad_currency: str            # a code the FX API rejected; ignored on the next parse
    # retrieval results
    product_name: str
    price_records: list[dict]
    notes: list[dict]
    # fx + results
    fx: dict
    force_refresh: bool
    comparison: dict
    narrative: str
    report_path: str
    warnings: Annotated[list[str], operator.add]
    # control flow
    error: str | None
    error_code: str | None
    error_stage: str | None
    last_error: str
    hint: str
    retries: int
    retry_target: str
    attempt_log: Annotated[list[str], operator.add]
    status: str
    final_message: str


# error code -> node to re-run after `recover`
RETRY_TARGET = {
    "PARSE_FAILED": "parse_query",
    "UNKNOWN_HOME": "parse_query",
    "PRODUCT_NOT_FOUND": "parse_query",      # re-parse with the catalog as a hint; retrieval also widens
    "HOME_PRICE_MISSING": "parse_query",
    "INVALID_CURRENCY": "parse_query",
    "RAG_ERROR": "retrieve_context",
    "FX_NETWORK": "fetch_fx",
    "FX_BAD_DATA": "fetch_fx",
    "COMPUTE_ERROR": "fetch_fx",             # force-refresh the rates, then recompute
    "REPORT_ERROR": "save_report",
}

SUGGESTION = {
    "PARSE_FAILED": "Make sure Ollama is running (`ollama serve`) and the model is pulled (`ollama pull qwen3:8b`).",
    "UNKNOWN_HOME": "Say where you live, e.g. 'I live in India' or 'home base: Dubai (AED)'.",
    "PRODUCT_NOT_FOUND": "Add the product to data/prices.json, then run `python rag_store.py --rebuild`.",
    "HOME_PRICE_MISSING": "Add a price for your home country to data/prices.json, then run `python rag_store.py --rebuild`.",
    "INVALID_CURRENCY": "Use a valid ISO 4217 code such as INR, USD or AED.",
    "RAG_ERROR": "Make sure Ollama is running and the embedding model is pulled (`ollama pull nomic-embed-text`).",
    "FX_NETWORK": "Check your internet connection (the open ExchangeRate-API endpoint needs no key). A cached rate file is used when one exists.",
    "FX_BAD_DATA": "The exchange-rate response was unusable. Try again later or delete cache/fx_cache.json.",
    "COMPUTE_ERROR": "The exchange-rate data looked wrong. Delete cache/fx_cache.json and try again.",
    "REPORT_ERROR": "Check that the reports/ folder is writable.",
}


def _fail(stage: str, code: str, message: str, hint: str = "", **extra: Any) -> dict:
    return {
        "error": message,
        "error_code": code,
        "error_stage": stage,
        "hint": hint,
        "attempt_log": [f"[{stage}] {code}: {message}"],
        **extra,
    }


def _ok(**updates: Any) -> dict:
    return {"error": None, "error_code": None, "error_stage": None, **updates}


# =========================================================================== helpers
def tool_json(result: Any) -> dict:
    """Turn whatever an MCP tool call returns (str / content blocks / tuple) into a dict."""
    if isinstance(result, tuple):  # (content, artifact)
        result = result[0]
    if isinstance(result, dict):
        data: Any = result
    else:
        if isinstance(result, list):
            parts = []
            for item in result:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict):
                    parts.append(str(item.get("text", "")))
                else:
                    parts.append(str(getattr(item, "text", "")))
            text = "".join(parts)
        else:
            text = str(result)
        data = json.loads(text)
    if isinstance(data, dict) and isinstance(data.get("result"), str) and "ok" not in data:
        data = json.loads(data["result"])  # FastMCP may wrap plain-string returns as {"result": "..."}
    if not isinstance(data, dict):
        raise ValueError("Tool did not return a JSON object.")
    return data


def money(value: Decimal, ccy: str) -> str:
    q = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    sign = "-" if q < 0 else ""
    whole, frac = f"{abs(q):.2f}".split(".")
    if ccy == "INR" and len(whole) > 3:  # Indian digit grouping: 1,23,456.00
        head = re.sub(r"(\d)(?=(\d\d)+$)", r"\1,", whole[:-3])
        whole = f"{head},{whole[-3:]}"
    else:
        whole = f"{int(whole):,}"
    return f"{sign}{ccy} {whole}.{frac}"


def _strip_think(text: str) -> str:
    return re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()


# =========================================================================== LLM chains
class ParsedQuery(BaseModel):
    product: str = Field(default="", description="Product name as the user wrote it; empty string if none is named.")
    home_country: str = Field(default="", description="Country, city or region the user lives in; empty string if not stated.")
    home_currency: str = Field(default="", description="3-letter ISO 4217 code ONLY if the user explicitly wrote a currency; otherwise empty.")


PARSE_SYSTEM = (
    "You extract three fields from a shopping price-comparison request.\n"
    "- product: the product name as written by the user (empty string if none is named).\n"
    "- home_country: the country, city or region where the user lives; savings are measured against it.\n"
    "- home_currency: a 3-letter ISO 4217 code, but ONLY if the user explicitly mentioned a currency; otherwise empty.\n"
    "Never invent values. {feedback}"
)

NARRATIVE_SYSTEM = (
    "You write short shopping advice for a student. Use ONLY the facts provided. Do not calculate anything and "
    "do not mention any number that is not in the facts. Write 3 to 5 plain sentences: (1) where the product is "
    "cheapest and the saving versus the home base, (2) the main price-basis caveat (tax included or not), "
    "(3) the most important tax, VAT or duty caveat from the notes, especially anything that could reduce the "
    "saving when bringing the product home. No markdown and no bullet points."
)


def _llm(temperature: float) -> ChatOllama:
    # reasoning=False turns off qwen3's 'thinking' mode: faster and cleaner structured output.
    return ChatOllama(model=LLM_MODEL, base_url=OLLAMA_BASE_URL, temperature=temperature, reasoning=False)


def default_parse_chain():
    prompt = ChatPromptTemplate.from_messages([("system", PARSE_SYSTEM), ("human", "{query}")])
    return prompt | _llm(0).with_structured_output(ParsedQuery)


def default_narrative_chain():
    prompt = ChatPromptTemplate.from_messages([("system", NARRATIVE_SYSTEM), ("human", "{facts}")])
    return prompt | _llm(0.2) | StrOutputParser()


# =========================================================================== report rendering
def _savings_text(row: dict, ccy: str) -> str:
    if row["is_home"]:
        return "home price (reference)"
    if row["savings"] > 0:
        return f"Save {money(row['savings'], ccy)}"
    if row["savings"] < 0:
        return f"Costs {money(-row['savings'], ccy)} more"
    return "Same as home"


def _facts_text(state: State) -> str:
    cmp_ = state["comparison"]
    ccy = cmp_["home_currency"]
    lines = [
        f"Product: {state['product_name']}",
        f"Home base: {cmp_['home_country']} ({ccy})",
        f"Ranking, cheapest first (all converted to {ccy}):",
    ]
    for row in cmp_["rows"]:
        lines.append(
            f"{row['rank']}. {row['country']}: {money(row['local'], row['currency'])} = {money(row['converted'], ccy)}; "
            f"{_savings_text(row, ccy)}; price basis: {row['price_basis']}"
        )
    lines.append("Notes:")
    for n in state.get("notes", [])[:8]:
        lines.append(f"- {n['country']} / {n['topic']}: {n['text'][:350]}")
    return "\n".join(lines)


def _plain_summary(state: State) -> str:
    cmp_ = state["comparison"]
    ccy = cmp_["home_currency"]
    top = cmp_["rows"][0]
    if top["is_home"]:
        return f"Your home market ({cmp_['home_country']}) already has the lowest price in the data."
    return (
        f"The cheapest option is {top['country']} at {money(top['converted'], ccy)}, which saves "
        f"{money(top['savings'], ccy)} ({top['savings_pct']:.1f}%) compared with buying in {cmp_['home_country']}."
    )


def render_report(state: State) -> str:
    cmp_ = state["comparison"]
    ccy, home = cmp_["home_currency"], cmp_["home_country"]
    fx = state["fx"]
    out = [
        f"# Price comparison: {state['product_name']}",
        "",
        f"Generated {datetime.now():%Y-%m-%d %H:%M} | Home base: {home} ({ccy})",
        f"Request: \"{state['user_query']}\"",
        "",
        f"## Ranking, cheapest to most expensive (converted to {ccy})",
        "",
        f"| Rank | Country | Local price | In {ccy} | Rate (1 {ccy} =) | Versus {home} | % cheaper (+) / dearer (-) | After duty (est.) |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in cmp_["rows"]:
        pct = "-" if r["is_home"] else f"{r['savings_pct']:+.1f}%"
        out.append(
            f"| {r['rank']} | {r['country']} | {money(r['local'], r['currency'])} | {money(r['converted'], ccy)} | "
            f"{format(r['rate'], '.6g')} {r['currency']} | {_savings_text(r, ccy)} | {pct} | {money(r['after_duty'], ccy)} |"
        )
    out += ["", f"**Result:** {_plain_summary(state)}", "", "## Price basis (read before comparing)", ""]
    out += [f"- {r['country']}: {r['price_basis']} ({r['source_note']}, as of {r['as_of']})" for r in cmp_["rows"]]

    if state.get("notes"):
        out += ["", "## Tax, VAT and duty notes (from the local knowledge base)", ""]
        seen = set()
        for n in state["notes"]:
            key = (n["country"], n["topic"])
            if key not in seen:
                seen.add(key)
                out.append(f"- **{n['country']} - {n['topic']}:** {n['text']}")

    if state.get("narrative"):
        out += ["", "## Commentary (local LLM; the numbers above are authoritative)", "", state["narrative"]]

    warnings = sorted(set(state.get("warnings", [])))
    out += ["", "## Data & FX", ""]
    out.append(
        f"- FX source: {fx.get('source')} (fetched {fx.get('fetched_at')}; provider last update {fx.get('last_update_utc')})"
    )
    if fx.get("source") == "stale-cache":
        out.append("- WARNING: live rates could not be fetched, so an older cached rate was used.")
    out += [f"- WARNING: {w}" for w in warnings]
    out += [f"- {ATTRIBUTION}", "", "_Sample data for a college project. Prices and tax rules change - verify before buying._"]
    return "\n".join(out)


# =========================================================================== graph
def build_graph(tools: dict[str, Any], parse_chain=None, narrative_chain=None):
    """Build and compile the StateGraph. `tools` maps MCP tool names to LangChain tools."""
    parse_chain = parse_chain or default_parse_chain()
    narrative_chain = narrative_chain or default_narrative_chain()

    # ---- node: parse_query --------------------------------------------------
    async def parse_query(state: State) -> dict:
        feedback = ""
        if state.get("last_error"):
            feedback = f"A previous attempt failed: {state['last_error']} {state.get('hint', '')}".strip()
        try:
            parsed = await parse_chain.ainvoke({"query": state["user_query"], "feedback": feedback})
            if parsed is None:
                raise ValueError("the model returned no structured output")
        except Exception as exc:
            return _fail(
                "parse", "PARSE_FAILED",
                f"The local LLM could not read the request ({type(exc).__name__}: {exc}).",
            )

        query = state["user_query"]
        product = (parsed.product or "").strip() or DEFAULT_PRODUCT
        country = resolve_country(parsed.home_country) or resolve_country(query, scan=True)

        code = (parsed.home_currency or "").strip().upper()
        if not re.fullmatch(r"[A-Z]{3}", code) or code == state.get("bad_currency"):
            code = ""
        # Only trust a currency the user really wrote (guards against a hallucinated code).
        if code and not re.search(rf"\b{code}\b", query, flags=re.IGNORECASE):
            code = ""
        if not country and code:
            country = CURRENCY_COUNTRY.get(code)
        currency = code or COUNTRY_CURRENCY.get(country or "", "")

        if not country or not currency:
            return _fail(
                "parse", "UNKNOWN_HOME",
                "Could not work out your home country / currency from the request.",
                hint=f"Supported home countries: {', '.join(COUNTRY_CURRENCY)}.",
            )
        return _ok(product_query=product, home_country=country, home_currency=currency)

    # ---- node: retrieve_context (local RAG) -----------------------------------
    async def retrieve_context(state: State) -> dict:
        k = 8 + 8 * state.get("retries", 0)  # re-querying widens the search
        try:
            found = await asyncio.to_thread(rag_store.retrieve, state["product_query"], k)
        except rag_store.ProductNotFoundError as exc:
            return _fail(
                "retrieve", "PRODUCT_NOT_FOUND",
                f"'{state['product_query']}' is not in the local price knowledge base.",
                hint=f"Products in the catalog: {'; '.join(exc.available)}. If the user means one of them, use that name.",
            )
        except rag_store.RagError as exc:
            return _fail("retrieve", "RAG_ERROR", str(exc))
        except Exception as exc:
            return _fail("retrieve", "RAG_ERROR", f"Unexpected knowledge-base error ({type(exc).__name__}: {exc}).")

        countries = [r["country"] for r in found["price_records"]]
        if state["home_country"] not in countries:
            return _fail(
                "retrieve", "HOME_PRICE_MISSING",
                f"There is no price for {state['home_country']} for '{found['product_name']}'.",
                hint=f"Countries with prices: {', '.join(countries)}. Map the user's place to one of them (e.g. Dubai -> UAE).",
            )
        return _ok(
            product_name=found["product_name"],
            price_records=found["price_records"],
            notes=found["notes"],
            attempt_log=[f"[retrieve] matched '{found['product_name']}' (score {found['match_score']}, k={k})"],
        )

    # ---- node: fetch_fx (MCP tool) ----------------------------------------------
    async def fetch_fx(state: State) -> dict:
        home = state["home_currency"]
        wanted = sorted({r["currency"] for r in state["price_records"]} | {home})
        try:
            raw = await tools["get_fx_rates"].ainvoke(
                {"base_currency": home, "target_currencies": wanted, "force_refresh": bool(state.get("force_refresh"))}
            )
            data = tool_json(raw)
        except Exception as exc:
            return _fail("fx", "FX_NETWORK", f"The get_fx_rates tool call failed ({type(exc).__name__}: {exc}).")

        if not data.get("ok"):
            kind, msg = data.get("error_type", "unknown"), data.get("error", "unknown error")
            if kind == "invalid_currency_code":
                return _fail(
                    "fx", "INVALID_CURRENCY", f"Currency code '{home}' was rejected: {msg}",
                    hint="Use the default currency of the home country or a valid ISO 4217 code.",
                    bad_currency=home,
                )
            if kind in ("network_error", "bad_response") or kind.startswith("http_"):
                return _fail("fx", "FX_NETWORK", f"{kind}: {msg}")
            return _fail("fx", "FX_BAD_DATA", f"{kind}: {msg}")

        if home not in data.get("rates", {}):
            return _fail("fx", "FX_BAD_DATA", f"The rate table does not contain the base currency {home}.")
        warn = [f"No exchange rate for {c}; those prices were left out." for c in data.get("missing_targets", [])]
        return _ok(
            fx=data,
            force_refresh=False,
            warnings=warn,
            attempt_log=[f"[fx] {home} rates from {data.get('source')}"],
        )

    # ---- node: compute_comparison (Decimal maths, no LLM) -------------------------
    async def compute_comparison(state: State) -> dict:
        try:
            home_ccy, home_country = state["home_currency"], state["home_country"]
            rates = {k: Decimal(str(v)) for k, v in state["fx"]["rates"].items()}
            rows, skipped = [], []
            for rec in state["price_records"]:
                ccy = rec["currency"]
                if ccy not in rates:
                    skipped.append(f"{rec['country']} ({ccy})")
                    continue
                if rates[ccy] <= 0:
                    raise ValueError(f"non-positive exchange rate for {ccy}")
                local = Decimal(rec["price"])
                rows.append({
                    **rec,
                    "local": local,
                    "rate": rates[ccy],                       # units of local currency per 1 home-currency unit
                    "converted": with_tax(local / rates[ccy], rec["country"], state.get("us_sales_tax", 0)),
                    "is_home": rec["country"] == home_country,
                })
            reference = next((r["converted"] for r in rows if r["is_home"]), None)
            if reference is None or reference <= 0:
                raise ValueError(f"no usable reference price for {home_country}")
            for r in rows:
                r["savings"] = reference - r["converted"]     # positive = cheaper than at home
                r["savings_pct"] = r["savings"] / reference * 100
                r["after_duty"] = after_duty(r["converted"], r["country"], home_country)
                if not r.get("tax_included", True):
                    tax = state.get("us_sales_tax", 0)
                    r["price_basis"] += f" (assumed {tax}% sales tax added)" if tax else " (pre-tax: not like-for-like)"
            rows.sort(key=lambda r: r["converted"])
            for i, r in enumerate(rows, 1):
                r["rank"] = i
        except Exception as exc:
            return _fail("compute", "COMPUTE_ERROR", f"Price conversion failed ({type(exc).__name__}: {exc}).", force_refresh=True)

        today = datetime.now()
        old = [r for r in rows if re.match(r"\d{4}-\d\d", r.get("as_of", ""))
               and (today - datetime.strptime(r["as_of"][:7], "%Y-%m")).days > 90]
        warn = [f"{r['country']} price is from {r['as_of']} and may be out of date." for r in old]
        warn += [f"Skipped {s}: currency not supported by the rate source." for s in skipped]
        return _ok(
            comparison={"rows": rows, "home_country": home_country, "home_currency": home_ccy, "reference": reference},
            warnings=warn,
        )

    # ---- node: summarize (LLM commentary; never fails the run) ----------------------
    async def summarize(state: State) -> dict:
        try:
            text = _strip_think(await narrative_chain.ainvoke({"facts": _facts_text(state)}))
            if not text:
                raise ValueError("empty commentary")
        except Exception:
            text = _plain_summary(state)
        return {"narrative": text}

    # ---- node: save_report (MCP tool) ----------------------------------------------------
    async def save_report(state: State) -> dict:
        title = f"Price comparison - {state['product_name']} - {state['home_country']}"
        try:
            raw = await tools["save_comparison_report"].ainvoke(
                {"title": title, "content": render_report(state), "filename_hint": f"{state['product_name']} {state['home_country']}"}
            )
            data = tool_json(raw)
        except Exception as exc:
            return _fail("report", "REPORT_ERROR", f"The save_comparison_report tool call failed ({type(exc).__name__}: {exc}).")
        if not data.get("ok"):
            return _fail("report", "REPORT_ERROR", f"{data.get('error_type')}: {data.get('error')}")
        return _ok(report_path=data["path"], attempt_log=[f"[report] saved {data['path']}"])

    # ---- node: recover (the retry brain) ---------------------------------------------------
    async def recover(state: State) -> dict:
        retries = state.get("retries", 0) + 1
        code = state.get("error_code") or "PARSE_FAILED"
        target = RETRY_TARGET.get(code, "parse_query")
        update: dict[str, Any] = {
            "retries": retries,
            "retry_target": target,
            "last_error": state.get("error") or "",
            "error": None,
            "error_code": None,
            "error_stage": None,
            "attempt_log": [f"retry {retries}/{MAX_RETRIES}: {code} -> re-run {target}"],
        }
        if code in ("FX_NETWORK", "FX_BAD_DATA"):
            update["force_refresh"] = code == "FX_BAD_DATA"
            await asyncio.sleep(min(1.5 * retries, 4))  # small back-off before calling the API again
        return update

    # ---- terminal nodes ----------------------------------------------------------------------
    async def finalize(state: State) -> dict:
        return {
            "status": "success",
            "final_message": f"{render_report(state)}\n\nReport saved to: {state['report_path']}",
        }

    async def give_up(state: State) -> dict:
        code = state.get("error_code") or "UNKNOWN"
        lines = [
            f"Sorry - I could not finish the comparison (retries used: {state.get('retries', 0)}).",
            f"Last problem: {state.get('error')}",
            f"What to try: {SUGGESTION.get(code, 'Check the request and the setup, then run again.')}",
        ]
        message = "\n".join(lines)
        if state.get("comparison") and state.get("fx"):  # e.g. only the report file could not be written
            message += "\n\nThe comparison itself was calculated:\n\n" + render_report(state)
        return {"status": "failed", "final_message": message}

    # ---- routing ---------------------------------------------------------------------------------
    def route(next_node: str):
        def _route(state: State) -> str:
            if state.get("error"):
                if state.get("error_code") in ("HOME_PRICE_MISSING", "PRODUCT_NOT_FOUND"):
                    return "give_up"
                return "recover" if state.get("retries", 0) < MAX_RETRIES else "give_up"
            return next_node
        return _route

    graph = StateGraph(State)
    for name, fn in [
        ("parse_query", parse_query), ("retrieve_context", retrieve_context), ("fetch_fx", fetch_fx),
        ("compute_comparison", compute_comparison), ("summarize", summarize), ("save_report", save_report),
        ("recover", recover), ("finalize", finalize), ("give_up", give_up),
    ]:
        graph.add_node(name, fn)

    graph.add_edge(START, "parse_query")
    for node, nxt in [
        ("parse_query", "retrieve_context"),
        ("retrieve_context", "fetch_fx"),
        ("fetch_fx", "compute_comparison"),
        ("compute_comparison", "summarize"),
        ("save_report", "finalize"),
    ]:
        graph.add_conditional_edges(node, route(nxt), {nxt: nxt, "recover": "recover", "give_up": "give_up"})
    graph.add_edge("summarize", "save_report")
    graph.add_conditional_edges(
        "recover",
        lambda s: s["retry_target"],
        {t: t for t in ("parse_query", "retrieve_context", "fetch_fx", "save_report")},
    )
    graph.add_edge("finalize", END)
    graph.add_edge("give_up", END)
    return graph.compile()


# =========================================================================== runner / CLI
def mcp_client() -> MultiServerMCPClient:
    env = {k: os.environ[k] for k in ("EXCHANGERATE_API_KEY", "FX_CACHE_TTL_HOURS") if k in os.environ}
    return MultiServerMCPClient({
        "price_tools": {
            "transport": "stdio",
            "command": sys.executable,                      # the same venv Python
            "args": [str(BASE_DIR / "mcp_server.py")],
            "env": env or None,
        }
    })


async def run(query: str, parse_chain=None, narrative_chain=None, us_tax: float = 0) -> State:
    client = mcp_client()
    async with client.session("price_tools") as session:    # one server process for the whole run
        tools = {t.name: t for t in await load_mcp_tools(session)}
        app = build_graph(tools, parse_chain, narrative_chain)
        return await app.ainvoke(
            {"user_query": query, "us_sales_tax": us_tax, "retries": 0, "attempt_log": [], "warnings": []},
            config={"recursion_limit": 60},
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Global Price & Home-Country Savings Comparator")
    parser.add_argument("query", nargs="*", help='e.g. "Compare the 11-inch M5 iPad Pro. I live in India (INR)"')
    parser.add_argument("--rebuild-index", action="store_true", help="re-ingest data/ into the local vector store first")
    parser.add_argument("--verbose", action="store_true", help="always print the step / retry log")
    parser.add_argument("--us-tax", type=float, default=0, help="assumed US sales tax percent")
    parser.add_argument("--demo", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.rebuild_index:
        rag_store.get_store(force_rebuild=True)
    query = " ".join(args.query).strip() or input(
        f"Your request (product + home base), e.g. 'Compare the {DEFAULT_PRODUCT}, I live in India': "
    ).strip()
    if not query:
        sys.exit("No request given.")

    result = asyncio.run(run(query, us_tax=args.us_tax))
    print("\n" + result["final_message"])
    if args.verbose or result.get("retries"):
        print("\n--- step log ---")
        print("\n".join(result.get("attempt_log", [])))


if __name__ == "__main__":
    main()
