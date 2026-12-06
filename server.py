#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""共テ地理 模試（公開版）- stdlib-only server (http.server + sqlite3)."""
import json, os, sqlite3, secrets, datetime
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE, "data.sqlite3")
with open(os.path.join(BASE, "questions.json"), encoding="utf-8") as f:
    EXAM = json.load(f)
QUESTIONS = EXAM["questions"]
QMAP = {q["id"]: q for q in QUESTIONS}

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = db()
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS users(
      token TEXT PRIMARY KEY, nickname TEXT NOT NULL, created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS attempts(
      token TEXT PRIMARY KEY, mode TEXT NOT NULL, answers TEXT NOT NULL,
      current_q INTEGER NOT NULL DEFAULT 0, elapsed INTEGER NOT NULL DEFAULT 0,
      updated_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS scores(
      id INTEGER PRIMARY KEY AUTOINCREMENT, token TEXT NOT NULL,
      nickname TEXT NOT NULL, score INTEGER NOT NULL, date TEXT NOT NULL);
    """)
    conn.commit(); conn.close()

def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).astimezone().isoformat(timespec="seconds")

def public_questions():
    return {"title": EXAM["title"], "time_limit_sec": EXAM["time_limit_sec"],
            "total_points": EXAM["total_points"], "sections": EXAM["sections"],
            "questions": [{k: q[k] for k in ("id", "section", "points", "material", "question", "choices")}
                          for q in QUESTIONS]}

def grade(answers):
    per_section, total, detail = {}, 0, []
    for q in QUESTIONS:
        chosen = answers.get(str(q["id"]))
        ok = (chosen == q["answer"])
        pts = q["points"] if ok else 0
        total += pts
        per_section[q["section"]] = per_section.get(q["section"], 0) + pts
        detail.append({"id": q["id"], "section": q["section"], "points": q["points"],
                       "chosen": chosen, "answer": q["answer"], "correct": ok,
                       "explanation": q["explanation"], "trap": q["trap"]})
    return total, per_section, detail

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def _send(self, code, obj, ctype="application/json; charset=utf-8"):
        body = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return {}

    def _user(self, token):
        if not token: return None
        conn = db(); row = conn.execute("SELECT * FROM users WHERE token=?", (token,)).fetchone()
        conn.close(); return row

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            with open(os.path.join(BASE, "index.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
            return
        if self.path == "/api/questions":
            self._send(200, public_questions()); return
        if self.path.startswith("/api/state"):
            token = self.path.split("token=")[-1] if "token=" in self.path else ""
            user = self._user(token)
            if not user: self._send(404, {"error": "no user"}); return
            conn = db()
            att = conn.execute("SELECT * FROM attempts WHERE token=?", (token,)).fetchone()
            best = conn.execute("SELECT MAX(score) AS b FROM scores WHERE token=?", (token,)).fetchone()["b"]
            conn.close()
            self._send(200, {"nickname": user["nickname"], "best": best,
                             "attempt": ({"mode": att["mode"], "answers": json.loads(att["answers"]),
                                          "current_q": att["current_q"], "elapsed": att["elapsed"]}
                                         if att else None)})
            return
        if self.path.startswith("/api/ranking"):
            token = self.path.split("token=")[-1] if "token=" in self.path else ""
            conn = db()
            rows = conn.execute(
                "SELECT nickname, score, date FROM scores ORDER BY score DESC, date ASC LIMIT 50").fetchall()
            own = conn.execute(
                "SELECT nickname, score, date FROM scores WHERE token=? ORDER BY score DESC, date ASC LIMIT 1",
                (token,)).fetchone() if token else None
            conn.close()
            self._send(200, {"ranking": [dict(r) for r in rows],
                             "own_best": dict(own) if own else None})
            return
        self._send(404, {"error": "not found"})

    def do_POST(self):
        data = self._body()
        if self.path == "/api/register":
            nick = (data.get("nickname") or "").strip()[:20]
            if not nick: self._send(400, {"error": "nickname required"}); return
            token = secrets.token_hex(16)
            conn = db()
            conn.execute("INSERT INTO users(token, nickname, created_at) VALUES(?,?,?)",
                         (token, nick, now_iso()))
            conn.commit(); conn.close()
            self._send(200, {"token": token, "nickname": nick}); return
        if self.path == "/api/check":  # practice-mode instant feedback
            q = QMAP.get(data.get("qid"))
            if not q: self._send(404, {"error": "no question"}); return
            self._send(200, {"correct": data.get("choice") == q["answer"],
                             "answer": q["answer"], "explanation": q["explanation"],
                             "trap": q["trap"]}); return
        user = self._user(data.get("token"))
        if not user: self._send(403, {"error": "bad token"}); return
        token = data["token"]
        if self.path == "/api/nickname":
            nick = (data.get("nickname") or "").strip()[:20]
            if not nick: self._send(400, {"error": "nickname required"}); return
            conn = db()
            conn.execute("UPDATE users SET nickname=? WHERE token=?", (nick, token))
            conn.commit(); conn.close()
            self._send(200, {"nickname": nick}); return
        if self.path == "/api/save":
            conn = db()
            conn.execute(
                "INSERT INTO attempts(token, mode, answers, current_q, elapsed, updated_at)"
                " VALUES(?,?,?,?,?,?) ON CONFLICT(token) DO UPDATE SET mode=excluded.mode,"
                " answers=excluded.answers, current_q=excluded.current_q,"
                " elapsed=excluded.elapsed, updated_at=excluded.updated_at",
                (token, data.get("mode", "exam"), json.dumps(data.get("answers", {})),
                 int(data.get("current_q", 0)), int(data.get("elapsed", 0)), now_iso()))
            conn.commit(); conn.close()
            self._send(200, {"ok": True}); return
        if self.path == "/api/submit":
            mode = data.get("mode", "exam")
            total, per_section, detail = grade(data.get("answers", {}))
            conn = db()
            conn.execute("DELETE FROM attempts WHERE token=?", (token,))
            if mode == "exam":
                conn.execute("INSERT INTO scores(token, nickname, score, date) VALUES(?,?,?,?)",
                             (token, user["nickname"], total, now_iso()))
            conn.commit(); conn.close()
            self._send(200, {"score": total, "kyoto_converted": total * 0.5,
                             "per_section": per_section, "detail": detail,
                             "ranked": mode == "exam"}); return
        self._send(404, {"error": "not found"})

if __name__ == "__main__":
    init_db()
    port = int(os.environ.get("PORT", "8000"))
    print(f"Serving on port {port}")
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
