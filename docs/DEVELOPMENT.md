# NeuralLoop (Mac and Windows)

Pip lives in your menu bar. Drop a PDF or EPUB on NeuralLoop and every chapter becomes a learning loop: listen (video +
podcast), read with a guide, recall in your own words and take a quiz, remake the mind map from memory and explore the
concept graph, then flashcards on a spaced-repetition schedule. The book map grows with every chapter you map. NotebookLM
makes everything by default; your own AI takes over whenever NotebookLM can't (or all the time, if you choose).

## Install

Download `NeuralLoop-<version>.dmg`, drag NeuralLoop to Applications, and open it. It isn't signed by Apple yet, so the first
time macOS asks: open System Settings → Privacy & Security and choose **Open Anyway**. The programs it needs are inside the
app (Python, every AI provider, Rumik's voice engine, NotebookLM, Chromium for videos, and Ollama); Rumik's voices and the
local model download the first time your Mac's own AI is used.

After an update, macOS may ask once whether NeuralLoop may use what it saved in your keychain ("NeuralLoop wants to use
your confidential information…"). Enter your Mac's login password and click **Always Allow**; that's NeuralLoop reading
its own API keys and Google sign-in again (each build is signed ad hoc, so macOS sees it as a new app).

## Using it

- **Add a book**: drop it on the window or choose Add a book. Pip prepares each chapter just before you reach it
  (spec 08): chapter 1 whole and chapter 2's quick items first, then a chapter or two ahead of wherever you are.
  Settings → Your AI → **Prepare whole books right away** makes every chapter at once instead; a book's **Prepare more**
  does the same for that book and retries anything that needs another go.
- **Settings** (⌘,): sign in with Google for NotebookLM, pick your AI and keys (kept in the Keychain), voices and podcast
  length, and nudges (at most one a day, never in quiet hours, backing off if you skip them).
- **Menu bar**: pick up where you left off, play the chapter's podcast and video, review due cards, see NotebookLM's allowance.
- Books and progress live in `~/Library/Application Support/app.neuralloop.books/books/`.

## For developers

```bash
make setup     # once: Python dev tools, Playwright + Chromium (for explainer videos)
make check     # linters + every test (Python and Swift)
make mac       # build and open the app (Xcode + XcodeGen: brew install xcodegen)
make package   # dist/NeuralLoop-<version>.dmg
```

- `pipeline/` — the Python pipeline (a book in, `book.json` out); see its README and `CLAUDE.md` for the file map.
- `apple/Sources/NeuralLoopCore` — the app's pure logic with Swift tests; `apple/App` — SwiftUI views and services.
- `scripts/` — the runtime build (hash-locked packages, checksummed Ollama) and packaging.

The rules: pure logic lives in `NeuralLoopCore` and `neuralloop_books`, with tests; screens stay thin. Write the failing test
first, then the change. `CLAUDE.md` has the contracts between the app and the pipeline.

## Windows

The Windows app is Python all the way down: `windows/neuralloop_desktop` with a web window (pywebview on Microsoft
Edge WebView2) instead of SwiftUI. It reads and writes the same book folders, `book.json`, `progress.json`, and
`ai.json` as the Mac, and runs the same pipeline.

| Path | What it is |
|---|---|
| `windows/neuralloop_desktop/core` | The Mac app's pure rules (`NeuralLoopCore`), ported to Python with the Swift tests: FSRS, the loop, progress merging, the just-ahead window, nudges, the pipeline's command line, IMA4 CAF decoding for Silly mode's sounds |
| `windows/neuralloop_desktop/app` | I/O: the library and its background loop, pipeline runs, a local web server for the window (random token, `127.0.0.1` only), keys in Windows Credential Manager, the tray, toasts, and whether the moment suits the big Pip (`SHQueryUserNotificationState`, microphone in use) |
| `windows/neuralloop_desktop/ui` | The window: shelf, the five steps, the book map, Settings, Pip's panel, and the big Pip (`pip.html`) |
| `windows/build.py`, `NeuralLoop.spec`, `installer.iss` | The build: `NeuralLoop.exe` (the app) and `nl-book.exe` (the pipeline, a console program the app reads) in one PyInstaller folder, and a per-user Inno Setup installer |

Working on it:

```bash
pip install --require-hashes -r windows/requirements.txt   # on Windows (hash-locked; refresh: windows/requirements.in)
pip install --no-deps --no-build-isolation -e ./pipeline -e ./windows
cd windows && python -m pytest -q          # make test-windows; not part of make test (CI runs it on Windows)
make windows-dev                           # the window in your browser (no tray or native dialogs), on any OS
python -m neuralloop_desktop               # the real app, on Windows (from windows/)
python windows/build.py                    # dist/NeuralLoop-<version>-Setup.exe and a zip (`make windows`)
```

`NEURALLOOP_HOME` puts the library somewhere other than `%LOCALAPPDATA%\NeuralLoop` (on a Mac or Linux, the app uses its own `NeuralLoop for Windows (development)` folder next to the Mac app's, never the Mac app's library), so a test library never touches yours.
The Windows CI job (`.github/workflows/windows.yml`) runs both test suites on Windows, builds, makes the sample book with
the built `nl-book.exe`, and uploads the installer.

Kokoro's phonemes come from the `espeak-ng` program, run as its own process (it's GPL-3.0; NeuralLoop never loads its
library). The Windows build ships the official one (`build.py` fetches it, pinned by SHA-256); on Linux install it
(`sudo apt install espeak-ng`); `NEURALLOOP_ESPEAK` points at any other copy.

Drive sync works on Windows (Settings → Sync; the PC prepares books like the Mac, see "Google Drive sync" below). Not on
Windows: the Mac's "move into Applications" sheet (the installer covers it). Voices are Kokoro (Apache-2.0) instead of Rumik, which needs Apple silicon. The installer
isn't signed, so SmartScreen asks once (**More info → Run anyway**).

## Signing

`make package` makes a DMG that is **ad-hoc signed** (every Mach-O file in the runtime, inside out, then the app), **not
notarized**, with the **hardened runtime off** (`ENABLE_HARDENED_RUNTIME: NO` in `apple/project.yml`). Ollama keeps its
own Developer ID signature. So people choose **Open Anyway** once, and after each update macOS may ask once to let
NeuralLoop use its saved Keychain items (**Always Allow**). `package-mac.sh` also stops if the build carries the example
`GoogleClientID` from `Google.xcconfig.example`, and warns when there is none (Drive sync is then off) or when it doesn't
end in `.apps.googleusercontent.com` (the app ignores such an ID, so Drive sign-in stays off).

Turning on the hardened runtime needs, together:

- **A Developer ID Application certificate** (paid Apple Developer Program) to sign the app and every Mach-O file in the
  runtime with `--options runtime --timestamp`; ad-hoc signatures can't be notarized.
- **Entitlements for the bundled runtime.** Python loads native extension modules signed by us, and MLX, PyAV, and
  Chromium are native too: expect `com.apple.security.cs.disable-library-validation` on `runtime/python/bin/python3`,
  and possibly `com.apple.security.cs.allow-jit` / `allow-unsigned-executable-memory` for Chromium and MLX. Test each
  (`--dry-run`, a real local podcast, an explainer video, Ollama) before shipping.
- **Notarization** (`xcrun notarytool submit … --wait`, then `xcrun stapler staple` on the DMG), which also removes the
  "Open Anyway" step, and a stable signature, which ends the Keychain prompt after updates.

## Google Drive sync

Your library follows you through a private folder in each person's own Google Drive that only NeuralLoop can see (the
`drive.appdata` scope: the app can't read or list any other file). There's no NeuralLoop server: the apps talk to Google
directly, so each person's books and progress stay in their own account.

Google needs to know about the app once. That's an **OAuth client ID**: one for the project, baked into the apps you
build, used by everyone who signs in. It isn't a password (installed apps can't keep secrets), but keep it out of the
public repo so forks register their own app instead of appearing as yours.

### Step 1: set it up for yourself (about 10 minutes)

1. Open <https://console.cloud.google.com/> with the Google account that should own NeuralLoop (ideally a business
   account, not your personal one) and create a project called **NeuralLoop**.
2. **APIs & Services → Library** → **Google Drive API** → **Enable**.
3. **Google Auth Platform → Branding**: app name **NeuralLoop**, a support email you're happy to show people.
4. **Audience**: user type **External**, publishing status **Testing**, and add your own Google account under **Test
   users**.
5. **Data access → Add or remove scopes**: `openid`, `.../auth/userinfo.email`, `.../auth/userinfo.profile` (your name in
   Settings → Account), and `.../auth/drive.appdata`.
6. **Clients → Create client** → application type **iOS**, bundle ID `app.neuralloop.books`. Copy the **Client ID**
   (it ends in `.apps.googleusercontent.com`). One client serves both the Mac and iPad apps; there's no client secret.
7. `cp apple/Config/Google.xcconfig.example apple/Config/Google.xcconfig` and paste the client ID there (the file is in
   `.gitignore`).
8. Rebuild: `make package` (then install the new DMG), and the iPad app from Xcode. Sign in from **Settings → Account**
   on the Mac and from the profile button → Settings on the iPad, with the same Google account.
9. For the Windows app: **Clients → Create client** → application type **Desktop app**, in the same project (every
   client of one project reaches the same hidden folder, so the PC sees the Mac's and iPad's library). **Download JSON**
   and save it as `windows/google-client.json` (in `.gitignore`); `python windows/build.py` bundles it. A desktop client
   has a "client secret" in that file; Google says plainly it isn't secret for installed apps, but keep it out of the
   public repo like the iOS ID. Sign in from **Settings → Sync** on the PC: it can be a different Google account from
   the one NotebookLM uses (handy when that Drive is full); every device then signs in to the library's account. CI builds
   take the same JSON from the repository secret `GOOGLE_CLIENT_WINDOWS`.

While the project is in **Testing**, only test users can sign in (up to 100), and Google asks them to sign in again
about once a week. That's perfect for you and a few friends.

### Step 2: open it to everyone

1. **A home page and a privacy policy.** Google shows both on the sign-in screen. The policy should say plainly: NeuralLoop
   reads your email address to show who's signed in, and stores your library in a hidden app folder in your own Drive;
   there's no NeuralLoop server; nothing is shared or sold; remove everything with Settings → Account → Remove all books,
   and revoke access at <https://myaccount.google.com/permissions>. Host them on a domain you own (a GitHub Pages site on
   your own domain works) and verify the domain in Google Search Console.
2. **Branding → Authorized domains**: add that domain; fill in the home page, privacy policy, and terms links; add the
   logo (Pip's icon from `design/pip/`).
3. **Audience → Publish app** (Testing → In production).
4. **Verification.** `drive.appdata`, `openid`, `email`, and `profile` are all non-sensitive scopes, so no security assessment is
   needed. Because the consent screen shows your name and logo, Google checks the branding (home page, policy, domain
   ownership). Submit it from **Verification Center**; it usually takes a few business days. Until it's verified, people
   see your app without the logo.
5. **Ship the client ID in your release builds.** Build the DMG (and later the iPad app) on a machine that has
   `apple/Config/Google.xcconfig`, or keep the ID as a secret in your release pipeline and write that file before
   building. Everyone who installs that build can sign in.
6. **Watch the quotas** in **APIs & Services → Google Drive API → Quotas**. Each person syncs a few requests every couple
   of minutes; the free per-user limits are far above that.

Before selling NeuralLoop, read `NOTICE.md`: the Rumik voices are licensed for non-commercial use only, and NotebookLM
is used through unofficial interfaces.

### Testing sync without Google

Development builds can sync through a local stand-in for Drive, so you can try the Mac app and the iPad **simulator**
together: `python scripts/fake_drive.py`, then launch both development builds with `-NLFakeDrive http://127.0.0.1:8765`.
(It only listens on this Mac, so it can't reach a physical iPad; use Step 1 for that.) The Windows app uses it with
`NEURALLOOP_FAKE_DRIVE=http://127.0.0.1:8765` (`make windows-dev` works too); `windows/tests/test_sync_http.py` syncs a
PC and a phone through it.

## The phone's web app

`web/` builds a static site that runs the Windows app's screens and Python core in the browser (Pyodide), for phones
and tablets of any kind. It studies what a Mac or PC synced; it never prepares books.

```bash
pip install --require-hashes -r web/requirements.txt   # Pillow (the icons) and pytest
python web/build.py                                     # dist/web (make web)
python scripts/fake_drive.py &                          # development: the Drive stand-in…
python web/build.py --fake-drive && python web/serve.py # …and the web app on http://127.0.0.1:8770 (make web-dev)
NEURALLOOP_PYODIDE=…/node_modules/pyodide python -m pytest -q web/tests   # after npm install pyodide@<build.py's version>
```

With `make windows-dev` started as `NEURALLOOP_FAKE_DRIVE=http://127.0.0.1:8765 make windows-dev`, the Windows app and
the web app sync through the same stand-in, so a book made on the "PC" appears on the "phone".

**Hosting.** Any static host with HTTPS works (service workers need it): GitHub Pages from a branch or an Actions
artifact, Netlify, Cloudflare Pages. Pyodide (about 10 MB) and pdf.js load from cdn.jsdelivr.net, pinned in
`web/build.py`, and are kept for offline use after the first visit. A new build replaces the cached app on the next
visit.

**Google.** In the same Google Cloud project as the other clients (so every device reaches the same hidden folder):
**Clients → Create client** → **Web application**, with the site's origin (`https://you.github.io`, say) under
**Authorized JavaScript origins**. Put the client ID in `web/google-client.json` (`{"client_id": "…"}`, in
`.gitignore`) or `NEURALLOOP_WEB_CLIENT_ID`, then build. The page uses Google Identity Services' token model: a token
lasts an hour, and browsers only let Google's window open after a tap, so when it runs out the Sync page asks for a tap
on **Sync now**. Studying keeps working meanwhile, and what you did goes up with the next sync.

Not on the phone yet: checking recall with a model (word matching does it), notifications, and preparing books.

## Installing on your iPad

For your own iPad, no paid Apple account is needed.

1. **Xcode → Settings → Accounts → +** and sign in with your Apple ID. Select it and note the **Team ID** of your
   Personal Team (Xcode shows it under the team, or at <https://developer.apple.com/account> → Membership).
2. Create `apple/Config/Local.xcconfig` (not committed) with one line: `NEURALLOOP_TEAM = <your Team ID>`.
3. Plug the iPad into the Mac with a cable, unlock it, and tap **Trust**. Then on the iPad: **Settings → Privacy &
   Security → Developer Mode → On** (it appears once Xcode has seen the iPad), and restart when asked.
4. For sync, do "Step 1" above first (the client ID must be in `apple/Config/Google.xcconfig` before building).
5. `cd apple && xcodegen generate && open NeuralLoop.xcodeproj`, choose the **NeuralLoopPad** scheme and your iPad at the
   top, and press **Run** (⌘R).
6. The first time, the iPad won't open it yet: **Settings → General → VPN & Device Management** → your Apple ID → **Trust**.
   Open NeuralLoop again.
7. Profile button → **Settings → Sign in with Google** with the same account as the Mac. Your books appear within a couple
   of minutes; opening a chapter brings its podcast and video.

With a free Apple ID the app keeps working for 7 days; plug in and press Run again to renew it (your books and progress
stay). The paid Apple Developer Program ($99/year) makes installs last a year and allows TestFlight or Ad Hoc links for
others.

## Keeping maintainer notes private

This repository is public. Keep anything personal or business-only (Google Cloud project details, customer notes,
release checklists with account names) in `docs/private/`, which is in `.gitignore`, and keep your client ID and Apple
team in `apple/Config/Google.xcconfig` and `Local.xcconfig`, which are too.
