#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""共テ地理 模試（公開版）- stdlib-only server (http.server + sqlite3).
第1回・第2回の2回分に対応。進捗・ランキングは試験ごとに分けて保存する。

identity は users テーブル（user_id 主キー）に一本化し、端末トークンは
sessions テーブルで user_id に紐付ける。ニックネームのみのゲストでも、
ニックネーム+パスワードのアカウントでも利用でき、アカウントは複数端末で
同じデータ（解きかけ・ベストスコア・ランキング）を共有する。
パスワードは salt 付き PBKDF2-HMAC-SHA256 ハッシュのみを保存する。

本番モードの一時中断はサーバー側の累積方式で計時する。ページを閉じる際の
beacon と、実行中のハートビート途絶（stale）検出による自動中断も備える。"""
import json, os, sqlite3, secrets, datetime, time, hashlib, hmac
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE, "data.sqlite3")

PBKDF2_ITER = 200_000
STALE_SEC = 30          # ハートビートがこの秒数を超えて途絶えたら自動中断
NICK_MAX = 20
PW_MIN = 6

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

def _cols(conn, table):
    return [r["name"] for r in conn.execute(f"PRAGMA table_info({table})")]

def _users_ddl(name):
    return (f"CREATE TABLE {name}("
            " user_id INTEGER PRIMARY KEY AUTOINCREMENT, nickname TEXT NOT NULL,"
            " password_hash TEXT, password_salt TEXT, password_iter INTEGER,"
            " is_account INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL)")

def _attempts_ddl(name):
    return (f"CREATE TABLE {name}("
            " user_id INTEGER NOT NULL, exam_id TEXT NOT NULL, mode TEXT NOT NULL,"
            " answers TEXT NOT NULL, current_q INTEGER NOT NULL DEFAULT 0,"
            " elapsed INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,"
            " paused INTEGER NOT NULL DEFAULT 0,"
            " accumulated INTEGER, resumed_at REAL, last_heartbeat REAL,"
            " PRIMARY KEY(user_id, exam_id))")

def _scores_ddl(name):
    return (f"CREATE TABLE {name}("
            " id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,"
            " nickname TEXT NOT NULL, score INTEGER NOT NULL, date TEXT NOT NULL,"
            " exam_id TEXT NOT NULL DEFAULT 'exam1',"
            " historical INTEGER NOT NULL DEFAULT 0)")

def init_db():
    conn = db()
    # ---- users / sessions ----
    ucols = _cols(conn, "users")
    if not ucols:
        conn.execute(_users_ddl("users"))
    elif "user_id" not in ucols:
        # 旧形式 users(token, nickname, created_at): 各行をゲストユーザーとして移行し、
        # 旧トークンは sessions にそのまま引き継ぐ（既存端末はログインし直さず使える）
        old = conn.execute("SELECT token, nickname, created_at FROM users").fetchall()
        conn.execute(_users_ddl("users_new"))
        conn.execute("CREATE TABLE IF NOT EXISTS sessions("
                     " token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, created_at TEXT NOT NULL)")
        for r in old:
            cur = conn.execute(
                "INSERT INTO users_new(nickname, is_account, created_at) VALUES(?,0,?)",
                (r["nickname"], r["created_at"]))
            conn.execute(
                "INSERT OR REPLACE INTO sessions(token, user_id, created_at) VALUES(?,?,?)",
                (r["token"], cur.lastrowid, r["created_at"]))
        conn.execute("DROP TABLE users")
        conn.execute("ALTER TABLE users_new RENAME TO users")
    conn.execute("CREATE TABLE IF NOT EXISTS sessions("
                 " token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, created_at TEXT NOT NULL)")
    try:
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_account_nickname"
                     " ON users(nickname) WHERE is_account=1")
    except sqlite3.Error:
        pass
    # ---- attempts: 主キーを (user_id, exam_id) に移行 ----
    acols = _cols(conn, "attempts")
    if not acols:
        conn.execute(_attempts_ddl("attempts"))
    elif "user_id" not in acols:
        exam_expr = "exam_id" if "exam_id" in acols else "'exam1'"
        paused_expr = "paused" if "paused" in acols else "0"
        acc_expr = "accumulated" if "accumulated" in acols else "NULL"
        res_expr = "resumed_at" if "resumed_at" in acols else "NULL"
        conn.execute(_attempts_ddl("attempts_new"))
        conn.execute(
            "INSERT INTO attempts_new(user_id, exam_id, mode, answers, current_q, elapsed,"
            " updated_at, paused, accumulated, resumed_at)"
            " SELECT (SELECT user_id FROM sessions WHERE sessions.token=attempts.token),"
            f" {exam_expr}, mode, answers, current_q, elapsed, updated_at,"
            f" {paused_expr}, {acc_expr}, {res_expr} FROM attempts"
            " WHERE EXISTS (SELECT 1 FROM sessions WHERE sessions.token=attempts.token)")
        conn.execute("DROP TABLE attempts")
        conn.execute("ALTER TABLE attempts_new RENAME TO attempts")
    if "last_heartbeat" not in _cols(conn, "attempts"):
        conn.execute("ALTER TABLE attempts ADD COLUMN last_heartbeat REAL")
    # ---- scores: user_id を付与（nickname は表示用スナップショットとして保持） ----
    scols = _cols(conn, "scores")
    if not scols:
        conn.execute(_scores_ddl("scores"))
    elif "user_id" not in scols:
        exam_expr = "exam_id" if "exam_id" in scols else "'exam1'"
        conn.execute(_scores_ddl("scores_new"))
        conn.execute(
            "INSERT INTO scores_new(user_id, nickname, score, date, exam_id, historical)"
            " SELECT (SELECT user_id FROM sessions WHERE sessions.token=scores.token),"
            f" nickname, score, date, {exam_expr}, 0 FROM scores"
            " WHERE EXISTS (SELECT 1 FROM sessions WHERE sessions.token=scores.token)")
        conn.execute("DROP TABLE scores")
        conn.execute("ALTER TABLE scores_new RENAME TO scores")
    # ---- accumulated が NULL の行は旧形式の経過時間を引き継ぐ ----
    # answers 内に旧形式の開始時刻 _started（クライアントepochミリ秒）があれば
    # それを resumed_at とし、従来どおり閉じている間も経過したことにする。
    # last_heartbeat は移行時刻で初期化し、移行直後に自動中断されないようにする。
    now = time.time()
    for row in conn.execute(
            "SELECT user_id, exam_id, answers, elapsed, paused FROM attempts"
            " WHERE accumulated IS NULL").fetchall():
        started = None
        try:
            started = json.loads(row["answers"]).get("_started")
        except Exception:
            started = None
        if started and not row["paused"]:
            conn.execute("UPDATE attempts SET accumulated=0, resumed_at=?, last_heartbeat=?"
                         " WHERE user_id=? AND exam_id=?",
                         (started / 1000.0, now, row["user_id"], row["exam_id"]))
        else:
            conn.execute("UPDATE attempts SET accumulated=?, resumed_at=?, last_heartbeat=?"
                         " WHERE user_id=? AND exam_id=?",
                         (row["elapsed"], None if row["paused"] else now, now,
                          row["user_id"], row["exam_id"]))
    conn.commit(); conn.close()

def effective_elapsed(att):
    """実行中のみ積算した実効経過秒。中断中は accumulated で止まる。"""
    acc = att["accumulated"] if att["accumulated"] is not None else att["elapsed"]
    if att["paused"] or att["resumed_at"] is None:
        return int(acc)
    return int(acc + max(0.0, time.time() - att["resumed_at"]))

def autopause_if_stale(conn, att):
    """実行中の本番 attempt でハートビートが STALE_SEC を超えて途絶えていたら
    自動中断する。経過時間は「最後のハートビート時刻」までで凍結し、
    離席していた時間は数えない。中断したら True を返す。"""
    if att["mode"] != "exam" or att["paused"]:
        return False
    now = time.time()
    hb = att["last_heartbeat"]
    if hb is None:
        # ハートビート未記録（移行直後など）は猶予として現在時刻を記録する
        conn.execute("UPDATE attempts SET last_heartbeat=?"
                     " WHERE user_id=? AND exam_id=?",
                     (now, att["user_id"], att["exam_id"]))
        return False
    if now - hb <= STALE_SEC:
        return False
    acc = att["accumulated"] if att["accumulated"] is not None else att["elapsed"]
    if att["resumed_at"] is not None:
        frozen = int(acc + max(0.0, hb - att["resumed_at"]))
    else:
        frozen = int(acc)
    conn.execute("UPDATE attempts SET paused=1, accumulated=?, elapsed=?,"
                 " resumed_at=NULL, updated_at=? WHERE user_id=? AND exam_id=?",
                 (frozen, frozen, now_iso(), att["user_id"], att["exam_id"]))
    return True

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

# ---- identity helpers ----

def resolve_user(conn, token):
    """端末トークン -> users 行（ゲスト/アカウント共通）。なければ None。"""
    if not token:
        return None
    return conn.execute(
        "SELECT u.* FROM sessions s JOIN users u ON u.user_id=s.user_id"
        " WHERE s.token=?", (token,)).fetchone()

def create_session(conn, user_id):
    token = secrets.token_hex(32)
    conn.execute("INSERT INTO sessions(token, user_id, created_at) VALUES(?,?,?)",
                 (token, user_id, now_iso()))
    return token

def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITER)
    return salt.hex(), digest.hex(), PBKDF2_ITER

def verify_password(password, salt_hex, hash_hex, iterations):
    try:
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                      bytes.fromhex(salt_hex), iterations or PBKDF2_ITER)
    except Exception:
        return False
    return hmac.compare_digest(digest.hex(), hash_hex or "")

def _answer_count(answers_json):
    try:
        return len([k for k in json.loads(answers_json) if not k.startswith("_")])
    except Exception:
        return 0

def merge_guest_into_account(conn, guest_id, account_id):
    """ゲストのデータをアカウントへ引き継ぐ。
    - attempts: アカウント側に無ければそのまま移行。両方にある回は
      回答数の多い方を残す。
    - scores: user_id をアカウントへ移す（ベストスコアに反映される）が、
      nickname スナップショットはゲスト名のまま残し、ランキング上は
      履歴エントリとして扱う（historical=1。以後の改名では書き換わらない）。
    - ゲストの sessions はアカウントへ付け替え、ゲスト行は削除する。"""
    for att in conn.execute("SELECT * FROM attempts WHERE user_id=?",
                            (guest_id,)).fetchall():
        existing = conn.execute("SELECT * FROM attempts WHERE user_id=? AND exam_id=?",
                                (account_id, att["exam_id"])).fetchone()
        if existing is None:
            conn.execute("UPDATE attempts SET user_id=? WHERE user_id=? AND exam_id=?",
                         (account_id, guest_id, att["exam_id"]))
        elif _answer_count(att["answers"]) > _answer_count(existing["answers"]):
            conn.execute("DELETE FROM attempts WHERE user_id=? AND exam_id=?",
                         (account_id, att["exam_id"]))
            conn.execute("UPDATE attempts SET user_id=? WHERE user_id=? AND exam_id=?",
                         (account_id, guest_id, att["exam_id"]))
        else:
            conn.execute("DELETE FROM attempts WHERE user_id=? AND exam_id=?",
                         (guest_id, att["exam_id"]))
    conn.execute("UPDATE scores SET user_id=?, historical=1 WHERE user_id=?",
                 (account_id, guest_id))
    conn.execute("UPDATE sessions SET user_id=? WHERE user_id=?",
                 (account_id, guest_id))
    conn.execute("DELETE FROM users WHERE user_id=?", (guest_id,))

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
        conn = db(); row = resolve_user(conn, token)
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
        if path == "/api/me":
            user = self._user((params.get("token") or [""])[0])
            if not user: self._send(404, {"error": "no user"}); return
            self._send(200, {"nickname": user["nickname"],
                             "is_account": bool(user["is_account"])}); return
        if path == "/api/state":
            token = (params.get("token") or [""])[0]
            user = self._user(token)
            if not user: self._send(404, {"error": "no user"}); return
            uid = user["user_id"]
            conn = db()
            attempts, bests = {}, {}
            for eid in EXAM_IDS:
                att = conn.execute("SELECT * FROM attempts WHERE user_id=? AND exam_id=?",
                                   (uid, eid)).fetchone()
                if att and autopause_if_stale(conn, att):
                    att = conn.execute("SELECT * FROM attempts WHERE user_id=? AND exam_id=?",
                                       (uid, eid)).fetchone()
                if att:
                    eff = effective_elapsed(att)
                    attempts[eid] = {"mode": att["mode"], "answers": json.loads(att["answers"]),
                                     "current_q": att["current_q"], "elapsed": eff,
                                     "status": "paused" if att["paused"] else "running",
                                     "remaining": max(0, EXAMS[eid]["time_limit_sec"] - eff)}
                else:
                    attempts[eid] = None
                bests[eid] = conn.execute(
                    "SELECT MAX(score) AS b FROM scores WHERE user_id=? AND exam_id=?",
                    (uid, eid)).fetchone()["b"]
            conn.commit(); conn.close()
            # 後方互換: 第1回の attempt / best も従来キーで返す
            self._send(200, {"nickname": user["nickname"],
                             "is_account": bool(user["is_account"]),
                             "attempts": attempts, "bests": bests,
                             "attempt": attempts.get(DEFAULT_EXAM),
                             "best": bests.get(DEFAULT_EXAM)})
            return
        if path == "/api/ranking":
            token = (params.get("token") or [""])[0]
            eid = exam_id_of((params.get("exam") or [DEFAULT_EXAM])[0])
            if not eid: self._send(404, {"error": "no exam"}); return
            viewer = self._user(token)
            conn = db()
            rows = conn.execute(
                "SELECT nickname, score, date FROM scores WHERE exam_id=?"
                " ORDER BY score DESC, date ASC LIMIT 50", (eid,)).fetchall()
            own = conn.execute(
                "SELECT nickname, score, date FROM scores WHERE user_id=? AND exam_id=?"
                " ORDER BY score DESC, date ASC LIMIT 1",
                (viewer["user_id"], eid)).fetchone() if viewer else None
            conn.close()
            self._send(200, {"exam_id": eid, "ranking": [dict(r) for r in rows],
                             "own_best": dict(own) if own else None})
            return
        self._send(404, {"error": "not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        data = self._body()
        # sendBeacon などクエリで渡された場合のフォールバック
        qs = parse_qs(parsed.query)
        for key in ("token", "exam"):
            if key not in data and key in qs:
                data[key] = qs[key][0]
        if path == "/api/register":
            # ゲスト登録（ニックネームのみ）。従来どおり端末トークンを発行する
            nick = (data.get("nickname") or "").strip()[:NICK_MAX]
            if not nick: self._send(400, {"error": "ニックネームを入力してください"}); return
            conn = db()
            cur = conn.execute(
                "INSERT INTO users(nickname, is_account, created_at) VALUES(?,0,?)",
                (nick, now_iso()))
            token = create_session(conn, cur.lastrowid)
            conn.commit(); conn.close()
            self._send(200, {"token": token, "nickname": nick, "is_account": False}); return
        if path in ("/api/account/register", "/api/account/login"):
            nick = (data.get("nickname") or "").strip()
            password = data.get("password") or ""
            if not nick:
                self._send(400, {"error": "ニックネームを入力してください"}); return
            if len(nick) > NICK_MAX:
                self._send(400, {"error": f"ニックネームは{NICK_MAX}文字以内にしてください"}); return
            conn = db()
            current = resolve_user(conn, data.get("token"))
            if path == "/api/account/register":
                if len(password) < PW_MIN:
                    conn.close()
                    self._send(400, {"error": f"パスワードは{PW_MIN}文字以上にしてください"}); return
                taken = conn.execute(
                    "SELECT user_id FROM users WHERE nickname=? AND is_account=1",
                    (nick,)).fetchone()
                if taken:
                    conn.close()
                    self._send(400, {"error": "そのニックネームは既に使われています"}); return
                salt_hex, hash_hex, iters = hash_password(password)
                try:
                    cur = conn.execute(
                        "INSERT INTO users(nickname, password_hash, password_salt,"
                        " password_iter, is_account, created_at) VALUES(?,?,?,?,1,?)",
                        (nick, hash_hex, salt_hex, iters, now_iso()))
                except sqlite3.IntegrityError:
                    conn.close()
                    self._send(400, {"error": "そのニックネームは既に使われています"}); return
                account_id = cur.lastrowid
            else:  # login
                account = conn.execute(
                    "SELECT * FROM users WHERE nickname=? AND is_account=1",
                    (nick,)).fetchone()
                if account is None:
                    # タイミングで利用可否を漏らさないようダミー計算を行う
                    hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                        b"\x00" * 16, PBKDF2_ITER)
                    conn.close()
                    self._send(401, {"error": "ニックネームまたはパスワードが違います"}); return
                if not verify_password(password, account["password_salt"],
                                       account["password_hash"], account["password_iter"]):
                    conn.close()
                    self._send(401, {"error": "ニックネームまたはパスワードが違います"}); return
                account_id = account["user_id"]
            # この端末がゲストとして使っていたら、そのデータをアカウントへ引き継ぐ
            if current is not None and not current["is_account"] \
                    and current["user_id"] != account_id:
                merge_guest_into_account(conn, current["user_id"], account_id)
            token = create_session(conn, account_id)
            conn.commit(); conn.close()
            self._send(200, {"token": token, "nickname": nick, "is_account": True}); return
        if path == "/api/logout":
            conn = db()
            conn.execute("DELETE FROM sessions WHERE token=?", (data.get("token") or "",))
            conn.commit(); conn.close()
            self._send(200, {"ok": True}); return
        if path == "/api/check":  # practice-mode instant feedback
            eid = exam_id_of(data.get("exam") or DEFAULT_EXAM)
            if not eid: self._send(404, {"error": "no exam"}); return
            q = QMAPS[eid].get(data.get("qid"))
            if not q: self._send(404, {"error": "no question"}); return
            self._send(200, {"correct": data.get("choice") == q["answer"],
                             "answer": q["answer"], "explanation": q["explanation"],
                             "trap": q["trap"]}); return
        user = self._user(data.get("token"))
        if not user: self._send(403, {"error": "bad token"}); return
        uid = user["user_id"]
        if path == "/api/nickname":
            nick = (data.get("nickname") or "").strip()
            if not nick: self._send(400, {"error": "ニックネームを入力してください"}); return
            if len(nick) > NICK_MAX:
                self._send(400, {"error": f"ニックネームは{NICK_MAX}文字以内にしてください"}); return
            conn = db()
            if user["is_account"]:
                taken = conn.execute(
                    "SELECT user_id FROM users WHERE nickname=? AND is_account=1"
                    " AND user_id<>?", (nick, uid)).fetchone()
                if taken:
                    conn.close()
                    self._send(400, {"error": "そのニックネームは既に使われています"}); return
            try:
                conn.execute("UPDATE users SET nickname=? WHERE user_id=?", (nick, uid))
            except sqlite3.IntegrityError:
                conn.close()
                self._send(400, {"error": "そのニックネームは既に使われています"}); return
            if user["is_account"]:
                # アカウントのランキング表示名も追随させる（履歴エントリは除く）
                conn.execute("UPDATE scores SET nickname=? WHERE user_id=? AND historical=0",
                             (nick, uid))
            conn.commit(); conn.close()
            self._send(200, {"nickname": nick}); return
        eid = exam_id_of(data.get("exam") or DEFAULT_EXAM)
        if not eid: self._send(404, {"error": "no exam"}); return
        limit = EXAMS[eid]["time_limit_sec"]
        if path == "/api/heartbeat":
            conn = db()
            att = conn.execute("SELECT * FROM attempts WHERE user_id=? AND exam_id=?",
                               (uid, eid)).fetchone()
            if att is None:
                conn.close(); self._send(404, {"error": "no attempt"}); return
            if att["mode"] != "exam":
                conn.close()
                self._send(200, {"ok": True,
                                 "status": "paused" if att["paused"] else "running"}); return
            auto = False
            if not att["paused"]:
                auto = autopause_if_stale(conn, att)
                if auto:
                    conn.commit()
                    att = conn.execute("SELECT * FROM attempts WHERE user_id=? AND exam_id=?",
                                       (uid, eid)).fetchone()
                else:
                    conn.execute("UPDATE attempts SET last_heartbeat=?"
                                 " WHERE user_id=? AND exam_id=?",
                                 (time.time(), uid, eid))
                    conn.commit()
            eff = effective_elapsed(att)
            conn.close()
            self._send(200, {"ok": True, "exam_id": eid,
                             "status": "paused" if att["paused"] else "running",
                             "auto_paused": auto,
                             "elapsed": eff, "remaining": max(0, limit - eff)})
            return
        if path == "/api/save":
            conn = db()
            att = conn.execute("SELECT * FROM attempts WHERE user_id=? AND exam_id=?",
                               (uid, eid)).fetchone()
            if att is not None and autopause_if_stale(conn, att):
                att = conn.execute("SELECT * FROM attempts WHERE user_id=? AND exam_id=?",
                                   (uid, eid)).fetchone()
            answers_json = json.dumps(data.get("answers", {}))
            cur_q = int(data.get("current_q", 0))
            mode = data.get("mode", "exam")
            client_elapsed = int(data.get("elapsed", 0))
            if att is None:
                # 新規 attempt: クライアント申告の経過秒を累積値として引き継ぎ、ここからサーバー側で計時する
                conn.execute(
                    "INSERT INTO attempts(user_id, exam_id, mode, answers, current_q, elapsed,"
                    " updated_at, paused, accumulated, resumed_at, last_heartbeat)"
                    " VALUES(?,?,?,?,?,?,?,0,?,?,?)",
                    (uid, eid, mode, answers_json, cur_q, client_elapsed,
                     now_iso(), client_elapsed, time.time(), time.time()))
            elif att["paused"]:
                # 中断中はタイマー関係の列に触れない（経過時間は accumulated で固定）
                conn.execute(
                    "UPDATE attempts SET mode=?, answers=?, current_q=?, updated_at=?"
                    " WHERE user_id=? AND exam_id=?",
                    (mode, answers_json, cur_q, now_iso(), uid, eid))
            else:
                # 実行中: クライアントの経過秒で再同期し、現在時刻から計時を続ける
                conn.execute(
                    "UPDATE attempts SET mode=?, answers=?, current_q=?, elapsed=?,"
                    " accumulated=?, resumed_at=?, last_heartbeat=?, updated_at=?"
                    " WHERE user_id=? AND exam_id=?",
                    (mode, answers_json, cur_q, client_elapsed, client_elapsed,
                     time.time(), time.time(), now_iso(), uid, eid))
            conn.commit()
            att = conn.execute("SELECT * FROM attempts WHERE user_id=? AND exam_id=?",
                               (uid, eid)).fetchone()
            eff = effective_elapsed(att)
            conn.close()
            self._send(200, {"ok": True, "exam_id": eid,
                             "status": "paused" if att["paused"] else "running",
                             "elapsed": eff, "remaining": max(0, limit - eff)}); return
        if path in ("/api/pause", "/api/resume"):
            conn = db()
            att = conn.execute("SELECT * FROM attempts WHERE user_id=? AND exam_id=?",
                               (uid, eid)).fetchone()
            if att is None or att["mode"] != "exam":
                conn.close()
                self._send(400, {"error": "no exam-mode attempt"}); return
            if path == "/api/pause":
                if not att["paused"]:
                    eff = effective_elapsed(att)
                    conn.execute(
                        "UPDATE attempts SET paused=1, accumulated=?, elapsed=?,"
                        " resumed_at=NULL, updated_at=? WHERE user_id=? AND exam_id=?",
                        (eff, eff, now_iso(), uid, eid))
                    conn.commit()
                    att = conn.execute("SELECT * FROM attempts WHERE user_id=? AND exam_id=?",
                                       (uid, eid)).fetchone()
            else:  # resume
                if att["paused"]:
                    conn.execute(
                        "UPDATE attempts SET paused=0, resumed_at=?, last_heartbeat=?,"
                        " updated_at=? WHERE user_id=? AND exam_id=?",
                        (time.time(), time.time(), now_iso(), uid, eid))
                    conn.commit()
                    att = conn.execute("SELECT * FROM attempts WHERE user_id=? AND exam_id=?",
                                       (uid, eid)).fetchone()
            eff = effective_elapsed(att)
            conn.close()
            self._send(200, {"ok": True, "exam_id": eid,
                             "status": "paused" if att["paused"] else "running",
                             "elapsed": eff, "remaining": max(0, limit - eff)})
            return
        if path == "/api/submit":
            mode = data.get("mode", "exam")
            conn = db()
            att = conn.execute("SELECT * FROM attempts WHERE user_id=? AND exam_id=?",
                               (uid, eid)).fetchone()
            if mode == "exam" and att is not None and att["mode"] == "exam" and att["paused"]:
                # 中断中の attempt は提出できない（古いクライアントの誤作動防止）。
                # 再開してから提出すること。練習モード扱いの破棄リクエストは対象外。
                eff = effective_elapsed(att)
                conn.close()
                self._send(409, {"error": "paused", "status": "paused",
                                 "elapsed": eff, "remaining": max(0, limit - eff)}); return
            total, per_section, detail = grade(eid, data.get("answers", {}))
            conn.execute("DELETE FROM attempts WHERE user_id=? AND exam_id=?", (uid, eid))
            if mode == "exam":
                conn.execute(
                    "INSERT INTO scores(user_id, nickname, score, date, exam_id)"
                    " VALUES(?,?,?,?,?)",
                    (uid, user["nickname"], total, now_iso(), eid))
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
