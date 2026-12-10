# Global Price Comparator


## Browser interface

Run `python web_app.py` from this folder to open PriceScope in your browser.
It uses the same `.env` file as the live terminal command. Keep the PowerShell
window open while you use the website. Press Ctrl+C there when finished.
The interface is served on this computer at http://127.0.0.1:8765.

## Live comparison

The default command searches Google Shopping via SerpApi, ranks the cheapest
matching listing found per market, and converts prices to your home currency.
It prints the recommendation and writes a Markdown report in `reports/`.
Use the exact make and model. Include storage, size or other variants when
they change the price. The listing filter checks title terms, condition and
local currency. Review the listing title and link before buying.

1. Use Python 3.10 or later. The live command needs no pip packages or Ollama.
2. Create a [SerpApi account](https://serpapi.com/users/sign_up). Copy
   `.env.example` to `.env` and add your SerpApi key to `SERPAPI_KEY=`.
3. Run from the extracted project directory in PowerShell.

```powershell
Copy-Item .env.example .env
notepad .env
python cli.py --home IN --countries IN,US,AE "Sony WH-1000XM5"
```

Omit `--countries` to search all 18 configured markets. Each market uses one
shopping API request and the home market is always included. Run
`python cli.py --help` for available market codes. Market coverage varies
by provider and product. Markets without a comparable listing appear in the report.

Prices reflect listings found in the search. Shipping, taxes, customs and
payment fees can change the result. When a home price is available, the
report shows the extra-cost threshold at which buying abroad stops saving
money. When the same variant matters, include it explicitly in the search.

## Bundled offline-data demo

The instructions below describe the original sample-data workflow. Launch it
with `python graph_app.py --demo` after installing its optional dependencies.
The demo uses offline product data and can still fetch live exchange rates.

Compares the price of a product across countries using **live exchange rates**, converts every
price into *your* home currency, ranks countries from cheapest to most expensive and shows the
exact saving (or extra cost) versus buying at home. Everything runs locally for **$0**:
Ollama (LLM + embeddings), Chroma (vector store on disk), a FastMCP server over stdio, and
the free ExchangeRate-API open endpoint.

## Folder structure

```
price-comparator/
├── graph_app.py          LangGraph workflow + CLI (entry point)
├── mcp_server.py         FastMCP stdio server: get_fx_rates, save_comparison_report
├── rag_store.py          Local RAG: ingest + search (Chroma on disk, Ollama embeddings)
├── config.py             Paths, model names, country/currency tables
├── requirements.txt
├── .env.example          Optional settings (API key, model names, cache TTL)
├── data/
│   ├── prices.json       Sample product prices (iPad Pro 11-inch M5: India, US, UAE)
│   └── regional_notes.md Sample VAT / GST / duty notes per country
├── chroma_db/            (auto-created) persistent vector index
├── cache/fx_cache.json   (auto-created) cached exchange rates
├── reports/              (auto-created) saved comparison reports (.md)
└── tests/test_offline.py Offline tests of the retry loop (fake LLM / RAG / MCP tools)
```

## Setup (one time)

1. **Install Ollama** from https://ollama.com/download (Windows/macOS: start the app; Linux: `ollama serve`).
2. **Pull the two local models:**
   ```bash
   ollama pull qwen3:8b
   ollama pull nomic-embed-text
   ```
   Smaller machine? Use `qwen3:4b` and set `LLM_MODEL=qwen3:4b` in `.env`.
   Alternative embedding model: `ollama pull qwen3-embedding:0.6b` and set `EMBED_MODEL=qwen3-embedding:0.6b`.
3. **Create a virtual environment and install packages** (Python 3.10+):
   ```bash
   cd price-comparator
   python -m venv .venv
   # Windows:      .venv\Scripts\activate
   # macOS/Linux:  source .venv/bin/activate
   pip install -r requirements.txt
   ```
4. *(Optional)* `copy .env.example .env` (Windows) or `cp .env.example .env` and edit it.
   No API key is needed. If you have a free key from exchangerate-api.com, set `EXCHANGERATE_API_KEY`.

## Run

```bash
# Build the knowledge base once (it also rebuilds itself automatically when data/ changes)
python rag_store.py --rebuild

# Ask a question
python graph_app.py --demo "Compare the 11-inch M5 iPad Pro prices across countries. I live in India."
python graph_app.py --demo "11-inch M5 iPad Pro, my home base is Dubai, UAE (AED)"

# Interactive prompt
python graph_app.py --demo

# Show the step / retry log too
python graph_app.py --demo --verbose "11-inch M5 iPad Pro, I live in India"
```

The result is printed in the terminal and saved as a Markdown file in `reports/`.

## Test without Ollama or internet

```bash
pip install pytest
python -m pytest tests -q
```

The tests replace the LLM, the vector store and the MCP tools with fakes and check ranking, exact savings,
the invalid-currency fix, network retries, report-write retries and the 3-retry give-up message.

## How it works

```
parse_query -> retrieve_context -> fetch_fx -> compute_comparison -> summarize -> save_report -> finalize
     ^               ^                 ^                                              ^
     +---------------+-----------------+------------- recover (max 3 retries) --------+---> give_up
```

| Step | What happens |
|---|---|
| `parse_query` | qwen3 (via LangChain structured output) extracts product, home country and optional currency. Python then normalises it (Dubai -> UAE -> AED). |
| `retrieve_context` | Semantic search in Chroma finds the product, an exact lookup fetches all its country prices, and per-country search returns the tax / VAT / duty notes. |
| `fetch_fx` | Calls the MCP tool `get_fx_rates` (live rates, cached in `cache/fx_cache.json`). |
| `compute_comparison` | Converts, ranks and computes savings with Python `Decimal`. **The LLM never does the maths.** |
| `summarize` | The LLM writes a short commentary from the computed facts (falls back to a plain sentence if it fails). |
| `save_report` | Calls the MCP tool `save_comparison_report`, which writes to `reports/`. |

**Retry loop.** Any failing step sets an error code. A conditional edge sends the run to `recover`,
which retries up to **3 times** and then goes to `give_up` with a clear message and what to do next:

| Problem | Recovery |
|---|---|
| LLM output unusable, or home country / currency unknown | Re-parse, passing the error and the supported countries as feedback |
| Product not found | Re-parse with the product catalog as a hint, and search wider (`k` grows each retry) |
| No price for the home country | Re-parse with the list of countries that do have prices |
| Invalid currency code (rejected by the API) | The bad code is dropped; the home country's default currency is used |
| Network / bad API response | Back-off, then call `get_fx_rates` again (a stale cached rate is used with a warning if one exists) |
| Rate looks wrong during maths | Force-refresh rates, then recompute |
| Report file cannot be written | Only the save step is retried |

## Add your own product or country

1. Edit `data/prices.json` (add a product or another entry in `prices`). The `country` must match a
   `## Country` heading in `data/regional_notes.md` and a name in `config.py` (`COUNTRY_CURRENCY`).
2. Add tax / duty notes under that country's heading in `data/regional_notes.md`.
3. Run `python rag_store.py --rebuild` (or just run the app, which re-ingests when the files change).

> The sample prices are launch-era (Oct 2025) list prices and retailer listings, kept for demo purposes.
> Retail prices move, so verify on apple.com/in, /us and /ae before relying on a number.
> Tax and customs notes are general; check the official rules before buying abroad.

## Troubleshooting

| Message | Fix |
|---|---|
| `Failed to connect to Ollama` / `ConnectError` | Start Ollama (`ollama serve`) and confirm both models appear in `ollama list`. |
| `model "qwen3:8b" not found` | `ollama pull qwen3:8b` (and `ollama pull nomic-embed-text`). |
| Changed `EMBED_MODEL` | Run `python rag_store.py --rebuild` (vectors from different models are not compatible). |
| `ImportError` mentioning `mcp` / `fastmcp` | You have fastmcp 4.x. Run `pip install -r requirements.txt` again (it pins fastmcp 3.x and mcp 1.x). |
| `network_error` from the FX tool | Check your internet connection; the open endpoint needs no key. Cached rates are reused when available. |
| Reset everything | Delete the `chroma_db/` and `cache/` folders. |

## Attribution

Exchange rates by [Exchange Rate API](https://www.exchangerate-api.com). The open endpoint
is rate-limited, which is why results are cached on disk (default 6 hours).
