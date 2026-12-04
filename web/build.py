"""Builds the phone's web app into dist/web: a static site any web host can serve (GitHub Pages, say).

    python web/build.py [--out dist/web] [--fake-drive]

What it holds:

    index.html             → ui/index.html
    ui/                    the Windows app's screens (windows/neuralloop_desktop/ui), with web/bridge.js in
                           place of pywebview, and web/phone.css for small screens
    assets/                Pip's poses and the fonts (the pipeline's assets)
    py/neuralloop.zip      the Python the page runs: windows/neuralloop_desktop (the core, the library, an
                           open book, the sync engine), neuralloop_books/portable.py, and web/webapi.py
    py/pypdf-*.whl         pure Python, for a PDF chapter's reading time (windows/requirements.txt's version)
    sw.js, files.json      the service worker, and the files it keeps for offline use
    manifest.webmanifest, icon-*.png

Pyodide and pdf.js come from cdn.jsdelivr.net (their npm packages, pinned below) and are kept by the service
worker after the first visit. Google's sign-in needs a **Web application** OAuth client in the same Google
Cloud project as the other apps, with this site's address as an authorised JavaScript origin: its client ID
goes in web/google-client.json ({"client_id": "…"}, not in git) or the NEURALLOOP_WEB_CLIENT_ID environment
variable. `--fake-drive` builds for development with scripts/fake_drive.py instead (see web/serve.py).
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
UI = ROOT / "windows" / "neuralloop_desktop" / "ui"
PYODIDE = "https://cdn.jsdelivr.net/npm/pyodide@314.0.8/"  # the npm package: the core, all this app loads
PDFJS = "https://cdn.jsdelivr.net/npm/pdfjs-dist@6.5.438"
ICON = ROOT / "apple" / "App" / "iPad" / "Assets.xcassets" / "AppIcon.appiconset" / "icon-1024.png"
FAKE_DRIVE_PATH = "fake-drive"  # web/serve.py passes this path on to scripts/fake_drive.py


def pypdf_version() -> str:
    text = (ROOT / "windows" / "requirements.txt").read_text(encoding="utf-8")
    found = re.search(r"^pypdf==([0-9.]+)", text, re.M)
    if not found:
        raise SystemExit("windows/requirements.txt doesn't pin pypdf")
    return found[1]


def client_id() -> str:
    from_env = os.environ.get("NEURALLOOP_WEB_CLIENT_ID", "").strip()
    if from_env:
        return from_env
    try:
        data = json.loads((WEB / "google-client.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    data = data.get("web", data) if isinstance(data, dict) else {}
    found = data.get("client_id", "") if isinstance(data, dict) else ""
    return found if isinstance(found, str) and found.endswith(".apps.googleusercontent.com") else ""


def python_zip(out: Path) -> None:
    """The Python the page imports, as one zip: only .py files, never caches or the screens."""
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        package = ROOT / "windows" / "neuralloop_desktop"
        for path in sorted(package.rglob("*.py")):
            if "__pycache__" not in path.parts:
                z.write(path, path.relative_to(package.parent).as_posix())
        books = ROOT / "pipeline" / "neuralloop_books"
        for name in ("__init__.py", "portable.py"):
            z.write(books / name, f"neuralloop_books/{name}")
        z.write(WEB / "webapi.py", "webapi.py")


def pypdf_wheel(out: Path) -> str:
    version = pypdf_version()
    for found in out.glob(f"pypdf-{version}-*.whl"):
        return found.name
    subprocess.run(
        [sys.executable, "-m", "pip", "download", "--quiet", "--no-deps", "--only-binary=:all:",
         f"pypdf=={version}", "-d", str(out)],
        check=True,
    )  # fmt: skip
    return next(out.glob(f"pypdf-{version}-*.whl")).name


def icons(out: Path) -> list[str]:
    from PIL import Image  # Pillow: in windows/requirements.txt and the pipeline's dev tools

    picture = Image.open(ICON).convert("RGBA")
    names = []
    for size in (192, 512):
        name = f"icon-{size}.png"
        picture.resize((size, size), Image.LANCZOS).save(out / name)
        names.append(name)
    shutil.copyfile(out / "icon-192.png", out / "apple-touch-icon.png")
    return names


def page(config: dict) -> str:
    """The Windows app's ui/index.html, with the web app's bridge in place of the development shim."""
    html = (UI / "index.html").read_text(encoding="utf-8")
    head = (
        # The phone's status and navigation bars take the page's own paper colour, light or dark (styles.css).
        '  <meta name="theme-color" media="(prefers-color-scheme: light)" content="#FFF7F2">\n'
        '  <meta name="theme-color" media="(prefers-color-scheme: dark)" content="#1D1716">\n'
        '  <link rel="manifest" href="../manifest.webmanifest">\n'
        '  <link rel="apple-touch-icon" href="../apple-touch-icon.png">\n'
        '  <meta name="apple-mobile-web-app-capable" content="yes">\n'
        '  <link rel="stylesheet" href="phone.css">\n'
        f"  <script>window.NL_WEB_CONFIG = {json.dumps(config)};</script>\n"
    )
    html = html.replace(
        '  <link rel="stylesheet" href="styles.css">\n',
        '  <link rel="stylesheet" href="styles.css">\n' + head,
    )
    html = html.replace('  <script src="browser-shim.js"></script>\n', "")
    html = html.replace(
        '  <script src="app.js"></script>\n',
        '  <script src="app.js"></script>\n  <script src="bridge.js"></script>\n',
    )
    if "bridge.js" not in html or "browser-shim" in html:
        raise SystemExit("ui/index.html changed: update page() in web/build.py")
    return html


def build(out: Path, fake_drive: bool = False, pyodide: str = PYODIDE, pdfjs: str = PDFJS) -> Path:
    if out.exists():
        keep = list(out.glob("py/pypdf-*.whl"))
        saved = {p.name: p.read_bytes() for p in keep}
        shutil.rmtree(out)
    else:
        saved = {}
    (out / "ui").mkdir(parents=True)
    (out / "py").mkdir()
    for name, data in saved.items():
        (out / "py" / name).write_bytes(data)
    for path in UI.iterdir():
        if path.is_file() and path.name not in ("index.html", "browser-shim.js", "pip.html", "pip.js"):
            shutil.copyfile(path, out / "ui" / path.name)
    shutil.copyfile(WEB / "bridge.js", out / "ui" / "bridge.js")
    shutil.copyfile(WEB / "phone.css", out / "ui" / "phone.css")
    assets = ROOT / "pipeline" / "neuralloop_books" / "assets"
    shutil.copytree(assets / "fonts", out / "assets" / "fonts")
    shutil.copyfile(assets / "pip-poses.js", out / "assets" / "pip-poses.js")
    python_zip(out / "py" / "neuralloop.zip")
    wheel = pypdf_wheel(out / "py")
    config = {
        "pyodide": pyodide,
        "pdfjs": pdfjs,
        "pypdf": wheel,
        "clientId": "" if fake_drive else client_id(),
        "driveBase": f"__ROOT__/{FAKE_DRIVE_PATH}" if fake_drive else "",
    }
    (out / "ui" / "index.html").write_text(page(config), encoding="utf-8")
    (out / "index.html").write_text(
        '<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="0; url=ui/index.html">'
        '<title>NeuralLoop</title><a href="ui/index.html">NeuralLoop</a>\n',
        encoding="utf-8",
    )
    names = icons(out)
    manifest = {
        "name": "NeuralLoop",
        "short_name": "NeuralLoop",
        "description": "Study the books your PC prepared, on your phone.",
        "start_url": "ui/index.html",
        "scope": "./",
        "display": "standalone",
        # Android colours an installed app's navigation (gesture) bar from the manifest alone, with one colour
        # for light and dark: the dark paper suits both, where a light one leaves a white strip under a dark
        # app.
        "background_color": "#1D1716",
        "theme_color": "#1D1716",
        "icons": [
            {"src": n, "sizes": n[5:-4] + "x" + n[5:-4], "type": "image/png", "purpose": "any"} for n in names
        ],
    }
    (out / "manifest.webmanifest").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    files = sorted(
        p.relative_to(out).as_posix()
        for p in out.rglob("*")
        if p.is_file() and p.name not in ("sw.js", "files.json")
    )
    (out / "files.json").write_text(json.dumps(files), encoding="utf-8")
    fingerprint = hashlib.sha256()
    for name in files:
        fingerprint.update(name.encode() + b"\0" + (out / name).read_bytes())
    worker = (WEB / "sw.js").read_text(encoding="utf-8").replace("__VERSION__", fingerprint.hexdigest()[:16])
    (out / "sw.js").write_text(worker, encoding="utf-8")
    if fake_drive:  # the stand-in's address is the page's own (web/serve.py passes it on)
        index = out / "ui" / "index.html"
        index.write_text(
            index.read_text(encoding="utf-8").replace('"__ROOT__/', '"" + location.origin + "/'),
            encoding="utf-8",
        )
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", default=str(ROOT / "dist" / "web"))
    parser.add_argument("--fake-drive", action="store_true", help="sync through web/serve.py's stand-in")
    parser.add_argument("--pyodide", default=PYODIDE, help="where Pyodide is (development: a local copy)")
    parser.add_argument("--pdfjs", default=PDFJS, help="where pdf.js is (development: a local copy)")
    args = parser.parse_args()
    out = build(Path(args.out), args.fake_drive, args.pyodide, args.pdfjs)
    if not args.fake_drive and not client_id():
        print("No Google client ID (web/google-client.json or NEURALLOOP_WEB_CLIENT_ID): sync stays off.")
    print(f"Built the web app in {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
