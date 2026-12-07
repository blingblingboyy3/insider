"""Local test server for the Research feature. Run:  python3 tests/dev_server.py   then open http://localhost:8765/

Serves the repo's files (so docs/ is the app, exactly as on GitHub Pages) and gives tests/worker.html a way to let the
Worker code reach its real data sources from a browser: /__up?u=<address> fetches that address from this computer.
It only listens on this computer and only fetches from the hosts the Worker itself uses.
"""
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOSTS = {"query1.finance.yahoo.com", "query2.finance.yahoo.com", "feeds.finance.yahoo.com", "api.nasdaq.com", "news.google.com",
         "www.sec.gov", "data.sec.gov", "efts.sec.gov", "api.coingecko.com", "api.exchange.coinbase.com", "api.kraken.com", "api.coinpaprika.com", "www.bing.com", "api.gdeltproject.org"}


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=str(ROOT), **k)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def do_GET(self):
        if not self.path.startswith("/__up?"):
            return super().do_GET()
        u = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("u", [""])[0]
        if urllib.parse.urlsplit(u).scheme != "https" or urllib.parse.urlsplit(u).hostname not in HOSTS:
            self.send_error(403, "host not on the list")
            return
        try:
            headers = json.loads(self.headers.get("x-up-headers") or "{}")
            headers.pop("Accept-Encoding", None)
            with urllib.request.urlopen(urllib.request.Request(u, headers=headers), timeout=20) as r:
                status, body, ctype = r.status, r.read(), r.headers.get("Content-Type", "application/octet-stream")
        except urllib.error.HTTPError as e:
            status, body, ctype = e.code, e.read(), e.headers.get("Content-Type", "text/plain")
        except Exception as e:  # noqa: BLE001
            status, body, ctype = 599, str(e).encode(), "text/plain"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    print(f"http://localhost:{port}/docs/  (app)   http://localhost:{port}/tests/worker.html  (Worker tests)")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
