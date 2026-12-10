"""Local RAG over data/prices.json and data/regional_notes.md.

* Embeddings: Ollama (default nomic-embed-text), fully local.
* Vector store: Chroma persisted on disk in ./chroma_db.
* The index is rebuilt automatically when the data files or the embedding model change.

Run on its own to test retrieval:
    python rag_store.py --rebuild
    python rag_store.py --search "11-inch M5 iPad Pro"
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from typing import Any

from langchain_chroma import Chroma
from langchain_core.documents import Document
from langchain_ollama import OllamaEmbeddings
from langchain_text_splitters import MarkdownHeaderTextSplitter

from config import (
    CHROMA_DIR,
    EMBED_MODEL,
    NOTES_FILE,
    OLLAMA_BASE_URL,
    PRICES_FILE,
    resolve_country,
)

COLLECTION = "price_knowledge_base"
HASH_FILE = CHROMA_DIR / ".ingest_hash"
MATCH_THRESHOLD = 0.6  # fraction of the user's product words that must be found in a catalog entry

_STOPWORDS = {
    "the", "a", "an", "of", "for", "in", "inch", "inches", "apple", "price", "cost", "new",
    "compare", "buy", "with", "and", "wifi", "wi", "fi",
}


class RagError(RuntimeError):
    """Knowledge base could not be built or searched (usually Ollama is not reachable)."""


class ProductNotFoundError(LookupError):
    def __init__(self, query: str, available: list[str]):
        self.query = query
        self.available = available
        super().__init__(f"No product in the knowledge base matches '{query}'.")


# --------------------------------------------------------------------------- helpers
def _embeddings() -> OllamaEmbeddings:
    return OllamaEmbeddings(model=EMBED_MODEL, base_url=OLLAMA_BASE_URL)


def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", re.sub(r"(\d+)\s*(gb|tb)\b", r"\1\2", text.lower())) if t not in _STOPWORDS}


def _match_score(query: str, meta: dict[str, Any]) -> float:
    """Lexical check used on top of semantic search so '13-inch' never matches an '11-inch' entry.

    Every token that contains a digit (11, m5, 256gb ...) must appear in the catalog entry;
    otherwise the score is 0. For the remaining words we use simple containment.
    """
    q = _tokens(query)
    if not q:
        return 0.0
    d = _tokens(" ".join([meta.get("product_name", ""), meta.get("variant", ""), meta.get("aliases", "")]))
    strict = {t for t in q if any(ch.isdigit() for ch in t)}
    if not strict <= d:
        return 0.0
    return len(q & d) / len(q)


def _load_price_docs() -> tuple[list[Document], list[str]]:
    data = json.loads(PRICES_FILE.read_text(encoding="utf-8"))
    docs: list[Document] = []
    ids: list[str] = []
    for product in data["products"]:
        aliases = product.get("aliases", [])
        for rec in product["prices"]:
            price = str(rec["price"])  # keep exactly as written; converted with Decimal later
            text = (
                f"{product['name']} ({product.get('variant', '')}) costs {rec['currency']} {price} "
                f"in {rec['country']}. {rec.get('price_basis', '')}. "
                f"Also known as: {', '.join(aliases)}."
            )
            meta = {
                "doc_type": "price",
                "product_id": product["id"],
                "product_name": product["name"],
                "variant": product.get("variant", ""),
                "aliases": " | ".join(aliases),
                "country": rec["country"],
                "currency": rec["currency"].upper(),
                "price": price,
                "tax_included": bool(rec.get("tax_included", True)),
                "price_basis": rec.get("price_basis", ""),
                "source_note": rec.get("source_note", ""),
                "as_of": rec.get("as_of", ""),
            }
            docs.append(Document(page_content=text, metadata=meta))
            ids.append(f"price::{product['id']}::{rec['country']}")
    return docs, ids


def _load_note_docs() -> tuple[list[Document], list[str]]:
    splitter = MarkdownHeaderTextSplitter(
        headers_to_split_on=[("#", "doc"), ("##", "country"), ("###", "topic")],
        strip_headers=True,
    )
    docs: list[Document] = []
    ids: list[str] = []
    for i, chunk in enumerate(splitter.split_text(NOTES_FILE.read_text(encoding="utf-8"))):
        country = chunk.metadata.get("country", "").strip()
        if not country or not chunk.page_content.strip():
            continue  # intro text above the first '## Country' heading
        country = resolve_country(country) or country
        topic = chunk.metadata.get("topic", "Overview").strip()
        text = f"[{country} - {topic}] {chunk.page_content.strip()}"
        docs.append(Document(page_content=text, metadata={"doc_type": "note", "country": country, "topic": topic}))
        ids.append(f"note::{country}::{i}")
    return docs, ids


def _data_hash() -> str:
    h = hashlib.sha256()
    h.update(EMBED_MODEL.encode())
    for path in (PRICES_FILE, NOTES_FILE):
        h.update(path.read_bytes())
    return h.hexdigest()


# --------------------------------------------------------------------------- store
_STORE: Chroma | None = None


def _open() -> Chroma:
    return Chroma(
        collection_name=COLLECTION,
        embedding_function=_embeddings(),
        persist_directory=str(CHROMA_DIR),
    )


def get_store(force_rebuild: bool = False) -> Chroma:
    """Return the Chroma store, (re)ingesting the data files when needed."""
    global _STORE
    if _STORE is not None and not force_rebuild:
        return _STORE

    current = _data_hash()
    up_to_date = HASH_FILE.exists() and HASH_FILE.read_text().strip() == current
    store = _open()
    if force_rebuild or not up_to_date:
        try:
            try:
                store.delete_collection()
            except Exception:  # collection may not exist yet
                pass
            store = _open()
            price_docs, price_ids = _load_price_docs()
            note_docs, note_ids = _load_note_docs()
            store.add_documents(price_docs + note_docs, ids=price_ids + note_ids)
        except Exception as exc:
            raise RagError(
                f"Could not build the local knowledge base ({type(exc).__name__}: {exc}). "
                f"Check that Ollama is running and that '{EMBED_MODEL}' is pulled "
                f"(ollama pull {EMBED_MODEL})."
            ) from exc
        CHROMA_DIR.mkdir(parents=True, exist_ok=True)
        HASH_FILE.write_text(current)
    _STORE = store
    return store


def list_catalog() -> list[str]:
    """Human-readable list of products currently in the knowledge base."""
    got = get_store().get(where={"doc_type": {"$eq": "price"}}, include=["metadatas"])
    seen: dict[str, str] = {}
    for m in got["metadatas"]:
        seen[m["product_id"]] = f"{m['product_name']} ({m['variant']})"
    return sorted(seen.values())


def list_countries(product_id: str | None = None) -> list[str]:
    where: dict[str, Any] = {"doc_type": {"$eq": "price"}}
    if product_id:
        where = {"$and": [where, {"product_id": {"$eq": product_id}}]}
    got = get_store().get(where=where, include=["metadatas"])
    return sorted({m["country"] for m in got["metadatas"]})


# --------------------------------------------------------------------------- retrieval
def retrieve(product_query: str, k: int = 8) -> dict[str, Any]:
    """Find the product, all of its prices and the regional notes for those countries.

    1. Semantic search (embeddings) over price documents -> candidate products.
    2. Lexical sanity check picks the best candidate or raises ProductNotFoundError.
    3. Exact metadata lookup fetches every country's price for that product.
    4. Per-country semantic search pulls the tax/VAT/duty notes (plus 'General').
    """
    store = get_store()
    try:
        hits = store.similarity_search_with_score(product_query, k=k, filter={"doc_type": "price"})
    except Exception as exc:
        raise RagError(f"Knowledge-base search failed ({type(exc).__name__}: {exc}).") from exc

    best: tuple[float, int, dict[str, Any]] | None = None
    for rank, (doc, _score) in enumerate(hits):
        score = _match_score(product_query, doc.metadata)
        if score >= MATCH_THRESHOLD and (best is None or (score, -rank) > (best[0], -best[1])):
            best = (score, rank, doc.metadata)
    if best is None:
        raise ProductNotFoundError(product_query, list_catalog())

    score, _, meta = best
    product_id = meta["product_id"]
    got = store.get(
        where={"$and": [{"doc_type": {"$eq": "price"}}, {"product_id": {"$eq": product_id}}]},
        include=["metadatas"],
    )
    records = sorted(
        (
            {
                "country": m["country"],
                "currency": m["currency"],
                "price": m["price"],
                "tax_included": m["tax_included"],
                "price_basis": m["price_basis"],
                "source_note": m["source_note"],
                "as_of": m["as_of"],
            }
            for m in got["metadatas"]
        ),
        key=lambda r: r["country"],
    )

    notes: list[dict[str, str]] = []
    try:
        for country in [r["country"] for r in records] + ["General"]:
            found = store.similarity_search(
                f"{meta['product_name']} VAT GST sales tax import duty warranty {country}",
                k=3,
                filter={"$and": [{"doc_type": {"$eq": "note"}}, {"country": {"$eq": country}}]},
            )
            for d in found:
                text = d.page_content.split("] ", 1)[-1]
                notes.append({"country": country, "topic": d.metadata.get("topic", ""), "text": text})
    except Exception as exc:
        raise RagError(f"Notes search failed ({type(exc).__name__}: {exc}).") from exc

    return {
        "product_id": product_id,
        "product_name": f"{meta['product_name']} ({meta['variant']})",
        "match_score": round(score, 2),
        "price_records": records,
        "notes": notes,
    }


# --------------------------------------------------------------------------- CLI
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Build / test the local knowledge base")
    parser.add_argument("--rebuild", action="store_true", help="force re-ingestion of the data files")
    parser.add_argument("--search", metavar="PRODUCT", help="run a retrieval and print the result")
    args = parser.parse_args()

    get_store(force_rebuild=args.rebuild)
    print(f"Knowledge base ready. Catalog: {list_catalog()}")
    if args.search:
        try:
            print(json.dumps(retrieve(args.search), indent=2, ensure_ascii=False))
        except ProductNotFoundError as err:
            print(f"{err} Available: {err.available}")
