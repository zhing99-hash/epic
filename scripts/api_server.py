#!/usr/bin/env python3
"""历史知识图谱 API 服务（v1）。

启动：
    python scripts/api_server.py            # 默认 0.0.0.0:8700
    python scripts/api_server.py --port 9000

鉴权：所有 /api/v1/* 请求须带  X-API-Key: <key> 头。
首次启动自动在 db/api.db 建表并生成两个 key（admin / demo），打印到控制台。
用量：每次调用写入 db/api.db 的 api_usage 表（按 key / endpoint 统计），GET /api/v1/usage 可查。

设计原则：
- 对 history.db 一律只读（mode=ro），绝不与抽取进程抢写锁；
- 每条返回的 claim 都带 quote + 出处（book / chapter / passage_id），可溯源；
- 人物查询支持简繁体与别名。
"""
import argparse
import json
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent.parent
HIST_DB = ROOT / "db" / "history.db"
API_DB = ROOT / "db" / "api.db"

app = FastAPI(
    title="历史知识图谱 API",
    description="人物 · 事件 · 时间 · 关系 · 原文溯源。每条论断带回原文引证。",
    version="1.0.0",
)
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"]
)


# ---------------- 数据库连接 ----------------

def hist_conn():
    """history.db 只读连接；被抽取进程独占时降级 immutable 快照。"""
    uri = f"file:{HIST_DB.as_posix()}?mode=ro"
    try:
        con = sqlite3.connect(uri, uri=True, timeout=10)
        con.execute("SELECT COUNT(*) FROM person").fetchone()
        return con
    except sqlite3.OperationalError:
        con = sqlite3.connect(f"file:{HIST_DB.as_posix()}?immutable=1", uri=True)
        return con


@contextmanager
def get_hist():
    con = hist_conn()
    try:
        yield con
    finally:
        con.close()


def api_conn():
    Path(API_DB).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(API_DB, timeout=15)
    con.execute("""CREATE TABLE IF NOT EXISTS api_key(
        key TEXT PRIMARY KEY, name TEXT, active INTEGER DEFAULT 1,
        created_at TEXT DEFAULT (datetime('now','localtime')))""")
    con.execute("""CREATE TABLE IF NOT EXISTS api_usage(
        id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT, endpoint TEXT,
        params TEXT, status INTEGER, ts TEXT DEFAULT (datetime('now','localtime')))""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_usage_key ON api_usage(key, endpoint)")
    con.commit()
    return con


def ensure_keys():
    con = api_conn()
    try:
        if not con.execute("SELECT COUNT(*) FROM api_key").fetchone()[0]:
            admin = "hk-admin-" + secrets.token_hex(12)
            demo = "hk-demo-" + secrets.token_hex(8)
            con.execute("INSERT INTO api_key(key,name) VALUES(?,?)", (admin, "admin"))
            con.execute("INSERT INTO api_key(key,name) VALUES(?,?)", (demo, "demo"))
            con.commit()
            print(f"\n=== API Keys（已写入 db/api.db，请妥善保存）===")
            print(f"  admin: {admin}")
            print(f"  demo : {demo}\n")
    finally:
        con.close()


# ---------------- 鉴权 + 用量 ----------------

def require_key(x_api_key: str = Header(default=None)):
    if not x_api_key:
        raise HTTPException(401, "缺少 X-API-Key 请求头")
    con = api_conn()
    try:
        row = con.execute("SELECT name, active FROM api_key WHERE key=?", (x_api_key,)).fetchone()
    finally:
        con.close()
    if not row or not row[1]:
        raise HTTPException(401, "API key 无效或已停用")
    return {"key": x_api_key, "name": row[0]}


def log_usage(key, endpoint, params, status):
    try:
        con = api_conn()
        con.execute("INSERT INTO api_usage(key,endpoint,params,status) VALUES(?,?,?,?)",
                    (key, endpoint, json.dumps(params, ensure_ascii=False), status))
        con.commit()
        con.close()
    except Exception:
        pass


@app.middleware("http")
async def usage_mw(request, call_next):
    resp = await call_next(request)
    if request.url.path.startswith("/api/v1"):
        key = request.headers.get("x-api-key", "-")
        params = dict(request.query_params)
        log_usage(key, request.url.path, params, resp.status_code)
    return resp


# ---------------- 简繁兼容 ----------------

try:
    from opencc import OpenCC
    _t2s = OpenCC("t2s")
    _s2t = OpenCC("s2t")

    def t2s(s):
        return _t2s.convert(s)

    def s2t(s):
        return _s2t.convert(s)
except ImportError:
    def t2s(s):
        return s

    def s2t(s):
        return s


# ---------------- 查询实现 ----------------

def find_person(con, name):
    """按规范名/常用名/别名匹配，简繁兼容。返回 person 行或 None。"""
    for cand in {name, s2t(name), t2s(name)}:
        row = con.execute(
            "SELECT person_id FROM person WHERE canonical_name=? OR display_name=?",
            (cand, cand)).fetchone()
        if row:
            return row[0]
    for cand in {name, s2t(name), t2s(name)}:
        rows = con.execute(
            "SELECT person_id FROM person WHERE aliases LIKE ? LIMIT 5",
            (f'%"{cand}"%',)).fetchall()
        if rows:
            return rows[0][0]
    return None


def person_profile(con, pid, dim=None, limit_claims=200):
    p = con.execute(
        "SELECT person_id, canonical_name, display_name, surname, given_name,"
        " courtesy, posthumous, aliases, birth_year, death_year, birth_raw,"
        " death_raw, identity, is_disputed FROM person WHERE person_id=?", (pid,)).fetchone()
    if not p:
        return None
    cols = ["person_id", "canonical_name", "display_name", "surname", "given_name",
            "courtesy", "posthumous", "aliases", "birth_year", "death_year",
            "birth_raw", "death_raw", "identity", "is_disputed"]
    out = {c: v for c, v in zip(cols, p)}
    if out.get("aliases"):
        try:
            out["aliases"] = json.loads(out["aliases"])
        except (TypeError, ValueError):
            pass

    cond, args = "subject_id=?", [pid]
    if dim:
        cond += " AND predicate LIKE ?"
        args.append(f"{dim}%")

    rows = con.execute(
        f"""SELECT c.predicate, c.object_value, c.strength, c.quote, c.stance,
               c.confidence, c.passage_id, c.source_id,
               s.book, s.chapter_title, s.historiography,
               (SELECT display_name FROM person WHERE person_id=c.object_id) obj_name
            FROM claim c LEFT JOIN source s ON s.source_id=c.source_id
            WHERE {cond} ORDER BY c.predicate, c.confidence DESC LIMIT ?""",
        args + [limit_claims]).fetchall()

    claims = [{
        "predicate": r[0], "value": r[1],
        "strength": r[2], "quote": r[3], "stance": r[4], "confidence": r[5],
        "passage_id": r[6], "source_id": r[7], "book": r[8], "chapter": r[9],
        "historiography": r[10] or "未分级",
        "object": r[11],
    } for r in rows]
    out["claims"] = claims

    # 朝代归属：一个人可以横跨多个朝代（刘邦生于秦、创立汉）。
    # 主朝代（person.dynasty_id / is_primary=1）在前，其余按证据量降序。
    out["dynasties"] = [
        {"dynasty_id": r[0], "name": r[1], "n_total": r[2],
         "n_claim": r[3], "n_mention": r[4], "is_primary": bool(r[5])}
        for r in con.execute("""
            SELECT pd.dynasty_id, d.name, pd.n_total, pd.n_claim, pd.n_mention, pd.is_primary
              FROM person_dynasty pd JOIN dynasty d ON d.dynasty_id = pd.dynasty_id
             WHERE pd.person_id = ? ORDER BY pd.is_primary DESC, pd.n_total DESC""", (pid,))
    ]

    # 六轴性格 / 三观 / 能力汇总
    summary = {}
    for c in claims:
        if isinstance(c["strength"], (int, float)) and "." in (c["predicate"] or ""):
            dim_name, sub = c["predicate"].split(".", 1)
            if dim_name in ("性格", "三观", "能力"):
                d = summary.setdefault(dim_name, {})
                cur = d.get(sub)
                w = (c["confidence"] or 0.5) * (1.0 if c["stance"] == "原文陈述" else 0.6)
                if cur is None:
                    d[sub] = {"score": c["strength"] * w, "weight": w, "count": 1}
                else:
                    cur["score"] += c["strength"] * w
                    cur["weight"] += w
                    cur["count"] += 1
    for dim_name, d in summary.items():
        for sub, v in d.items():
            v["score"] = round(v["score"] / v["weight"], 3) if v["weight"] else 0
    out["summary"] = summary
    return out


EVIDENCE_LABEL = {
    "quote": "引文实证",
    "context": "语境推定",
}
EVIDENCE_NOTE = {
    "quote": "引文原文直接出现双方关系表述",
    "context": "由本纪纪年语境推出：臣下在本朝皇帝纪年段内被授官或任事，引文通常不含帝王名",
}


def person_relations(con, pid):
    """人物关系边。evidence_type 是一等字段：
       quote=引文实证（引文里有双方关系表述）；context=语境推定（本纪纪年语境推出，强度弱一级）。
       消费端必须分开显示，否则关系网密度会被高估。"""
    rows = con.execute(
        """SELECT r.rel_type, r.from_id, r.to_id, r.weight, c.quote, c.source_id,
                  r.evidence_type, r.source_id, r.relation_id
           FROM relation r LEFT JOIN claim c ON c.claim_id=r.claim_id
           WHERE r.from_type='person' AND (r.from_id=? OR r.to_id=?) LIMIT 500""",
        (pid, pid)).fetchall()
    out = []
    for rel_type, from_id, to_id, weight, quote, sid, ev, rel_sid, rid in rows:
        other = to_id if from_id == pid else from_id
        name = con.execute(
            "SELECT COALESCE(display_name, canonical_name) FROM person WHERE person_id=?",
            (other,)).fetchone()
        direction = "out" if from_id == pid else "in"
        ev = ev or "quote"
        out.append({"type": rel_type, "other_id": other,
                    "other_name": name[0] if name else None,
                    "direction": direction, "weight": weight,
                    "quote": quote, "source": sid,
                    "relation_id": rid,
                    "evidence_type": ev,
                    "evidence_label": EVIDENCE_LABEL.get(ev, ev),
                    "evidence_note": EVIDENCE_NOTE.get(ev, ""),
                    "rel_source": rel_sid})

    # 关系人的朝代归属（一个人可跨多朝代，如张良：汉＋秦）
    others = sorted({r["other_id"] for r in out})
    dynmap = defaultdict(list)
    for i in range(0, len(others), 400):
        part = others[i:i + 400]
        ph = ",".join("?" * len(part))
        for row in con.execute(
                f"""SELECT person_id, dynasty_id FROM person_dynasty
                     WHERE person_id IN ({ph})""", part):
            dynmap[row[0]].append(row[1])
    for r in out:
        r["other_dynasties"] = dynmap.get(r["other_id"], [])
    return out


def relation_groups(con, pid, ctx_dynasty=None):
    """把人物关系边按「证据强度 → 朝代」分组，供前端直接渲染分段标题。

    ctx_dynasty 传入时，本朝代的关系人排在前面（跨朝代的另起一段）。
    """
    rels = person_relations(con, pid)
    out = []
    for ev in ("quote", "context"):
        bucket = [r for r in rels if r["evidence_type"] == ev]
        if not bucket:
            continue
        if ctx_dynasty:
            inside = [r for r in bucket if ctx_dynasty in (r["other_dynasties"] or [])]
            outside = [r for r in bucket if ctx_dynasty not in (r["other_dynasties"] or [])]
        else:
            inside, outside = bucket, []
        out.append({
            "evidence_type": ev,
            "evidence_label": EVIDENCE_LABEL.get(ev, ev),
            "evidence_note": EVIDENCE_NOTE.get(ev, ""),
            "n": len(bucket),
            "in_dynasty": inside,
            "cross_dynasty": outside,
        })
    other = [r for r in rels if r["evidence_type"] not in ("quote", "context")]
    if other:
        out.append({"evidence_type": "other", "evidence_label": "其他",
                    "evidence_note": "", "n": len(other),
                    "in_dynasty": other, "cross_dynasty": []})
    return {
        "total": len(rels),
        "by_evidence": {e: sum(1 for r in rels if r["evidence_type"] == e)
                        for e in ("quote", "context")},
        "groups": out,
    }


def person_events(con, pid, limit=50):
    """事件关联：claim 落段与 event mention 同段落共现。"""
    rows = con.execute(
        """SELECT DISTINCT e.event_id, e.name, e.event_type, e.time_raw, e.year_start,
               m2.passage_id
           FROM mention m1
           JOIN mention m2 ON m2.passage_id=m1.passage_id AND m2.entity_type='event'
           JOIN event e ON e.event_id=m2.entity_id
           WHERE m1.entity_type='person' AND m1.entity_id=?
           LIMIT ?""", (pid, limit)).fetchall()
    return [{"event_id": r[0], "name": r[1], "type": r[2], "time_raw": r[3],
             "year": r[4], "passage_id": r[5]} for r in rows]


def person_traits(con, pid):
    """六轴画像 + 情境画像 + 三观标签 + 矛盾归因。

    三件必须分开返回的东西：
      1) axes        六轴得分（|score|<0.2 视为噪声，不返回；没有就空）
      2) situations  同一轴在不同事由上的表现 —— 用户的核心判断：
                     性格「矛盾」多半是面对不同事情表现不同，不是史料打架
      3) conflicts   按类型分开：情境差异（正常，高信息量）/ 史料对立（真矛盾）
    confidence 已乘过「证据覆盖率」，故「分数高但 confidence 低」= 只看到一半证据。
    """
    axes = []
    for r in con.execute("""SELECT axis, axis_label, pos_label, neg_label, ord,
                                   score, n_claim, n_pos, n_neg, n_quote, n_context,
                                   n_situation, confidence, method
                            FROM v_person_trait WHERE person_id=?
                            ORDER BY ord""", (pid,)):
        # 连接未设 row_factory（get_hist 返回元组），按列序取值
        (axis, axis_label, pos_label, neg_label, _ord, score, n_claim, n_pos, n_neg,
         n_quote, n_context, n_situation, confidence, method) = r
        if score is None or abs(score) < 0.2:
            continue
        axes.append({
            "axis": axis, "label": axis_label,
            "pos_label": pos_label, "neg_label": neg_label,
            "score": round(score, 2), "n_claim": n_claim,
            "n_pos": n_pos, "n_neg": n_neg,
            "n_quote": n_quote, "n_context": n_context,
            "n_situation": n_situation, "confidence": confidence,
            "method": method,
        })
    situations = [
        {"axis": a, "situation": s, "score": sc, "n_claim": n,
         "n_pos": np_, "n_neg": nn}
        for a, s, sc, n, np_, nn in con.execute("""
            SELECT axis, situation, score, n_claim, n_pos, n_neg
            FROM v_person_trait_situation WHERE person_id=?
            ORDER BY axis, ABS(score) DESC""", (pid,))]
    values = [
        {"axis": a, "label": lb, "n_claim": n, "n_quote": q}
        for a, lb, n, q in con.execute("""
            SELECT axis, label, n_claim, n_quote FROM v_person_value
            WHERE person_id=? ORDER BY axis, n_claim DESC""", (pid,))]
    conflicts = []
    for r in con.execute("""SELECT conflict_id, axis, axis_label, conflict_type,
                                   situation, detail, claim_ids, n_claim
                            FROM v_person_trait_conflict WHERE person_id=?
                            ORDER BY conflict_type DESC, n_claim DESC""", (pid,)):
        cid, axis, axis_label, ctype, sit, detail, ids, n = r
        try:
            ids = json.loads(ids or "[]")
        except Exception:
            ids = []
        conflicts.append({"conflict_id": cid, "axis": axis, "axis_label": axis_label,
                          "conflict_type": ctype, "situation": sit,
                          "detail": detail, "claim_ids": ids, "n_claim": n})
    # 待补标数量：让界面能诚实说明「这个人还有多少性格记载没判」
    pending = con.execute(
        "SELECT count(*) FROM trait_claim WHERE person_id=? AND method='pending'",
        (pid,)).fetchone()[0]
    return {"axes": axes, "situations": situations, "values": values,
            "conflicts": conflicts, "n_pending": pending}


def passage_text(con, passage_id):
    r = con.execute(
        """SELECT p.text, s.book, s.chapter_title, s.historiography FROM passage p
           JOIN source s ON s.source_id=p.source_id WHERE p.passage_id=?""",
        (passage_id,)).fetchone()
    if not r:
        return None
    return {"passage_id": passage_id, "text": r[0], "book": r[1],
            "chapter": r[2], "historiography": r[3] or "未分级"}


# ---------------- API 端点 ----------------

@app.get("/api/v1/person")
def api_person(name: str = Query(..., description="人物名（简繁/别名均可）"),
               dim: str = Query(None, description="可选过滤：性格/三观/能力/关系/官职"),
               ctx: str = Query(None, description="可选：当前朝代上下文 dynasty_id，用于关系分段"),
               auth=Depends(require_key)):
    with get_hist() as con:
        pid = find_person(con, name)
        if not pid:
            raise HTTPException(404, f"未找到人物：{name}")
        prof = person_profile(con, pid, dim)
        prof["relations"] = person_relations(con, pid)
        prof["relation_groups"] = relation_groups(con, pid, ctx)
        prof["events"] = person_events(con, pid)
        # 画像两个入口都要带：前端「按名查」(?name=) 与「按 ID 查」({id}) 是两条路径，
        # 只给其中一个加会表现为「深链进来没有画像区」，很难排查。
        prof["traits"] = person_traits(con, pid)
        return prof


@app.get("/api/v1/person/{person_id}")
def api_person_id(person_id: str, dim: str = None, ctx: str = None, auth=Depends(require_key)):
    with get_hist() as con:
        prof = person_profile(con, person_id, dim)
        if not prof:
            raise HTTPException(404, "未找到该 person_id")
        prof["relations"] = person_relations(con, person_id)
        prof["relation_groups"] = relation_groups(con, person_id, ctx)
        prof["events"] = person_events(con, person_id)
        prof["traits"] = person_traits(con, person_id)
        return prof


@app.get("/api/v1/person/{person_id}/relations")
def api_person_relations(person_id: str, ctx: str = None, auth=Depends(require_key)):
    with get_hist() as con:
        if not con.execute("SELECT 1 FROM person WHERE person_id=?", (person_id,)).fetchone():
            raise HTTPException(404, "未找到该 person_id")
        return {"person_id": person_id,
                "relations": person_relations(con, person_id),
                "groups": relation_groups(con, person_id, ctx)}


@app.get("/api/v1/search")
def api_search(q: str = Query(..., min_length=2, description="关键词，检索原文段落"),
               limit: int = Query(10, le=50), auth=Depends(require_key)):
    with get_hist() as con:
        rows = []
        for cand in {t2s(q), q}:
            r = con.execute(
                """SELECT p.passage_id, p.text, s.book, s.chapter_title
                   FROM passage_fts f JOIN passage p ON p.rowid = f.rowid
                   JOIN source s ON s.source_id = p.source_id
                   WHERE f.rowid IN (SELECT rowid FROM passage_fts WHERE passage_fts MATCH ?)
                   LIMIT ?""", (f'"{cand}"', limit)).fetchall()
            rows.extend(r)
            if rows:
                break
        if not rows or len(t2s(q)) < 3:  # trigram 需 ≥3 字；2 字词走 LIKE 兜底
            for cand in {t2s(q), s2t(q), q}:
                rows = con.execute(
                    """SELECT p.passage_id, p.text, s.book, s.chapter_title
                       FROM passage p JOIN source s ON s.source_id=p.source_id
                       WHERE p.text LIKE ? OR p.text_s LIKE ? LIMIT ?""",
                    (f"%{cand}%", f"%{cand}%", limit)).fetchall()
                if rows:
                    break
        return {"query": q, "count": len(rows),
                "results": [{"passage_id": r[0], "text": r[1][:300],
                             "book": r[2], "chapter": r[3]} for r in rows]}


@app.get("/api/v1/passage/{passage_id}")
def api_passage(passage_id: str, auth=Depends(require_key)):
    with get_hist() as con:
        out = passage_text(con, passage_id)
        if not out:
            raise HTTPException(404, "未找到该段落")
        return out


@app.get("/api/v1/timeline")
def api_timeline(year_from: int = Query(-3000), year_to: int = Query(1912),
                 limit: int = Query(100, le=5000), auth=Depends(require_key)):
    with get_hist() as con:
        rows = con.execute(
            """SELECT e.event_id, e.name, e.event_type, e.year_start, e.time_raw
               FROM event e WHERE e.year_start IS NOT NULL
               AND e.year_start BETWEEN ? AND ?
               ORDER BY e.year_start LIMIT ?""", (year_from, year_to, limit)).fetchall()
        return {"count": len(rows), "events": [
            {"event_id": r[0], "name": r[1], "type": r[2], "year": r[3],
             "time_raw": r[4]} for r in rows]}


@app.get("/api/v1/event")
def api_event(name: str = Query(...), limit: int = Query(20, le=100),
              auth=Depends(require_key)):
    with get_hist() as con:
        rows = con.execute(
            """SELECT e.event_id, e.name, e.event_type, e.time_raw, e.year_start
               FROM event e WHERE e.name LIKE ? LIMIT ?""", (f"%{name}%", limit)).fetchall()
        return {"count": len(rows), "events": [
            {"event_id": r[0], "name": r[1], "type": r[2], "time_raw": r[3],
             "year": r[4]} for r in rows]}


@app.get("/api/v1/stats")
def api_stats(auth=Depends(require_key)):
    with get_hist() as con:
        out = {}
        for t in ("source", "passage", "person", "event", "place", "claim",
                  "relation", "mention"):
            out[t] = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        out["events_dated"] = con.execute(
            "SELECT COUNT(*) FROM event WHERE year_start IS NOT NULL").fetchone()[0]
        out["books"] = [r[0] for r in con.execute(
            """SELECT DISTINCT s.book FROM extraction_run r
               JOIN source s ON s.source_id=r.source_id""")]
        # 史料分级分布（正史/编年/野史……）
        out["historiography"] = {
            r[0] or "未分级": {"books": r[1], "sources": r[2], "claims": r[3], "passages": r[4]}
            for r in con.execute(
                """SELECT s.historiography,
                          COUNT(DISTINCT s.book), COUNT(*),
                          (SELECT COUNT(*) FROM claim c JOIN source s2 ON s2.source_id=c.source_id
                            WHERE s2.historiography=s.historiography),
                          (SELECT COUNT(*) FROM passage p WHERE p.source_id IN
                            (SELECT source_id FROM source WHERE historiography=s.historiography))
                   FROM source s GROUP BY s.historiography""")}
        return out


@app.get("/api/v1/usage")
def api_usage(auth=Depends(require_key)):
    con = api_conn()
    try:
        total = con.execute(
            "SELECT COUNT(*), MIN(ts), MAX(ts) FROM api_usage WHERE key=?",
            (auth["key"],)).fetchone()
        by_ep = con.execute(
            "SELECT endpoint, COUNT(*) FROM api_usage WHERE key=? GROUP BY endpoint ORDER BY 2 DESC",
            (auth["key"],)).fetchall()
        return {"key_name": auth["name"], "total_calls": total[0],
                "first_call": total[1], "last_call": total[2],
                "by_endpoint": [{"endpoint": r[0], "calls": r[1]} for r in by_ep]}
    finally:
        con.close()


@app.get("/api/v1/key/rotate")
def api_key_rotate(auth=Depends(require_key)):
    """为当前 key 生成替换 key（旧 key 停用）。"""
    new_key = "hk-" + secrets.token_hex(12)
    con = api_conn()
    try:
        con.execute("UPDATE api_key SET active=0 WHERE key=?", (auth["key"],))
        con.execute("INSERT INTO api_key(key,name) VALUES(?,?)",
                    (new_key, auth["name"]))
        con.commit()
    finally:
        con.close()
    return {"new_key": new_key, "note": "旧 key 已停用，请更新调用方"}


class KeyCreate(BaseModel):
    name: str


@app.post("/api/v1/key/create")
def api_key_create(body: KeyCreate, auth=Depends(require_key)):
    if not auth["name"].startswith("admin"):
        raise HTTPException(403, "仅 admin key 可创建新 key")
    key = "hk-" + secrets.token_hex(8)
    con = api_conn()
    try:
        con.execute("INSERT INTO api_key(key,name) VALUES(?,?)", (key, body.name))
        con.commit()
    finally:
        con.close()
    return {"key": key, "name": body.name}


# ---------------- 查看器数据端点（前端动态取数，替代静态 graph.json） ----------------

@app.get("/api/v1/dynasties")
def api_dynasties(auth=Depends(require_key)):
    """朝代列表：按朝代顺序返回，含人物数 / 论断数 / 篇目数。

    前端首屏用这个端点铺朝代卡片；点进某个朝代后再用 /persons?dynasty= 取人物。
    """
    with get_hist() as con:
        rows = con.execute("""
            SELECT d.dynasty_id, d.name, d.order_no, d.year_start, d.year_end,
                   COALESCE(pc.n, 0)  AS n_person,
                   COALESCE(cc.n, 0)  AS n_claim,
                   COALESCE(sc.n, 0)  AS n_source,
                   COALESCE(sc.ch, 0) AS n_char,
                   COALESCE(rc.n, 0)  AS n_relation,
                   COALESCE(rq.n, 0)  AS n_relation_quote,
                   COALESCE(rk.n, 0)  AS n_relation_context,
                   COALESCE(pcc.n, 0) AS n_person_claim,
                   COALESCE(pp.n, 0)  AS n_person_primary
              FROM dynasty d
              LEFT JOIN (SELECT pd.dynasty_id, COUNT(*) n FROM person_dynasty pd
                          JOIN person p ON p.person_id = pd.person_id
                         WHERE p.note IS NULL OR (p.note NOT LIKE '泛称：%'
                              AND p.note NOT LIKE '非具体人物%')
                         GROUP BY pd.dynasty_id) pc
                     ON pc.dynasty_id = d.dynasty_id
              LEFT JOIN (SELECT s.dynasty_id, COUNT(*) n FROM claim cl
                          JOIN source s ON s.source_id = cl.source_id
                         WHERE s.dynasty_id IS NOT NULL GROUP BY s.dynasty_id) cc
                     ON cc.dynasty_id = d.dynasty_id
              LEFT JOIN (SELECT dynasty_id, COUNT(*) n, SUM(char_count) ch FROM source
                         WHERE dynasty_id IS NOT NULL GROUP BY dynasty_id) sc
                     ON sc.dynasty_id = d.dynasty_id
              LEFT JOIN (SELECT p.dynasty_id, COUNT(*) n FROM relation r
                          JOIN person p ON p.person_id = r.from_id
                         WHERE p.dynasty_id IS NOT NULL GROUP BY p.dynasty_id) rc
                     ON rc.dynasty_id = d.dynasty_id
              LEFT JOIN (SELECT p.dynasty_id, COUNT(*) n FROM relation r
                          JOIN person p ON p.person_id = r.from_id
                         WHERE p.dynasty_id IS NOT NULL
                           AND r.evidence_type = 'quote' GROUP BY p.dynasty_id) rq
                     ON rq.dynasty_id = d.dynasty_id
              LEFT JOIN (SELECT p.dynasty_id, COUNT(*) n FROM relation r
                          JOIN person p ON p.person_id = r.from_id
                         WHERE p.dynasty_id IS NOT NULL
                           AND r.evidence_type = 'context' GROUP BY p.dynasty_id) rk
                     ON rk.dynasty_id = d.dynasty_id
              LEFT JOIN (SELECT pd.dynasty_id, COUNT(*) n FROM person_dynasty pd
                          JOIN person p ON p.person_id = pd.person_id
                          JOIN (SELECT subject_id FROM claim
                                 WHERE subject_id IS NOT NULL GROUP BY subject_id) c
                            ON c.subject_id = p.person_id
                         WHERE p.note IS NULL OR (p.note NOT LIKE '泛称：%'
                              AND p.note NOT LIKE '非具体人物%')
                         GROUP BY pd.dynasty_id) pcc
                     ON pcc.dynasty_id = d.dynasty_id
              LEFT JOIN (SELECT pd.dynasty_id, COUNT(*) n FROM person_dynasty pd
                          JOIN person p ON p.person_id = pd.person_id
                         WHERE pd.is_primary = 1
                           AND (p.note IS NULL OR (p.note NOT LIKE '泛称：%'
                                AND p.note NOT LIKE '非具体人物%'))
                         GROUP BY pd.dynasty_id) pp
                     ON pp.dynasty_id = d.dynasty_id
             ORDER BY d.order_no""").fetchall()
        return {"count": len(rows), "dynasties": [
            {"dynasty_id": r[0], "name": r[1], "order_no": r[2],
             "year_start": r[3], "year_end": r[4],
             "n_person": r[5], "n_claim": r[6], "n_source": r[7],
             "n_char": r[8] or 0, "n_relation": r[9],
             "n_relation_quote": r[10], "n_relation_context": r[11],
             "n_person_claim": r[12], "n_person_primary": r[13]}
            for r in rows]}


@app.get("/api/v1/persons")
def api_persons(q: str = Query(None, description="按名字/别名搜索"),
                dynasty: str = Query(None, description="按朝代筛选（dynasty_id，含跨朝代人物）"),
                identity: str = Query(None, description="按身份筛选"),
                focus: str = Query(None, description="置顶人物：其本人排第一，其次是与其有关系的人"),
                limit: int = Query(100, le=500),
                offset: int = Query(0, ge=0),
                all: bool = Query(False, description="true 时包含无 claim 的人物"),
                auth=Depends(require_key)):
    """人物列表（默认只返回有 claim 证据的，按证据数降序）。

    带 focus 时改用「本人 → 关系人 → 其余」的排序（grp 0/1/2），
    关系人按关系边数降序，其余按论断数降序。配合 dynasty 参数，
    就是「某朝代人物列表里把当前打开的人和他的人顶到前面」。
    """
    with get_hist() as con:
        cond, args = [], {}
        # 泛称（史官/皇后/太后…）与引文残句不是人，不进人物列表
        cond.append("(p.note IS NULL OR (p.note NOT LIKE '泛称：%' "
                    "AND p.note NOT LIKE '非具体人物%'))")
        if not all:
            cond.append("cc.n > 0")
        if q:
            cond.append("(p.canonical_name LIKE :like OR p.display_name LIKE :like "
                        "OR p.aliases LIKE :like)")
            args["like"] = f"%{q}%"
        if dynasty:
            # 一个人可以横跨多个朝代（刘邦：汉＋秦），按 person_dynasty 全表匹配
            cond.append("p.person_id IN (SELECT person_id FROM person_dynasty "
                        "WHERE dynasty_id = :dyn)")
            args["dyn"] = dynasty
        if identity:
            cond.append("p.identity = :ident")
            args["ident"] = identity
        where = ("WHERE " + " AND ".join(cond)) if cond else ""

        if focus:
            # rel：focus 的关系人及其关系边条数
            rel_sql = """(SELECT CASE WHEN from_id=:fp THEN to_id ELSE from_id END other,
                                 COUNT(*) n
                            FROM relation
                           WHERE (from_id=:fp OR to_id=:fp)
                           GROUP BY other)"""
            join_rel = f"LEFT JOIN {rel_sql} rel ON rel.other = p.person_id"
            order_sql = """CASE WHEN p.person_id = :fp THEN 0
                                   WHEN rel.n IS NOT NULL THEN 1
                                   ELSE 2 END,
                           COALESCE(rel.n, 0) DESC, cc.n DESC, p.person_id"""
            args["fp"] = focus
        else:
            join_rel = ""
            order_sql = "cc.n DESC, p.person_id"
        args["lim"] = limit
        args["off"] = offset

        rows = con.execute(
            f"""SELECT p.person_id, p.canonical_name, p.display_name, p.identity,
                       p.birth_year, p.death_year, COALESCE(cc.n, 0), COALESCE(rr.n, 0),
                       p.dynasty_id, COUNT(*) OVER() AS total_rows
                FROM person p
                LEFT JOIN (SELECT subject_id, COUNT(*) n FROM claim
                            WHERE subject_id IS NOT NULL GROUP BY subject_id) cc
                       ON cc.subject_id = p.person_id
                LEFT JOIN (SELECT id, SUM(n) n FROM (
                             SELECT from_id id, COUNT(*) n FROM relation
                              WHERE from_type='person' GROUP BY from_id
                             UNION ALL
                             SELECT to_id id, COUNT(*) n FROM relation
                              WHERE to_type='person' GROUP BY to_id)
                           GROUP BY id) rr
                       ON rr.id = p.person_id
                {join_rel}
                {where}
                ORDER BY {order_sql} LIMIT :lim OFFSET :off""",
            args).fetchall()
        # 窗口函数给出的是「筛选后全集」行数（LIMIT 之前的窗口），不是本页条数
        total = rows[0][9] if rows and rows[0][9] is not None else len(rows)
        return {"count": len(rows), "total": total, "persons": [
            {"person_id": r[0], "name": r[2] or r[1], "identity": r[3],
             "birth_year": r[4], "death_year": r[5],
             "n_claims": r[6], "n_relations": r[7], "dynasty_id": r[8]} for r in rows]}


def _graph_nodes(con, ids):
    if not ids:
        return {}, []
    ph = ",".join("?" * len(ids))
    rows = con.execute(
        f"""SELECT person_id, COALESCE(display_name, canonical_name), identity
            FROM person WHERE person_id IN ({ph})""", ids).fetchall()
    return {r[0]: {"id": r[0], "name": r[1], "identity": r[2]} for r in rows}


def _graph_edges(con, ids):
    if not ids:
        return []
    ph = ",".join("?" * len(ids))
    rows = con.execute(
        f"""SELECT r.from_id, r.to_id, r.rel_type, r.weight, r.evidence_type
            FROM relation r WHERE r.from_type='person'
            AND r.from_id IN ({ph}) AND r.to_id IN ({ph})""", ids + ids).fetchall()
    return [{"source": r[0], "target": r[1], "type": r[2], "weight": r[3],
             "evidence_type": r[4] or "quote"} for r in rows]


@app.get("/api/v1/graph")
def api_graph(person: str = Query(None, description="人物名/ID：给 ego 网络；不给则返回全库度数最高子图"),
              limit: int = Query(60, le=300, description="节点数上限"),
              auth=Depends(require_key)):
    """关系子图（nodes + edges），供力导向图渲染。"""
    with get_hist() as con:
        if person:
            pid = find_person(con, person) or person
            if not con.execute("SELECT 1 FROM person WHERE person_id=?", (pid,)).fetchone():
                raise HTTPException(404, f"未找到人物：{person}")
            rows = con.execute(
                """SELECT r.from_id, r.to_id FROM relation r
                   WHERE r.from_type='person' AND (r.from_id=? OR r.to_id=?) LIMIT ?""",
                (pid, pid, limit * 2)).fetchall()
            neighbors = {pid} | {x for r in rows for x in (r[0], r[1])}
            nodes = _graph_nodes(con, list(neighbors)[:limit])
            ids = list(nodes.keys())
            edges = _graph_edges(con, ids)
            deg = {}
            for e in edges:
                deg[e["source"]] = deg.get(e["source"], 0) + 1
                deg[e["target"]] = deg.get(e["target"], 0) + 1
            for n in nodes.values():
                n["degree"] = deg.get(n["id"], 0)
            return {"center": pid, "nodes": list(nodes.values()), "edges": edges}
        # 全库度数最高子图
        rows = con.execute(
            """SELECT id, COUNT(*) deg FROM (
                 SELECT from_id id FROM relation WHERE from_type='person'
                 UNION ALL SELECT to_id FROM relation WHERE to_type='person')
               GROUP BY id ORDER BY deg DESC LIMIT ?""", (limit,)).fetchall()
        ids = [r[0] for r in rows]
        nodes = _graph_nodes(con, ids)
        edges = _graph_edges(con, ids)
        deg = dict(rows)
        for n in nodes.values():
            n["degree"] = deg.get(n["id"], 0)
        return {"center": None, "nodes": list(nodes.values()), "edges": edges}


@app.get("/api/v1/events")
def api_events(q: str = Query(None, description="事件名搜索"),
               etype: str = Query(None, description="事件类型过滤"),
               year_from: int = Query(None), year_to: int = Query(None),
               dated: bool = Query(False, description="true 时只看有年份的"),
               limit: int = Query(100, le=500), offset: int = Query(0, ge=0),
               auth=Depends(require_key)):
    with get_hist() as con:
        cond, args = [], []
        if q:
            like = f"%{q}%"
            cond.append("(e.name LIKE ? OR e.time_raw LIKE ?)")
            args.extend([like, like])
        if etype:
            cond.append("e.event_type = ?")
            args.append(etype)
        if dated:
            cond.append("e.year_start IS NOT NULL")
        if year_from is not None:
            cond.append("e.year_start >= ?")
            args.append(year_from)
        if year_to is not None:
            cond.append("e.year_start <= ?")
            args.append(year_to)
        where = ("WHERE " + " AND ".join(cond)) if cond else ""
        order = "e.year_start IS NOT NULL DESC, e.year_start, e.name" if dated else "e.name"
        rows = con.execute(
            f"""SELECT e.event_id, e.name, e.event_type, e.time_raw, e.year_start,
                       (SELECT s.book FROM mention m
                          JOIN passage p ON p.passage_id=m.passage_id
                          JOIN source s ON s.source_id=p.source_id
                         WHERE m.entity_type='event' AND m.entity_id=e.event_id LIMIT 1),
                       (SELECT s.historiography FROM mention m
                          JOIN passage p ON p.passage_id=m.passage_id
                          JOIN source s ON s.source_id=p.source_id
                         WHERE m.entity_type='event' AND m.entity_id=e.event_id LIMIT 1)
                FROM event e {where} ORDER BY {order} LIMIT ? OFFSET ?""",
            args + [limit, offset]).fetchall()
        return {"count": len(rows), "events": [
            {"event_id": r[0], "name": r[1], "type": r[2], "time_raw": r[3],
             "year": r[4], "source": r[5],
             "historiography": r[6] or "未分级"} for r in rows]}


# ---------------- 静态页面托管（查看器由 API 服务直接提供） ----------------

from fastapi.staticfiles import StaticFiles  # noqa: E402

WEB_DIR = ROOT / "web"
if WEB_DIR.exists():
    app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")


# ---------------- 入口 ----------------

if __name__ == "__main__":
    import uvicorn

    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8700)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    ensure_keys()
    print(f"API 文档: http://{args.host}:{args.port}/docs")
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
