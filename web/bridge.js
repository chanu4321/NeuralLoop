// The phone's web app: the Windows app's screens (ui/) on top of its Python core, run in the browser by Pyodide.
// This file stands where pywebview stands on Windows: it starts Python, keeps the library in the browser's storage
// (IndexedDB, through Pyodide's IDBFS, mounted at /nl), signs in to Google for the Drive, and hands the screens
// `window.pywebview.api`. Everything the screens ask for is answered by web/webapi.py, except what a phone does
// itself: choosing a file, Google's sign-in, opening links, and drawing a PDF's pages (pdf.js).
"use strict";
(() => {
  const CONFIG = window.NL_WEB_CONFIG || {};
  const ROOT = new URL("..", document.baseURI).href.replace(/\/$/, "");  // the site: ui/, assets/, py/, book/
  const NL = window.NL;
  NL.web = true;
  let py = null;
  let api = null;
  let saving = null;

  // Before Python is ready: Pip, and a word on what's happening.
  const appEl = document.getElementById("app");
  const note = document.createElement("p");
  note.className = "muted center";
  note.textContent = "Pip is getting your shelf ready…";
  const holder = document.createElement("div");
  holder.className = "empty-state";
  holder.style.cssText = "padding-top:18vh";
  holder.innerHTML = '<div class="pip-slot" data-pose="read" data-size="150"></div>';
  holder.append(note);
  appEl.replaceChildren(holder);
  if (window.fillPips) window.fillPips();

  // Storage: the library in IndexedDB. Changes are written back a moment after they happen.
  function saveSoon() {
    if (!py || saving) return;
    saving = setTimeout(() => {
      saving = null;
      py.FS.syncfs(false, err => { if (err) console.warn("NeuralLoop: couldn't save to this browser", err); });
    }, 600);
  }

  // Google's sign-in for the Drive (drive.appdata: only NeuralLoop's own hidden folder). A token lasts an hour;
  // after that a tap (Sync now) brings a new one, since browsers only allow Google's window after a tap.
  const SCOPE = "openid email profile https://www.googleapis.com/auth/drive.appdata";
  const store = {
    get(k) { try { return JSON.parse(localStorage.getItem("nl." + k)); } catch { return null; } },
    set(k, v) { try { v == null ? localStorage.removeItem("nl." + k) : localStorage.setItem("nl." + k, JSON.stringify(v)); } catch { /* private mode */ } },
  };
  let token = store.get("token");
  let client = null;

  function loadGoogle() {
    if (!CONFIG.clientId || window.google?.accounts) return Promise.resolve();
    return new Promise(resolve => {
      const s = document.createElement("script");
      s.src = "https://accounts.google.com/gsi/client";
      s.async = true;
      s.onload = resolve;
      s.onerror = resolve;  // offline: studying still works
      document.head.append(s);
    });
  }

  function fresh() { return token && token.access && Date.now() < token.expires - 60000; }

  // Must be called straight from a tap (no await before it), or the browser blocks Google's window.
  function askGoogle(chooseAccount) {
    return new Promise(resolve => {
      if (!window.google?.accounts?.oauth2) return resolve({ ok: false, message: "Pip couldn't reach Google. Check your connection, then try again." });
      client = google.accounts.oauth2.initTokenClient({
        client_id: CONFIG.clientId, scope: SCOPE,
        callback: async answer => {
          if (answer.error) return resolve({ ok: false, message: "Google didn't sign you in. Try again, and choose Allow." });
          token = { access: answer.access_token, expires: Date.now() + (Number(answer.expires_in) || 3600) * 1000 };
          let email = store.get("email");
          try {
            const me = await fetch("https://www.googleapis.com/oauth2/v3/userinfo", { headers: { Authorization: `Bearer ${token.access}` } }).then(r => r.json());
            if (me.email) email = me.email;
          } catch { /* keep the one we had */ }
          token.email = email;
          store.set("token", token);
          store.set("email", email);
          resolve({ ok: true, email });
        },
        error_callback: e => resolve({ ok: false, cancelled: true, message: e && e.type === "popup_failed_to_open" ? "Your browser blocked Google's window. Allow pop-ups for this page, then try again." : "" }),
      });
      client.requestAccessToken({ prompt: chooseAccount ? "select_account consent" : "", hint: store.get("email") || undefined });
    });
  }

  window.NLWeb = {
    available: Boolean(CONFIG.clientId || CONFIG.driveBase),
    driveBase: CONFIG.driveBase || "",
    saveSoon,
    async token(force) {
      if (CONFIG.driveBase) return "development";
      return !force && fresh() ? token.access : "";
    },
  };

  // What the screens ask for: Python, except for the few things the page does itself.
  const toPy = v => (v !== null && typeof v === "object" && !(v instanceof Uint8Array) ? py.toPy(v) : v);
  const toJs = v => (v && typeof v.toJs === "function" ? v.toJs({ dict_converter: Object.fromEntries, create_pyproxies: false }) : v);
  async function call(name, args) {
    const fn = api[name];
    if (!fn) throw new Error(`No such call: ${name}`);
    let result = fn(...args.map(toPy));
    if (result && typeof result.then === "function") result = await result;
    const out = toJs(result);
    if (result && result.destroy) result.destroy();
    saveSoon();
    return out;
  }

  const own = {
    add_book() {
      const input = document.createElement("input");
      input.type = "file";
      input.accept = ".pdf,.epub,application/pdf,application/epub+zip";
      input.multiple = true;
      input.onchange = async () => {
        for (const file of input.files) await call("add_upload", [file.name, new Uint8Array(await file.arrayBuffer())]);
      };
      input.click();
      return true;
    },
    add_sample() { return own.add_book(); },
    open_link(url) { if (/^https?:\/\//i.test(url)) window.open(url, "_blank", "noopener"); },
    async sync_sign_in() {
      if (CONFIG.driveBase) return { ok: true, ...(await call("sync_signed_in", ["development@localhost"])) };
      const answer = await askGoogle(true);
      if (!answer.ok) return { ...answer, ...(await call("sync_status", [])) };
      return { ok: true, ...(await call("sync_signed_in", [answer.email])) };
    },
    async sync_sign_out() {
      const status = await call("sync_sign_out", []);
      if (token && window.google?.accounts?.oauth2) google.accounts.oauth2.revoke(token.access, () => {});
      token = null;
      store.set("token", null);
      store.set("email", null);
      return status;
    },
    async sync_now() {
      if (!CONFIG.driveBase && !fresh() && store.get("email")) {
        const answer = await askGoogle(false);  // straight from the tap on Sync now
        if (answer.ok) await call("sync_signed_in", [answer.email]);
      }
      return call("sync_now", []);
    },
    cancel_sign_in() {},
  };
  window.pywebview = { api: new Proxy({}, { get: (_, name) => (own[name] ? own[name] : (...args) => call(name, args)) }) };

  // A chapter's PDF pages, drawn with pdf.js (loaded the first time a PDF chapter is read).
  let pdfjs = null;
  const documents = new Map();
  NL.drawPage = async (img, id, file, index) => {
    try {
      pdfjs ||= await import(CONFIG.pdfjs + "/legacy/build/pdf.min.mjs").then(m => { m.GlobalWorkerOptions.workerSrc = CONFIG.pdfjs + "/legacy/build/pdf.worker.min.mjs"; return m; });
      const url = `${ROOT}/book/${id}/${file.split("/").map(encodeURIComponent).join("/")}`;
      if (!documents.has(url)) documents.set(url, pdfjs.getDocument({ url }).promise);
      const page = await (await documents.get(url)).getPage(index + 1);
      const viewport = page.getViewport({ scale: 1.6 });
      const canvas = document.createElement("canvas");
      canvas.width = viewport.width;
      canvas.height = viewport.height;
      await page.render({ canvasContext: canvas.getContext("2d"), viewport }).promise;
      img.src = canvas.toDataURL("image/png");
    } catch {
      img.alt = `Page ${index + 1} comes with the chapter's media. Sync now while online to bring it.`;
    }
  };

  // On a phone the chapter list is folded to the chapter you're in (phone.css): a tap opens it, a choice folds it.
  document.addEventListener("click", e => {
    const list = e.target.closest?.(".chapters");
    const open = document.querySelector(".chapters.open");
    if (!list) { open?.classList.remove("open"); return; }
    if (!matchMedia("(max-width: 760px)").matches) return;
    if (!list.classList.contains("open")) {
      e.preventDefault();
      e.stopPropagation();
      list.classList.add("open");
      list.querySelector(".chapter-item.on")?.scrollIntoView({ block: "nearest" });
    } else if (e.target.closest(".chapter-item")) {
      list.classList.remove("open");
    }
  }, true);

  // Media that came down after a chapter was opened: once it's in storage, the players load it again.
  NL.on("media", () => {
    if (!py) return;
    clearTimeout(saving);
    saving = null;
    py.FS.syncfs(false, () => {
      for (const m of document.querySelectorAll('audio[src*="/book/"], video[src*="/book/"], img[src*="/book/"]')) {
        if (m.tagName === "IMG" ? m.naturalWidth : m.readyState > 0) continue;  // already showing
        const src = m.src;
        m.removeAttribute("src");
        m.src = src;
        if (m.load) m.load();
      }
    });
  });

  async function start() {
    if ("serviceWorker" in navigator) {
      // A new version took over (it's checked each time the app opens): load it once, so one reopen is enough.
      const had = Boolean(navigator.serviceWorker.controller);
      let reloaded = false;
      navigator.serviceWorker.addEventListener("controllerchange", () => {
        if (had && !reloaded) { reloaded = true; location.reload(); }
      });
      try {
        const registration = await navigator.serviceWorker.register(`${ROOT}/sw.js`, { scope: `${ROOT}/`, updateViaCache: "none" });
        registration.update().catch(() => {});
      } catch (e) { console.warn("NeuralLoop: no offline support here", e); }
    }
    const google = loadGoogle();
    const { loadPyodide } = await import(CONFIG.pyodide + "pyodide.mjs");
    py = await loadPyodide({ indexURL: CONFIG.pyodide });
    py.FS.mkdirTree("/nl");
    py.FS.mount(py.FS.filesystems.IDBFS, { autoPersist: true }, "/nl");
    await new Promise(resolve => py.FS.syncfs(true, err => { if (err) console.warn(err); resolve(); }));
    if (navigator.storage?.persist) navigator.storage.persist().catch(() => {});
    const code = await fetch(`${ROOT}/py/neuralloop.zip`).then(r => r.arrayBuffer());
    py.unpackArchive(code, "zip", { extractDir: "/lib/neuralloop" });
    py.unpackArchive(await fetch(`${ROOT}/py/${CONFIG.pypdf}`).then(r => r.arrayBuffer()), "wheel");  // pure Python
    py.runPython("import sys; sys.path.insert(0, '/lib/neuralloop')");
    const web = py.pyimport("webapi");
    api = web.WebApi(ROOT, deviceName());
    await google;
    const email = store.get("email");
    if (CONFIG.driveBase || email) api.sync_signed_in(CONFIG.driveBase ? "development@localhost" : email);
    window.dispatchEvent(new Event("pywebviewready"));
    setInterval(() => { if (fresh() || CONFIG.driveBase) call("sync_now", []); }, 120000);
    document.addEventListener("visibilitychange", () => { if (document.visibilityState === "hidden") py.FS.syncfs(false, () => {}); });
  }

  function deviceName() {
    const ua = navigator.userAgent;
    const kind = /iPad/.test(ua) ? "iPad" : /iPhone/.test(ua) ? "iPhone" : /Android/.test(ua) ? (/Mobile/.test(ua) ? "Android phone" : "Android tablet") : "Browser";
    return `NeuralLoop on ${kind}`;
  }

  start().catch(e => {
    console.error(e);
    note.textContent = "Pip couldn't start here. Check your connection the first time you open NeuralLoop, then reload.";
  });
})();
