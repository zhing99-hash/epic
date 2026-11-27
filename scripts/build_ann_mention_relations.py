#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""本纪 mention 级「帝王—臣下」补边器。

背景（2026-11-20 全库扫查）：
  库内 32,611 人中 20,922 人无任何关系边，其中 **16,685 人（79.7%）的提及来自本纪**
  且只被提及 1–2 次 —— 他们从未成为任何 claim 的主语，因此
  `build_emperor_relations.py`（候选源 = claim）永远看不见他们。
  这就是「唐之后的人物没有关系」的真正来源：不是没抽到人，是抽到了人却没建边。

本脚本把候选源从 claim 扩展到 **「段内人名 + 授官动词邻近」**：
  * 人名识别 / 分词碎片消解 / 授官邻近判定  -> 复用 build_bio_relations.py
  * 段→帝王定位                        -> _imperial_map.json（卷→帝王）+ VOL_SPLIT 换帝点
  * 专为本纪新增的过滤：别名地名、别名官职、身份归属他政权、政权名本身

为什么本纪比列传更可靠：
  * 本纪**一卷一帝**（卷→帝王映射 305 卷 100% 正确），不需要靠年号推断在位者；
  * 本纪段落短（明史多 9–20 字），人名少而准，分词碎片消歧的基数小。

用法：
    python scripts/build_ann_mention_relations.py                 # 干跑
    python scripts/build_ann_mention_relations.py --show 40       # 抽样人工核对
    python scripts/build_ann_mention_relations.py --apply         # 写库
"""
import argparse
import collections
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import build_bio_relations as B          # noqa: E402
import build_emperor_relations as ER     # noqa: E402
import build_relations as BR             # noqa: E402
import extract as ex                     # noqa: E402

DB = ex.DB
ROOT = Path(__file__).parent.parent
MAP = json.loads((ROOT / 'scripts' / '_imperial_map.json').read_text(encoding='utf-8'))

# 书 -> 朝代 id（用于 dynasty_id 落库与「敌国标记」判定）
BOOK_DYNASTY = {
    '宋史': 'song', '辽史': 'liao', '金史': 'jurchen', '元史': 'yuan',
    '明史': 'ming', '清史稿': 'qing', '旧唐书': 'tang', '新唐书': 'tang',
    '晋书': 'jin', '隋书': 'sui', '魏书': 'northern-southern', '宋书': 'northern-southern',
    '北史': 'northern-southern', '南史': 'northern-southern', '梁书': 'northern-southern',
    '南齐书': 'northern-southern', '北齐书': 'northern-southern', '周书': 'northern-southern',
    '陈书': 'northern-southern', '三国志': 'three-kingdoms', '汉书': 'han',
    '后汉书': 'han', '新五代史': 'five-dynasties', '旧五代史': 'five-dynasties',
    '史记': 'pre-qin',
}

# 「敌国标记」：identity 里出现这些词 -> 该人属他政权，不能挂本朝帝王。
# 只列**明确对立**的政权/势力，保守优先（宁可漏不可错）。
# key = 本朝 dynasty_id；value = 视为「他政权」的标记词。
ENEMY_MARK = {
    'song':      ['辽将', '辽臣', '辽主', '金将', '金臣', '金主', '西夏', '蒙古', '女真', '契丹'],
    'liao':      ['宋将', '宋臣', '宋主', '金将', '金臣', '西夏'],
    'jurchen':   ['宋将', '宋臣', '宋主', '辽将', '辽臣', '西夏', '蒙古'],
    'yuan':      ['宋将', '宋臣', '金将', '金臣', '辽将', '西夏'],
    'ming':      ['北元', '蒙古', '鞑靼', '瓦剌', '女真', '兀良哈'],
    'qing':     ['明将', '明臣', '明主', '蒙古', '准噶尔'],
    'tang':      ['吐蕃', '突骑施', '契丹', '渤海'],
    'jin':       [],
    'sui':       ['突厥', '吐谷浑'],
    'han':       ['匈奴', '西域'],
    'three-kingdoms': ['魏将', '魏臣', '蜀将', '蜀臣', '吴将', '吴臣'],
    'northern-southern': ['魏将', '魏臣', '东魏', '西魏', '北齐', '北周', '南齐', '南梁'],
    'pre-qin':   ['秦将', '秦臣'],
    'five-dynasties': [],
}

# 政权名本身（不是人）：魏/蜀/吴/晋/宋/齐/梁/陈/隋/唐/汉/秦/元/明/清/金/辽 …
POLITY_NAME = set('''魏 蜀 吴 晋 宋 齐 梁 陈 隋 唐 汉 秦 元 明 清 金 辽 夏 商 周 燕 赵 韩
楚 秦晋 新罗 高丽 渤海 吐蕃 回鹘 突厥 契丹 女真 蒙古 西夏 大理 越南 倭 日本
燕京 河东 河北 河南 江南 淮南 漢 晉 齊 陳 隋 唐 漢 秦 遼 金 夏'''.split())

# 敌国将领句式：段内出现「X遣其将Y」「大X遣Y」-> 主体属他政权
RE_ENEMY_ARMY = re.compile(r'(?:大[宋辽金元明清唐晋魏蜀吴]|北虏|南蛮|西戎|东夷|契丹|女真|蒙古)'
                            r'[遣發发来]*[遣使将帅兵]')

# 「他国遣使」局部窗口：「宋韓侂胄遣左司郎中王柟」—— 王柟是宋臣，不是金臣。
# 形态：<他国名> + ≤6 字 + 遣/使/發/来 + 主体名
# ⚠ 中间段必须**非贪婪**：贪婪会一路吃到后面的「來」字，导致匹配终点越过主体名。
RE_OTHER_SEND = re.compile(
    r'(?:大)?(宋|辽|金|元|西夏|吐蕃|蒙古|契丹|女真|唐|晋|汉|魏|蜀|吴|北虏|南蛮|'
    r'西戎|东夷|高丽|新罗|渤海|女直|党项|回鹘)[^，。；、]{0,4}?(?:遣|使|發|发)')

# 称谓切碎：「左庶子韋安石」里的「子韋」=「庶子」+「韋」，人名被切碎。
# 判据：名字首字是称谓字，且**前一个字**是称谓修饰字。
TITLE_HEAD = set('子君卿父公侯甫氏')          # 作为人名首字时几乎都是被切碎
TITLE_MOD = set('庶嫡皇帝天长次嗣太少诸从故门舍群眾卿大世先幼后内中外新舊')
# 「改元延熹」—— 年号被切成两半
RE_CHANGE_ERA = re.compile(r'改元([^，。；、]{2,4})')
# 「元徽五年」「升明元年」—— 从「X年/X元」模式自动抽出年号词，
# 免去维护年号表（era_map 缺 17 本书）。末尾的年序数字要去掉。
RE_YEAR_MARK = re.compile(r'([\u4e00-\u9fff]{2,5})[年紀纪]')
CN_DIGITS = set('一二三四五六七八九十百千零〇元兩两廿卅')
# 人名里含「之」几乎不可能（「妻子之饥寒」切出「子之」）
RE_ZHI = re.compile(r'之')
# 以「子」开头的 2 字名（子将/子之/子曰）多半是切碎；真名「子婴」等只 1 个，弃之
LEAD_ZI = set('子')
# 泛称/机构：不是具体的人
GENERIC_WORD = set('''有司 宰臣 臣工 群臣 百官 廷臣 公卿 朝廷 官府 諸司 諸臣
南單于 北單于 单于 單于 昆邪 休屠 御史 丞相 尚书 侍郎 中书 门下 枢密
都督 将军 太尉 司徒 司空 大夫 郎官 令史 书佐 府吏 从事 掾属 掾 令 史
朝廷 政府 天下 邦国 郡县 百姓 人民 士民 生灵 天光 聖憲 玄機 玄覽'''.split())
# 外藩首领：羁縻关系不是「臣下」
OUTER_CHIEF = re.compile(r'(單于|单于|可汗|乞力牙|俟斤|大石素|藥葛羅)')
# 妃嫔称谓：不是「臣下」
CONCUBINE = re.compile(r'(美人|才人|贵人|昭仪|昭容|婕妤|修媛|充仪|充容|嬪|妃|嬪|昭儀|貴人|才人)')
# 主体名后紧跟官职 -> 该名字被明确当作「某人任某官」使用 -> 高置信
CONF_OFFICE_AFTER = re.compile(
    r'^(?:郎|史|军|帅|臣|宰|令|兵|将|尉|丞|监|使|长|官|司|院|部|寺|府|牧|录事|参议|'
    r'將|帥|總督|巡撫|侍郎|尚書|尚書令|侍中|給事中|舍人|祭酒|博士|助教|學士|'
    r'通判|推官|縣令|知縣|郡守|太守|刺史|長史|司馬|從事|主簿|縣丞|總管|都統|'
    r'節度使|觀察使|轉運使|經略使|宣撫使|安撫使|招討使|巡按|布政使|按察使|'
    r'學政|提學|教授|教諭|著作|修撰|編修|侍讀|侍講|留守|元帥|將軍|都督|監軍|'
    r'參軍|書記|都監|副使|同知|府尹|知府|中官|內官|宦官|女官|禁軍|騎都尉|'
    r'散騎常侍|中郎將|牙門|校尉|裨將|偏將|冠軍將軍|折衝|太常|光祿|鴻臚|衛尉|'
    r'大司農|大司寇|宗正|殿中|太僕|少府|將作|符寶|起居|舍人|通判|縣丞)')

# 人名里含中文数字 -> 多半是数量词碎片（「進馬五百匹」切出「馬五」）
RE_CN_NUM = re.compile(r'[一二三四五六七八九十百千万零〇两]')
# 数字可出现在人名里的罕见字（排行/排行号之外的用法），保留白名单
NUM_NAME_OK = set('一二三五六七' + '')   # 保留空集，实测人名含数字极少

# ── 第 8 轮迭代新增（2026-11-20，修 20% 抽样噪声）──────────────────
# 抽样 30 条发现三类噪声：
#   ① 帝后/宗女被当「臣下」：「賜雪雪的斤公主鈔千錠」「冊命皇后雍吉剌氏」
#      —— 帝后是**配偶**关系，不是君臣关系；应走「关系.亲属」，不应进本边。
#   ② 名字被截断：「完者」实为「完者帖木兒」、「王宗」实为「王宗暉」——
#      库内 canonical_name 本身存了这个碎片，词典命中后被误当成人。
#   ③ 敌对/叛军身份：「王璠（黄巢部将）」挂到唐敬宗名下（年代/阵营双错）。
# 这三条规则实现在 build_bio_relations.py（两个脚本共用，避免规则漂移）：
#   B.is_imperial_woman() / B.is_rebel() / B.has_longer_person()


def load_ident_map(con):
    """person_id -> (identity, 消歧限定语)。"""
    return B.load_qual_map(con)




def build_extra_filters(con):
    """构造三个数据驱动的附加黑名单。

    1) 别名地名 —— 库内 person 的 **aliases** 里混着地名（「河南」是某河南尹的别名、
       「东丹」是「东丹王」的别名），命中即误判。
    2) 别名官职 —— aliases 里混着官职名（「於越」是北院官的别称、「柱国」「大夫」）。
    3) 身份污染 —— identity 是一句叙事短语（长度 > 8）而不是身份类别。

    **最重要的发现（2026-11-20）**：库内 aliases 污染极重 ——
    抽取时把「官职+名」「地名+名」「部族+名」整串塞进了 aliases
    （「興國」「文安」「柱國」「吐渾」「子韋」**在库里根本没有对应的规范名**，
    只能作为某个人的别名匹配到）。因此建边时**只信 canonical_name**，
    别名一律降级为「不可作主体」。
    """
    place_names = set()
    for r in con.execute('SELECT name, name_modern FROM place'):
        for n in (r[0], r[1]):
            if n:
                place_names.add(B.t2s(n))
    alias_place = set()
    alias_office = set()
    dirty_ident = set()
    for r in con.execute('SELECT person_id, canonical_name, aliases, identity FROM person'):
        pid, canon, al, ident = r
        try:
            alist = json.loads(al or '[]')
        except Exception:
            alist = []
        for a in alist:
            a = B.t2s((a or '').strip())
            if not a or len(a) < 2:
                continue
            if a in place_names:
                alias_place.add(a)
            if BR.TITLE_PAT.fullmatch(a) or BR.TITLE_PAT.match(a):
                alias_office.add(a)
        if ident and len(ident) > 8 and ident not in ('蒙古宗室', '蒙古首领'):
            # 长 identity 基本都是 LLM 抽取时塞进去的叙事短语
            dirty_ident.add(B.t2s(canon))
    return alias_place, alias_office, dirty_ident


def load_lexicon_canonical(con):
    """只用 canonical_name 建人名词典（别名一律不作为可匹配面）。

    这是本脚本最重要的一条纪律：库内 aliases 污染极重，抽取时把
    「官职+名」「地名+名」「部族+名」整串塞进了 aliases，
    照别名匹配会把这些碎片当成人挂到帝王名下。
    """
    lex = collections.defaultdict(set)
    for r in con.execute('SELECT person_id, canonical_name, note FROM person'):
        note = r['note'] or ''
        if '泛称' in note or '非具体人物' in note:
            continue
        nm = (r['canonical_name'] or '').strip()
        if len(nm) < 2:
            continue
        m = re.match(r'^([^（(]{2,8})[（(]', nm)
        core = m.group(1) if m else nm
        if len(core) >= 2:
            lex[B.t2s(core)].add(r['person_id'])
    by_first = collections.defaultdict(list)
    for nm in sorted(lex.keys(), key=len, reverse=True):
        by_first[nm[0]].append(nm)
    return lex, by_first


def build_alias_only(con):
    """只作为别名出现、从来不是规范名的词面 —— 一律不可作主体。"""
    canon = set()
    for (nm,) in con.execute('SELECT canonical_name FROM person'):
        canon.add(B.t2s(nm or ''))
    alias_only = set()
    for (al,) in con.execute('SELECT aliases FROM person'):
        try:
            for a in json.loads(al or '[]'):
                a = B.t2s((a or '').strip())
                if len(a) >= 2 and a not in canon:
                    alias_only.add(a)
        except Exception:
            pass
    return alias_only


def build_emperor_re(con):
    """按朝代编译「本朝之外的帝王名字面」正则 —— 用于识别追述前朝的段落。

    本纪里常提本朝先帝的庙号（同朝代，不触发），但出现**他朝**帝号
    （南齐书卷里写「晉宣不內迫曹爽」）说明该段在追述前朝，不该挂本朝帝王。
    """
    by_dy = collections.defaultdict(set)
    for r in con.execute("SELECT person_id, canonical_name, aliases, dynasty_id FROM person "
                          "WHERE identity='帝王'"):
        pid, canon, al, dy = r
        if not dy:
            continue
        names = {canon}
        try:
            names |= set(json.loads(al or '[]'))
        except Exception:
            pass
        for n in names:
            n = (n or '').strip()
            if len(n) >= 2:
                by_dy[dy].add(B.t2s(n))
    out = {}
    for dy, s in by_dy.items():
        if not s:
            continue
        # 长名字优先，避免「宣」先于「宣帝」匹配
        alts = sorted(s, key=len, reverse=True)
        out[dy] = re.compile('|'.join(re.escape(x) for x in alts))
    return out


def collect(con, verbose=True):
    # 人名词典：**只用 canonical_name**（别名污染极重，见 load_lexicon_canonical 文档）
    lex, by_first = load_lexicon_canonical(con)
    alias_only = build_alias_only(con)
    mortal, office = set(), set()
    for r in con.execute("SELECT canonical_name, aliases, identity FROM person WHERE identity='帝王'"):
        mortal.add(B.t2s(r['canonical_name']))
        try:
            for a in json.loads(r['1'] or '[]'):
                mortal.add(B.t2s(a))
        except Exception:
            pass
    B._MORTAL.clear(); B._MORTAL.update(mortal)
    B._OFFICE.clear(); B._OFFICE.update(office)
    B._PLACE_NAME.clear()
    for (nm,) in con.execute(
            "SELECT p.canonical_name FROM person p JOIN place pl ON pl.name=p.canonical_name "
            "WHERE p.identity IS NULL OR p.identity='其他'"):
        B._PLACE_NAME.add(B.t2s(nm))

    alias_place, alias_office, dirty_ident = build_extra_filters(con)
    if verbose:
        print(f'[词典] 人名 {len(lex)}（仅规范名）｜别名独有的脏词面 {len(alias_only)}'
              f'｜帝王庙号 {len(B._MORTAL)}｜别名地名 {len(alias_place)}'
              f'｜别名官职 {len(alias_office)}｜身份污染 {len(dirty_ident)}')

    # 帝王规范名 -> person_id
    mapping = {}
    for r in con.execute('SELECT person_id, canonical_name FROM person'):
        mapping.setdefault(B.t2s(r['canonical_name']), r['person_id'])
    # 帝王的所有名字面（用于 quote 判定）
    pid_names = collections.defaultdict(set)
    for nm, pids in lex.items():
        for pid in pids:
            pid_names[pid].add(nm)

    generic = set()
    for pid, note in con.execute('SELECT person_id, note FROM person WHERE note IS NOT NULL'):
        if note.startswith('泛称') or note.startswith('非具体人物'):
            generic.add(pid)

    # 已有边（去重）。**排除本脚本自己的产物** —— 规则迭代后必须能重新评估
    # 上一版规则产出的边，否则改进的规则会被旧边挡住。
    # 落库时先 purge 自己的产物（见 purge_own_edges），保证干跑/实跑一致。
    have = set()
    for a, b in con.execute("SELECT r.from_id, r.to_id FROM relation r "
                            "JOIN claim c ON c.claim_id=r.claim_id "
                            "WHERE r.rel_type='关系.君臣' AND r.from_type='person' "
                            "AND c.extractor!='ann-mention:rule'"):
        have.add((a, b))

    ident_map = load_ident_map(con)
    po_lex = B.load_place_office_lex(con)

    emp_ids = set(v['person_id'] for v in MAP.values() if v.get('person_id'))
    emp_re = build_emperor_re(con)
    # 置信信号 1：主体当过多少次 claim 主语（抽取时确认过他是「人物」）
    ns_of = {}
    for r in con.execute('SELECT subject_id, COUNT(*) n FROM claim GROUP BY subject_id'):
        ns_of[r[0]] = r[1]
    # 置信信号 2：地名表（用于「阿克」+「蘇」= 阿克蘇 这类地名碎片判定）
    place_set = set()
    for r in con.execute('SELECT name, name_modern FROM place'):
        for n in (r[0], r[1]):
            if n:
                place_set.add(B.t2s(n))
    pdy = {}
    for pid, dy in con.execute('SELECT person_id, dynasty_id FROM person'):
        if dy:
            pdy[pid] = dy

    plan = []
    stats = collections.Counter()
    per_book = collections.Counter()
    seen_pair = set()

    for sid, info in sorted(MAP.items()):
        book = info.get('book')
        empid = info.get('person_id')
        if not empid or book not in BOOK_DYNASTY:
            continue
        dy = BOOK_DYNASTY[book]
        own_eras = {B.t2s(k) for k in ER.E.BOOK_ERA.get(book, {})}
        ps = con.execute('SELECT passage_id, seq, text FROM passage WHERE source_id=? ORDER BY seq',
                         (sid,)).fetchall()
        if not ps:
            continue
        for p in ps:
            t = B.t2s(p['text'] or '')
            if not t or len(t) < 6:
                continue
            # 换帝切分点
            cur_emp, cur_name = empid, info.get('name')
            for kw, after_pid, _ in ER.VOL_SPLIT.get(sid, []):
                if kw in t:
                    cur_emp = after_pid
                    cur_name = None
                    break
            if sid in ER.VOL_OVERRIDE:
                cur_emp = ER.VOL_OVERRIDE[sid][0]
                cur_name = ER.VOL_OVERRIDE[sid][1]
            # 追述前朝：段内出现非本朝年号
            if own_eras and ER.foreign_era(t, own_eras):
                stats['他朝年号跳过'] += 1
                continue
            # 追述前朝的帝王名面（他朝帝号）—— **只作局部窗口判定**，
            # 段落级会误杀（本纪每段都可能提本朝先帝庙号，而这些庙号在库内
            # 因为 person.dynasty_id 标注不准会落到「他朝」）。
            other_emp = []
            for od, rx in emp_re.items():
                if od == dy:
                    continue
                for m in rx.finditer(t):
                    other_emp.append((m.start(), m.end()))
            if other_emp:
                stats['段含他朝帝号'] += 1
            # 段内是敌军叙述（「大金遣将X」）
            m = RE_ENEMY_ARMY.search(t)
            if m:
                stats['敌军叙述跳过'] += 1
                continue
            persons = B.find_persons(t, lex, by_first)
            if not persons:
                stats['段内无人名'] += 1
                continue
            # 段内的年号（「改元延熹」的「延熹」「元徽五年」的「元徽」）——
            # 用「X年/X元」模式自动抽取，不依赖年号表
            era_frags = set()
            for m in RE_CHANGE_ERA.finditer(t):
                for k in range(0, max(1, len(m.group(1)) - 1)):
                    era_frags.add(m.group(1)[k:k + 2])
            for m in RE_YEAR_MARK.finditer(t):
                s = m.group(1)
                while s and s[-1] in CN_DIGITS:
                    s = s[:-1]
                if len(s) >= 2:
                    era_frags.add(s)
                    era_frags.add(s[-2:])
            for pos, nm, pids in persons:
                # R-C 官职前缀别名：「左司郎中王柟」是抽取时把官职+名一起写进了 alias。
                # 剥离前缀（取末尾 2-3 字），剥不出库内人名则整体拒绝。
                if len(nm) > 4 and BR.TITLE_PAT.search(nm):
                    for _L in (3, 2):
                        tail = nm[-_L:]
                        if tail in lex:
                            pos = pos + len(nm) - _L
                            nm = tail
                            pids = lex[tail]
                            break
                    else:
                        stats['官职前缀别名'] += 1
                        continue
                if B.is_bad_subject(nm):
                    stats['泛称/封号主体'] += 1
                    continue
                if nm in POLITY_NAME:
                    stats['政权名'] += 1
                    continue
                if nm in alias_place:
                    stats['别名地名'] += 1
                    continue
                if nm in alias_only:
                    stats['仅别名(脏词面)'] += 1
                    continue
                if nm in alias_office or nm in B.POSITION_NAME:
                    stats['别名/职位官职'] += 1
                    continue
                if nm in dirty_ident:
                    stats['身份污染实体'] += 1
                    continue
                if nm in era_frags:
                    stats['年号碎片'] += 1
                    continue
                if nm in GENERIC_WORD:
                    stats['泛称机构'] += 1
                    continue
                if RE_ZHI.search(nm):
                    stats['含代词之'] += 1
                    continue
                if len(nm) == 2 and nm[0] in LEAD_ZI:
                    stats['子字开头'] += 1
                    continue
                if OUTER_CHIEF.search(nm):
                    stats['外藩首领'] += 1
                    continue
                if CONCUBINE.search(nm):
                    stats['妃嫔称谓'] += 1
                    continue
                if nm in ('斡耳朵', '斡脱', '牌子', '怯薛', '奥鲁', '怯薛歹'):
                    stats['蒙古机构名'] += 1
                    continue
                # 地名碎片：「命舒赫德回阿克蘇辦事」切出「阿克」—— 若 +1/2 字成地名则拒
                tail = t[pos + len(nm):pos + len(nm) + 2]
                if tail and (nm + tail[:1] in place_set or nm + tail in place_set):
                    stats['地名碎片'] += 1
                    continue
                # ---- 置信门槛（宁可漏不可错）----
                # 信号 A：主体名后**紧跟官职词** -> 「散騎常侍裴豪」明确把该名当人用
                after = t[pos + len(nm):pos + len(nm) + 6]
                conf_office = bool(CONF_OFFICE_AFTER.match(after))
                # 信号 B：主体在库内当过 ≥2 次 claim 主语 -> 抽取时确认过是人物
                n_subj = max((ns_of.get(pid, 0) for pid in pids), default=0)
                if not (conf_office or n_subj >= 2):
                    stats['置信不足'] += 1
                    continue
                # 数字碎片：「進馬五百匹」切出「馬五」
                if RE_CN_NUM.search(nm):
                    stats['数字碎片'] += 1
                    continue
                # R-A 称谓切碎：「庶子韋」-> 「子韋」
                before1 = t[pos - 1] if pos > 0 else ''
                if len(nm) == 2 and nm[0] in TITLE_HEAD and before1 in TITLE_MOD:
                    stats['称谓切碎'] += 1
                    continue
                # R-D 他国遣使：「宋韓侂胄遣王柟」-> 王柟是他国臣子
                bad_send = False
                for m in RE_OTHER_SEND.finditer(t):
                    if 0 <= pos - m.end() <= 12:
                        bad_send = True
                        break
                if bad_send:
                    stats['他国遣使'] += 1
                    continue
                # 追述前朝：他朝帝号就在主体名附近 -> 主体属前朝
                if any(s2 <= pos + len(nm) + 10 and pos <= e2 + 10 for s2, e2 in other_emp):
                    stats['近旁他朝帝号'] += 1
                    continue
                rej = B.ctx_reject(t, pos, nm)
                if rej:
                    stats[rej] += 1
                    continue
                if not B.has_grant_near(t, pos, nm):
                    stats['无授官动词'] += 1
                    continue
                for pid in pids:
                    if pid in generic:
                        stats['泛称实体'] += 1
                        continue
                    if pid == cur_emp or pid in emp_ids:
                        stats['帝本人'] += 1
                        continue
                    if (pid, cur_emp) in have or (pid, cur_emp) in seen_pair:
                        stats['已有边'] += 1
                        continue
                    # F1 身份归属他政权 —— **用当前卷的朝代**查敌国标记
                    # （主体自己的 dynasty_id 没用：金史卷里的「宋将帅」要按金朝敌国标记判）
                    ident, qual = ident_map.get(pid, ('', ''))
                    marks = ENEMY_MARK.get(dy, [])
                    hit_mark = next((w for w in marks if w in ident or w in qual), None)
                    if hit_mark:
                        stats[f'身份他政权:{hit_mark}'] += 1
                        break
                    # F-C 叛军/敌属武装的部将：阵营与年代都不明，本边器不处理
                    if B.is_rebel(ident, qual):
                        stats['叛军/部将身份'] += 1
                        break
                    # F-A 帝后/宗女 —— 是配偶/血亲关系，不是「臣下」
                    if B.is_imperial_woman(nm, ident, t, pos):
                        stats['帝后/宗女'] += 1
                        break
                    # F-B 名字被截断（「完者」实为「完者帖木兒」）
                    if B.has_longer_person(t, pos, nm, lex):
                        stats['名字截断'] += 1
                        break
                    # F-D 地名/官职专名的内部片段（「瀚海都护府」切出「海都」）
                    if B.in_place_or_office(t, pos, nm, po_lex):
                        stats['专名碎片'] += 1
                        break
                    # F-E 名后紧跟官职词 -> 疑似官职名的一部分（「荣禄大夫」）
                    if B.name_is_office_fragment(t, pos, nm):
                        stats['官职名碎片'] += 1
                        break
                    quote = B.clip_sentence(t, pos, nm)
                    if not quote:
                        stats['引文为空'] += 1
                        continue
                    # 负面语境（死亡/篡位/被斩）
                    if ER.negative_context(quote, nm):
                        stats['负面语境'] += 1
                        break
                    ruler_in = any(x in t for x in pid_names.get(cur_emp, ()))
                    ev = 'quote' if ruler_in else 'context'
                    plan.append({
                        'source_id': sid, 'passage_id': p['passage_id'],
                        'from_id': pid, 'to_id': cur_emp,
                        'subj_name': nm, 'ruler_name': cur_name or '',
                        'quote': quote, 'evidence': ev, 'dynasty_id': dy,
                        'ruler_dynasty': pdy.get(cur_emp),
                    })
                    seen_pair.add((pid, cur_emp))
                    per_book[book] += 1
                    break
    return plan, stats, per_book


def apply_plan(con, plan):
    """先建 claim（relation.claim_id 是 NOTNULL 外键），再建 relation。"""
    n_c = n_r = 0
    for x in plan:
        quote = x['quote'].strip()
        cid = 'cl-' + ex._md5(f"{x['subj_name']}|关系.君臣|{x['ruler_name']}|{quote}")[:16]
        subj = x['subj_name']
        cur = con.execute(
            "INSERT OR IGNORE INTO claim(claim_id,subject_type,subject_id,predicate,"
            "object_type,object_id,object_value,strength,quote,passage_id,source_id,"
            "stance,confidence,extractor) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (cid, 'person', x['from_id'], '关系.君臣', 'person', x['to_id'], None,
             0.8, quote, x['passage_id'], x['source_id'], '原文陈述', 0.8,
             'ann-mention:rule'))
        if cur.rowcount:
            n_c += 1
        rid = 'rel-' + ex._md5(f"{x['from_id']}|关系.君臣|{x['to_id']}|{cid}")[:16]
        cur = con.execute(
            "INSERT OR IGNORE INTO relation(relation_id,from_type,from_id,rel_type,"
            "to_type,to_id,claim_id,weight,source_id,dynasty_id,evidence_type) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (rid, 'person', x['from_id'], '关系.君臣', 'person', x['to_id'], cid,
             0.8, x['source_id'], x['ruler_dynasty'] or x['dynasty_id'], x['evidence']))
        if cur.rowcount:
            n_r += 1
    con.commit()
    return n_c, n_r


def purge_own_edges(con):
    """删除本脚本此前写入的边与 claim（extractor='ann-mention:rule'）。

    规则迭代后必须先清除旧产物，否则「已有边去重」会让旧规则留下的
    噪声边挡住新规则。
    """
    cids = [r[0] for r in con.execute(
        "SELECT claim_id FROM claim WHERE extractor='ann-mention:rule'")]
    if not cids:
        return 0, 0
    n_rel = 0
    for i in range(0, len(cids), 500):
        chunk = cids[i:i + 500]
        q = ','.join('?' * len(chunk))
        n_rel += con.execute(f"DELETE FROM relation WHERE claim_id IN ({q})", chunk).rowcount
    n_claim = con.execute("DELETE FROM claim WHERE extractor='ann-mention:rule'").rowcount
    con.commit()
    return n_rel, n_claim


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--show', type=int, default=30)
    ap.add_argument('--books', default='')
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    # ⚠ purge 只允许在 --apply 时执行 —— 干跑阶段任何 DELETE + COMMIT 都会毁库。
    if args.apply:
        n_rel, n_claim = purge_own_edges(con)
        print(f'[清除旧产物] relation {n_rel} 条 / claim {n_claim} 条')
    plan, stats, per_book = collect(con)
    if args.books:
        plan = [x for x in plan if x['source_id'].split('-')[0] in args.books.split(',')]

    print(f'\n候选：{len(plan)} 条')
    print('按书：', dict(per_book.most_common()))
    print('过滤统计：', dict(stats.most_common()))
    ev = collections.Counter(x['evidence'] for x in plan)
    print('证据强度：', dict(ev))

    if args.show:
        import random
        random.seed(3)
        print('\n=== 抽样（人工核对）===')
        for x in random.sample(plan, min(args.show, len(plan))):
            print(f'[{x["source_id"]}] {x["subj_name"]} → {x["ruler_name"]} ({x["evidence"]})')
            print(f'    {x["quote"][:74]}')

    if args.apply:
        n_c, n_r = apply_plan(con, plan)
        print(f'\n已写入：claim {n_c} 条 / relation {n_r} 条')
        print('relation 总数', con.execute('SELECT COUNT(*) FROM relation').fetchone()[0])


if __name__ == '__main__':
    main()
