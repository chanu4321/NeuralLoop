// Runs the web app's Python (web/webapi.py on top of windows/neuralloop_desktop) in Pyodide under Node, as the
// page would, with the library in a real folder (NODEFS) so a test can look at it between runs.
//   node web/tests/pyodide_run.mjs <pyodide package dir> <library folder> <drive URL> <python code>
// The code runs with `api` (a WebApi) in scope, after `await api.drive.sync_now()` when it starts with "#sync".
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

const [pyodideDir, library, drive, code] = process.argv.slice(2);
const repo = path.resolve(path.dirname(new URL(import.meta.url).pathname), "..", "..");
const { loadPyodide } = await import(pathToFileURL(path.join(pyodideDir, "pyodide.mjs")).href);
const py = await loadPyodide({ indexURL: pyodideDir + "/" });

const events = [];
globalThis.NL = { event: e => events.push(e.name) };
globalThis.NLWeb = { available: true, driveBase: drive, saveSoon() {}, async token() { return "development"; } };

function copy(src, dst) {
  py.FS.mkdirTree(dst);
  for (const name of fs.readdirSync(src)) {
    if (name === "__pycache__" || name === "ui") continue;
    const s = path.join(src, name);
    if (fs.statSync(s).isDirectory()) copy(s, `${dst}/${name}`);
    else if (name.endsWith(".py")) py.FS.writeFile(`${dst}/${name}`, fs.readFileSync(s));
  }
}
copy(path.join(repo, "windows", "neuralloop_desktop"), "/lib/neuralloop/neuralloop_desktop");
py.FS.mkdirTree("/lib/neuralloop/neuralloop_books");
for (const name of ["__init__.py", "portable.py"])
  py.FS.writeFile(`/lib/neuralloop/neuralloop_books/${name}`, fs.readFileSync(path.join(repo, "pipeline", "neuralloop_books", name)));
py.FS.writeFile("/lib/neuralloop/webapi.py", fs.readFileSync(path.join(repo, "web", "webapi.py")));
fs.mkdirSync(library, { recursive: true });
py.FS.mkdirTree("/nl");
py.FS.mount(py.FS.filesystems.NODEFS, { root: library }, "/nl");
py.runPython("import sys; sys.path.insert(0, '/lib/neuralloop')");
py.globals.set("events", events);
const result = await py.runPythonAsync(`
import json, webapi
api = webapi.WebApi("http://phone.test", "NeuralLoop on Android phone")
api.drive.signed_in_as("library@gmail.com")
${code.startsWith("#sync") ? "await api.drive.sync_now()" : ""}
${code}
`);
console.log(JSON.stringify(result && result.toJs ? result.toJs({ dict_converter: Object.fromEntries }) : result ?? null));
