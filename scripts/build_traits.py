"""人物六轴画像 / 三观标签 / 情境画像 / 矛盾归因 —— 聚合层。

分层
----
```
claim (性格.* / 三观.*)          7,526 条
   ↓ trait_axes.score_claim()    规则判轴 + 极性
trait_claim                      claim 级判定缓存（method: rule / llm / pending）
   ↓ 按 stance + confidence 加权聚合
person_trait                     六轴得分（每人每轴一行）
person_value                     三观标签计数（每人每标签一行）
person_trait_situation           情境画像（每人 每轴 每事由 一行）
person_trait_conflict            矛盾归因（情境差异 / 史料对立 两类）
```

设计要点
--------
1. **不信任 claim.strength**：那是抽取时拍的，方向不自洽（「刚狠」被判 −0.8）。
   一律从 object_value 的用词重判，见 `trait_axes.py` 模块注释。
2. **判不出就不给分**：`score IS NULL` 且 `method='pending'`，等 LLM 补标。
   这是项目「宁可漏不可错」原则在画像层的落地 —— 空着比编出来强。
3. **矛盾分两类**（用户的领域判断）：
   - `情境差异`：同一轴在不同事由（军事/刑狱/用人…）上方向相反 →
     这不是史料打架，是**人物面对不同事情表现不同**，属正常且高信息量。
   - `史料对立`：同一事由、不同 stance（时人评价 vs 后世评价）方向相反 →
     这才是真矛盾，需并列展示并标明立场。
4. **数据可换**：`trait_claim` 是缓存层，LLM 补标只改这一张表，
   重跑本脚本即刷新全部下游，前端零改动。

用法
----
    ./.venv/Scripts/python.exe scripts/build_traits.py            # 干跑，只报数
    ./.venv/Scripts/python.exe scripts/build_traits.py --apply    # 落库
    ./.venv/Scripts/python.exe scripts/build_traits.py --apply --rebuild   # 清空重建
    ./.venv/Scripts/python.exe scripts/build_traits.py --show 5   # 看样例
"""

import argparse
import collections
import json
import os
import sqlite3
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import trait_axes as T

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, 'db', 'history.db')

# stance 权重：原文陈述最硬，编者推断/语境推定要压权。
# 这套权重决定「同一人物多源记载」如何合成一个分数，改动需在此处集中调。
STANCE_W = {
    '原文陈述': 1.0,
    '文引证': 0.9,
    '注文引证': 0.8,
    '编者推断': 0.6,
    '语境推定': 0.5,
}
DEFAULT_STANCE_W = 0.7

# 判定来源权重。规则 = 命中了词表里的具体词（可复现、可审计）；
# LLM = 靠语境理解给出（抽检 14 条有 2 条方向可争议，约 85% 可信）。
# mixed 表示同一 (人, 轴) 下两种来源都有，取中间值。
# 这一层不是「惩罚 LLM」，而是让画像卡上的可信度数字诚实反映证据硬度。
METHOD_W = {
    'rule': 1.0,
    'llm': 0.85,
    'mixed': 0.92,
}

# 情境差异 / 史料对立 的判定门槛
SIT_MIN_ABS = 0.4      # 该事由内平均分绝对值须达此值，才算「表现出倾向」
CONFLICT_MIN_CLAIMS = 2  # 一个事由内至少几条 claim 才算能比较

DDL = {
    'trait_claim': """
        CREATE TABLE IF NOT EXISTS trait_claim (
            claim_id   TEXT PRIMARY KEY,
            person_id  TEXT,
            predicate  TEXT,
            axis       TEXT,
            score      REAL,
            method     TEXT,        -- rule / llm / pending
            hits       TEXT,        -- JSON: [[词, 极性, 是否否定翻转], ...]
            situation  TEXT,
            updated_at TEXT
        )""",
    'person_trait': """
        CREATE TABLE IF NOT EXISTS person_trait (
            person_id   TEXT NOT NULL,
            axis        TEXT NOT NULL,
            score       REAL,
            n_claim     INTEGER,
            n_pos       INTEGER,
            n_neg       INTEGER,
            n_quote     INTEGER,
            n_context   INTEGER,
            n_situation INTEGER,
            confidence  REAL,
            method      TEXT,       -- rule / llm / mixed
            updated_at  TEXT,
            PRIMARY KEY (person_id, axis)
        )""",
    'person_value': """
        CREATE TABLE IF NOT EXISTS person_value (
            person_id  TEXT NOT NULL,
            axis       TEXT NOT NULL,
            label      TEXT NOT NULL,
            n_claim    INTEGER,
            n_quote    INTEGER,
            method     TEXT,
            updated_at TEXT,
            PRIMARY KEY (person_id, axis, label)
        )""",
    'person_trait_situation': """
        CREATE TABLE IF NOT EXISTS person_trait_situation (
            person_id  TEXT NOT NULL,
            axis       TEXT NOT NULL,
            situation  TEXT NOT NULL,
            score      REAL,
            n_claim    INTEGER,
            n_pos      INTEGER,
            n_neg      INTEGER,
            updated_at TEXT,
            PRIMARY KEY (person_id, axis, situation)
        )""",
    'person_trait_conflict': """
        CREATE TABLE IF NOT EXISTS person_trait_conflict (
            conflict_id   TEXT PRIMARY KEY,
            person_id     TEXT NOT NULL,
            axis          TEXT NOT NULL,
            conflict_type TEXT NOT NULL,   -- 情境差异 / 史料对立
            situation     TEXT,
            detail        TEXT,
            claim_ids     TEXT,            -- JSON 数组，可点回原文
            n_claim       INTEGER,
            updated_at    TEXT
        )""",
}
INDEXES = [
    "CREATE INDEX IF NOT EXISTS ix_trait_claim_pid ON trait_claim(person_id)",
    "CREATE INDEX IF NOT EXISTS ix_person_trait_pid ON person_trait(person_id)",
    "CREATE INDEX IF NOT EXISTS ix_person_value_pid ON person_value(person_id)",
    "CREATE INDEX IF NOT EXISTS ix_pts_pid ON person_trait_situation(person_id)",
    "CREATE INDEX IF NOT EXISTS ix_ptc_pid ON person_trait_conflict(person_id)",
]


def ensure_schema(con):
    for ddl in DDL.values():
        con.execute(ddl)
    for ix in INDEXES:
        con.execute(ix)


def load_claims(con):
    """取全部性格/三观 claim（只取人物作主语的）。"""
    return con.execute("""
        SELECT claim_id, subject_id AS person_id, predicate, object_value,
               quote, stance, confidence, source_id
        FROM claim
        WHERE subject_type = 'person'
          AND (predicate LIKE '性格.%' OR predicate LIKE '三观.%')
    """).fetchall()


def classify_rule(claims):
    """规则判定：写 claim 级结果。返回 (有分, 待LLM, 三观标签数)。"""
    rows = []
    now = datetime.now().isoformat(timespec='seconds')
    n_scored = n_pending = n_triad = 0
    for r in claims:
        pred = r['predicate'] or ''
        text = r['object_value'] or ''
        if pred.startswith('三观.'):
            ax = T.axis_of(pred)
            labels = T.triad_labels(ax, text) if ax in T.TRIAD_AXES else []
            if labels:
                n_triad += 1
                rows.append((r['claim_id'], r['person_id'], pred, ax, None,
                             'rule', json.dumps(labels, ensure_ascii=False),
                             T.situation_of(text, r['quote']), now))
            else:
                n_pending += 1
                rows.append((r['claim_id'], r['person_id'], pred, ax, None,
                             'pending', None,
                             T.situation_of(text, r['quote']), now))
            continue

        ax, sc, hits, src = T.score_claim(pred, text)
        sit = T.situation_of(text, r['quote'])
        if sc is None:
            n_pending += 1
            rows.append((r['claim_id'], r['person_id'], pred, ax, None,
                         'pending', json.dumps(hits, ensure_ascii=False) if hits else None,
                         sit, now))
        else:
            n_scored += 1
            rows.append((r['claim_id'], r['person_id'], pred, ax, sc,
                         'rule', json.dumps(hits, ensure_ascii=False),
                         sit, now))
    return rows, n_scored, n_pending, n_triad


def write_trait_claims(con, rows):
    """写 claim 级判定 —— upsert 必须带 WHERE，否则会把 LLM 补标清掉。

    这里的语义：
      规则判出（excluded.method='rule'）→ 无条件覆盖。规则是幂等可复现的，
          且比 LLM 可靠，规则能判就以规则为准。
      规则判不出（excluded.method='pending'）→ 只在原记录不是 'llm' 时才写。
          否则「跑完 trait_llm.py 补判 → 重跑 build_traits.py」会把 3,568 条
          LLM 判定全部盖回 pending，画像人数原地不动（实测踩过：补判后重建
          仍是 1,025 人、待判仍是 4,941 条，看上去像补判没生效）。
    """
    con.executemany("""
        INSERT INTO trait_claim
            (claim_id, person_id, predicate, axis, score, method, hits, situation, updated_at)
        VALUES (?,?,?,?,?,?,?,?,?)
        ON CONFLICT(claim_id) DO UPDATE SET
            person_id=excluded.person_id, predicate=excluded.predicate,
            axis=excluded.axis, score=excluded.score, method=excluded.method,
            hits=excluded.hits, situation=excluded.situation,
            updated_at=excluded.updated_at
        WHERE excluded.method = 'rule' OR trait_claim.method != 'llm'
    """, rows)


def aggregate(con):
    """从 trait_claim 聚合到 person_trait / person_value / 情境 / 矛盾。"""
    meta = {r[0]: r for r in con.execute(
        "SELECT claim_id, stance, confidence, source_id FROM claim")}
    bid = {}   # claim_id -> 出处，便于前端点回原文
    for r in con.execute("SELECT claim_id, source_id FROM claim"):
        bid[r[0]] = r[1]

    # ── 六轴：加权平均 ─────────────────────────────────────────────
    acc = collections.defaultdict(lambda: {'w': 0.0, 'ws': 0.0, 'n': 0, 'pos': 0, 'neg': 0,
                                          'q': 0, 'c': 0, 'sit': set(), 'methods': set()})
    sit_acc = collections.defaultdict(lambda: {'w': 0.0, 'ws': 0.0, 'n': 0, 'pos': 0, 'neg': 0,
                                              'claims': []})
    for r in con.execute("""SELECT claim_id, person_id, axis, score, method, situation
                            FROM trait_claim
                            WHERE score IS NOT NULL AND axis NOT IN (?,?,?)""",
                         T.TRIAD_AXES):
        stance = (meta.get(r['claim_id'])[1] if meta.get(r['claim_id']) else None) or ''
        conf = (meta.get(r['claim_id'])[2] if meta.get(r['claim_id']) else None)
        # 判定来源也进权重：规则判出的是词表可复现的命中（实测约 95% 可信），
        # LLM 判出的靠语境理解（抽检约 85% 可信）。两者混算会让「靠 LLM 猜出来
        # 的画像」和「有词面依据的画像」显示成同等可信 —— 违背本项目
        # 「证据强度必须显式区分」的原则。
        w = (STANCE_W.get(stance, DEFAULT_STANCE_W)
             * (conf if conf else 1.0)
             * METHOD_W.get(r['method'], 1.0))

        k = (r['person_id'], r['axis'])
        a = acc[k]
        a['w'] += w
        a['ws'] += w * r['score']
        a['n'] += 1
        a['pos'] += 1 if r['score'] > 0 else 0
        a['neg'] += 1 if r['score'] < 0 else 0
        a['q'] += 1 if (stance and stance != '语境推定') else 0
        a['c'] += 1 if stance == '语境推定' else 0
        a['sit'].add(r['situation'] or '其他')
        a['methods'].add(r['method'])

        sk = (r['person_id'], r['axis'], r['situation'] or '其他')
        b = sit_acc[sk]
        b['w'] += w
        b['ws'] += w * r['score']
        b['n'] += 1
        b['pos'] += 1 if r['score'] > 0 else 0
        b['neg'] += 1 if r['score'] < 0 else 0
        b['claims'].append((r['claim_id'], r['score']))

    now = datetime.now().isoformat(timespec='seconds')

    # 每个 (人, 轴) 的 claim 总数与已判出数 —— 用于算「覆盖率」。
    # 这一步是必要的：实测发现未命中的 claim 里反向证据占比很高
    # （刘邦宽容 15 条 claim，判出的 15 条全正向、未命中的 15 条里 4 条是
    # 「轻慢士人」「素慢无礼」这类反向证据），纯按条数算 confidence 会把
    # 「只看到一半证据」的画像报成高可信。故 confidence 必须乘覆盖率。
    cover = collections.defaultdict(lambda: [0, 0])   # (pid,axis) -> [已判出, 总数]
    for r in con.execute("""SELECT person_id, axis, score FROM trait_claim
                            WHERE axis NOT IN (?,?,?)""", T.TRIAD_AXES):
        k = (r['person_id'], r['axis'])
        cover[k][1] += 1
        if r['score'] is not None:
            cover[k][0] += 1

    trait_rows = []
    for (pid, axis), a in acc.items():
        score = a['ws'] / a['w'] if a['w'] else None
        scored, total = cover.get((pid, axis), [a['n'], a['n']])
        cover_rate = scored / total if total else 0.0
        # 聚合可信度 = 条数充分度（3 条封顶）× 平均 stance 权重 × 证据覆盖率
        conf = min(1.0, a['n'] / 3.0) * (a['w'] / a['n']) * cover_rate
        method = 'rule' if a['methods'] == {'rule'} else (
            'llm' if a['methods'] == {'llm'} else 'mixed')
        trait_rows.append((pid, axis, round(score, 3), a['n'], a['pos'], a['neg'],
                           a['q'], a['c'], len(a['sit']), round(conf, 3), method, now))

    sit_rows = []
    for (pid, axis, sit), b in sit_acc.items():
        s = b['ws'] / b['w'] if b['w'] else None
        sit_rows.append((pid, axis, sit, round(s, 3) if s is not None else None,
                         b['n'], b['pos'], b['neg'], now))

    # ── 三观标签 ───────────────────────────────────────────────────
    val_acc = collections.defaultdict(lambda: {'n': 0, 'q': 0})
    for r in con.execute("""SELECT claim_id, person_id, axis, hits FROM trait_claim
                            WHERE axis IN (?,?,?) AND hits IS NOT NULL""", T.TRIAD_AXES):
        stance = (meta.get(r['claim_id'])[1] if meta.get(r['claim_id']) else None) or ''
        # hits 的约定是 JSON 数组，但历史上存在裸字符串（trait_llm 首版写错）。
        # 这里容错而不是让它崩：一条脏数据不该阻断整张画像表的重建。
        try:
            labels = json.loads(r['hits'])
            if not isinstance(labels, list):
                labels = [str(labels)]
        except (TypeError, ValueError):
            labels = [r['hits']]
        for lb in labels:
            if not lb:
                continue
            v = val_acc[(r['person_id'], r['axis'], lb)]
            v['n'] += 1
            v['q'] += 1 if stance and stance != '语境推定' else 0
    val_rows = [(pid, ax, lb, v['n'], v['q'], 'rule', now)
                for (pid, ax, lb), v in val_acc.items()]

    # ── 矛盾归因（两类）────────────────────────────────────────────
    conflicts = []
    # ① 情境差异：同一轴，不同事由的均分方向相反
    by_pa = collections.defaultdict(dict)
    for (pid, axis, sit), b in sit_acc.items():
        if b['n'] < CONFLICT_MIN_CLAIMS:
            continue
        s = b['ws'] / b['w'] if b['w'] else 0.0
        if abs(s) >= SIT_MIN_ABS:
            by_pa[(pid, axis)][sit] = (s, b)
    for (pid, axis), sits in by_pa.items():
        pos = {k: v for k, v in sits.items() if v[0] > 0}
        neg = {k: v for k, v in sits.items() if v[0] < 0}
        if pos and neg:
            detail = ' / '.join(
                f'{k} {v[0]:+.2f}（{v[1]["n"]}条）' for k, v in
                sorted(sits.items(), key=lambda x: -abs(x[1][0])))
            ids = []
            for _, (_, b) in sits.items():
                ids.extend(c for c, _ in b['claims'])
            conflicts.append(('情境差异', pid, axis, '、'.join(sorted(sits)),
                              detail, ids))
    # ② 史料对立：同一人物同一轴，**不同史书**给出的方向相反。
    #    这是项目「多源并列、不做唯一真相」设计的落地 —— 分组维度必须是
    #    「哪本书说的」，而不是「谁的立场」（立场是同书内部的次级标签）。
    #    门槛：至少 2 本书、合计 ≥3 条、两侧均分都够显著。
    book_acc = collections.defaultdict(lambda: {'w': 0.0, 'ws': 0.0, 'n': 0, 'claims': []})
    for r in con.execute("""SELECT claim_id, person_id, axis, score
                            FROM trait_claim
                            WHERE score IS NOT NULL AND axis NOT IN (?,?,?)""",
                         T.TRIAD_AXES):
        sid = bid.get(r['claim_id']) or ''
        book = sid.split('-')[0] if '-' in sid else (sid or '未知')
        k = (r['person_id'], r['axis'], book)
        a = book_acc[k]
        a['w'] += 1.0
        a['ws'] += r['score']
        a['n'] += 1
        a['claims'].append((r['claim_id'], r['score']))

    by_pab = collections.defaultdict(dict)
    for (pid, axis, book), a in book_acc.items():
        by_pab[(pid, axis)][book] = (a['ws'] / a['w'], a)
    for (pid, axis), books in by_pab.items():
        if len(books) < 2:
            continue
        total_n = sum(v[1]['n'] for v in books.values())
        if total_n < 3:
            continue
        pos = {b: v[0] for b, v in books.items() if v[0] >= SIT_MIN_ABS}
        neg = {b: v[0] for b, v in books.items() if v[0] <= -SIT_MIN_ABS}
        if pos and neg:
            detail = ' / '.join(f'{b} {v[0]:+.2f}（{v[1]["n"]}条）'
                                for b, v in sorted(books.items(),
                                                   key=lambda x: -x[1][1]['n']))
            ids = []
            for _, (_, a) in books.items():
                ids.extend(c for c, _ in a['claims'])
            conflicts.append(('史料对立', pid, axis, '、'.join(pos.keys() | neg.keys()),
                              detail, ids))

    cf_rows = []
    for i, (ctype, pid, axis, sit, detail, ids) in enumerate(conflicts):
        cid = 'tc-' + str(abs(hash((ctype, pid, axis, sit))) % (10 ** 16))
        cf_rows.append((cid, pid, axis, ctype, sit, detail,
                        json.dumps(ids, ensure_ascii=False), len(ids), now))
    return trait_rows, val_rows, sit_rows, cf_rows


def apply_all(con, trait_rows, val_rows, sit_rows, cf_rows):
    con.execute("DELETE FROM person_trait")
    con.execute("DELETE FROM person_value")
    con.execute("DELETE FROM person_trait_situation")
    con.execute("DELETE FROM person_trait_conflict")
    con.executemany("""INSERT INTO person_trait
        (person_id, axis, score, n_claim, n_pos, n_neg, n_quote, n_context,
         n_situation, confidence, method, updated_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""", trait_rows)
    con.executemany("""INSERT INTO person_value
        (person_id, axis, label, n_claim, n_quote, method, updated_at)
        VALUES (?,?,?,?,?,?,?)""", val_rows)
    con.executemany("""INSERT INTO person_trait_situation
        (person_id, axis, situation, score, n_claim, n_pos, n_neg, updated_at)
        VALUES (?,?,?,?,?,?,?,?)""", sit_rows)
    con.executemany("""INSERT INTO person_trait_conflict
        (conflict_id, person_id, axis, conflict_type, situation, detail,
         claim_ids, n_claim, updated_at)
        VALUES (?,?,?,?,?,?,?,?,?)""", cf_rows)
    con.commit()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--apply', action='store_true', help='落库（默认干跑只报数）')
    ap.add_argument('--rebuild', action='store_true', help='先删表重建（慎用，会清缓存）')
    ap.add_argument('--show', type=int, default=0, help='展示几个人物的画像')
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    ensure_schema(con)

    if args.rebuild and args.apply:
        con.execute("DELETE FROM trait_claim")

    claims = load_claims(con)
    rows, n_scored, n_pending, n_triad = classify_rule(claims)
    total = len(claims)
    print(f'性格/三观 claim {total:,} 条')
    print(f'  规则判出极性   {n_scored:>6,}（{n_scored*100/max(total,1):.1f}%）')
    print(f'  三观命中标签   {n_triad:>6,}（{n_triad*100/max(total,1):.1f}%）')
    # 上面三项是「本轮规则重算」的结果，不等于库里实际状态 —— 规则判不出的条目
    # 可能已被 trait_llm.py 补标过。直接把二者混着看会误判成「补标没生效」。
    # 所以下面单列一次真实 method 分布。
    real = dict(con.execute(
        "SELECT method, count(*) FROM trait_claim GROUP BY method").fetchall())
    print(f'  规则未判出     {n_pending:>6,}  其中已由 LLM 补标 '
          f'{real.get("llm", 0):,} / 仍待判 {real.get("pending", 0):,}')

    if not args.apply:
        print('\n（干跑：未写库。加 --apply 落库）')
        return

    write_trait_claims(con, rows)
    con.commit()
    trait_rows, val_rows, sit_rows, cf_rows = aggregate(con)
    apply_all(con, trait_rows, val_rows, sit_rows, cf_rows)

    n_person = len({r[0] for r in trait_rows})
    print(f'\n已落库：')
    print(f'  trait_claim            {len(rows):>6,}')
    print(f'  person_trait           {len(trait_rows):>6,} 行 / {n_person:,} 人')
    print(f'  person_value           {len(val_rows):>6,} 行')
    print(f'  person_trait_situation {len(sit_rows):>6,} 行')
    print(f'  person_trait_conflict  {len(cf_rows):>6,} 行'
          f'（情境差异 {sum(1 for r in cf_rows if r[3]=="情境差异")}'
          f' / 史料对立 {sum(1 for r in cf_rows if r[3]=="史料对立")}）')

    if args.show:
        print('\n' + '=' * 62)
        for r in con.execute("""SELECT p.canonical_name, t.axis, t.score, t.n_claim,
                                       t.n_situation, t.confidence
                                FROM person_trait t JOIN person p ON p.person_id=t.person_id
                                ORDER BY t.n_claim DESC LIMIT ?""", (args.show * 6,)):
            print(f"  {r['canonical_name']:<12} {r['axis']:<4} "
                  f"{r['score']:+.2f}  {r['n_claim']}条/{r['n_situation']}情境 "
                  f"conf={r['confidence']}")
    con.close()


if __name__ == '__main__':
    main()
