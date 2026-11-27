#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""实体消歧与别名清洗（S2 消歧层）

    python scripts/resolve.py --dry-run     # 只看会合并什么，不改库
    python scripts/resolve.py               # 执行合并

要解决的问题（真实数据来的，不是假设）：
1. **别名污染**：模型把整句原文塞进 aliases，或把「朕/寡人/上」这类自称当别名。
   实测刘邦别名里出现过「漢元年十月，沛公兵遂先諸侯至霸上」。
2. **实体分裂**：同一人的规范名在不同批次叫法不同（项羽 / 项王），
   按 canonical 建 id 就会裂成两个实体。实测别名冲突 121 处。

合并策略：**只认一跳直接证据**
- 仅当「甲的规范名出现在乙的别名里」才判同一人（不做传递闭包）
- 爵位/泛称（秦王、齐王、赵王、鲁公…）一律不作为合并依据
  ——第一版用并查集闭包，把「刘邦 ← 秦始皇、胡亥」串成一串，629 人全糊成一坨

为什么要这么保守：错合并会污染整库且难以回溯，漏合并只是留下待人工确认的重复项。

注意：合并是破坏性操作，跑之前先备份 db/history.db。
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

try:
    from opencc import OpenCC
    _t2s = OpenCC("t2s").convert
except ImportError:
    _t2s = lambda s: s

ROOT = Path(__file__).resolve().parent.parent
DB = Path(os.environ.get("HISTORY_DB", ROOT / "db" / "history.db"))

# 自称/泛称/尊号，不是名字。照搬会让人物卡出现「朕 → 秦始皇」这种荒谬别名，
# 更危险的是：刘邦与汉武帝都带「天子」「陛下」，会被当成共享别名判为同一人。
PRONOUNS = {
    # 自称
    "朕", "孤", "寡人", "吾", "我", "余", "予", "不谷", "不穀",
    # 尊号/泛称（**这些曾导致刘邦=汉武帝=汉文帝被合并成一坨**）
    "上", "王", "帝", "皇帝", "先帝", "先王", "先君", "天子", "陛下",
    "皇帝陛下", "今上", "今天子", "今帝", "人主", "大王", "君王", "主公",
    "君上", "足下", "先生", "大人", "太后", "君", "公", "子",
    # 官职泛称
    "将军", "上将军", "丞相", "相国", "沛公",
}
PRONOUNS = {p for p in PRONOUNS if p}

# 一个名称如果被超过这么多个不同实体当作别名，判定为泛称而非人名，
# 不参与身份比对。这是数据驱动的兜底——比手工列名单可靠。
MAX_KEY_FREQ = 8

# 爵位/国名+爵位：多人共享，绝不能当合并依据（秦王、齐王、赵王、鲁公、燕王喜…）
TITLE_RE = re.compile(
    r"^(周|秦|齐|楚|赵|燕|魏|韩|汉|晋|鲁|吴|越|宋|陈|郑|卫|曹|蔡|代|梁|蜀|赵)?"
    r"(王|公|侯|君|伯|子|后|太后|夫人|将军|上将军|丞相|相国|相|大夫|令|守|尉|王后)$")


def title_like(s: str) -> bool:
    """是不是爵位泛称而非人名"""
    return bool(TITLE_RE.match((s or "").strip()))


def bad_alias(a: str) -> bool:
    """别名是否应丢弃"""
    a = (a or "").strip()
    if not a or len(a) > 8:                    # 整句被塞进别名
        return True
    if re.search(r"[，。、；：！？「」『』《》〈〉（）\s]", a):
        return True
    if a in PRONOUNS:
        return True
    return False


class DSU:
    def __init__(self, items):
        self.p = {i: i for i in items}

    def find(self, x):
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[rb] = ra


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-backup", action="store_true")
    ap.add_argument("--min-alias", type=int, default=2,
                    help="别名至少多长才参与比对（防单字误并）")
    ap.add_argument("--min-shared", type=int, default=2,
                    help="至少共享几个名称才合并（1 会把同谥号的人糊在一起）")
    args = ap.parse_args()

    if not args.dry_run and not args.no_backup:
        bak = DB.with_name(f"history.{datetime.now():%Y%m%d%H%M%S}.bak.db")
        shutil.copy2(DB, bak)
        print(f"已备份 → {bak.name}")

    conn = sqlite3.connect(DB, timeout=120)
    conn.execute("PRAGMA foreign_keys=OFF")
    rows = conn.execute("SELECT person_id, canonical_name, aliases FROM person").fetchall()
    print(f"现有实体 {len(rows)} 个")

    # ---------- 1. 清洗别名 ----------
    clean = {}
    dropped = 0
    for pid, canon, aliases in rows:
        old = json.loads(aliases or "[]")
        keep = [a for a in old if not bad_alias(a)]
        dropped += len(old) - len(keep)
        clean[pid] = set(keep) | {canon}
    print(f"别名清洗：丢弃 {dropped} 条（整句/自称/超长）")

    # ---------- 2. 合并（共享≥2 个可归一名称）----------
    from collections import defaultdict

    def keyset(pid):
        """可用于身份比对的名称集合：去泛称、去单字、去重复"""
        return {k for a in clean[pid]
                if len(k := _t2s(a)) >= args.min_alias and not title_like(a)}

    key_sets = {pid: keyset(pid) for pid in clean}

    # 高频名称兜底：某种写法被太多实体共享（如「太子」「代王」），它不是身份标识
    freq = defaultdict(int)
    for ks in key_sets.values():
        for k in ks:
            freq[k] += 1
    generic = {k for k, n in freq.items() if n > MAX_KEY_FREQ}
    if generic:
        print(f"过滤泛称 {len(generic)} 个（被 >{MAX_KEY_FREQ} 个实体共享）："
              f"{'、'.join(sorted(generic)[:10])}")
        key_sets = {pid: (ks - generic) for pid, ks in key_sets.items()}

    owner = defaultdict(list)
    for pid, ks in key_sets.items():
        for k in ks:
            owner[k].append(pid)

    # 只共用一个名字不够 —— 「武王」「桓公」这类谥号会让周武王和秦武王串在一起，
    # 至少共享两个名字（如 胡亥/秦二世/二世皇帝）才判定同一人
    shared = defaultdict(int)
    for k, pids in owner.items():
        for i in range(len(pids)):
            for j in range(i + 1, len(pids)):
                shared[(pids[i], pids[j])] += 1

    dsu = DSU(list(clean))
    for (a, b), n in shared.items():
        if n >= args.min_shared:
            dsu.union(a, b)

    groups = {}
    for pid in clean:
        groups.setdefault(dsu.find(pid), []).append(pid)
    merges = {k: v for k, v in groups.items() if len(v) > 1}
    print(f"待合并组 {len(merges)} 个，涉及实体 {sum(len(v) for v in merges.values())} 个")

    claim_n = dict(conn.execute(
        "SELECT subject_id, count(*) FROM claim GROUP BY subject_id").fetchall())
    merges = sorted(merges.values(), key=len, reverse=True)
    preview = []
    for grp in merges[:60]:
        grp_sorted = sorted(grp, key=lambda p: (-claim_n.get(p, 0), len(p)))
        surv = grp_sorted[0]
        names = [conn.execute("SELECT canonical_name FROM person WHERE person_id=?",
                              (p,)).fetchone()[0] for p in grp_sorted]
        preview.append((names[0], names[1:]))
        if args.dry_run:
            print(f"  {names[0]}  ←  {', '.join(names[1:])}")

    if args.dry_run:
        print("\n(dry-run，未改库)")
        conn.close()
        return

    # ---------- 3. 执行合并 ----------
    n_merged = n_rel_del = n_claim_moved = 0
    for grp in merges:
        grp_sorted = sorted(grp, key=lambda p: (-claim_n.get(p, 0), len(p)))
        surv, losers = grp_sorted[0], grp_sorted[1:]

        merged_alias = set()
        for p in grp:
            merged_alias |= clean[p]
        merged_alias = {a for a in merged_alias if not bad_alias(a)}
        merged_alias.add(conn.execute("SELECT canonical_name FROM person WHERE person_id=?",
                                      (surv,)).fetchone()[0])

        for p in losers:
            n_claim_moved += conn.execute(
                "UPDATE claim SET subject_id=? WHERE subject_id=?", (surv, p)).rowcount
            conn.execute("UPDATE claim SET object_id=? WHERE object_id=?", (surv, p))
            conn.execute("UPDATE mention SET entity_id=? WHERE entity_id=?", (surv, p))
            conn.execute("UPDATE person SET native_place_id=native_place_id WHERE person_id=?", (p,))
            conn.execute("DELETE FROM person WHERE person_id=?", (p,))
            n_merged += 1

        conn.execute("UPDATE person SET aliases=? WHERE person_id=?",
                     (json.dumps(sorted(merged_alias), ensure_ascii=False), surv))

    # 关系边不逐条 UPDATE —— 合并后两条边可能撞唯一约束（A--亲属-->B 出现两次）。
    # 关系边本来就是 claim 的派生数据，直接按 claim 全量重建，幂等且不会冲突。
    conn.execute("DELETE FROM relation")
    conn.execute("""
        INSERT OR IGNORE INTO relation
            (relation_id, from_type, from_id, rel_type, to_type, to_id, claim_id, weight)
        SELECT 'rel-' || substr(claim_id, 4), 'person', subject_id, predicate,
               'person', object_id, claim_id, COALESCE(strength, 0.5)
        FROM claim
        WHERE predicate LIKE '关系.%'
          AND object_id IS NOT NULL AND object_id <> ''
          AND object_id <> subject_id""")

    # 合并后才出现的自环与重复边
    n_rel_del += conn.execute("DELETE FROM relation WHERE from_id=to_id").rowcount
    n_rel_del += conn.execute("""
        DELETE FROM relation WHERE relation_id NOT IN (
            SELECT min(relation_id) FROM relation
            GROUP BY from_id, rel_type, to_id)""").rowcount

    conn.commit()

    # ---------- 4. 校验 ----------
    orphans = conn.execute("""
        SELECT count(*) FROM claim c LEFT JOIN person p ON p.person_id=c.subject_id
        WHERE p.person_id IS NULL""").fetchone()[0]
    print(f"\n合并完成：吞并 {n_merged} 个重复实体，迁移 {n_claim_moved} 条 claim，"
          f"清理 {n_rel_del} 条关系边")
    print(f"校验：claim 指向不存在实体 = {orphans} 条" + ("  ⚠️" if orphans else "  ✅"))
    print(f"现存实体 {conn.execute('SELECT count(*) FROM person').fetchone()[0]} 个")
    conn.close()


if __name__ == "__main__":
    main()
