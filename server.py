#!/usr/bin/env python3
"""Hearth — a personal agent that lives in your Fly.io Sprite.

Python stdlib only (http.server + sqlite3): zero installs, tiny RAM, deploy =
copy files. Port from env PORT (default 8080). State in SQLite on the Sprite
disk, so the agent sleeps when idle and wakes up still remembering you.
"""
import ast
import csv
import html
import io
import json
import os
import re
import sqlite3
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import seed
from agent import Planner, classify_email, detect_injection
from connectors import PARTNER_CONNECTORS

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"; DATA.mkdir(exist_ok=True)
ARTIFACTS = ROOT / "artifacts"; ARTIFACTS.mkdir(exist_ok=True)
DB_PATH = Path(os.environ.get("HEARTH_DB", DATA / "hearth.db"))
PORT = int(os.environ.get("PORT", "8080"))
STARTED = datetime.now(timezone.utc)
planner = Planner()
_lock = threading.RLock()  # re-entrant: /api/reset re-enters init_db under the lock
_hits = defaultdict(deque)  # per-IP rate limit


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def audit(conn, action, detail):
    conn.execute("INSERT INTO audit(ts,action,detail) VALUES(?,?,?)", (now(), action, detail))


def init_db(reset=False):
    with _lock, db() as conn:
        if reset:
            for t in ("memory", "tasks", "inbox", "approvals", "audit"):
                conn.execute(f"DROP TABLE IF EXISTS {t}")
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE IF NOT EXISTS memory(id INTEGER PRIMARY KEY, kind TEXT, text TEXT, ts TEXT);
        CREATE TABLE IF NOT EXISTS tasks(id INTEGER PRIMARY KEY, title TEXT, due TEXT, done INTEGER DEFAULT 0, ts TEXT);
        CREATE TABLE IF NOT EXISTS inbox(id INTEGER PRIMARY KEY, sender TEXT, subject TEXT, body TEXT, status TEXT DEFAULT 'new', category TEXT, draft TEXT);
        CREATE TABLE IF NOT EXISTS approvals(id INTEGER PRIMARY KEY, action TEXT, detail TEXT, status TEXT DEFAULT 'pending', ts TEXT);
        CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, ts TEXT, action TEXT, detail TEXT);
        """)
        # Wake counter: proof the agent slept and woke with memory intact.
        row = conn.execute("SELECT v FROM meta WHERE k='wakes'").fetchone()
        wakes = int(row["v"]) + 1 if row else 1
        prev = conn.execute("SELECT v FROM meta WHERE k='last_seen'").fetchone()
        conn.execute("INSERT OR REPLACE INTO meta VALUES('wakes',?)", (str(wakes),))
        conn.execute("INSERT OR REPLACE INTO meta VALUES('last_sleep',?)",
                     (prev["v"] if prev else "first boot — no previous sleep",))
        conn.execute("INSERT OR REPLACE INTO meta VALUES('last_seen',?)", (now(),))
        if conn.execute("SELECT COUNT(*) c FROM memory").fetchone()["c"] == 0:
            for kind, text in seed.MEMORY:
                conn.execute("INSERT INTO memory(kind,text,ts) VALUES(?,?,?)", (kind, text, now()))
            for title, due in seed.TASKS:
                conn.execute("INSERT INTO tasks(title,due,ts) VALUES(?,?,?)", (title, due, now()))
            for mail in seed.INBOX:
                conn.execute("INSERT INTO inbox(sender,subject,body) VALUES(?,?,?)",
                             (mail["sender"], mail["subject"], mail["body"]))
            audit(conn, "seed", "demo data seeded (fictional)")
        audit(conn, "wake", f"wake #{wakes}")
        conn.commit()
    return wakes


WAKE = init_db()


# ---------- real execution: allowlisted python ----------
ALLOWED_FUNCS = {"print", "len", "sum", "min", "max", "abs", "round", "sorted", "range", "str", "int", "float"}
ALLOWED_NODES = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.Constant, ast.Name, ast.Load,
                 ast.Call, ast.List, ast.Tuple, ast.Add, ast.Sub, ast.Mult, ast.Div,
                 ast.FloorDiv, ast.Mod, ast.Pow, ast.USub, ast.UAdd)


def run_allowlisted(code):
    """Evaluate a tiny allowlisted Python snippet. No imports, no attributes,
    no dunders, no names outside a safe builtin set."""
    if len(code) > 500:
        raise ValueError("snippet too long")
    tree = ast.parse(code.strip(), mode="eval") if not code.strip().startswith("print") \
        else ast.parse(code.strip(), mode="exec")
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id not in ALLOWED_FUNCS:
            raise ValueError(f"name not allowlisted: {node.id}")
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.Attribute)):
            raise ValueError("imports/attributes are not allowlisted")
    out = io.StringIO()
    safe = {k: __builtins__[k] if isinstance(__builtins__, dict) else getattr(__builtins__, k)
            for k in ALLOWED_FUNCS if k != "print"}
    safe["print"] = lambda *a: out.write(" ".join(str(x) for x in a) + "\n")
    if isinstance(tree, ast.Expression):
        result = eval(compile(tree, "<hearth>", "eval"), {"__builtins__": {}}, safe)
        if result is not None:
            out.write(str(result) + "\n")
    else:
        exec(compile(tree, "<hearth>", "exec"), {"__builtins__": {}}, safe)
    return out.getvalue().strip() or "(no output)"


# ---------- artifacts (real files, served from this Sprite) ----------
def make_card(conn):
    facts = [r["text"] for r in conn.execute(
        "SELECT text FROM memory WHERE kind='person' LIMIT 3")]
    name = "holiday-card.html"
    body = f"""<!doctype html><meta charset=utf-8><title>Holiday card by Hearth</title>
<body style="font-family:Georgia,serif;background:#1d2b1f;color:#f5eeda;text-align:center;padding:8vh 5vw">
<div style="font-size:64px">🕯️🎄🕯️</div><h1>Warm wishes from Hearth</h1>
<p>Generated {now()} by a personal agent living in a Fly.io Sprite —<br>
from its own persistent memory:</p>
{''.join(f'<p>• {html.escape(f)}</p>' for f in facts)}
<p style="opacity:.7">No API key was harmed (or present) in the making of this card.</p></body>"""
    (ARTIFACTS / name).write_text(body)
    return name


def make_budget_csv(conn):
    name = "budget.csv"
    rows = [["item", "amount", "note"],
            ["rent", 450, "due on the 1st (from memory)"],
            ["groceries", 180, "weekly shop"],
            ["gifts", 60, "Maya: astronomy book"],
            ["tea (not coffee)", 12, "owner preference, from memory"],
            ["sprite compute", 0, "idle = paused; wakes on HTTP"]]
    with open(ARTIFACTS / name, "w", newline="") as f:
        csv.writer(f).writerows(rows)
    return name


def briefing(conn):
    tasks = conn.execute("SELECT title,due FROM tasks WHERE done=0 ORDER BY id").fetchall()
    unread = conn.execute("SELECT COUNT(*) c FROM inbox WHERE status='new'").fetchone()["c"]
    pending = conn.execute("SELECT COUNT(*) c FROM approvals WHERE status='pending'").fetchone()["c"]
    lines = [f"☀️ Morning briefing — {now()}",
             f"• {len(tasks)} open task(s): " + ("; ".join(f"{t['title']} ({t['due']})" for t in tasks) or "none"),
             f"• {unread} untriaged email(s) in the demo inbox",
             f"• {pending} action(s) waiting for your approval",
             "• Memory intact after sleep — that's the Sprite disk doing its job."]
    return "\n".join(lines)


def state(conn):
    meta = {r["k"]: r["v"] for r in conn.execute("SELECT * FROM meta")}
    return {
        "wake_count": int(meta.get("wakes", WAKE)),
        "last_sleep": meta.get("last_sleep"),
        "started": STARTED.strftime("%Y-%m-%d %H:%M UTC"),
        "memory": [dict(r) for r in conn.execute("SELECT * FROM memory ORDER BY id DESC")],
        "tasks": [dict(r) for r in conn.execute("SELECT * FROM tasks ORDER BY done,id")],
        "inbox": [dict(r) for r in conn.execute("SELECT * FROM inbox ORDER BY id")],
        "approvals": [dict(r) for r in conn.execute("SELECT * FROM approvals ORDER BY id DESC LIMIT 10")],
        "audit": [dict(r) for r in conn.execute("SELECT * FROM audit ORDER BY id DESC LIMIT 15")],
        "artifacts": sorted(p.name for p in ARTIFACTS.iterdir() if p.is_file()),
        "connectors": [planner.llm.describe()] + [c().describe() for c in PARTNER_CONNECTORS],
    }


KEY_NAMES = ["OPENAI_API_KEY", "OPENROUTER_API_KEY", "ANTHROPIC_API_KEY",
             "AWS_SECRET_ACCESS_KEY", "FLY_API_TOKEN"]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else (
            json.dumps(body).encode() if ctype == "application/json" else body.encode())
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _rate_limited(self):
        ip = self.client_address[0]
        q, t = _hits[ip], time.time()
        while q and q[0] < t - 60:
            q.popleft()
        q.append(t)
        return len(q) > 120  # 120 req/min/IP — plenty for a judge, stops abuse

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return {}

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._send(200, (ROOT / "static" / "index.html").read_bytes(), "text/html")
        if path == "/api/health":
            return self._send(200, {"ok": True, "app": "hearth", "wake_count": WAKE,
                                    "llm_connector_configured": planner.llm.configured})
        if path == "/api/state":
            with db() as conn:
                return self._send(200, state(conn))
        if path == "/api/briefing":
            with db() as conn:
                return self._send(200, {"briefing": briefing(conn)})
        if path == "/api/env-check":
            # Names only, never values — proving there is nothing to leak.
            return self._send(200, {"api_keys_present_in_sprite":
                                    {k: (k in os.environ) for k in KEY_NAMES},
                                    "note": "connector credentials live in the Sprites gateway, outside this machine"})
        if path.startswith("/artifacts/"):
            name = Path(path).name
            f = ARTIFACTS / name
            if f.is_file():
                ctype = "text/html" if name.endswith(".html") else "text/csv"
                return self._send(200, f.read_bytes(), ctype)
            return self._send(404, {"error": "no such artifact"})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        if self._rate_limited():
            return self._send(429, {"error": "rate limited — slow down a touch"})
        path = urlparse(self.path).path
        data = self._body()
        with _lock, db() as conn:
            try:
                result = self._post(conn, path, data)
                conn.commit()
                return self._send(200, result)
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            except Exception as e:
                return self._send(500, {"error": f"{type(e).__name__}: {e}"})

    def _post(self, conn, path, data):
        if path == "/api/memory":
            kind = data.get("kind", "fact")
            text = (data.get("text") or "").strip()
            if kind not in ("fact", "person", "commitment") or not text:
                raise ValueError("kind must be fact/person/commitment and text non-empty")
            cur = conn.execute("INSERT INTO memory(kind,text,ts) VALUES(?,?,?)", (kind, text, now()))
            audit(conn, "memory.add", text)
            return {"id": cur.lastrowid, "kind": kind, "text": text}
        if path == "/api/tasks":
            title = (data.get("title") or "").strip()
            if not title:
                raise ValueError("title required")
            cur = conn.execute("INSERT INTO tasks(title,due,ts) VALUES(?,?,?)",
                               (title, data.get("due", "today"), now()))
            audit(conn, "task.add", title)
            return {"id": cur.lastrowid, "title": title}
        m = re.match(r"/api/tasks/(\d+)/done", path)
        if m:
            conn.execute("UPDATE tasks SET done=1 WHERE id=?", (m.group(1),))
            audit(conn, "task.done", m.group(1))
            return {"ok": True}
        m = re.match(r"/api/inbox/(\d+)/triage", path)
        if m:
            mail = conn.execute("SELECT * FROM inbox WHERE id=?", (m.group(1),)).fetchone()
            if not mail:
                raise ValueError("no such email")
            r = classify_email(mail["sender"], mail["subject"], mail["body"])
            conn.execute("UPDATE inbox SET status='triaged',category=?,draft=? WHERE id=?",
                         (r["category"], r["draft"], mail["id"]))
            if r["injection"]:
                audit(conn, "shield.refuse", f"injection email from {mail['sender']} refused")
            else:
                audit(conn, "inbox.triage", f"{mail['subject']} → {r['category']}")
                if r["commitment"]:
                    conn.execute("INSERT INTO tasks(title,due,ts) VALUES(?,?,?)",
                                 (r["commitment"], "from inbox", now()))
                    conn.execute("INSERT INTO memory(kind,text,ts) VALUES('commitment',?,?)",
                                 (r["commitment"], now()))
                if r["draft"]:
                    # Outward action => approval gate, never auto-send.
                    conn.execute("INSERT INTO approvals(action,detail,ts) VALUES(?,?,?)",
                                 ("send email reply", r["draft"], now()))
            return r
        if path == "/api/exec":
            code = data.get("code") or ""
            out = run_allowlisted(code)
            audit(conn, "exec", code[:120])
            return {"output": out}
        if path == "/api/artifact":
            kind = data.get("kind", "card")
            name = make_budget_csv(conn) if kind == "csv" else make_card(conn)
            audit(conn, "artifact", name)
            return {"artifact": name, "url": f"/artifacts/{name}"}
        if path == "/api/write-file":
            name = re.sub(r"[^a-zA-Z0-9._-]", "", data.get("name", "note.txt")) or "note.txt"
            (ARTIFACTS / name).write_text(str(data.get("content", ""))[:10000])
            audit(conn, "file.write", name)
            return {"artifact": name, "url": f"/artifacts/{name}"}
        m = re.match(r"/api/approvals/(\d+)/(approve|reject)", path)
        if m:
            status = "approved" if m.group(2) == "approve" else "rejected"
            conn.execute("UPDATE approvals SET status=? WHERE id=? AND status='pending'",
                         (status, m.group(1)))
            audit(conn, f"approval.{status}", m.group(1))
            return {"ok": True, "status": status,
                    "note": "approved actions are recorded; demo mode sends nothing externally"}
        if path == "/api/chat":
            return self._chat(conn, (data.get("message") or "").strip())
        if path == "/api/reset":
            conn.commit()
            init_db(reset=True)
            for f in ARTIFACTS.iterdir():
                f.unlink()
            return {"ok": True, "note": "demo reset to seed data"}
        raise ValueError("unknown endpoint")

    def _chat(self, conn, msg):
        if not msg:
            raise ValueError("message required")
        ctx = "; ".join(r["text"] for r in conn.execute("SELECT text FROM memory LIMIT 5"))
        reply, source = planner.plan(msg, ctx)
        if reply.startswith("__REMEMBER__"):
            text = reply[len("__REMEMBER__"):]
            conn.execute("INSERT INTO memory(kind,text,ts) VALUES('fact',?,?)", (text, now()))
            audit(conn, "memory.add", text)
            reply = f"🧠 Remembered: {text} (it'll survive my next sleep — it's on the Sprite disk)"
        elif reply.startswith("__TASK__"):
            title = reply[len("__TASK__"):]
            conn.execute("INSERT INTO tasks(title,due,ts) VALUES(?,?,?)", (title, "today", now()))
            audit(conn, "task.add", title)
            reply = f"✅ Task added: {title}"
        elif reply == "__BRIEFING__":
            reply = briefing(conn)
        elif reply == "__ARTIFACT_CARD__":
            name = make_card(conn); audit(conn, "artifact", name)
            reply = f"🎄 Holiday card written to my disk and served here: /artifacts/{name}"
        elif reply == "__ARTIFACT_CSV__":
            name = make_budget_csv(conn); audit(conn, "artifact", name)
            reply = f"📊 Budget CSV written and served here: /artifacts/{name}"
        elif reply.startswith("__EXEC__"):
            code = reply[len("__EXEC__"):]
            try:
                reply = f"🐍 Ran allowlisted Python on the Sprite:\n{run_allowlisted(code)}"
                audit(conn, "exec", code[:120])
            except Exception as e:
                reply = f"🐍 Refused/failed safely: {e}"
        elif source == "shield":
            audit(conn, "shield.refuse", msg[:120])
        return {"reply": reply, "source": source}


if __name__ == "__main__":
    print(f"Hearth awake (wake #{WAKE}) on port {PORT} — LLM connector "
          f"{'configured' if planner.llm.configured else 'not set, offline planner active'}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
