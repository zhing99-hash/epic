#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""知识抽取流水线：原文段落 -> 结构化 claim

    python scripts/extract.py --source 史记-007 --dry-run    # 只打印 prompt，不花钱
    python scripts/extract.py --source 史记-007              # 真实抽取
    python scripts/extract.py --book 史记 --limit 5          # 按书批量，先跑 5 篇
    python scripts/extract.py --source 史记-007 --mock       # 本地假模型，验证流水线

配置（.env 或环境变量，OpenAI 兼容接口通用）：
    LLM_BASE_URL=https://api.deepseek.com/v1
    LLM_API_KEY=sk-xxx
    LLM_MODEL=deepseek-chat

设计核心：**本地 quote 校验闸**。
模型返回的每条 claim/实体都必须带 quote，且 quote 必须能在对应段落里
逐字找到。找不到就丢弃并计数 —— 这是防幻觉唯一有效的手段，
比任何 prompt 约束都硬。校验失败率会写进 extraction_run.dropped。
"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

try:
    from opencc import OpenCC
    _t2s = OpenCC("t2s").convert
except ImportError:                      # 没装 opencc 时退化为恒等映射
    _t2s = lambda s: s

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "db" / "history.db"

PROMPT_VERSION = "v2"

SYSTEM = """你是一位严谨的史料整理专家，正在为历史知识图谱抽取结构化数据。

铁律（违反任何一条，本条数据作废）：
1. 每条输出的 quote 必须是给定原文中【逐字连续出现】的片段。不得改写、不得拼接、
   不得补字、不得改标点、不得把繁体转简体。
2. 原文没有明确写的内容，一律不输出。宁可少抽，绝不推测补全。
3. 人物性格、评价类内容，必须区分来源：
   - 原文直接陈述（如「項羽為人剛毅」）→ stance = "原文陈述"
   - 你从行为推断（如「不肯竟學」→ 缺乏恒心）→ stance = "编者推断"
   推断必须给出 strength（-1.0 到 1.0），并说明依据的 quote。
4. 年份不确定就填 null，不要用后世推算的年份冒充原文记载。
5. 一处原文若同时涉及多个人物，可以输出多条，但每条各自引用自己的 quote。
6. 关系类 predicate（关系.*）的 claim 必须填 object 字段：对方的规范名，
   且该人必须出现在 persons 列表里。没有明确对方的不要输出关系。

性格维度（predicate 只能用这些）：
性格.进取 性格.刚柔 性格.疑信 性格.宽容 性格.决疑 性格.义利
三观.政治 三观.价值 三观.思想
能力.军事 能力.政治 能力.文才 能力.谋略
关系.亲属 关系.师承 关系.举荐 关系.君臣 关系.敌对 关系.同僚
官职.授 官职.迁 官职.贬 官职.罢

输出严格 JSON，不要 markdown 代码块，不要任何解释文字。"""

USER_TMPL = """请从下面这些段落中抽取人物、事件、地点与人物特质。

段落（每条前面是 passage_id）：
{passages}

输出 JSON：
{{
  "persons": [
    {{"surface": "原文出现的写法", "canonical": "规范名", "aliases": ["其他写法"],
      "identity": "帝王/将帅/文士/游侠/方士/其他", "birth_raw": "原文生年表述或null",
      "death_raw": "原文卒年表述或null", "quote": "支撑该人物存在的原文片段"}}
  ],
  "events": [
    {{"name": "事件名（原文有则用原文词，没有则概括）", "event_type": "战争/政变/改革/灾荒/著作/制度/外交",
      "time_raw": "原文时间表述或null", "place_raw": "原文地点或null", "quote": "..."}}
  ],
  "places": [
    {{"name": "地名（原文写法）", "quote": "..."}}
  ],
  "claims": [
    {{"subject": "人物规范名（必须出现在 persons 里）", "predicate": "见维度表",
      "object": "关系类必填：对方规范名；其余为 null",
      "object_value": "一句话描述", "strength": 0.0,
      "quote": "支撑该判断的原文片段", "stance": "原文陈述/编者推断",
      "passage_id": "该 quote 所在的段落 id"}}
    ]
}}

如果某类没有任何内容，返回空数组。"""


# ---------------- 模型调用 ----------------

def load_env():
    env = {}
    f = ROOT / ".env"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    # 环境变量优先级高于 .env —— 便于临时试别的模型而不改文件
    for k in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL",
              "LLM_MAX_TOKENS", "LLM_TEMPERATURE", "LLM_TIMEOUT",
              "LLM_JSON_MODE", "LLM_EXTRA_HEADERS"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env


# 各家模型的输出上限不同，max_tokens 硬编码 8192 会让上限低的模型直接 400。
# 这几个参数走配置，是「换模型零改代码」的关键 —— 换模型最常见的失败不是
# 中文能力不够，而是 max_tokens / JSON 模式 / temperature 取值范围不支持。
LLM_DEFAULTS = {
    "LLM_MAX_TOKENS": 8192,
    "LLM_TEMPERATURE": 0.1,
    "LLM_TIMEOUT": 240,
    "LLM_JSON_MODE": "1",          # 1=首次尝试 response_format=json_object，不支持会自动降级
}


def llm_conf(env):
    """把 env 里的 LLM_* 解析成带类型、带默认值的配置，并做范围校验。

    校验必须在调用前做：temperature 有些模型只接受 [0,1]、有些只接受 0 或 1，
    显式报错比让网关返回含糊的 400 好排查得多。
    """
    def num(key, cast):
        raw = env.get(key)
        if raw in (None, ""):
            return LLM_DEFAULTS[key]
        try:
            return cast(raw)
        except (TypeError, ValueError):
            raise SystemExit(f"{key}={raw!r} 不是合法数值")

    max_tokens = num("LLM_MAX_TOKENS", int)
    temperature = num("LLM_TEMPERATURE", float)
    timeout = num("LLM_TIMEOUT", int)
    if max_tokens < 256:
        raise SystemExit(f"LLM_MAX_TOKENS={max_tokens} 过低（本流水线单批需 ≥2000）")
    if not (0.0 <= temperature <= 2.0):
        raise SystemExit(f"LLM_TEMPERATURE={temperature} 超出 [0,2]")
    if timeout < 30:
        raise SystemExit(f"LLM_TIMEOUT={timeout} 过短（古籍长段建议 ≥120）")
    return {
        "max_tokens": max_tokens,
        "temperature": temperature,
        "timeout": timeout,
        "json_mode": str(env.get("LLM_JSON_MODE", LLM_DEFAULTS["LLM_JSON_MODE"])).strip().lower()
                    not in ("0", "false", "no", "off"),
    }


def log_usage(usage, model):
    """把每次调用的 token 消耗追加到台账，供成本核算（进程崩溃也不丢）。"""
    p = ROOT / "logs" / "usage_ledger.csv"
    p.parent.mkdir(exist_ok=True)
    new = not p.exists()
    with p.open("a", encoding="utf-8") as f:
        if new:
            f.write("ts,model,prompt_tokens,completion_tokens,cached_tokens\n")
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')},{model},"
                f"{usage.get('prompt_tokens', 0)},{usage.get('completion_tokens', 0)},"
                f"{(usage.get('prompt_tokens_details') or {}).get('cached_tokens', 0)}\n")


def call_llm(messages, env, tries=3):
    import requests
    base = env.get("LLM_BASE_URL", "").rstrip("/")
    key = env.get("LLM_API_KEY", "")
    model = env.get("LLM_MODEL", "")
    if not (base and key and model):
        raise SystemExit("缺少 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL，请在 .env 里配置")
    conf = llm_conf(env)

    last = None
    for i in range(tries):
        try:
            payload = {"model": model, "messages": messages,
                       "temperature": conf["temperature"],
                       "max_tokens": conf["max_tokens"]}
            # JSON 模式可杜绝前后缀废话；个别网关不支持则自动降级
            if i == 0 and conf["json_mode"]:
                payload["response_format"] = {"type": "json_object"}
            r = requests.post(
                f"{base}/chat/completions",
                headers={"Authorization": f"Bearer {key}",
                         "Content-Type": "application/json"},
                json=payload,
                timeout=conf["timeout"],
            )
            if r.status_code == 200:
                data = r.json()
                if data.get("usage"):
                    log_usage(data["usage"], model)
                return data["choices"][0]["message"]["content"]
            last = f"HTTP {r.status_code}: {r.text[:200]}"
        except Exception as exc:
            last = repr(exc)
        time.sleep(2 * (i + 1))
    raise RuntimeError(f"模型调用失败：{last}")


def parse_json(text):
    """容错解析：模型偶尔会包 markdown 代码块或加前言"""
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*", "", t)
    t = re.sub(r"\s*```$", "", t)
    if not t.startswith("{"):
        i, j = t.find("{"), t.rfind("}")
        if i >= 0 and j > i:
            t = t[i:j + 1]
    return json.loads(t)


def mock_llm(passages):
    """本地假模型：故意混入一条伪造 quote，用来验证校验闸是否拦得住"""
    pid, ptext = passages[0]
    real = ptext[:30]
    rel_q = "其季父項梁" if "其季父項梁" in ptext else ptext[10:22]
    return json.dumps({
        "persons": [{
            "surface": "項籍", "canonical": "項籍", "aliases": ["項羽"],
            "identity": "将帅", "birth_raw": None, "death_raw": None,
            "quote": real,
        }, {
            "surface": "項梁", "canonical": "項梁", "aliases": [],
            "identity": "将帅", "birth_raw": None, "death_raw": None,
            "quote": rel_q,
        }],
        "events": [],
        "places": [{"name": "下相", "quote": "下相人也"}],
        "claims": [
            {"subject": "項籍", "predicate": "性格.决疑",
             "object": None,
             "object_value": "学书学剑皆不成，不肯竟学", "strength": -0.4,
             "quote": "學書不成，去，學劍，又不成",
             "stance": "原文陈述", "passage_id": pid},
            {"subject": "項籍", "predicate": "关系.亲属",
             "object": "項梁",
             "object_value": "项梁是项羽的季父", "strength": 0.9,
             "quote": rel_q,
             "stance": "原文陈述", "passage_id": pid},
            {"subject": "項籍", "predicate": "性格.刚柔",
             "object": None,
             "object_value": "这条是伪造的，原文里没有这句", "strength": 0.9,
             "quote": "項羽天生神力能举千斤鼎",     # ← 假 quote，应被丢弃
             "stance": "编者推断", "passage_id": pid},
        ],
    }, ensure_ascii=False)


# ---------------- 实体落库 ----------------

def norm_key(name):
    """实体合并键：简体、去空白。模型返回的规范名繁简不定（刘邦/劉邦），
    不归一的话同一个人会裂成两个实体。"""
    return _t2s(re.sub(r"\s+", "", name or ""))


def _md5(s):
    return hashlib.md5(s.encode("utf-8")).hexdigest()


# 自称/泛称不是名字；整句、带标点的也不是。实测模型会写出
# 「漢元年十月，沛公兵遂先諸侯至霸上」「朕」「寡人」这类别名
_BAD_ALIAS = {"朕", "孤", "寡人", "吾", "我", "上", "王", "帝", "皇帝",
              "先帝", "太后", "大王", "君王", "主公", "君", "公"}


def clean_aliases(names):
    out = []
    for a in names:
        a = (a or "").strip()
        if not a or len(a) > 8 or a in _BAD_ALIAS:
            continue
        if re.search(r"[，。、；：！？「」『』《》〈〉（）\s]", a):
            continue
        out.append(a)
    return set(out)


def upsert_person(conn, name, surface=None, aliases=None, identity=None,
                  birth_raw=None, death_raw=None):
    """注册人物，返回 person_id。已存在则合并别名，不覆盖已有字段。"""
    key = norm_key(name)
    if not key:
        return None
    pid = "per-" + key
    names = clean_aliases({key, name, surface, *(aliases or [])})
    row = conn.execute("SELECT aliases, identity, birth_raw, death_raw FROM person WHERE person_id=?",
                       (pid,)).fetchone()
    if row:
        old = set(json.loads(row[0])) if row[0] else set()
        conn.execute(
            "UPDATE person SET aliases=?, identity=COALESCE(identity,?),"
            " birth_raw=COALESCE(birth_raw,?), death_raw=COALESCE(death_raw,?) WHERE person_id=?",
            (json.dumps(sorted(old | names), ensure_ascii=False), identity,
             birth_raw, death_raw, pid))
    else:
        conn.execute(
            "INSERT INTO person(person_id, canonical_name, display_name, aliases,"
            " identity, birth_raw, death_raw) VALUES(?,?,?,?,?,?,?)",
            (pid, key, name, json.dumps(sorted(names), ensure_ascii=False),
             identity, birth_raw, death_raw))
    return pid


def upsert_place(conn, name):
    key = norm_key(name)
    if not key:
        return None
    pid = "plc-" + key
    conn.execute("INSERT OR IGNORE INTO place(place_id, name) VALUES(?,?)", (pid, key))
    return pid


def upsert_event(conn, name, event_type=None, time_raw=None, place_id=None,
                 summary=None, source_id=None):
    """注册事件，返回 event_id。

    id 必须带出处（source_id）：只按名字合并会把「日食」「蝗」这类
    反复发生的事糊成一条 —— 实测《史记》里九次日食被合成一个事件。
    同一篇内重名的仍合并，跨篇的同名视为不同次事件，更细的跨书合并留给消歧层。
    """
    key = norm_key(name)
    if not key:
        return None
    eid = "evt-" + _md5(f"{key}|{source_id or ''}")[:12]
    conn.execute(
        "INSERT INTO event(event_id, name, event_type, time_raw, place_id, summary)"
        " VALUES(?,?,?,?,?,?)"
        " ON CONFLICT(event_id) DO UPDATE SET"
        " event_type=COALESCE(event.event_type, excluded.event_type),"
        " time_raw=COALESCE(event.time_raw, excluded.time_raw),"
        " place_id=COALESCE(event.place_id, excluded.place_id)",
        (eid, key, event_type, time_raw, place_id, summary))
    return eid


def add_mention(conn, passage_id, surface, etype, eid, resolution="verified"):
    """mention 是「原文段落 ↔ 实体」的串联层，图谱点回原文靠它。"""
    if not (passage_id and surface and eid):
        return
    mid = "m-" + _md5(f"{passage_id}|{norm_key(surface)}|{eid}")[:16]
    conn.execute(
        "INSERT OR IGNORE INTO mention(mention_id, passage_id, surface,"
        " entity_type, entity_id, confidence, resolution) VALUES(?,?,?,?,?,?,?)",
        (mid, passage_id, surface, etype, eid, 0.9, resolution))


# ---------------- 校验闸 ----------------

def verify(items, passage_map, field="quote"):
    """保留 quote 能在本批段落中逐字找到的条目，其余丢弃。

    模型给的 passage_id 可能不准（它自己也会数错段落）。所以：
    先查它声称的段落，找不到就在整批里搜，搜到就把该条挂到实际所在段落。
    关键防线始终是「quote 必须逐字存在」，而不是「模型说它在哪一段」。
    """
    ok, dropped = [], []
    for it in items:
        q = (it.get(field) or "").strip()
        if not q:
            dropped.append((it, "quote 为空"))
            continue
        pid = it.get("passage_id")
        if pid in passage_map and q in passage_map[pid]:
            it["resolved_pid"] = pid
            ok.append(it)
            continue
        hit = next((k for k, v in passage_map.items() if q in v), None)
        if hit:
            it["resolved_pid"] = hit
            it["pid_corrected"] = pid
            ok.append(it)
        else:
            dropped.append((it, "quote 在原文中找不到"))
    return ok, dropped


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", help="单篇 source_id，如 史记-007")
    ap.add_argument("--book", help="按书批量")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--mock", action="store_true")
    ap.add_argument("--batch", type=int, default=6, help="每批送几段")
    ap.add_argument("--only-narrative", action="store_true",
                    help="只抽本纪/列传等叙事篇，跳过志、表（志表是典章制度与世系名单，"
                         "几乎抽不出人物关系，但占用大量 token：宋史表 36,545 段、"
                         # argparse 会对 help 做 % 格式化，裸「%）」会被当成格式符
                         # 直接抛 ValueError（unsupported format character）。
                         # help 里要写字面百分号必须写 %%。
                         "志 16,117 段，占全书 72%%）")
    ap.add_argument("--redo", action="store_true",
                    help="重抽已完成篇目（默认跳过，避免中断续跑时重复花钱）")
    args = ap.parse_args()

    if not DB.exists():
        raise SystemExit("数据库不存在，先跑 scripts/init_db.py")
    env = load_env()
    conn = sqlite3.connect(DB, timeout=60)   # 被强杀的进程可能留下 WAL 热日志，留足等锁时间
    conn.execute("PRAGMA foreign_keys=ON")

    sql = "SELECT source_id, book, chapter_title FROM source"
    params = []
    if args.source:
        sql += " WHERE source_id=?"
        params = [args.source]
    elif args.book:
        sql += " WHERE book=?"
        params = [args.book]
    sql += " ORDER BY source_id"
    sources = conn.execute(sql, params).fetchall()

    # 跳过志/表：典章制度与世系名单几乎不产出人物关系，却是段落大户
    if args.only_narrative:
        before = len(sources)
        sources = [s for s in sources
                   if not any(k in (s[2] or "") for k in ("志第", "表第", "　志", "　表"))]
        print(f"跳过志表 {before - len(sources)} 篇，剩 {len(sources)} 篇")

    # 断点续跑：已有完成记录的篇目直接跳过（要重抽加 --redo）
    if not args.redo:
        done = {r[0] for r in conn.execute(
            "SELECT DISTINCT source_id FROM extraction_run WHERE finished_at IS NOT NULL")}
        skipped = [s for s in sources if s[0] in done]
        sources = [s for s in sources if s[0] not in done]
        if skipped:
            print(f"跳过已完成 {len(skipped)} 篇（--redo 可强制重抽）")

    if args.limit:
        sources = sources[:args.limit]
    if not sources:
        raise SystemExit("没有匹配的篇目")

    print(f"待处理 {len(sources)} 篇 | 模型 {env.get('LLM_MODEL','(未配置)')} | "
          f"{'dry-run' if args.dry_run else ('mock' if args.mock else '真实调用')}\n")

    grand = {"persons": 0, "events": 0, "places": 0, "claims": 0, "dropped": 0}

    for sid, book, title in sources:
        rows = conn.execute(
            "SELECT passage_id, text FROM passage WHERE source_id=? AND is_table=0 ORDER BY seq",
            (sid,)).fetchall()
        if not rows:
            continue
        passage_map = dict(rows)

        run_id = f"{sid}-{datetime.now().strftime('%Y%m%d%H%M%S')}"
        # dry-run / mock 不能写运行记录：否则会被当成「已完成」，续跑时被跳过，
        # 造成整篇静默漏抽（实测踩过一次：15 篇被标完成但 0 产出）
        if not (args.dry_run or args.mock):
            conn.execute("INSERT INTO extraction_run(run_id,source_id,model,notes) VALUES(?,?,?,?)",
                         (run_id, sid, env.get("LLM_MODEL", "mock" if args.mock else "?"),
                          f"prompt {PROMPT_VERSION}"))

        n_p = n_e = n_l = n_c = n_drop = 0

        for i in range(0, len(rows), args.batch):
            chunk = rows[i:i + args.batch]
            pmap = dict(chunk)
            block = "\n".join(f"[{pid}] {txt}" for pid, txt in chunk)
            user = USER_TMPL.format(passages=block)

            if args.dry_run:
                print(f"--- {sid} 批次 {i//args.batch + 1} ---")
                print(user[:600], "...\n")
                continue

            data = None
            for attempt in range(2):
                try:
                    raw = mock_llm(chunk) if args.mock else call_llm(
                        [{"role": "system", "content": SYSTEM},
                         {"role": "user", "content": user}], env)
                    data = parse_json(raw)
                    break
                except Exception as exc:
                    if attempt == 1:
                        print(f"  [{sid}] 批次 {i//args.batch + 1} 失败：{str(exc)[:120]}")
                    time.sleep(3)
            if data is None:
                n_drop += len(chunk)          # 整批失败，计入丢弃防止虚报
                continue

            # 校验闸
            persons, dp = verify(data.get("persons", []), pmap)
            events, de = verify(data.get("events", []), pmap)
            places, dl = verify(data.get("places", []), pmap)
            claims, dc = verify(data.get("claims", []), pmap)

            n_p += len(persons); n_e += len(events)
            n_l += len(places); n_c += len(claims)
            n_drop += len(dp) + len(de) + len(dl) + len(dc)

            # ---- 实体落库（claim 的 subject 一律解析成 person_id，杜绝裸名）----
            n_fail_subj = 0
            for p in persons:
                rpid = upsert_person(conn, p.get("canonical") or p.get("surface"),
                                     surface=p.get("surface"), aliases=p.get("aliases"),
                                     identity=p.get("identity"),
                                     birth_raw=p.get("birth_raw"), death_raw=p.get("death_raw"))
                if rpid:
                    add_mention(conn, p.get("resolved_pid"), p.get("surface"), "person", rpid)

            for pl in places:
                rpid = upsert_place(conn, pl.get("name"))
                if rpid:
                    add_mention(conn, pl.get("resolved_pid"), pl.get("name"), "place", rpid)

            for e in events:
                epid = upsert_event(conn, e.get("name"), event_type=e.get("event_type"),
                                    time_raw=e.get("time_raw"), source_id=sid)
                if epid:
                    add_mention(conn, e.get("resolved_pid"), e.get("name"), "event", epid)

            for c in claims:
                cpid = c.get("resolved_pid") or chunk[0][0]
                subj = (c.get("subject") or "").strip()
                if not subj:
                    n_fail_subj += 1
                    continue
                spid = upsert_person(conn, subj)   # subject 不在 persons 里也兜底注册
                opid = None
                if str(c.get("predicate", "")).startswith("关系.") and c.get("object"):
                    opid = upsert_person(conn, c["object"])
                strength = c.get("strength")
                if not isinstance(strength, (int, float)):
                    strength = None
                cid = "cl-" + _md5(f"{subj}|{c.get('predicate')}|{c['quote'].strip()}")[:16]
                conn.execute(
                    "INSERT OR IGNORE INTO claim(claim_id,subject_type,subject_id,predicate,"
                    "object_type,object_id,object_value,strength,quote,passage_id,source_id,"
                    "stance,confidence,extractor) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (cid, "person", spid, c.get("predicate", ""),
                     "person", opid, c.get("object_value"), strength,
                     c["quote"].strip(), cpid, sid, c.get("stance"),
                     0.8 if c.get("stance") == "原文陈述" else 0.5,
                     f"llm:{env.get('LLM_MODEL','mock')}"))
                if spid:
                    add_mention(conn, cpid, subj, "person", spid, resolution="claim-subject")
                if spid and opid:
                    conn.execute(
                        "INSERT OR IGNORE INTO relation(relation_id,from_type,from_id,"
                        "rel_type,to_type,to_id,claim_id,weight) VALUES(?,?,?,?,?,?,?,?)",
                        ("rel-" + _md5(f"{spid}|{c['predicate']}|{opid}|{cid}")[:16],
                         "person", spid, c["predicate"], "person", opid, cid, strength))
            n_drop += n_fail_subj

        conn.execute("UPDATE extraction_run SET finished_at=datetime('now','localtime'),"
                     "passages_in=?, claims_out=?, dropped=? WHERE run_id=?",
                     (len(rows), n_c, n_drop, run_id))
        conn.commit()

        for k, v in zip(("persons", "events", "places", "claims"),
                        (n_p, n_e, n_l, n_c)):
            grand[k] += v
        grand["dropped"] += n_drop
        print(f"  {sid}《{title}》 人物{n_p} 事件{n_e} 地点{n_l} claim{n_c}"
              + (f"  🚫丢弃{n_drop}" if n_drop else ""))

    conn.close()
    print(f"\n合计：人物 {grand['persons']} 事件 {grand['events']} 地点 {grand['places']} "
          f"claim {grand['claims']} | 校验拦截 {grand['dropped']} 条")


if __name__ == "__main__":
    main()
