"""Development: serves the built web app on this computer, and passes /fake-drive/… on to
scripts/fake_drive.py, so the web app and the Windows app (NEURALLOOP_FAKE_DRIVE) can sync without a Google
account.

    python scripts/fake_drive.py                     # the stand-in, on 127.0.0.1:8765
    python web/build.py --fake-drive && python web/serve.py [--port 8770] [--drive http://127.0.0.1:8765]

Then open http://127.0.0.1:8770/ (a phone on the same network can't reach it: it listens on this computer
only, like the stand-in). Service workers need http://127.0.0.1 or https, which this is."""

import argparse
import functools
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib import error, parse, request

ROOT = Path(__file__).resolve().parents[1]
PREFIX = "/fake-drive"


class Handler(SimpleHTTPRequestHandler):
    drive = "http://127.0.0.1:8765"

    def log_message(self, *args):
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def _proxy(self, method: str) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        url = self.drive + self.path[len(PREFIX) :]
        headers = {k: v for k, v in self.headers.items() if k.lower() in ("content-type", "authorization")}
        req = request.Request(url, data=body, method=method, headers=headers)
        if body is not None:
            req.add_header("Content-Length", str(len(body)))
        try:
            reply = request.urlopen(req, timeout=60)
            status, data, got = reply.status, reply.read(), reply.headers
        except error.HTTPError as e:
            status, data, got = e.code, e.read(), e.headers
        self.send_response(status)
        for key in ("Content-Type",):
            if got.get(key):
                self.send_header(key, got[key])
        if got.get("Location"):  # the upload session, through this server too
            there = parse.urlsplit(got["Location"])
            self.send_header(
                "Location", f"http://{self.headers['Host']}{PREFIX}{there.path}?{there.query}".rstrip("?")
            )
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.startswith(PREFIX + "/"):
            return self._proxy("GET")
        return super().do_GET()

    def do_POST(self):
        return self._proxy("POST") if self.path.startswith(PREFIX + "/") else self.send_error(405)

    def do_PATCH(self):
        return self._proxy("PATCH") if self.path.startswith(PREFIX + "/") else self.send_error(405)

    def do_PUT(self):
        return self._proxy("PUT") if self.path.startswith(PREFIX + "/") else self.send_error(405)

    def do_DELETE(self):
        return self._proxy("DELETE") if self.path.startswith(PREFIX + "/") else self.send_error(405)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--port", type=int, default=8770)
    parser.add_argument("--dir", default=str(ROOT / "dist" / "web"))
    parser.add_argument("--drive", default="http://127.0.0.1:8765")
    args = parser.parse_args()
    Handler.drive = args.drive.rstrip("/")
    Handler.extensions_map = {
        **Handler.extensions_map,
        ".mjs": "text/javascript",
        ".webmanifest": "application/manifest+json",
    }
    server = ThreadingHTTPServer(("127.0.0.1", args.port), functools.partial(Handler, directory=args.dir))
    print(f"NeuralLoop's web app: http://127.0.0.1:{args.port}/", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
