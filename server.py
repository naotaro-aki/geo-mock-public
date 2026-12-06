#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""共テ地理 模試（公開版）- stdlib-only server (http.server + sqlite3).
第1回・第2回の2回分に対応。進捗・ランキングは試験ごとに分けて保存する。"""
import json, os, sqlite3, secrets, datetime
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE, "data.sqlite3")

def _load_exam(fname):
    with open(os.path.join(BASE, fname), encoding="utf-8") as f:
        return json.load(f)

EXAMS = {}          # exam_id -> exam dict
QMAPS = {}          # exam_id -> {qid: question}
for _eid, _fname in (("exam1", "questions.json"), ("exam2", "questions2.json")):
    _exam = _load_exam(_fname)
    EXAMS[_eid] = _exam
    QMAPS[_eid] = {q["id"]: q for q in _exam["questions"]}
EXAM_IDS = list(EXAMS.keys())
DEFAULT_EXAM = "exam1"

def exam_id_of(value):
    return value if value in EXAMS else None

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = db()
    conn.execute("CREATE TABLE IF NOT EXISTS users("
                 " token TEXT PRIMARY KEY, nickname TEXT NOT NULL, created_at TEXT NOT NULL)")
    # scores: exam_id 列がなければ追加（既存行は exam1 として扱う）
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(scores)")]
    if not cols:
        conn.execute("CREATE TABLE scores("
                     " id INTEGER PRIMARY KEY AUTOINCREMENT, token TEXT NOT NULL,"
                     " nickname TEXT NOT NULL, score INTEGER NOT NULL, date TEXT NOT NULL,"
                     " exam_id TEXT NOT NULL DEFAULT 'exam1')")
    elif "exam_id" not in cols:
        conn.execute("ALTER TABLE scores ADD COLUMN exam_id TEXT NOT NULL DEFAULT 'exam1'")
    # attempts: 主キーを (token, exam_id) に移行（旧形式は exam1 として引き継ぐ）
    acols = [r["name"] for r in conn.execute("PRAGMA table_info(attempts)")]
    if not acols:
        conn.execute("CREATE TABLE attempts("
                     " token TEXT NOT NULL, exam_id TEXT NOT NULL, mode TEXT NOT NULL,"
                     " answers TEXT NOT NULL, current_q INTEGER NOT NULL DEFAULT 0,"
                     " elapsed INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,"
                     " PRIMARY KEY(token, exam_id))")
    elif "exam_id" not in acols:
        conn.execute("CREATE TABLE attempts_new("
                     " token TEXT NOT NULL, exam_id TEXT NOT NULL, mode TEXT NOT NULL,"
                     " answers TEXT NOT NULL, current_q INTEGER NOT NULL DEFAULT 0,"
                     " elapsed INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,"
                     " PRIMARY KEY(token, exam_id))")
        conn.execute("INSERT INTO attempts_new(token, exam_id, mode, answers, current_q, elapsed, updated_at)"
                     " SELECT token, 'exam1', mode, answers, current_q, elapsed, updated_at FROM attempts")
        conn.execute("DROP TABLE attempts")
        conn.execute("ALTER TABLE attempts_new RENAME TO attempts")
    conn.commit(); conn.close()

def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).astimezone().isoformat(timespec="seconds")

def public_questions(exam_id):
    exam = EXAMS[exam_id]
    return {"exam_id": exam_id, "title": exam["title"],
            "time_limit_sec": exam["time_limit_sec"],
            "total_points": exam["total_points"], "sections": exam["sections"],
            "questions": [{k: q[k] for k in ("id", "section", "points", "material", "question", "choices")}
                          for q in exam["questions"]]}

def grade(exam_id, answers):
    per_section, total, detail = {}, 0, []
    for q in EXAMS[exam_id]["questions"]:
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
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)
        path = parsed.path
        if path in ("/", "/index.html"):
            with open(os.path.join(BASE, "index.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
            return
        if path == "/api/exams":
            self._send(200, {"exams": [{"id": eid, "title": EXAMS[eid]["title"],
                                        "total_points": EXAMS[eid]["total_points"],
                                        "time_limit_sec": EXAMS[eid]["time_limit_sec"]}
                                       for eid in EXAM_IDS]})
            return
        if path == "/api/questions":
            eid = exam_id_of((params.get("exam") or [DEFAULT_EXAM])[0])
            if not eid: self._send(404, {"error": "no exam"}); return
            self._send(200, public_questions(eid)); return
        if path == "/api/state":
            token = (params.get("token") or [""])[0]
            user = self._user(token)
            if not user: self._send(404, {"error": "no user"}); return
            conn = db()
            attempts, bests = {}, {}
            for eid in EXAM_IDS:
                att = conn.execute("SELECT * FROM attempts WHERE token=? AND exam_id=?",
                                   (token, eid)).fetchone()
                attempts[eid] = ({"mode": att["mode"], "answers": json.loads(att["answers"]),
                                  "current_q": att["current_q"], "elapsed": att["elapsed"]}
                                 if att else None)
                bests[eid] = conn.execute(
                    "SELECT MAX(score) AS b FROM scores WHERE token=? AND exam_id=?",
                    (token, eid)).fetchone()["b"]
            conn.close()
            # 後方互換: 第1回の attempt / best も従来キーで返す
            self._send(200, {"nickname": user["nickname"], "attempts": attempts, "bests": bests,
                             "attempt": attempts.get(DEFAULT_EXAM), "best": bests.get(DEFAULT_EXAM)})
            return
        if path == "/api/ranking":
            token = (params.get("token") or [""])[0]
            eid = exam_id_of((params.get("exam") or [DEFAULT_EXAM])[0])
            if not eid: self._send(404, {"error": "no exam"}); return
            conn = db()
            rows = conn.execute(
                "SELECT nickname, score, date FROM scores WHERE exam_id=?"
                " ORDER BY score DESC, date ASC LIMIT 50", (eid,)).fetchall()
            own = conn.execute(
                "SELECT nickname, score, date FROM scores WHERE token=? AND exam_id=?"
                " ORDER BY score DESC, date ASC LIMIT 1", (token, eid)).fetchone() if token else None
            conn.close()
            self._send(200, {"exam_id": eid, "ranking": [dict(r) for r in rows],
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
            eid = exam_id_of(data.get("exam") or DEFAULT_EXAM)
            if not eid: self._send(404, {"error": "no exam"}); return
            q = QMAPS[eid].get(data.get("qid"))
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
        eid = exam_id_of(data.get("exam") or DEFAULT_EXAM)
        if not eid: self._send(404, {"error": "no exam"}); return
        if self.path == "/api/save":
            conn = db()
            conn.execute(
                "INSERT INTO attempts(token, exam_id, mode, answers, current_q, elapsed, updated_at)"
                " VALUES(?,?,?,?,?,?,?) ON CONFLICT(token, exam_id) DO UPDATE SET mode=excluded.mode,"
                " answers=excluded.answers, current_q=excluded.current_q,"
                " elapsed=excluded.elapsed, updated_at=excluded.updated_at",
                (token, eid, data.get("mode", "exam"), json.dumps(data.get("answers", {})),
                 int(data.get("current_q", 0)), int(data.get("elapsed", 0)), now_iso()))
            conn.commit(); conn.close()
            self._send(200, {"ok": True}); return
        if self.path == "/api/submit":
            mode = data.get("mode", "exam")
            total, per_section, detail = grade(eid, data.get("answers", {}))
            conn = db()
            conn.execute("DELETE FROM attempts WHERE token=? AND exam_id=?", (token, eid))
            if mode == "exam":
                conn.execute("INSERT INTO scores(token, nickname, score, date, exam_id) VALUES(?,?,?,?,?)",
                             (token, user["nickname"], total, now_iso(), eid))
            conn.commit(); conn.close()
            self._send(200, {"exam_id": eid, "score": total, "kyoto_converted": total * 0.5,
                             "per_section": per_section, "detail": detail,
                             "ranked": mode == "exam"}); return
        self._send(404, {"error": "not found"})

if __name__ == "__main__":
    init_db()
    port = int(os.environ.get("PORT", "8000"))
    print(f"Serving on port {port}")
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
