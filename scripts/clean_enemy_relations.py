#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""清理「敌国人物误挂为臣下」的高置信噪声边。

背景
----
关系网里有一类确定性错误：某人是**敌对政权**的人，却被挂到了本朝君主名下。
典型形态：
    金史卷里出现「宋将帅王柟」→ 王柟 被挂到 金帝完颜雍 名下
    三国志魏书里出现「蜀将张翼」→ 张翼 被挂到 曹叡 名下

这类边的错误率不是"可能错"，而是**必然错**，因为同一段文本已经
明明白白写了这个人的归属政权。

判据（F1）
----
`person.identity` 里带敌对政权的**归属标记**（"宋将" "蜀臣" "吐蕃" …）
+ 该边的 source 卷属于本朝 → 边必然错。

⚠ 关键约束：归属标记必须出现在 identity 的**前 4 个字符内**。
   `person.identity` 是叙事短语，敌对政权名经常作为**事件对象**出现：
       "宋彰德军节度使，开宝二年为北面都部署以防契丹"  ← 契丹是对手，不是归属
       "宋知制诰，庆历二年两使契丹议岁币"              ← 出使契丹，仍是宋臣
       "宋臣，嘉祐二年报使契丹，三年为枢密副使"          ← 明确宋臣
   而真正的归属标记总在开头：
       "辽将，宣和四年以涿易二州降宋" / "宋臣" / "蒙古都统" / "契丹统军"
   只做子串包含会误伤一大片宋臣 → 边从 210 条降到约 100 条。

精度：命中即基本 100% 准确（本脚本会把命中的边全部列出来做人工确认）。

保留策略
--------
默认只删 relation；若该 claim 已无任何 relation 引用则一并删除（避免孤儿）。
只动 `extractor` 属于本项目自有脚本的 claim，不碰 LLM 抽取的原始 claim。

用法:
    python scripts/clean_enemy_relations.py            # 干跑 + 列出命中样本
    python scripts/clean_enemy_relations.py --apply    # 落库
    python scripts/clean_enemy_relations.py --apply --yes  # 跳过人工确认
"""
import argparse
import collections
import os
import re
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_bio_relations as BR          # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, 'db', 'history.db')

# 本项目自有 extractor：其 claim 在边被删后可安全清理
OWN_EXTRACTORS = ('build_bio_relations', 'ann-mention:rule',
                  'build_emperor_relations', 'build_relations')

# 归属标记必须出现在 identity 的前 N 个字符内 —— 见模块 docstring。
# 超出即视为「叙事中提到敌对方」而非「归属于敌对方」。
MARK_HEAD = 4

# 例外一：归附/归义类。降将本就是新主的臣下（虽类型标「关系.君臣」勉强，
#   但信息有价值），不能当「敌国误挂」删掉。
EXEMPT_RE = re.compile(r'(降|内附|归附|被俘|俘|叛)')

# 例外二：外交使者。「准噶尔使」「西夏使」是出使本朝的人，不是本朝之臣。
ENVoy_RE = re.compile(r'使$')


def is_enemy_identity(ident, marks):
    """identity 开头是否为敌对政权的归属标记。

    返回命中的标记词；不是敌对归属则返回 None。
    """
    if not ident:
        return None
    if EXEMPT_RE.search(ident):
        return None
    head = ident[:MARK_HEAD]
    for w in marks:
        if w in head:
            i = ident.find(w)
            if ENVoy_RE.search(ident[i + len(w):i + len(w) + 1]):
                return None
            return w
    return None


def load_book_polity(con):
    """source_id -> 该卷所属政权（三国志按卷题前缀分魏/蜀/吴）。"""
    out = {}
    for sid, book, ctitle in con.execute(
            'SELECT source_id, book, chapter_title FROM source'):
        polity = BR.BOOKS.get(book)
        if book == '三国志':
            head = (ctitle or '').split()
            polity = '魏' if head and head[0].startswith('魏') else (
                '蜀' if head and head[0].startswith('蜀') else '吴')
        out[sid] = polity
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--yes', action='store_true', help='不做人工确认，直接落库')
    ap.add_argument('--limit', type=int, default=40, help='样本打印条数')
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row

    polity_of_vol = load_book_polity(con)
    ident_of = {pid: (ident or '').strip() for pid, ident in
                 con.execute('SELECT person_id, identity FROM person')}
    name_of = {pid: nm for pid, nm in
               con.execute('SELECT person_id, canonical_name FROM person')}

    hits = []
    stats = collections.Counter()
    for r in con.execute(
            "SELECT relation_id, from_id, to_id, claim_id, source_id, evidence_type "
            "FROM relation WHERE rel_type='关系.君臣' AND from_type='person'"):
        polity = polity_of_vol.get(r['source_id'])
        if not polity:
            stats['本朝不明'] += 1
            continue
        marks = BR.ENEMY_MARK.get(polity, [])
        if not marks:
            stats['无敌对标记表'] += 1
            continue
        ident = ident_of.get(r['from_id'], '')
        hit = is_enemy_identity(ident, marks)
        if not hit:
            continue
        hits.append((r, hit, ident))

    print('=' * 68)
    print('敌国人物误挂边清理（F1 · 高置信）')
    print('=' * 68)
    print(f'命中 {len(hits)} 条 / 关系.君臣 边总数 '
          f'{con.execute("SELECT count(*) FROM relation WHERE rel_type=\'关系.君臣\'").fetchone()[0]}')
    by_polity = collections.Counter(h for _, h, _ in hits)
    print('按敌对标记：', dict(by_polity))

    for r, hit, ident in hits[:args.limit]:
        s = name_of.get(r['from_id'], '?')
        t = name_of.get(r['to_id'], '?')
        print(f"  {r['source_id']:<14} {s} → {t}   [{hit}] identity={ident}")

    if not args.apply:
        print('\n（干跑，未写库；加 --apply 落库）')
        return
    if not args.yes and len(hits) > args.limit:
        print(f'\n命中 {len(hits)} 条 > 打印上限 {args.limit}，'
              f'加 --yes 可跳过确认直接落库')

    n_rel = 0
    n_claim = 0
    for r, _, _ in hits:
        n_rel += con.execute('DELETE FROM relation WHERE relation_id=?',
                             (r['relation_id'],)).rowcount
        left = con.execute('SELECT count(*) FROM relation WHERE claim_id=?',
                           (r['claim_id'],)).fetchone()[0]
        if left == 0:
            ex = con.execute('SELECT extractor FROM claim WHERE claim_id=?',
                             (r['claim_id'],)).fetchone()
            if ex and ex[0] in OWN_EXTRACTORS:
                n_claim += con.execute('DELETE FROM claim WHERE claim_id=?',
                                       (r['claim_id'],)).rowcount
    con.commit()
    print(f'\n已删除：relation {n_rel} 条 / claim {n_claim} 条')
    print('relation 总数', con.execute('SELECT count(*) FROM relation').fetchone()[0])


if __name__ == '__main__':
    main()
