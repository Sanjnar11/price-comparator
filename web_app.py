"""Serve the price comparison website on this computer."""
import argparse
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from decimal import Decimal, InvalidOperation
import json
from urllib.parse import urlsplit
import webbrowser

from costs import after_duty, with_tax
from live_prices import MARKETS, ROOT, RatesError, api_key, find_prices, render_report, words
from verified_prices import check_page

ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}


class Website(BaseHTTPRequestHandler):
    def send_content(self, status, content, data):
        self.send_response(status)
        self.send_header("Content-Type", content)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, status, data):
        self.send_content(status, "application/json", json.dumps(data, default=str).encode())

    def do_GET(self):
        path = urlsplit(self.path).path
        if path in ASSETS:
            name, content = ASSETS[path]
            self.send_content(200, content, (ROOT / "website" / name).read_bytes())
        elif path == "/api/markets":
            self.send_json(200, {code: [name, currency] for code, (name, currency, _) in MARKETS.items()})
        else:
            self.send_error(404)

    def do_POST(self):
        if self.path != "/api/compare":
            self.send_error(404)
            return
        origin = self.headers.get("Origin")
        allowed = [f"http://{host}:{self.server.server_port}" for host in ("127.0.0.1", "localhost")]
        if origin and origin not in allowed:
            self.send_json(403, {"error": "Open the website using " + allowed[0]})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 1 <= length <= 4096 or self.headers.get_content_type() != "application/json":
                raise ValueError
            body = json.loads(self.rfile.read(length))
            query, home, selected = body["product"].strip(), body["home"], body["markets"]
            if not 1 <= len(query) <= 180 or not any(char.isalnum() for char in query):
                raise ValueError
            if home not in MARKETS or not isinstance(selected, list) or any(code not in MARKETS for code in selected):
                raise ValueError
            countries = list(dict.fromkeys([home, *selected]))
            storage = body.get("storage", "").strip()
            us_tax = Decimal(str(body.get("us_tax") or 0))
            if len(storage) > 20 or not (us_tax.is_finite() and 0 <= us_tax <= 20):
                raise ValueError
        except (ValueError, AttributeError, TypeError, KeyError, InvalidOperation):
            self.send_json(400, {"error": "Enter a product name, valid markets and a US tax from 0 to 20."})
            return
        if storage and not words(storage) <= words(query):
            query = f"{query} {storage}"
        key = api_key()
        if not key:
            self.send_json(400, {"error": "Add your SerpApi key after SERPAPI_KEY= in the .env file, then try again."})
            return
        try:
            ranked, missing = find_prices(query, home, countries, key)
        except RatesError as error:
            self.send_json(502, {"error": str(error)})
            return
        except (OSError, ValueError) as error:
            self.send_json(502, {"error": f"The search failed: {type(error).__name__}."})
            return
        ranked = sorted(((with_tax(t, o.country, us_tax), o) for t, o in ranked), key=lambda e: e[0])
        report, _ = render_report(query, home, countries, ranked, missing)
        offers = [dict(asdict(o), converted=t, after_duty=after_duty(t, o.country, home),
                       check=check_page(o, query) if body.get("check_pages") else "") for t, o in ranked]
        report += f"\n\nAssumed US sales tax: {us_tax}%. After-duty figures are estimates.\n"
        report += "\n".join(f"- {MARKETS[o['country']][0]}: {MARKETS[home][1]} {o['after_duty']:,.2f} after duty. {o['check']}" for o in offers)
        self.send_json(200, {"product": query, "home": home, "searched": len(countries),
                             "report": report, "offers": offers, "missing": missing})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", args.port), Website) as server:
        url = f"http://127.0.0.1:{server.server_port}"
        print(f"PriceScope is running at {url}. Press Ctrl+C to stop.", flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
