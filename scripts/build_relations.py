#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从非关系类 claim 的引文中挖掘人-人关系边，补齐关系网。

背景：ingest_agent.py 只在 claim 主客都是 person 时建边，且依赖 LLM 抽取的 `关系.X`
谓词。本纪多为年表式记叙（「行幸雍，祠五畤」「太僕趙憙爲太尉」），LLM 常归为
`官职.授` / `能力.军事` 而非关系类，因此这些段落里同时出现的两个人（授受者、
交战双方）没有变成边。本脚本从这类 claim 的引文里恢复它们。

判定流程（全部高置信才建边，宁缺毋滥）：
  1. 伪实体过滤 —— 片段是官职词 / 地名（place 表为准）/ 封号尊号 / 数字 /
     部族名 / 泛称 / 被 2 人以上共有 → 跳过整块，避免「御史大夫」误配到「晁错」
  2. 类型判定 —— 并列名单（皆/並/等）→ 同僚；授官动词 → 君臣；
     军事动词与人名紧邻（间隔≤1字）→ 敌对；判不出则丢弃
  3. 去重 —— 已存在同向 (from_id, to_id) 的边则跳过

用法：
  .venv/Scripts/python.exe scripts/build_relations.py              # dry-run
  .venv/Scripts/python.exe scripts/build_relations.py --apply      # 写库
  .venv/Scripts/python.exe scripts/build_relations.py --apply --sample 30
  .venv/Scripts/python.exe scripts/build_relations.py --apply --wide   # 追加帝王动作类谓词
"""
import sys, sqlite3, json, re, argparse
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import extract as ex

try:
    import opencc
    _S2T = opencc.OpenCC("s2t")
except Exception:                                    # pragma: no cover
    _S2T = None

DB = ex.DB


def _variants(name: str):
    """人名的繁简两种写法。

    库里的 canonical_name 是简体（norm_key 做过 t2s），而 passage/claim 的 quote
    是**繁体原文**。若只按简体建索引，「王离」永远匹配不上引文里的「王離」，
    实测 36% 的候选边因此误判为「姓名不在引文中」。这里把两种写法都放进索引。
    """
    out = {name}
    if _S2T is not None:
        try:
            t = _S2T.convert(name)
            if t:
                out.add(t)
        except Exception:
            pass
    return out

# ---------------------------------------------------------------- 词表
# 原有官职词（简繁双写）
TITLE_WORDS_RAW = (
    r'將軍|将军|校尉|都尉|刺史|太守|縣令|县令|郡守|丞相|太尉|司徒|司空|司馬|司马|'
    r'尚書|尚书|侍郎|舍人|給事中|给事中|黃門|黄门|郎中|令史|中書|中书|太僕|太仆|'
    r'太常|光祿|光禄|大鴻臚|大鸿胪|少府|宗正|衛尉|卫尉|執金吾|执金吾|軍司馬|军司马|'
    r'護軍|护军|太保|太師|太师|太傅|少傅|三公|九卿|卿|令|尹|長史|长史|主簿|從事|从事|'
    r'參軍|参军|節度使|节度使|觀察使|观察使|樞密|枢密|學士|学士|侍中|散騎|散骑|'
    r'常侍|儀同|儀賓|仪宾|大都督|都督|大都護|都护|宦官|內大臣|内大臣|'
    r'御前|宿衛|宿卫|禁軍|禁军|議政|议政|領軍|领军|輔國|辅国|鎮國|镇国|親王|亲王|'
    r'將士|御林|禁衛|环卫|都督府|行臺|行台|留守|巡撫|巡抚|總督|总督|布政使|按察使|'
    r'大夫|博士|祭酒|軍師|军师|內史|内史|驃騎|骁骑|驍騎|輕騎|鐵騎|铁骑|白騎|白骑|'
    r'騎士|骑兵|騎尉|騎官|飛騎|飞骑|開府|开府|檢校|检校|節度|节度|招討|招讨|'
    r'統軍|统军|親軍|亲军|都統|都统|監軍|监军|軍使|军使')
# 从 person.identity 补充的官职名（2026-11-20）。
# 身份类别（进士/举人/状元/外藩/游侠/外戚/宋儒/海盗…）与封号（贝勒/辅国公/镇国公）
# **不**进此表：前者不是官职名，后者是封号（归 PRINCE_PAT）。
TITLE_WORDS_EXTRA = (
    "左都御史 右都御史 副都御史 都御史 侍郎 总兵 御史 提督 副都统 都统 巡抚 道员 "
    "给事中 编修 尚书 侍讲 参赞 郎中 知府 河道总督 理藩院尚书 步军统领 护军统领 "
    "参领 领催 佐领 骁骑校 领侍卫 内大臣 掌院 掌詹事 府尹 同知 知州 同知州 "
    "转运使 转运判官 提学 提刑 按察使 布政使 布政参议 参议 同知参议 "
    "指挥使 指挥同知 指挥佥事 都指挥使 都指挥同知 都指挥佥事 守备 游击 将军同知 "
    "千总 把总 守千总 守把总 副将 参将 总戎 镇总 镇守 汛守 "
    "大学士 学士 侍读 侍讲学士 检讨 修撰 编修 庶吉士 翰林 翰林院 "
    "枢密 枢密院 同平章 平章政事 参知政事 参议 参知 同知 中书令 中书侍郎 中书舍人 "
    "中书省 尚书省 门下省 御史台 都元帅 大元帅 元帅 副元帅 "
    "太师 太傅 太保 少师 少傅 少保 三公 三老 开府 仪同 三司 "
    "节度使 观察使 防御使 招讨使 团练使 采访使 转运使 盐运使 诸司使 "
    "招抚使 安抚使 抚慰使 经略使 宣抚使 宣慰使 招讨 团练 "
    "行军司马 行军参军 判官 书记 参谋 掌书记 支使 录事参军 仓曹参军 "
    "县令 县丞 主簿 县尉 典史 巡检 驿丞 县令 郡守 太守 刺史 长史 "
    "大农 大司农 治粟都尉 少府 卿 少卿 奉常 光禄 卫尉 太仆 太常 宗正 鸿胪 "
    "鸿胪寺 太医 太医令 光禄勋 执金吾 廷尉 廷尉卿 大理卿 "
    "少府卿 将作监 匠户 将作 大匠 少监 军器监 军器监 少监 "
    "内侍省 殿中省 御史中丞 侍御史 殿中侍御史 "
    "盐运使 诸路盐运 茶马 茶盐 运使 转运 提举 提点 提举学司 "
    "漕运 河道 河道总督 河道副都御史 "
    "满洲都统 蒙古都统 汉军都统 盛京将军 福州将军 成都将军 江宁将军 杭州将军 "
    "西安将军 吉林将军 黑龙江将军 盛京 奉天 热河 察哈尔 绥远城 伊犁 荆州 京口 "
    "广州 乌里雅苏台 阿拉善 归化 乌兰察布 伊克昭 "
    "贝子 贝勒 郡王 固山额真 靖逆侯 恭顺侯 "
    "冠军侯 武安侯 博陆侯 绛侯 舞阳侯 曲逆侯 信陵君 春申君 平原君 孟尝君 "
    "广平君 太子太保 太子太师 顾命大臣")
TITLE_WORDS = TITLE_WORDS_RAW + "|" + TITLE_WORDS_EXTRA


def _alternatives(words_raw: str):
    """把词表展开成「简体∪繁体」的正则候选串（按长度降序，长词优先匹配）。

    分隔符同时支持「|」与空白 —— 词表里两种写法混用。
    """
    ws = set()
    for w in re.split(r"[|\s]+", words_raw):
        w = w.strip()
        if not w:
            continue
        ws.add(w)
        for v in _variants(w):
            ws.add(v)
    return sorted(ws, key=len, reverse=True)


_TITLE_ALTS = _alternatives(TITLE_WORDS)
TITLE_PAT = re.compile("(" + "|".join(_TITLE_ALTS) + ")")
# 2 字官职边界词：用于识别「守光祿大夫」这类跨界误切（守光 + 祿）
TITLE_2 = {w for w in _TITLE_ALTS if len(w) == 2}
PRINCE_PAT = re.compile(r'.{1,4}[王公侯伯父]$')
NUM_PAT = re.compile(r'^[零一二三四五六七八九十百千萬万兩两]+$')
_GENERIC_RAW = """群臣 有司 朝廷 百姓 士民 天下 上下 左右 中外 諸侯 诸侯 群下 諸軍 諸將
百官 官屬 官属 吏 兵 軍 军 臣 工 匠 商 民 徒 衆 众 郡 縣 縣 州 國 国 城 邑 里 鄉 乡
后梁 北宋 南宋 西漢 東漢 後漢 前漢 大中 嗣君 嗣子
刺客 內侍 宦官 太監 太监 沙門 道士 方士 醫生 醫士 先生 夫子 醫官
陛下 聖上 圣上 殿下 皇后 太后 帝后 生民 黎民 蒼生 苍生
群帥 群帅 諸營 诸营 眾將 众将 衆将 蠻 蛮 夷 番 胡 羌 戎 狄 羯 契丹 党項 吐蕃
公主 郡主 郡君 公子 王孫 王孙 國公 国公 侯爵 伯爵 子爵 夫人 夫人
諸王 諸王 諸侯 群臣 百僚 卿士 大夫 士人 賢人 賢人 淑人 夫人"""
GENERIC_W = set(_alternatives(_GENERIC_RAW))
MIL_VERB = ["破", "攻", "伐", "擊", "击", "斬", "斩", "圍", "围", "誅", "诛", "殺", "杀", "敗", "败",
            "寇", "叛", "襲", "袭", "殲", "歼", "擒", "獲", "获",
            "征", "討", "讨", "平", "侵", "掠", "克", "殄", "焚", "燒", "烧", "掃", "扫", "蕩", "荡",
            "陷", "圍殲", "捕", "追", "抵", "禦", "御"]
GRANT_VERB = ["授", "拜", "以", "封", "除", "為", "爲", "遷", "迁", "徙", "署", "擢", "任", "加", "貶", "贬"]
PARALLEL = ["皆", "並", "并", "等", "俱", "咸", "悉", "同"]

CANON_REL = {"关系.亲属", "关系.敌对", "关系.君臣", "关系.同僚", "关系.举荐", "关系.师承"}
# 谓词白名单。2026-11-20 起改为**类别前缀**匹配：谓词已由 scripts/normalize_predicates.py
# 归一到规范体系（官职.授 / 事件.诏令 / 能力.军事 …），原先的精确 IN 白名单
# （'官职.授','能力.军事'…）会把用短谓词的书整本跳过 —— 那是唐宋元明清零关系边的根因。
PRED_CATS = ("官职.", "能力.军事", "事件.", "施政.", "言论.")
# 宽口径：追加帝王动作类谓词（立/封/即位/赐/诏/进位…），按授受关系归君臣
PRED_WIDE = ("立", "封", "即位", "賜", "赐", "封爵", "起復", "起复", "詔", "诏", "進位", "进位",
             "賜爵", "賜第", "立為", "封為", "命", "遣", "貶", "贬", "罷", "罢")
WIDE_GRANT = ("授", "拜", "以", "封", "除", "為", "爲", "徙", "進", "进", "賜", "赐", "立", "詔", "诏", "命")


def load_place_set(con):
    """地名集合（简体表 + 繁体变体）。

    place 表存的是简体（「城阳」），引文是繁体（「城陽」），不做繁简展开的话
    地名过滤在繁体引文上完全失效，会把地名当成人名（如「咸陽」→东郭咸阳）。
    """
    s = set()
    for name, modern in con.execute("SELECT name, name_modern FROM place"):
        for x in (name, modern):
            if not x:
                continue
            x = x.strip()
            if 2 <= len(x) <= 12:
                for v in _variants(x):
                    s.add(v)
    return s


def build_index(con):
    """人名索引：canonical + aliases -> person_id

    排除已标记的非具体人物实体（note 前缀「泛称：」「非具体人物」）——
    「史官」「皇后」「太后」这类是泛称不是人，建边会把它们当关系对象。
    """
    idx = {}
    for pid, canon, aliases, note in con.execute(
            "SELECT person_id, canonical_name, aliases, note FROM person"):
        if note and (note.startswith("泛称：") or note.startswith("非具体人物")):
            continue
        for n in {canon} | set(json.loads(aliases or "[]")):
            n = n.strip()
            if not (2 <= len(n) <= 12):
                continue
            # 规范名本身可以是 2 字；但**别名**若只有 2 字则歧义太大 ——
            # 如「信陵君」的别名「公子」会把「輕薄公子」误配成魏无忌。
            # 88 个 person 带这类短泛称别名，宁可漏不可错。
            if n != canon and len(n) < 3:
                continue
            for v in _variants(n):
                idx.setdefault(v, pid)
    return idx


def build_cnt(con):
    cnt = defaultdict(set)
    for pid, canon, aliases, note in con.execute(
            "SELECT person_id, canonical_name, aliases, note FROM person"):
        if note and (note.startswith("泛称：") or note.startswith("非具体人物")):
            continue
        for n in {canon} | set(json.loads(aliases or "[]")):
            n = n.strip()
            if len(n) < 2: continue
            if n != canon and len(n) < 3: continue
            for v in _variants(n):
                cnt[v].add(pid)
    return cnt


def is_bad_frag(frag, places, cnt, text=None, end=None):
    if frag in places: return True        # 地名（place 表为准）
    if TITLE_PAT.search(frag): return True  # 官职词
    if PRINCE_PAT.search(frag): return True # 封号尊号
    if NUM_PAT.match(frag): return True     # 数字
    if frag in GENERIC_W: return True       # 泛称
    if frag.endswith("部"): return True     # 部族名
    if len(cnt.get(frag, ())) >= 2: return True  # 多人共有 → 指代不明
    if len(frag) == 2 and frag[-1] in "之矣焉也耳爾云": return True  # 文言虚词误切（釋之/…矣）
    # 边界误切：「守光祿大夫」= 守 + 光禄大夫，「守光」实为光禄大夫的片段
    if text is not None and end is not None and len(frag) == 2:
        if text[end-1:end+1] in TITLE_2 or text[end:end+2] in TITLE_2:
            return True
    return False


def find_names(text, idx, places, cnt):
    """最长优先匹配人名；坏片段跳过整块（避免「驃騎大將軍」被拦后仍匹配到「驃騎」）。
    引号内（对话引语）的人名不作为关系对象——「壺遂曰：昔孔子何為…」非人物关系。

    匹配在**繁体副本**上进行（quote 是繁体原文，索引含繁简两种写法），
    位置仍映射回原 quote（s2t 通常是 1:1 字符映射；长度不一致时退回原文匹配）。
    """
    work = text
    if _S2T is not None:
        try:
            t = _S2T.convert(text)
            if len(t) == len(text):
                work = t
        except Exception:
            work = text
    quote_start = text.find('「')
    hits, L, i = [], len(work), 0
    while i < L:
        m, skip = None, 0
        for ln in range(min(10, L - i), 1, -1):
            frag = work[i:i+ln]
            if frag in idx:
                if is_bad_frag(frag, places, cnt, work, i+ln):
                    skip = ln
                    break
                m = (idx[frag], i, i+ln, frag)
                break
        if m:
            # 引号内（对话引语）的人名不作为关系对象
            if not (quote_start >= 0 and m[1] >= quote_start):
                hits.append(m)
            i = m[2]
        elif skip:
            i += skip
        else:
            i += 1
    return hits


BAD_GAP = ("論", "论", "讒", "谗", "劾", "誣", "诬", "請", "请", "彈", "弹",
           "詆", "讥", "譏", "斥", "訕", "讪")


def judge_all(pred, quote, names, main_idx):
    """逐个关系人判定关系类型。

    names: [(frag, start, end)] —— **含主语**；main_idx 是主语在 names 中的下标。
    返回 {关系人下标: rel_type}；判不出的关系人不出现（宁可漏，不可错）。

    必须逐人判定而不是「整条 claim 一个类型」：同一条引文里可能既有并列授官的同僚，
    也有被「以论」涉及的政敌（如「董敦逸、黃慶基以論蘇軾、蘇轍」），
    整条一刀切会把政敌也标成同僚。
    """
    res = {}
    rel = [i for i in range(len(names)) if i != main_idx]
    frags = [n[0] for n in names]

    # ① 军事动词紧邻人名 → 敌对（优先级最高：战场上同列的人多半是敌对而非同僚）
    for i in rel:
        nm = frags[i]
        hit = False
        for v in MIL_VERB:
            for m in re.finditer(re.escape(v), quote):
                s, e = m.span()
                after = quote[e:e + len(nm) + 1]
                before = quote[max(0, s - len(nm) - 1):s]
                if nm in after and len(after) - len(nm) <= 1: hit = True; break
                if nm in before and len(before) - len(nm) <= 1: hit = True; break
            if hit:
                break
        if hit:
            res[i] = "关系.敌对"

    # ② 亲属句式：「興祖有子六：長德世庫，次劉闡…」「乞以男希聲為帥」
    if any(k in quote for k in ("有子", "有女", "生男", "生女", "以男", "以女")) \
            or re.search(r"[長长第次三四五六七八九]子", quote):
        for i in rel:
            res.setdefault(i, "关系.亲属")

    # ③ 并列名单：与另一人之间被顿号/逗号隔开且中间无贬义动词 → 同僚。
    #    古籍本纪并列用「，」或「、」两种都有；gap 含「以論」等则不是并列而是「论及」。
    for i in rel:
        for j in range(len(names)):
            if j == i:
                continue
            a, b = (names[j], names[i]) if names[j][1] < names[i][1] else (names[i], names[j])
            gap = quote[a[2]:b[1]]
            if len(gap) > 14:
                continue
            if any(x in gap for x in BAD_GAP):
                continue
            if any(c in gap for c in "、，,"):
                res.setdefault(i, "关系.同僚")
                break
            if len(gap) <= 4 and "代" in gap:      # 「以段凝代王彥章」→ 接替
                res.setdefault(i, "关系.同僚")
                break

    # ④ 授受动词 → 君臣（官职类 / 事件类 / 施政类谓词）
    if pred.startswith(("官职.", "事件.", "施政.")) or pred in PRED_WIDE:
        if any(k in quote for k in GRANT_VERB) or any(k in quote for k in WIDE_GRANT):
            for i in rel:
                res.setdefault(i, "关系.君臣")
    # ⑤ 言论类（进谏/上表/奏议）→ 君臣
    if pred.startswith("言论."):
        if any(k in quote for k in ("奏", "疏", "諫", "谏", "表", "奏議", "奏议", "請", "请")):
            for i in rel:
                res.setdefault(i, "关系.君臣")
    return res


def mine(con, min_occur=2, wide=False):
    places = load_place_set(con)
    cnt = build_cnt(con)
    idx = build_index(con)
    occ = Counter()
    for (p,) in con.execute("SELECT subject_id FROM claim WHERE subject_id LIKE 'per-%'"): occ[p] += 1
    for (p,) in con.execute("SELECT object_id FROM claim WHERE object_id LIKE 'per-%'"): occ[p] += 1

    # 类别前缀白名单 → SQL LIKE OR
    like_sql = " OR ".join(["c.predicate LIKE ?"] * len(PRED_CATS))
    wl = [c + "%" for c in PRED_CATS]
    rows = con.execute(f"""SELECT c.claim_id, c.subject_id, c.predicate, c.quote, c.source_id
        FROM claim c WHERE c.subject_id LIKE 'per-%'
        AND ({like_sql})
        AND c.quote IS NOT NULL AND length(c.quote) > 3""", wl).fetchall()

    edges = []
    stat = Counter()
    for cid, sid, pred, quote, srcid in rows:
        stat["白名单内 claim"] += 1
        seen = []
        for pid, s, e, frag in find_names(quote, idx, places, cnt):
            if pid not in [x[0] for x in seen]:
                seen.append((pid, frag, s, e))
        if len(seen) < 2:
            stat["引文人名不足2"] += 1
            continue
        if sid not in [x[0] for x in seen]:
            stat["主语不在引文中"] += 1
            continue
        main_idx = [i for i, x in enumerate(seen) if x[0] == sid][0]
        others = [i for i, x in enumerate(seen)
                  if x[0] != sid and occ[x[0]] >= min_occur]
        if not others:
            stat["无合格关系人"] += 1
            continue
        jd = judge_all(pred, quote, [(x[1], x[2], x[3]) for x in seen], main_idx)
        jd = {i: t for i, t in jd.items() if i in others}
        if not jd:
            stat["判不出关系类型"] += 1
            continue
        stat["成边"] += len(jd)
        for i, rt in jd.items():
            edges.append((sid, seen[i][0], rt, cid, srcid, quote))
    mine.stat = stat
    return edges


def normalize_wild(con, apply):
    """野生 rel_type 归一到 6 种规范类型"""
    wild = {"关系.兄弟": "关系.亲属", "关系.父子": "关系.亲属", "关系.同母弟": "关系.亲属",
            "关系.姻亲": "关系.亲属", "关系.尚主": "关系.亲属", "关系.与存孝相恶": "关系.敌对"}
    items = []
    for rid, rt in con.execute("SELECT relation_id, rel_type FROM relation"):
        if rt in wild:
            items.append((rid, rt, wild[rt]))
    for c in con.execute("SELECT claim_id, predicate FROM claim WHERE predicate LIKE '关系.%'"):
        if c[1] in wild:
            items.append((c[0], c[1], wild[c[1]]))
    if apply:
        for rid, rt, new in items:
            con.execute("UPDATE relation SET rel_type=? WHERE relation_id=?", (new, rid))
            con.execute("UPDATE claim SET predicate=? WHERE claim_id=?", (new, rid))
        con.commit()
    return items


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--sample", type=int, default=0)
    ap.add_argument("--min-occur", type=int, default=2)
    ap.add_argument("--wide", action="store_true", help="并入帝王动作类谓词（立/封/赐/诏…）")
    args = ap.parse_args()

    con = sqlite3.connect(DB, timeout=60)
    edges = mine(con, args.min_occur, args.wide)

    existing = set(con.execute("SELECT from_id, to_id FROM relation"))
    new = [e for e in edges if (e[0], e[1]) not in existing]

    print(f"候选边 {len(edges)}  去重后新增 {len(new)}")
    print("类型分布:", dict(Counter(e[2] for e in new)))
    print("环节诊断:")
    for k, v in mine.stat.items():
        print(f"    {k:<18} {v:>7,}")

    wild = normalize_wild(con, args.apply)
    print(f"野生 rel_type 归一 {len(wild)} 条" + ("（已写库）" if args.apply else "（dry-run）"))

    if args.sample:
        import random; random.seed(5)
        names = dict(con.execute("SELECT person_id, canonical_name FROM person"))
        for e in random.sample(new, min(args.sample, len(new))):
            q = con.execute("SELECT quote FROM claim WHERE claim_id=?", (e[3],)).fetchone()[0]
            print(f"  {names.get(e[0], e[0]):9s} -> {names.get(e[1], e[1]):9s} [{e[2]}] | {q[:44]}")

    if args.apply:
        n = 0
        for sid, oid, rt, cid, srcid, quote in new:
            rid = "rel-" + ex._md5(f"{sid}|{rt}|{oid}|{cid}")[:16]
            dy = con.execute("SELECT dynasty_id FROM source WHERE source_id=?", (srcid,)).fetchone()
            cur = con.execute(
                "INSERT OR IGNORE INTO relation(relation_id,from_type,from_id,rel_type,to_type,to_id,"
                "claim_id,weight,source_id,dynasty_id,evidence_type)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (rid, "person", sid, rt, "person", oid, cid, 1.0, srcid,
                 dy[0] if dy else None, "quote"))
            n += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        con.commit()
        total = con.execute("SELECT COUNT(*) FROM relation").fetchone()[0]
        people = con.execute("SELECT COUNT(DISTINCT from_id) FROM relation").fetchone()[0]
        print(f"已写入 {n} 条边；relation 总数 {total}，有边人物 {people}")
    else:
        print("[DRY-RUN] 未写库。加 --apply 执行。")
    con.close()


if __name__ == "__main__":
    main()
