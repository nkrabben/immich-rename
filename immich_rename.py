#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["fastapi>=0.115", "httpx>=0.27", "psycopg[binary]>=3.2", "uvicorn>=0.30"]
# ///
"""A web page to rename files in Immich. Runs on: the Immich Docker host (see compose.yml).

Immich's API can't rename. This changes the one column that holds the name, then asks
Immich to refresh the file's metadata, which makes Immich itself move the file on disk.
This script never touches a media file.

Env: IMMICH_URL, IMMICH_API_KEY, APP_PASSWORD, DATA_DIR, and PGHOST, PGDATABASE, PGUSER, PGPASSWORD.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import secrets
import threading
import unicodedata
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from uuid import UUID

import httpx
import psycopg
import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Response
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel

RESULTS = 50
MAX_BYTES = 240  # file systems stop at 255; this leaves room for Immich's "+1" and ".xmp"

# What Immich (sanitize-filename) silently drops from names on disk.
ILLEGAL = re.compile(r'[/?<>\\:*|"]')
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
RESERVED = re.compile(r"(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])(\..*)?", re.IGNORECASE)


# ---- names -----------------------------------------------------------------------


def split(name: str) -> tuple[str, str]:
    p = PurePosixPath(name)
    return p.stem, p.suffix


def escaped(stem: str) -> str:
    """Immich's storage template HTML-escapes names: "Tom & Ann" is "Tom &amp; Ann" on disk."""
    return html.escape(stem, quote=True).replace("=", "&#x3D;").replace("`", "&#x60;")


def on_disk(stem: str) -> str:
    """The name Immich gives the file, without extension."""
    return escaped(CONTROL.sub("", ILLEGAL.sub("", stem)).rstrip(". "))


def name_problems(stem: str, extension: str) -> list[str]:
    problems = []
    if not stem.strip():
        return ["The name is empty."]
    if bad := sorted(set(ILLEGAL.findall(stem))):
        problems.append(f"Not allowed in file names: {' '.join(bad)}")
    if CONTROL.search(stem):
        problems.append("It contains invisible control characters.")
    if stem != stem.strip():
        problems.append("It starts or ends with a space.")
    if stem.startswith(".") or stem.rstrip().endswith("."):
        problems.append("It starts or ends with a dot.")
    if RESERVED.fullmatch(stem):
        problems.append("Windows reserves this name, so Immich would drop it.")
    if extension and stem.lower().endswith(extension.lower()):
        problems.append(f"{extension} is added for you, so leave it off.")
    if (size := len((on_disk(stem) + extension).encode())) > MAX_BYTES:
        problems.append(f"Too long: {size} bytes, and the limit is {MAX_BYTES}.")
    return problems


def predicted_path(asset: dict, new_stem: str) -> str | None:
    """Where Immich will put the file, or None if its name on disk isn't simply the file name."""
    path = PurePosixPath(asset["originalPath"])
    old = on_disk(split(asset["originalFileName"])[0])
    if old and re.fullmatch(re.escape(old) + r"(\+\d+)?", path.stem):
        return str(path.with_name(on_disk(new_stem) + path.suffix))
    return None


def name_is_in_path(asset: dict) -> bool:
    """Whether a rename can matter on disk. Without a storage template, files are named by ID."""
    old = on_disk(split(asset["originalFileName"])[0])
    return bool(old) and old in asset["originalPath"]


# ---- Immich ----------------------------------------------------------------------


class Immich:
    def __init__(self, url: str, key: str, transport: httpx.BaseTransport | None = None):
        self.client = httpx.Client(base_url=url.rstrip("/"), headers={"x-api-key": key}, timeout=30, transport=transport)
        self._user: str | None = None

    def call(self, method: str, path: str, **kw) -> httpx.Response:
        try:
            r = self.client.request(method, f"/api{path}", **kw)
        except httpx.TransportError as e:
            raise HTTPException(502, f"Can't reach Immich: {e or type(e).__name__}") from e
        if r.is_error:
            try:
                message = r.json()["message"]
            except (ValueError, KeyError, TypeError):
                message = r.text[:200]
            raise HTTPException(502, f"Immich said {r.status_code}: {message}")
        return r

    @property
    def user(self) -> str:
        if self._user is None:
            self._user = self.call("GET", "/users/me").json()["id"]
        return self._user

    def search(self, **filters) -> list[dict]:
        """One page. Leaves out the hidden video halves of live photos, and other people's files."""
        found = self.call("POST", "/search/metadata", json={"size": 250, **filters}).json()["assets"]["items"]
        return [a for a in found if a["ownerId"] == self.user and a.get("visibility") != "hidden"]

    def asset(self, asset_id: UUID) -> dict:
        return self.call("GET", f"/assets/{asset_id}").json()

    def refresh(self, asset_id: str) -> None:
        self.call("POST", "/assets/jobs", json={"assetIds": [asset_id], "name": "refresh-metadata"})


def check(immich: Immich, asset: dict, new_stem: str) -> dict:
    """Problems stop a rename. Notes are only good to know."""
    old = asset["originalFileName"]
    extension = split(old)[1]
    new = new_stem + extension
    problems, notes = name_problems(new_stem, extension), []
    if new == old:
        problems.append("That's the name it has now.")
    if asset["ownerId"] != immich.user:
        problems.append("This file belongs to another Immich user.")
    if asset.get("visibility") == "hidden":
        problems.append("This is the video half of a live photo. Rename the photo instead.")
    if asset.get("libraryId"):
        problems.append("This file is in an external library, which Immich doesn't rename. Rename it there.")
    if asset.get("isTrashed"):
        problems.append("This file is in the trash.")
    if asset.get("isOffline"):
        problems.append("Immich can't find this file on disk (it's marked offline).")

    path = None
    if not problems:
        path = predicted_path(asset, new_stem)
        if path:
            current = PurePosixPath(asset["originalPath"])
            target = PurePosixPath(path)
            others = immich.search(originalPath=str(target.with_suffix("")) if target.suffix else path)
            # Without regard to case: the files may be shared with Windows or macOS.
            if any(a["id"] != asset["id"] and a["originalPath"].lower() == path.lower() for a in others):
                problems.append(f"The folder already has a file called {target.name}.")
            elif re.fullmatch(re.escape(target.stem) + r"\+\d+", current.stem):
                notes.append(f"Immich will keep {current.name} on disk: it takes the + number for its own.")
            if on_disk(new_stem) != new_stem:
                notes.append(f"Immich will write some characters differently on disk: {target.name}")
        elif name_is_in_path(asset):
            notes.append("Your storage template combines the name with other things, so the exact path isn't known yet.")
        else:
            notes.append("The file on disk isn't named after its file name, so only the name in Immich changes.")
        same = [a for a in immich.search(originalFileName=new_stem) if a["id"] != asset["id"]]
        if count := sum(a["originalFileName"].lower() == new.lower() for a in same):
            notes.append(f"{count} other file{'s' if count > 1 else ''} in Immich already called {new}, in another folder.")
    return {"ok": not problems, "old": old, "new": new, "problems": problems, "notes": notes,
            "moves": name_is_in_path(asset)}


def set_name(asset_id: str, owner: str, old: str, new: str) -> None:
    """Only if the name is still the one we checked. libpq reads the PG* variables."""
    try:
        with psycopg.connect("", connect_timeout=10) as db:
            changed = db.execute(
                'UPDATE asset SET "originalFileName" = %s WHERE id = %s AND "ownerId" = %s AND "originalFileName" = %s',
                (new, asset_id, owner, old),
            ).rowcount
    except psycopg.Error as e:
        raise HTTPException(502, f"The database refused: {str(e).strip()[:300]}") from e
    if changed != 1:
        raise HTTPException(409, "The name changed in the meantime. Nothing was renamed; search again.")


# ---- web -------------------------------------------------------------------------


class Rename(BaseModel):
    stem: str
    old: str = ""  # the name on screen, so a change made elsewhere isn't overwritten


def row(a: dict) -> dict:
    stem, extension = split(a["originalFileName"])
    return {"id": a["id"], "name": a["originalFileName"], "stem": stem, "extension": extension,
            "path": a["originalPath"], "date": a["localDateTime"][:10], "type": a["type"]}


def create_app(immich: Immich, password: str, data_dir: Path) -> FastAPI:
    if not password:
        raise SystemExit("Set APP_PASSWORD: this page can rename your files.")
    basic = HTTPBasic()
    one_at_a_time = threading.Lock()

    def login(given: HTTPBasicCredentials = Depends(basic)) -> None:
        if not secrets.compare_digest(given.password.encode(), password.encode()):
            raise HTTPException(401, "Wrong password", {"WWW-Authenticate": "Basic"})

    def from_page(x_rename: str = Header("")) -> None:
        # Browsers send the login along with requests from other sites, but not this header.
        if not x_rename:
            raise HTTPException(403, "Use the page")

    def log(event: str, **fields) -> None:
        line = json.dumps({"time": datetime.now(UTC).isoformat(timespec="seconds"), "event": event, **fields},
                          ensure_ascii=False)
        with (data_dir / "renames.jsonl").open("a", encoding="utf-8") as f:
            f.write(line + "\n")

    app = FastAPI(dependencies=[Depends(login)], docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/", response_class=HTMLResponse)
    def page() -> str:
        return PAGE

    @app.get("/api/search")
    def search(q: str) -> dict:
        if not (q := q.strip()):
            return {"items": [], "more": False}
        found = immich.search(originalFileName=q)
        return {"items": [row(a) for a in found[:RESULTS]], "more": len(found) > RESULTS}

    @app.get("/api/assets/{asset_id}")
    def asset(asset_id: UUID) -> dict:
        return row(immich.asset(asset_id))

    @app.get("/api/assets/{asset_id}/thumbnail")
    def thumbnail(asset_id: UUID) -> Response:
        r = immich.call("GET", f"/assets/{asset_id}/thumbnail", params={"size": "thumbnail"})
        return Response(r.content, media_type=r.headers.get("content-type"),
                        headers={"cache-control": "private, max-age=3600"})

    @app.post("/api/assets/{asset_id}/check", dependencies=[Depends(from_page)])
    def try_name(asset_id: UUID, body: Rename) -> dict:
        return check(immich, immich.asset(asset_id), unicodedata.normalize("NFC", body.stem))

    @app.post("/api/assets/{asset_id}/rename", dependencies=[Depends(from_page)])
    def rename(asset_id: UUID, body: Rename) -> dict:
        with one_at_a_time:
            a = immich.asset(asset_id)
            if a["originalFileName"] != body.old:
                raise HTTPException(409, "The name changed in the meantime. Nothing was renamed; search again.")
            result = check(immich, a, unicodedata.normalize("NFC", body.stem))
            if not result["ok"]:
                raise HTTPException(409, " ".join(result["problems"]))
            old, new = result["old"], result["new"]
            # Before the change: if this can't be written, nothing is renamed.
            log("rename", id=a["id"], old=old, new=new, old_path=a["originalPath"], sha1=a["checksum"])
            try:
                set_name(a["id"], a["ownerId"], old, new)
            except HTTPException as e:
                log("failed", id=a["id"], error=e.detail)
                raise
            if result["moves"]:
                try:
                    immich.refresh(a["id"])
                except HTTPException as e:
                    # Put the name back, or it and the file would differ.
                    set_name(a["id"], a["ownerId"], new, old)
                    log("undone", id=a["id"], error=e.detail)
                    raise HTTPException(502, f"Not renamed, the old name is back. {e.detail}") from e
            return {**result, "path": a["originalPath"]}

    return app


PAGE = """<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Rename in Immich</title>
<style>
:root { color-scheme: light dark; --line: light-dark(#d5d8de, #3a3e46); --soft: light-dark(#5c6470, #a0a7b3);
  --bad: light-dark(#b3261e, #ff8a80); --good: light-dark(#1b6e3c, #7ddc9c); --accent: light-dark(#3949ab, #a8b4ff); }
* { box-sizing: border-box; }
body { font: 16px/1.45 system-ui, sans-serif; max-width: 44rem; margin: 0 auto; padding: 1rem; }
h1 { font-size: 1.25rem; margin: 0 0 .75rem; }
input { font: inherit; padding: .6rem .7rem; border: 1px solid var(--line); border-radius: 8px; width: 100%; min-width: 0; }
button { font: inherit; cursor: pointer; }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 1px; }
ul { list-style: none; margin: .75rem 0; padding: 0; }
#results > li { border-top: 1px solid var(--line); }
.pick { display: flex; gap: .75rem; align-items: center; width: 100%; padding: .5rem 0; border: 0; background: none; text-align: left; color: inherit; }
img { width: 56px; height: 56px; object-fit: cover; border-radius: 6px; background: var(--line); flex: none; }
.text { min-width: 0; overflow-wrap: anywhere; }
.soft { color: var(--soft); font-size: .875rem; }
form.edit { padding: .25rem 0 1rem; }
.name { display: flex; align-items: center; gap: .5rem; margin: .35rem 0; }
.messages { margin: .5rem 0; font-size: .9375rem; overflow-wrap: anywhere; }
.bad { color: var(--bad); } .good { color: var(--good); }
.actions { display: flex; gap: .5rem; }
.actions button { padding: .55rem 1rem; border-radius: 8px; border: 1px solid var(--line); background: none; color: inherit; }
.actions .go { background: light-dark(#3949ab, #a8b4ff); color: light-dark(#fff, #14183a); border-color: transparent; }
button:disabled { opacity: .45; cursor: default; }
</style>
<h1>Rename in Immich</h1>
<input id="q" type="search" placeholder="Search file names" aria-label="Search file names" autocomplete="off" autocapitalize="off" spellcheck="false" autofocus>
<p id="status" class="soft" role="status"></p>
<ul id="results"></ul>
<script>
const $ = (id) => document.getElementById(id);
// Names go in as text, never as HTML.
function el(tag, props = {}, ...children) {
  const e = Object.assign(document.createElement(tag), props);
  e.append(...children);
  return e;
}
async function api(path, body) {
  const r = await fetch("/api" + path, body && { method: "POST", body: JSON.stringify(body),
    headers: { "content-type": "application/json", "x-rename": "1" } });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof data.detail === "string" ? data.detail : `Something went wrong (${r.status})`);
  return data;
}
const wait = (ms) => new Promise((done) => setTimeout(done, ms));

let searches = 0, timer;
async function search() {
  const mine = ++searches, q = $("q").value.trim();
  if (!q) { $("results").replaceChildren(); $("status").textContent = ""; return; }
  $("status").textContent = "Searching…";
  try {
    const { items, more } = await api("/search?q=" + encodeURIComponent(q));
    if (mine !== searches) return;  // a newer search is on its way
    $("results").replaceChildren(...items.map(result));
    $("status").textContent = !items.length ? "No files with that in their name."
      : more ? `The first ${items.length}. Type more of the name to narrow it down.` : "";
  } catch (e) { if (mine === searches) $("status").textContent = e.message; }
}
$("q").addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(search, 300); });

function result(file) {
  const li = el("li");
  const name = el("div", { textContent: file.name });
  const path = el("div", { className: "soft", textContent: `${file.date} · ${file.path}` });
  const pick = el("button", { className: "pick", type: "button" },
    el("img", { src: `/api/assets/${file.id}/thumbnail`, alt: "", loading: "lazy" }), el("div", { className: "text" }, name, path));
  pick.setAttribute("aria-expanded", "false");
  const shut = () => { li.querySelector("form")?.remove(); pick.setAttribute("aria-expanded", "false"); };
  pick.onclick = () => {
    const open = li.querySelector("form");
    document.querySelectorAll("form.edit").forEach((f) => f.dispatchEvent(new Event("shut")));
    if (open) return;
    li.querySelector(".done")?.remove();
    const form = editor(file, (fresh, message, good) => {
      Object.assign(file, fresh);
      name.textContent = file.name;
      path.textContent = `${file.date} · ${file.path}`;
      let done = li.querySelector(".done");
      if (!done) li.append(done = el("p", { className: "done messages", role: "status" }));
      done.className = "done messages " + (good ? "good" : "soft");
      done.textContent = message;
    }, shut);
    form.addEventListener("shut", shut);
    li.append(form);
    pick.setAttribute("aria-expanded", "true");
    form.querySelector("input").focus();
  };
  li.append(pick);
  return li;
}

function editor(file, renamed, shut) {
  const input = el("input", { value: file.stem, autocomplete: "off", spellcheck: false });
  input.setAttribute("aria-label", "New name");
  const messages = el("div", { className: "messages", role: "status" });
  const go = el("button", { className: "go", textContent: "Rename", disabled: true });
  const cancel = el("button", { type: "button", textContent: "Cancel", onclick: shut });
  const form = el("form", { className: "edit" },
    el("div", { className: "name" }, input, el("span", { textContent: file.extension })), messages,
    el("div", { className: "actions" }, go, cancel));
  let checks = 0, timer, busy = false;
  const say = (...lines) => messages.replaceChildren(...lines.map(([cls, text]) => el("div", { className: cls, textContent: text })));
  input.addEventListener("input", () => {
    const mine = ++checks;
    go.disabled = true;  // until this exact name has been checked
    clearTimeout(timer);
    if (input.value === file.stem) return say();
    say(["soft", "Checking…"]);
    timer = setTimeout(async () => {
      try {
        const r = await api(`/assets/${file.id}/check`, { stem: input.value });
        if (mine !== checks) return;
        go.disabled = !r.ok;
        say(...(r.ok ? [["good", `No problems. It will be called ${r.new}`]] : r.problems.map((p) => ["bad", p])),
          ...r.notes.map((n) => ["soft", n]));
      } catch (e) { if (mine === checks) say(["bad", e.message]); }
    }, 350);
  });
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (go.disabled || busy) return;
    busy = go.disabled = input.disabled = cancel.disabled = true;
    say(["soft", "Renaming…"]);
    let r;
    try {
      r = await api(`/assets/${file.id}/rename`, { stem: input.value, old: file.name });
    } catch (e) {
      busy = input.disabled = cancel.disabled = false;
      return say(["bad", e.message]);
    }
    shut();
    const was = r.path;
    const named = { name: r.new, stem: r.new.slice(0, r.new.length - file.extension.length) };
    if (!r.moves) return renamed(named, "Renamed in Immich.", true);
    renamed(named, "Renamed. Waiting for Immich to move the file…");
    for (let i = 0; i < 30; i++) {
      await wait(1000);
      const now = await api(`/assets/${file.id}`).catch(() => null);
      if (now && now.path !== was) return renamed(now, "Renamed, in Immich and on disk.", true);
    }
    renamed(named, "Renamed in Immich, but the file hasn't moved on disk yet. Immich may be busy, or its storage template may be off.");
  };
  return form;
}
</script>
"""


def main() -> None:
    parser = argparse.ArgumentParser(description="A web page to rename files in Immich.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    env = os.environ
    if missing := [v for v in ("IMMICH_URL", "IMMICH_API_KEY", "APP_PASSWORD", "PGHOST", "PGPASSWORD") if not env.get(v)]:
        raise SystemExit(f"Set {', '.join(missing)}")
    app = create_app(Immich(env["IMMICH_URL"], env["IMMICH_API_KEY"]), env["APP_PASSWORD"], Path(env.get("DATA_DIR") or "."))
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
