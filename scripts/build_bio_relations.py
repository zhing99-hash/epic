#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""列传帝王—臣下专项边。

与 build_emperor_relations.py（本纪侧）配套，处理「列传」体裁：
    段落 --(年号锚点)--> 绝对年 --(era_map)--> 在位帝王
    段内臣下 --(关系.君臣)--> 在位帝王

体裁差异（列传 vs 本纪）：
  * 本纪   —— 一卷一帝，年号即纪年，卷首有帝王世系段
  * 列传   —— 一卷多人（合传/类传），纪年靠段内年号 + 上下文继承

本脚本为列传段落**新建 claim**（relation.claim_id 是外键 NOTNULL），
再挂 relation 边。证据强度：
  * 段内直接出现帝王名 -> evidence_type='quote'（引文实证）
  * 仅靠年号语境       -> evidence_type='context'（语境推定）

用法:
    python scripts/build_bio_relations.py            # 干跑
    python scripts/build_bio_relations.py --sample 30 # 抽样人工核对
    python scripts/build_bio_relations.py --apply     # 写库
"""
import argparse
import collections
import json
import os
import re
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import era_map as E                      # noqa: E402
import extract as ex                     # noqa: E402

try:
    from opencc import OpenCC
    _cc = OpenCC('t2s')
except Exception:                       # pragma: no cover
    _cc = None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, 'db', 'history.db')

# --merge / --rebuild 时，本脚本旧产物在写库阶段被清除并重建。
# 干跑不得改动数据库（曾经因 purge 提前 commit 导致干跑毁库），
# 故用此开关让 collect() 按「旧产物已清除」口径构造去重集合。
IGNORE_OWN = False

# 只处理有纪年体系、且本纪已做完的断代史（列传侧的朝代归属必须可靠）
BOOKS = {
    '宋史': 'song', '辽史': 'liao', '金史': 'jurchen', '元史': 'yuan',
    '明史': 'ming', '清史稿': 'qing', '旧唐书': 'tang', '新唐书': 'tang',
    '晋书': 'jin', '隋书': 'sui', '魏书': 'northern-southern',
    '宋书': 'northern-southern', '北史': 'northern-southern',
    '南史': 'northern-southern', '汉书': 'han', '后汉书': 'han',
    '梁书': 'northern-southern', '南齐书': 'northern-southern',
    '北齐书': 'northern-southern', '周书': 'northern-southern',
    '陈书': 'northern-southern', '三国志': 'three-kingdoms',
    '史记': 'pre-qin', '新五代史': 'five-dynasties',
}

# 官职/泛称/地名 —— 人名识别时必须排除，否则是最大误匹配源
STOPWORDS = set('''皇帝皇后太后天子帝王朝廷圣上陛下殿下朕寡人卿卿等臣左右
上官下官前官后官故新旧前朝后代世家家族中国外国诸夏夷狄胡蛮番
京师朝廷都城京城宫城宫殿府第宅第里郡县州县道路山川河海天地宇宙
太尉司徒司空司马司空大司农大司寇光禄勋鸿胪卿太常卿卫尉卿
尚书侍中中书令门下散骑常骑都尉将军大将军车骑将军骠骑将军
校尉都尉指挥使节度使观察使转运使经略使招讨使安抚使宣慰使
御史监察御史侍御史殿中侍御史御史中丞大中大夫给事中舍人
供奉郎官县令郡守太守刺史太守长史司马别驾从事主簿县丞
元年二年三年四年五年六年七年八年九年十年十一年十二年
时月日岁春秋冬夏东南西北天地人物事情言语问答子曰孔子孟子
不亦乐乎诗书礼易春秋左传国语战国策史记汉书后汉书三国志
'''.split())

# 庙号 / 帝号 —— 库里对应多个朝代的帝王实体，作为「主体名」必误匹配
TEMPLE_NAME = set('''太祖 太宗 世祖 高宗 中宗 睿宗 肃宗 代宗 德宗 宪宗 敬宗 文宗
武宗 穆宗 哀宗 懿宗 献宗 哲宗 仁宗 英宗 神宗 显宗 昭宗 宣宗 孝宗 庄宗
懿祖 烈祖 昭烈 昭宣 明皇 光宪 康王 恭帝 殇帝 少帝 冲帝 废帝
思宗 端宗 显帝 崇祯 弘光 隆武 永历 献帝 愍帝 少主
宪德 应天 章圣 孝献 敬天 运天 昭德 建天 继天 圣祖 章皇帝 世祖
始祖 元祖 成祖 景祖 翼祖 显祖 世祖 太祖太祖 开祖 世祖 太祖
'''.split())

# 「其下」「彼」「此人」等虚指代词
VAGUE_PRON = set('''其下 彼 此人 其人 诸人 众人 斯人 是人 彼人 余人 诸子 其子
大氏 大妃 皇妃 贵妃 淑妃 徳妃 贤妃 昭仪 婕妤 才人 贵人 嫔
天子 皇帝 陛下 朝廷 天下 群臣 百官 诸臣 士大夫 匹夫 匹夫 竖子 逆贼
'''.split())

# 封号 / 尊号形态（后缀过滤用）
TITLE_SUFFIX = '王帝妃后公侯伯主守'
# 职位词尾（identity 值以此结尾 -> 是职位实体而非人）
OFFICE_TAIL = '郎史军帅臣宰令官兵将尉丞监使长官司院部寺府牧录事参议'

# 「帝王身份」判定 —— **不能只认 identity == '帝王'**。
# 库内实证（2026-11-20）：_imperial_map.json 引用的 143 个帝王实体里只有 50 个
# identity='帝王'，其余用的是「蒙古大汗」「君主」「魏主」「太上皇帝」「宣统帝」
# 「庄烈帝」「德宗（光绪皇帝）」等 —— 若黑名单只收 '帝王'，这些帝王的
# 庙号/名字面就会漏进普通词表，被当成臣子挂到别人名下。
RE_EMPEROR_IDENT = re.compile(r'(帝|君主|天子|大汗|可汗|皇帝|國主|国主|汗$)')
# 明确不算帝王的标签（皇后/太上皇虽然含「皇」但不是「帝王」这一层）
EMPEROR_IDENT_EXCLUDE = set('''后妃 皇后 太后 妃嫔 太皇太后 皇太后 宗室 蒙古宗室
女真 满洲首领 蒙古首领 部落首领 外藩 外国君主 释教 方士 僧道'''.split())

# F1「身份归属他政权」标记表：identity 里出现这些词 -> 该人属他政权，
# 挂到本朝帝王名下必错。key = 朝代 id（三国用政权名 魏/蜀/吴）。
# ⚠ 三国的 dynasty_id 统一是 'three-kingdoms'，所以另设 魏/蜀/吴 三个 key。
ENEMY_MARK = {
    'song':  ['辽将', '辽臣', '辽主', '金将', '金臣', '金主', '西夏', '蒙古', '女真', '契丹'],
    'liao':  ['宋将', '宋臣', '宋主', '金将', '金臣', '西夏'],
    'jurchen': ['宋将', '宋臣', '宋主', '辽将', '辽臣', '西夏', '蒙古'],
    'yuan':  ['宋将', '宋臣', '金将', '金臣', '辽将', '西夏'],
    'ming':  ['北元', '蒙古', '鞑靼', '瓦剌', '女真', '兀良哈'],
    'qing':  ['明将', '明臣', '明主', '蒙古', '准噶尔'],
    'tang':  ['吐蕃', '突骑施', '契丹', '渤海'],
    'jin':   [],
    'sui':   ['突厥', '吐谷浑'],
    'han':   ['匈奴', '西域'],
    'pre-qin': ['秦将', '秦臣'],
    'five-dynasties': [],
    'northern-southern': ['魏将', '魏臣', '东魏', '西魏', '北齐', '北周', '南齐', '南梁'],
    # ---- 三国：按政权 ----
    '魏': ['蜀将', '蜀臣', '吴将', '吴臣', '公孙渊将', '公孙渊校尉', '公孙渊'],
    '蜀': ['魏将', '魏臣', '吴将', '吴臣', '公孙渊'],
    '吴': ['魏将', '魏臣', '蜀将', '蜀臣', '公孙渊将', '公孙渊校尉', '公孙渊'],
}


def polity_of(sub_book, dy):
    """列传子书 -> 政权 key（三国按 魏/蜀/吴 分，其余用朝代 id）。"""
    if sub_book.startswith('三国志·'):
        return sub_book[-1]
    return dy


def is_emperor_ident(ident):
    """identity 是否表示「君主/帝王」这一层身份。"""
    if not ident:
        return False
    if ident in EMPEROR_IDENT_EXCLUDE:
        return False
    return bool(RE_EMPEROR_IDENT.search(ident))

# 官职线索词：授官动词的宾语（授官动词必须带官职，否则「朱泚乘之为乱」也命中）
OFFICE_CUE = re.compile(r'(尚书|侍郎|郎中|员外郎|给事中|中书令|门下|尚书省|枢密|'
                         r'御史|丞相|宰相|太尉|司徒|司空|尚书令|知州|知县|县令|太守|'
                         r'刺史|长史|司马|主簿|县丞|总管|都统|指挥使|节度使|观察使|'
                         r'转运使|经略使|宣抚使|安抚使|招讨使|巡抚|巡按|布政使|按察使|'
                         r'学政|提学|教谕|教授|祭酒|博士|著作|修撰|编修|侍读|侍讲|'
                         r'留守|行军|元帅|将军|都督|监军|参军|书记|都监|副使|同知|'
                         r'府尹|知府|通判|推官|仓官|盐官|宪司|台谏|馆阁|庶子|国子|'
                         r'中官|内官|宦官|太监|女官|亲军|神机|五军|三千|神策|羽林|龙武|禁军)')
# 姓氏 + 氏（女性称谓，不是人名实体）
_SURNAMES = ('赵钱孙李周吴郑王冯陈褚卫蒋沈韩杨朱秦尤许何吕施张孔曹严华金魏陶姜'
             '戚谢邹喻柏水窦章云苏潘葛奚范彭郎鲁韦昌马苗凤花方俞任袁柳酆鲍史唐'
             '费廉岑薛雷贺倪汤滕殷罗毕郝邬安常乐于时傅皮卞齐康伍余元卜顾孟平黄'
             '和穆萧尹姚邵湛汪祁毛禹狄米贝明臧计伏成戴谈宋茅庞熊纪舒屈项祝董梁'
             '杜阮蓝闵席季麻强贾路娄危江童颜郭梅盛林刁钟徐邱骆高夏蔡田樊胡凌霍虞'
             '万支柯昝管卢莫经房裘缪干解应宗丁宣贲邓郁单杭洪包诸左石崔吉钮龚'
             '程嵇邢滑裴陆荣翁荀羊惠甄曲家封芮羿储靳汲邴糜松井段富巫乌焦巴弓'
             '牧隗山谷车侯宓蓬全郗班仰秋仲伊宫宁仇栾暴甘钭厉戎祖武符刘景詹束龙'
             '叶幸司韶郜黎蓟薄印宿白怀蒲邰从鄂索咸籍赖卓蔺屠蒙池乔阴郁胥能苍双闻'
             '莘党翟谭贡劳逄姬申扶堵冉宰郦雍却璩桑桂濮牛寿通边扈燕冀郏浦尚农'
             '温别庄晏柴瞿阎充慕连茹习宦艾鱼容向古易慎戈廖庾终暨居衡步都耿满弘'
             '匡国文寇广禄阙东欧殳沃利蔚越夔隆师巩厍聂晁勾敖融冷訾辛阚那简饶空曾'
             '毋沙乜养鞠须丰巢关蒯相查后荆红游竺权逯盖益桓公')
RE_SHI = re.compile('^[' + _SURNAMES + r']氏$')

# 追述信号：段中出现这些词，说明在讲更早的时代，语境帝王的判定不可靠。
# ⚠ 不能把单字「初」放进来 —— 古文里「初」= 起初，几乎每段都有，
#   实测会让整本书的候选全被误杀（三国志本纪列传候选 252 -> 0）。
RE_RECALL = re.compile(r'(少时|少小|少长|尝为|尝|向时|向年|旧时|往时|既而|前代|'
                        r'前朝|高祖之时|太祖之时|逮|迨|其先|厥先|先帝|高宗时)')

# 死亡/篡位语境（沿用本纪侧已验证的规则）
RE_NEG_KILL = re.compile(r'[斩诛杀弒殁][其]?[^，。；、]{0,6}')
RE_NEG_USURP = re.compile(r'(自立|共立|群僚共立|羣僚共立|遂即位|即皇帝位|拥立)[^，。]{0,12}')
RE_NEG_DIE = re.compile(r'所[弒殺誅殁]|被[杀殺]|[遇殞]害|死於|殁於|殞於')

# 强授官动词 —— 主体名邻近必须出现其一，否则不建边。
# ⚠ 「为/為」须排除「以为/名为/所为/为人/为时」等非授官用法；
# ⚠ 不用「以/出/入/兼/领」等泛词（实测会让约束完全失效）。
GRANT_RE = re.compile(
    r'(?:授|拜|封|除|遷|迁|徙|署|擢|任|加|貶|贬|升|晉|晋|進|进|充|置|'
    r'賜|赐|命|宣|遣|罷|罢|召|起復|起复|進位|进位|進階|进阶|'
    r'(?<!以)(?:為|为)(?!时|時|人|言|名|此|之|故|是|由|所|日|月|年|矣))'
)
# 强动词：本身即足以表明「授官」，无需官职宾语佐证。
# ⚠ 不含「遣/召/宣/罢」——古文里「遣X」= 派 X 去做事，「召X」= 召见，
#   都不是授官（实测「俺答阿不孩复遣使款大同」被误判成嘉靖朝臣子）。
GRANT_STRONG = re.compile(
    r'(?:授|拜|封|除|遷|迁|徙|署|擢|任|貶|贬|升|晉|晋|進|进|充|置|'
    r'賜|赐|補|补|改授|改|領|领|任|擢用|簡|简)')
# 弱动词（须在主体名之前）：「帝命X」「遣X」「宣X」
GRANT_WEAK_PRE = re.compile(r'(?:命|宣|遣|罷|罢|召|起復|起复|進位|进位|進階|进阶)')
# 弱动词（可前可后，须有官职宾语佐证）：「X为Y」「X兼某职」
GRANT_WEAK_POST = re.compile(r'(?:為|为|兼|作|預|预)')


def t2s(s):
    if not s:
        return ''
    s = s.strip()
    if _cc is None:
        return s
    return _cc.convert(s)


# ───────────────────────── 年号 / 年份 ─────────────────────────

CN_NUM = {'元': 1, '一': 1, '二': 2, '三': 3, '四': 4, '五': 5,
           '六': 6, '七': 7, '八': 8, '九': 9, '十': 10, '百': 100}


def cn2int(s):
    """中文数字转整数（支持 一~九十九、百）。"""
    if not s:
        return None
    if s == '元':
        return 1
    if '百' in s:
        a, _, b = s.partition('百')
        hi = CN_NUM.get(a, 1) if a else 1
        rest = b
        return hi * 100 + (cn2int(rest) or 0)
    if '十' in s:
        a, _, b = s.partition('十')
        hi = CN_NUM.get(a, 1) if a else 1
        lo = CN_NUM.get(b, 0) if b else 0
        return hi * 10 + lo
    if len(s) == 1:
        return CN_NUM.get(s)
    return None


def build_era_index(book):
    """该书的年号 -> (首年, 在位帝王规范名)，按首年排序。"""
    tbl = E.BOOK_ERA.get(book, {})
    out = []
    for era, first in tbl.items():
        who = E.owner_of(era, None, book)
        out.append((t2s(era), first, who))
    out.sort(key=lambda x: x[1])
    return out


def era_bounds(era_index):
    """年号 -> (首年, 末年)。末年 = 下一个年号首年 - 1；末年缺失时用 REIGN 推。"""
    b = {}
    for i, (era, first, who) in enumerate(era_index):
        if i + 1 < len(era_index):
            last = era_index[i + 1][1] - 1
        else:
            last = None
            if who:
                for lo, hi in (E.REIGN.get(who) or []):
                    if lo <= first <= hi:
                        last = hi
                        break
        b[era] = (first, last)
    return b


def ruler_at_year(book, year, era_index):
    """绝对年 -> 该年在位帝王规范名。

    优先用该书年号表定位（年号覆盖区间内，其 owner 即在位帝）；
    年号表不覆盖时，回退到 REIGN 的在位期区间。
    """
    if year is None:
        return None
    # 1) 年号表：找最后一个 first <= year 的年号
    prev = None
    for era, first, who in era_index:
        if first <= year:
            prev = (era, first, who)
        else:
            break
    if prev:
        era, first, who = prev
        if who:
            for lo, hi in (E.REIGN.get(who) or []):
                if lo <= year <= hi:
                    return who
    # 2) 回退：遍历该书年号表的 owner 的在位期
    for era, first, who in era_index:
        if not who:
            continue
        for lo, hi in (E.REIGN.get(who) or []):
            if lo <= year <= hi:
                return who
    return None


def find_era_hits(text, era_index):
    """在文本中找 (位置, 年号, 年数, 首年, 归属帝)；用年号表做最长匹配，避免正则切分错误。

    按年号首字分桶，只在首字命中处比对，避免 O(len(text) × 年号数)。
    """
    hits = []
    by_first = {}
    for era, first, who in era_index:
        if era:
            by_first.setdefault(era[0], []).append((era, first, who))
    i = 0
    n = len(text)
    while i < n:
        grp = by_first.get(text[i])
        if not grp:
            i += 1
            continue
        best = None
        for era, first, who in grp:
            if text.startswith(era, i) and (best is None or len(era) > len(best[0])):
                best = (era, first, who)
        if best:
            era, first, who = best
            j = i + len(era)
            m = re.match(r'([元一二三四五六七八九十百]{1,4})年', text[j:])
            if m:
                y = cn2int(m.group(1))
                if y is not None:
                    hits.append((i, era, y, first, who))
                    i = j + m.end()
                    continue
            i = j
            continue
        i += 1
    return hits


RE_ABS_YEAR = re.compile(r'(?<![元一二三四五六七八九十百])([元一二三四五六七八九十百]{1,3})年')
RE_REL = re.compile(r'(是岁|是歲|明年|次年|翌年|后一年|後一年)')


def build_timeline(texts, book, era_index):
    """段落序列 -> 每段的 (绝对年 or None, 年号, 该年帝王)。

    规则（关键）：
      1) 段内绝对年号 -> year = 该年号首年 + N - 1，并钳位到该年号有效期
         （「嘉靖四十七年」超出嘉靖（45 年）-> 钳到嘉靖末年，交给 ruler_at_year
           判定是否已换帝）
      2) 相对年号（「是岁/明年」）-> year = 上一锚点 + 1
      3) 裸年（「三年」）-> year = **当前年号首年 + N - 1**
         ⚠ 不是 prev_year + N - 1。古文里裸年指「本朝第 N 年」，
           上一锚点年可能是另一个年号的年份（实测：清史稿「三十三年」若
           继承到「嘉庆十三年」=1808，会把乾隆三十三年的傅恒误挂到仁宗）
      4) 无标记段 -> 继承最近锚点（标记为 '继承'）
    """
    out = []
    bounds = era_bounds(era_index)
    prev_year = None
    cur_era = None          # 最近出现的年号（不论年份是否连续）
    for idx, t in enumerate(texts):
        hits = find_era_hits(t, era_index)
        year = None
        era = None
        how = ''
        if hits:
            pos, era, n, first, who = hits[0]
            year = first + n - 1
            cur_era = era
            how = '年号'
        else:
            m = RE_REL.search(t)
            if m and prev_year is not None:
                year = prev_year + (2 if m.group(1) in ('次年', '翌年', '后一年', '後一年') else 1)
                era = cur_era
                how = '相对'
            else:
                m2 = RE_ABS_YEAR.search(t)
                if m2 and cur_era is not None:
                    n = cn2int(m2.group(1))
                    if n is not None and 1 <= n <= 60:
                        year = bounds.get(cur_era, (None, None))[0] + n - 1
                        era = cur_era
                        how = '裸年'
        # 年号有效期钳位
        if year is not None and era:
            lo, hi = bounds.get(era, (None, None))
            if hi and year > hi:
                year = hi
        if year is not None:
            prev_year = year
        ruler = ruler_at_year(book, year, era_index) if year is not None else None
        out.append({'idx': idx, 'year': year, 'era': era, 'how': how,
                    'ruler': ruler, 'inherited': how == '',
                    'hits': hits})
    return out


# ───────────────────────── 人名识别 ─────────────────────────

def load_lexicon(con):
    """人名词典：name(繁简归一) -> set(person_id)。排除泛称实体。

    同时产出两张**数据驱动**的黑名单：
      * MORTAL —— 所有 identity='帝王' 实体的名字面（庙号/帝号/尊号）。
        「天祚」「兴宗」「章宗」这类在库里是独立的 person，但它们指向的是
        帝王本人，不能作为「臣下」主体（否则会把「天祚手书」误挂成臣下）。
      * OFFICE —— identity 值里形如职位的词（侍郎/御史/总兵/副留守…）。
        这些在库里也是独立 person，是关系挖掘的最大噪声源。
    """
    lex = collections.defaultdict(set)
    mortal = set()
    office = set()
    for r in con.execute('SELECT person_id, canonical_name, aliases, note, identity FROM person'):
        note = r['note'] or ''
        if '泛称' in note or '非具体人物' in note:
            continue
        ident = (r['identity'] or '').strip()
        if is_emperor_ident(ident):
            for n in {r['canonical_name']} | _alias_set(r['aliases']):
                n = (n or '').strip()
                if n:
                    mortal.add(t2s(n))
        elif ident and len(ident) <= 5 and ident[-1] in OFFICE_TAIL:
            office.add(t2s(ident))
        cands = {r['canonical_name']} | _alias_set(r['aliases'])
        for n in cands:
            n = (n or '').strip()
            if not n:
                continue
            m = re.match(r'^([^（(]{2,8})[（(]', n)
            if m and len(m.group(1)) >= 2:
                lex[t2s(m.group(1))].add(r['person_id'])
            if len(n) >= 2:
                lex[t2s(n)].add(r['person_id'])
    for w in STOPWORDS:
        lex.pop(w, None)
    # 按首字分桶（长度降序，保证长名优先）
    by_first = collections.defaultdict(list)
    for nm in sorted(lex.keys(), key=len, reverse=True):
        by_first[nm[0]].append(nm)
    return lex, by_first, mortal, office


def _alias_set(raw):
    try:
        return set(json.loads(raw or '[]'))
    except Exception:
        return set()


# 职位名黑名单：库内 person 表混入了大量职位实体（identity 为 NULL，
# 如「尚书郎」「副留守」），它们不是人，命中即误判。
POSITION_NAME = set('''尚书 侍郎 郎中 员外郎 舍人 给事中 中书令 门下 枢密 御史 丞相 宰相
太尉 司徒 司空 尚书令 知州 知县 县令 太守 刺史 长史 司马 主簿 县丞 总管 都统
指挥使 节度使 观察使 转运使 经略使 宣抚使 安抚使 招讨使 巡抚 巡按 布政使 按察使
学政 提学 教谕 教授 祭酒 博士 著作 修撰 编修 侍读 侍讲 留守 行军 元帅 将军 都督
监军 参军 书记 都监 副使 同知 府尹 知府 通判 推官 仓官 盐官 宪司 台谏 馆阁 庶子
国子 中官 内官 宦官 太监 女官 亲军 神机 五军 三千 神策 羽林 龙武 禁军 尚书郎
奉御 少监 太仆 宗正 殿中 散骑 羽林郎 门下省 尚书省 御史台 中书省 枢密院 国子监
太常 光禄 鸿胪 卫尉 宗人 大理 刑部 吏部 礼部 兵部 工部 户部 刑部 户曹 兵曹
礼曹 祠部 主客 膳部 太医 太医令 将作 军器 少府 符宝 太仆寺 光禄寺 鸿胪寺
'''.split())


def is_bad_subject(nm):
    """判断这个名字面是否不能作为「关系主体」（泛称 / 庙号 / 封号 / 姓氏+氏）。"""
    if not nm or len(nm) < 2:
        return True
    if nm in TEMPLE_NAME or nm in STOPWORDS or nm in VAGUE_PRON:
        return True
    if nm in _MORTAL:
        return True          # 天祚 / 兴宗 / 章宗 —— 帝王本人的庙号
    if len(nm) <= 3 and nm[-1] in TITLE_SUFFIX:
        return True          # 宋国王 / 魏王 / 天祚皇帝
    if nm[-1] in TITLE_SUFFIX and len(nm) >= 4:
        return True          # 柳城郡王 / 平阳郡公
    if nm in _ETHNIC:
        return True          # 夏 / 女直 / 契丹
    if nm in _OFFICE:
        return True          # 侍郎 / 御史 / 总兵 / 副留守
    if nm in POSITION_NAME:
        return True          # 尚书郎 / 员外郎 / 奉御
    if nm in _PLACE_NAME:
        return True          # 荆州 / 幽州（库内误建的地名实体）
    if RE_SHI.match(nm):
        return True          # 刘氏 / 马氏
    if len(nm) == 2 and nm[-1] == '子':
        return True          # 诸侯 / 有子 / 不齐
    return False


# 封号前缀字（「恭亲王常宁」里的「王常」是封号+名的一部分）
_PRINCE_PREFIX = set('亲国郡县大小上下前后安定泰建广济庆怀庄献英武昭宣恭康端定'
                      '简平宁崇康庄懿德昭穆庄常永').__iter__()
# 族称（不是人名实体）
_ETHNIC = set('夏 宋 金 辽 契丹 女真 女直 蒙古 汉 胡 虏 夷 蕃 番 西夏 党项 渤海 吐蕃'
               '高丽 倭 日本 琉球 安南 交趾 吐谷浑 突厥 回鹘 黠戛斯 达靼 鞑靼 秃发 乞伏'
               '乌桓 鲜卑 羯 氐 羌 匈奴 乌孙 楼烦 屠各 氐族').__iter__()
# 数据驱动黑名单（由 load_lexicon 从库内反查填充）
_MORTAL = set()
_OFFICE = set()
_PLACE_NAME = set()
# 地名用法：主体名前后紧邻这些动词/方位词 -> 该名字在句中作地名用
RE_PLACE_USE_BEFORE = re.compile(r'(取|进|克|复|陷|据|略|定|拔|攻|围|守|收|降|还|至|抵|出|入|自|往|返|奔|趋|失|弃|近|临|抵|抵)$')
RE_PLACE_USE_AFTER = re.compile(r'^(人|军|兵|城|县|州|府|道|关|路|驿|镇|部|郡|边|郡兵|守|屯)')
# 亲属语境：主体名附近出现这些 -> 是被提及的亲属（皇弟/皇太弟），不是任职臣子
RE_KIN_CTX = re.compile(r'(皇弟|皇太弟|皇太子|皇孙|皇兄|皇叔|皇伯|皇考|王兄|王弟|'
                         r'世子|太弟|太保|国弟|国兄|从子|从兄|从弟|兄弟)')
# 敌对 / 动乱语境
RE_HOSTILE = re.compile(r'(贼|寇|叛|反|盗|匪|作乱|犯上|啸聚|剽掠|攻劫|'
                         r'起事|谋反|谋逆|叛逆|敌国|北虏|南蛮|西戎|东夷|外敌)')
# 亲属提及（「祖之父」式的被提及者不是任职者）
RE_KIN_REF = re.compile(r'(之子|之孙|之女|之侄|之弟|之兄|之孙|之姪)$')
# 地名 / 部族后缀
RE_GEO_SUF = re.compile(r'(敌烈部|部|族|地|界|海|山|水|河|关|隘|郡|州|县|城|堡|寨|营|司|卫)$')
# 外藩 / 敌国交涉语境：对方不是本朝臣子
# ⚠ 不含「归附/入贡/来朝」——归附者确实成为本朝臣子，来朝者是藩属。
RE_DIPLO = re.compile(r'(求和|乞和|请和|乞臣|称臣|请降|叛)')
# 敌对军事语境：「以抗我军」「伐我」「入寇」——对方是敌军，不是臣子
RE_ENEMY_MIL = re.compile(r'(抗我|拒我|伐我|攻我|犯我|入寇|侵掠|掠我|拒命|'
                           r'桀骜|不庭|负恩|携贰)')
# 敌方统帅句式：「X遣其将」「X率其众」
RE_ENEMY_LEAD = re.compile(r'^(遣其将|遣其兵|率其众|帅其众|令其将|引其众|率众|引兵)')


def ctx_reject(t, pos, nm):
    """上下文消歧：判断该人名匹配是否只是分词切错的碎片 / 亲属提及 / 敌对方。

    返回拒绝原因字符串；None 表示通过。
    """
    before = t[max(0, pos - 3):pos]
    after = t[pos + len(nm):pos + len(nm) + 6]
    # R1 「姓 + 名」截断：「狄仁杰」被切成「仁杰」
    if len(nm) == 2 and before and before[-1] in _SURNAMES:
        return '姓+名截断'
    # R1b 「字子文」——「子文」是名不是人
    if before.endswith('字'):
        return '表字非人'
    # R3 封号前缀：「恭亲王常宁」被切成「王常」
    if nm[0] in TITLE_SUFFIX and before and before[-1] in _PRINCE_PREFIX:
        return '封号片段'
    # R4 敌对 / 动乱语境
    if RE_HOSTILE.search(t[max(0, pos - 12):pos + len(nm) + 12]):
        return '敌对语境'
    # R5 亲属提及：「祖之父」
    if RE_KIN_REF.search(t[pos:pos + len(nm) + 3]):
        return '亲属提及'
    # R6 地名 / 部族名
    if RE_GEO_SUF.search(after) or RE_GEO_SUF.search(t[pos + len(nm):pos + len(nm) + 10]):
        return '地名部族'
    # R7 地名用法（「进取常德」「克复河套」中的地名不是人）
    if RE_PLACE_USE_BEFORE.search(before) or RE_PLACE_USE_AFTER.match(after):
        return '地名用法'
    # R8 亲属语境（「皇弟隆庆为先锋」中的隆庆是帝弟，不是臣子）
    if RE_KIN_CTX.search(t[max(0, pos - 8):pos + len(nm) + 8]):
        return '亲属语境'
    # R9 敌对军事语境（「高丽将康肇以抗我军」）
    if RE_ENEMY_MIL.search(t[max(0, pos - 20):pos + len(nm) + 20]):
        return '敌军语境'
    # R10 敌方统帅（「噶尔丹策零遣其将大策零敦多卜」）
    if RE_ENEMY_LEAD.match(after):
        return '敌方统帅'
    return None


CLOSE_PUNCT = '，。；：！？、,.;:!?'


def clause_of(t, pos, end_pos):
    """取 pos..end_pos 所在分句的 [start, stop) 区间（不跨句读）。"""
    start = 0
    for i in range(pos - 1, -1, -1):
        if t[i] in CLOSE_PUNCT:
            start = i + 1
            break
    stop = len(t)
    for i in range(end_pos, len(t)):
        if t[i] in CLOSE_PUNCT:
            stop = i
            break
    return start, stop


def has_grant_near(t, pos, nm):
    """主体名同一分句内、且距其 ≤6 字处有授官动词 -> True。

    分级放行（实测：全线要求官职宾语会把候选从 3026 砍到 814）：
      * 强动词（授/拜/擢/迁/命/赐…）—— 本身即表明授官，直接放行
      * 弱动词（为/兼/领/作…）        —— 必须另有官职宾语佐证，
        否则「朱泚乘之为乱」「子为之乱」这类也会命中

    ⚠ 窗口跨句读会引入大量伪关系：实测「习烈复为其下所杀」「始祖兄阿古乃
      留高丽中」里的「为」不是授官，误把敌将/祖先挂成臣子。
    """
    start, stop = clause_of(t, pos, pos + len(nm))
    clause = t[start:stop]
    rel = pos - start
    # 强动词：必须在主体名**之前**（授X / 拜X / 擢X）
    for m in GRANT_STRONG.finditer(clause):
        d = m.start() - rel
        if -6 <= d <= 0:
            return True
    # 弱动词（须在前）：帝命X / 遣X / 宣X
    for m in GRANT_WEAK_PRE.finditer(clause):
        d = m.start() - rel
        if -6 <= d <= 0:
            return True
    # 「为/兼/作」可后置（X为Y），但必须另有官职宾语佐证
    for m in GRANT_WEAK_POST.finditer(clause):
        if abs(m.start() - rel) <= 6 and OFFICE_CUE.search(clause):
            return True
    return False


def clip_sentence(t, pos, nm, pad=14):
    """截取含主体名的最小片段，且不跨越句读。"""
    lo = max(0, pos - pad)
    hi = min(len(t), pos + len(nm) + pad)
    for i in range(pos - 1, lo - 1, -1):
        if t[i] in '，。；：！？、,.;:!?':
            lo = i + 1
            break
    for i in range(pos + len(nm), hi):
        if t[i] in '，。；：！？、,.;:!?':
            hi = i
            break
    return t[lo:hi]


# ───────────────────────── 共享消歧规则（2026-11-20 第 9 轮）─────────────────
# 抽样核验发现的三类残余噪声（列传 28 条抽样错 3 条，本纪 30 条抽样错 6 条）：
#
# R-S1 叛军/敌属武装的「部将」：「七年复参张辅军讨简定」—— 简定是元末
#      起义头目，与朱元璋是敌对关系，不是君臣。阵营/年代都不明者不建边。
REBEL_MARK = re.compile(r'(部将|部帅|叛将|叛帅|贼将|贼帅|流寇|叛军|贼众|义军)')

# R-S2 帝后/宗女：「冊命皇后雍吉剌氏」「賜雪雪的斤公主鈔千錠」
#      —— 帝后是**配偶**关系，应走「关系.亲属」，不该进「关系.君臣」。
IMPERIAL_WOMAN = re.compile(
    r'(皇后|公主|太后|贵妃|貴人|皇女|后妃|帝后|郡主|县主|大长公主|长公主)')


def has_longer_person(text, pos, nm, lex):
    """原文该位置是否存在**包含 nm 的更长库内人名** -> nm 是被截断的片段。

    例：「完者帖木兒」被切成「完者」、「塔尔巴哈台」被切成「巴哈」。
    只在同一位置（窗口内）出现更长人名时才判截断，因此不会误伤
    「库里有李宗望但原文写的是李宗」这类情况。
    lex 应为**只含规范名**的词典（别名污染重，不能用）。
    """
    L = max(0, pos - 3)
    R = min(len(text), pos + len(nm) + 4)
    if R - L <= len(nm):
        return False
    w = t2s(text[L:R])
    nm_s = t2s(nm)
    for i in range(len(w)):
        for ln in range(min(8, len(w) - i), len(nm), -1):
            cand = w[i:i + ln]
            if cand in lex and nm_s in cand:
                return True
    return False


def is_rebel(ident, qual):
    """主体是否属叛军/敌属武装（identity 或消歧限定语命中）。"""
    return bool(REBEL_MARK.search(ident or '') or REBEL_MARK.search(qual or ''))


def is_imperial_woman(nm, ident, text, pos):
    """主体是否是帝后/宗女（不应作「臣下」）。

    ⚠ 身份词必须与名字**紧邻**（前 3 字 / 后 2 字），否则会误伤：
    「命某官赐某物、其女封公主」这类句子里，名字离「公主」稍远。
    """
    if (ident or '') == '后妃' or nm.endswith('氏'):
        return True
    if IMPERIAL_WOMAN.search(text[max(0, pos - 3):pos]):
        return True
    if IMPERIAL_WOMAN.search(text[pos + len(nm):pos + len(nm) + 2]):
        return True
    return False


def load_qual_map(con):
    """person_id -> (identity, 消歧限定语)。"""
    out = {}
    for pid, cn, ident in con.execute(
            'SELECT person_id, canonical_name, identity FROM person'):
        ident = (ident or '').strip()
        qual = ''
        m = re.match(r'^[^（(]{2,8}[（(]([^）)]*)[）)]', cn or '')
        if m:
            qual = m.group(1)
        out[pid] = (ident, qual)
    return out


def load_canonical_lex(con):
    """只含规范名的词典（简体）—— 用于截断检测，别名污染重不能用。"""
    lex = set()
    for (nm,) in con.execute('SELECT canonical_name FROM person'):
        nm = (nm or '').strip()
        if len(nm) < 2:
            continue
        m = re.match(r'^([^（(]{2,8})[（(]', nm)
        core = m.group(1) if m else nm
        if len(core) >= 2:
            lex.add(t2s(core))
    return lex


def load_place_office_lex(con):
    """地名 + 官职词的集合（简体）—— 用于「专名碎片」检测。"""
    names = set()
    for nm, mod in con.execute('SELECT name, name_modern FROM place'):
        for s in (nm, mod):
            s = (s or '').strip()
            if len(s) >= 2:
                names.add(t2s(s))
    for s in POSITION_NAME:
        names.add(t2s(s))
    return names


def in_place_or_office(text, pos, nm, po_set):
    """该位置的名字是否是**地名/官职专名的内部片段**。

    例：「改瀚海都护府为安北都护府」切出「海都」—— 它是地名「瀚海都护府」的
    内部片段，不是人名。窗口内若存在包含 nm 的更长专名，即判定为碎片。
    """
    L = max(0, pos - 2)
    R = min(len(text), pos + len(nm) + 7)
    w = t2s(text[L:R])
    nm_s = t2s(nm)
    for i in range(len(w)):
        for ln in range(min(9, len(w) - i), len(nm), -1):
            cand = w[i:i + ln]
            if cand in po_set and nm_s in cand:
                return True
    return False


# 主体名后紧跟官职词 -> 该名是**官职名的构词成分**（如「骤升荣禄大夫」里的「荣禄」）。
# 中文正式语序是「官职 + 人名」（「散騎常侍裴豪」），名后跟官职 = 反过来 -> 碎片。
TITLE_TAIL = re.compile(
    r'^(?:大夫|将军|都督|刺史|太守|令|使|郎|侍郎|尚书|丞|尉|帅|监|长史|'
    r'司|院|部|寺|府|军|卫|营|指挥使|总管|总兵|知府|知县|通判|推官|'
    r'節度使|观察使|转运使|经略使|宣抚使|安抚使|招讨使|布政使|'
    r'按察使|学政|教授|谕示|侍读|侍讲|学士|供奉|直阁)')


def name_is_office_fragment(text, pos, nm):
    """名后紧跟官职词 -> 疑似官职名碎片。"""
    tail = text[pos + len(nm):pos + len(nm) + 6]
    return bool(TITLE_TAIL.match(tail))


def find_persons(text, lex, by_len):
    """在文本中识别人名（长名优先、去重叠）。

    按首字分桶，只在首字命中处比对，避免 O(len(text) × 人名词数)。
    """
    hits = []
    i = 0
    n = len(text)
    while i < n:
        grp = by_len.get(text[i])
        if not grp:
            i += 1
            continue
        best = None
        for nm in grp:
            if len(nm) < 2 or len(nm) > 6:
                continue
            if text.startswith(nm, i) and (best is None or len(nm) > len(best[0])):
                best = (nm, lex[nm])
        if best:
            nm, pids = best
            hits.append((i, nm, pids))
            i += len(nm)
            continue
        i += 1
    # 长名优先去重叠
    hits.sort(key=lambda x: (-len(x[1]), x[0]))
    kept, used = [], []
    for i, nm, pids in hits:
        if any(not (i + len(nm) <= u or i >= u + l) for u, l in used):
            continue
        kept.append((i, nm, pids))
        used.append((i, len(nm)))
    return kept


# ───────────────────────── 采集 ─────────────────────────

def collect(con, verbose=True):
    mapping = {}
    # 帝王规范名 -> person_id
    for r in con.execute('SELECT person_id, canonical_name FROM person'):
        mapping.setdefault(t2s(r['canonical_name']), r['person_id'])

    lex, by_first, mortal, office = load_lexicon(con)
    _MORTAL.clear(); _MORTAL.update(mortal)
    _OFFICE.clear(); _OFFICE.update(office)
    # 库内被误建成 person 的地名实体（identity 为空/其他，且 place 表里有同名的）
    _PLACE_NAME.clear()
    for (nm,) in con.execute(
            "SELECT p.canonical_name FROM person p JOIN place pl ON pl.name = p.canonical_name "
            "WHERE p.identity IS NULL OR p.identity = '其他'"):
        _PLACE_NAME.add(t2s(nm))
    print(f'[词典] 人名 {len(lex)} 条面｜帝王庙号 {len(_MORTAL)}｜职位实体 {len(_OFFICE)}'
          f'｜误建地名 {len(_PLACE_NAME)}')
    # 反向索引：person_id -> 名字集合（用于判定帝王名是否出现在段内）
    pid_names = collections.defaultdict(set)
    for nm, pids in lex.items():
        for pid in pids:
            pid_names[pid].add(nm)

    # 已知泛称实体
    generic = set()
    for pid, note in con.execute('SELECT person_id, note FROM person WHERE note IS NOT NULL'):
        if '泛称' in note or '非具体人物' in note:
            generic.add(pid)

    # 人物朝代
    pdy = {}
    for pid, dy in con.execute('SELECT person_id, dynasty_id FROM person'):
        if dy:
            pdy[pid] = dy
    # 人物 identity（F1 判据用）+ 消歧限定语
    ident_of = {}
    for pid, ident in con.execute('SELECT person_id, identity FROM person'):
        ident_of[pid] = (ident or '').strip()
    qual_of = {pid: q for pid, (_, q) in load_qual_map(con).items()}
    # 只含规范名的词典（截断检测用；别名污染重，不能用别名词典）
    canon_lex = load_canonical_lex(con)
    # 地名 + 官职专名词典（专名碎片检测用）
    po_lex = load_place_office_lex(con)

    # 已有边（去重）。--merge / --rebuild 模式下本脚本旧产物会被清除，
    # 此处只取其它来源的边（IGNORE_OWN=True）；旧边中未被新规则覆盖的部分
    # 在写库后回填。干跑时同样按「已清除」口径模拟，保证干跑与实跑一致。
    have = set()
    if IGNORE_OWN:
        sql = ("SELECT r.from_id, r.to_id FROM relation r "
               "JOIN claim c ON c.claim_id=r.claim_id "
               "WHERE r.rel_type='关系.君臣' AND r.from_type='person' "
               "AND c.extractor!='build_bio_relations'")
    else:
        sql = ("SELECT from_id, to_id FROM relation "
               "WHERE rel_type='关系.君臣' AND from_type='person'")
    for a, b in con.execute(sql):
        have.add((a, b))

    plan = []
    stats = collections.Counter()
    per_book = collections.Counter()
    bstats = collections.defaultdict(collections.Counter)

    books = [b for b in BOOKS if b in E.BOOK_ERA or b == '三国志']
    for book in books:
        dy = BOOKS[book]
        era_index = build_era_index(book)
        vols = con.execute(
            "SELECT source_id, chapter_title FROM source WHERE book=? AND "
            "(chapter_title LIKE '%傳%' OR chapter_title LIKE '%传%') ORDER BY source_id",
            (book,)).fetchall()
        for (sid, ctitle) in vols:
            # 三国志卷题自带政权前缀（「魏书 …传」「蜀书 …传」「吴书 …传」），
            # 按前缀换用对应政权的年号表（虚拟书名「三国志·魏书」等）。
            # ⚠ 这里的空表判断必须放在 sub_book 之后 —— 三国志本身没有年号表。
            sub_book = book
            if book == '三国志':
                head = (ctitle or '').split()
                if head and head[0] in ('魏书', '蜀书', '吴书'):
                    sub_book = f'三国志·{head[0]}'
            sub_index = era_index if sub_book == book else build_era_index(sub_book)
            if not sub_index:
                continue
            ps = con.execute("SELECT passage_id, seq, text FROM passage "
                             "WHERE source_id=? ORDER BY seq", (sid,)).fetchall()
            if not ps:
                continue
            texts = [p['text'] or '' for p in ps]
            texts_s = [t2s(t) for t in texts]
            tl = build_timeline(texts_s, sub_book, sub_index)
            for pi, p in enumerate(ps):
                info = tl[pi]
                ruler_name = info['ruler']
                if not ruler_name or not info['year']:
                    stats['无年份/无帝王'] += 1; bstats[sub_book]['无年份/无帝王'] += 1
                    continue
                empid = mapping.get(ruler_name)
                if not empid:
                    stats['帝王未入库'] += 1; bstats[sub_book]['帝王未入库'] += 1
                    continue
                t = texts_s[pi]
                # 段内是否直接出现帝王名（决定证据强度）
                ruler_in_text = any(nm in t for nm in pid_names.get(empid, ()))
                # 追述信号 -> 段落语境不可靠
                if RE_RECALL.search(t[:40]):
                    stats['追述标记跳过'] += 1; bstats[sub_book]['追述标记跳过'] += 1
                    continue
                # 段内出现他朝年号 -> 追述他朝
                other_era = False
                for pos, era, n, first, who in info['hits']:
                    if who and who != ruler_name:
                        other_era = True
                        break
                if other_era:
                    stats['他朝年号跳过'] += 1; bstats[sub_book]['他朝年号跳过'] += 1
                    continue
                # 外藩/敌国交涉语境：来求和、乞称臣、纳贡 -> 对方不是本朝臣子
                if RE_DIPLO.search(t):
                    stats['外交语境跳过'] += 1; bstats[sub_book]['外交语境跳过'] += 1
                    continue
                # ⚠ 原来这里有一段「敌方统帅」段落级检查：
                #   `if RE_ENEMY_LEAD.search(t[pos + len(nm):pos + len(nm) + 8])`
                #   其中 pos/nm 取自**上一段**的循环残留（nm 甚至尚未定义），
                #   等于在随机偏移处匹配 —— 既误杀正常段、又漏掉真正的敌军段。
                #   逐候选的同类判定已在 ctx_reject() 的 R10 里做（after 窗口），此处删除。
                persons = find_persons(t, lex, by_first)
                if not persons:
                    stats['段内无人名'] += 1; bstats[sub_book]['段内无人名'] += 1
                    continue
                # 帝王别名在段内出现（用于 quote 判定）
                ruler_alias_hit = False
                for nm in pid_names.get(empid, ()):  # 该帝王的别名
                    if nm and nm in t:
                        ruler_alias_hit = True
                        break
                if ruler_in_text or ruler_alias_hit:
                    ruler_in_text = True
                for pos, nm, pids in persons:
                    if is_bad_subject(nm):
                        stats['泛称/封号主体'] += 1; bstats[sub_book]['泛称/封号主体'] += 1
                        continue
                    rej = ctx_reject(t, pos, nm)
                    if rej:
                        stats[rej] += 1
                        continue
                    for pid in pids:
                        if pid == empid or pid in generic:
                            stats['帝本人/泛称'] += 1; bstats[sub_book]['帝本人/泛称'] += 1
                            continue
                        pd = pdy.get(pid)
                        if pd and pd != dy:
                            stats['他朝人物跳过'] += 1; bstats[sub_book]['他朝人物跳过'] += 1
                            continue
                        # F1 身份归属他政权（数据驱动，精确率 100%）：
                        #   identity 里明写「魏将」「公孙渊将」「吴将为田豫所杀」的人，
                        #   挂到本朝帝王名下必错。判据用**当前卷的朝代**。
                        marks = ENEMY_MARK.get(polity_of(sub_book, dy), [])
                        if marks:
                            ident = ident_of.get(pid, '') or ''
                            qual = qual_of.get(pid, '') or ''
                            hit = next((w for w in marks if w in ident or w in qual), None)
                            if hit:
                                stats[f'身份他政权:{hit}'] += 1
                                bstats[sub_book][f'身份他政权:{hit}'] += 1
                                continue
                        # R-S1 叛军/敌属武装的部将 —— 阵营与年代都不明，不建边
                        if is_rebel(ident_of.get(pid, ''), qual_of.get(pid, '')):
                            stats['叛军/部将身份'] += 1
                            bstats[sub_book]['叛军/部将身份'] += 1
                            continue
                        # R-S2 帝后/宗女 —— 是配偶/血亲关系，不是「臣下」
                        if is_imperial_woman(nm, ident_of.get(pid, ''), t, pos):
                            stats['帝后/宗女'] += 1
                            bstats[sub_book]['帝后/宗女'] += 1
                            continue
                        # R-S3 名字被截断（「完者」实为「完者帖木兒」）
                        if has_longer_person(t, pos, nm, canon_lex):
                            stats['名字截断'] += 1
                            bstats[sub_book]['名字截断'] += 1
                            continue
                        # R-S4 地名/官职专名的内部片段（「瀚海都护府」切出「海都」）
                        if in_place_or_office(t, pos, nm, po_lex):
                            stats['专名碎片'] += 1
                            bstats[sub_book]['专名碎片'] += 1
                            continue
                        # R-S5 名后紧跟官职词 -> 疑似官职名的一部分（「荣禄大夫」）
                        if name_is_office_fragment(t, pos, nm):
                            stats['官职名碎片'] += 1
                            bstats[sub_book]['官职名碎片'] += 1
                            continue
                        if (pid, empid) in have:
                            stats['已有边'] += 1; bstats[sub_book]['已有边'] += 1
                            continue
                        # 负面语境
                        q = t
                        if RE_NEG_KILL.search(q) and nm in RE_NEG_KILL.search(q).group(0):
                            stats['负面语境'] += 1; bstats[sub_book]['负面语境'] += 1
                            continue
                        if RE_NEG_USURP.search(q) and nm in q:
                            seg_ok = False
                            for m in RE_NEG_USURP.finditer(q):
                                seg = q[max(0, m.start() - 14):m.end() + 14]
                                if nm in seg:
                                    seg_ok = True
                            if seg_ok:
                                stats['负面语境'] += 1; bstats[sub_book]['负面语境'] += 1
                                continue
                        if RE_NEG_DIE.search(q[max(0, pos - 6):pos + 14]):
                            stats['死亡语境'] += 1; bstats[sub_book]['死亡语境'] += 1
                            continue
                        # ⚠ 授官动词须在主体名邻近（前后各 14 字）。
                        #   段内任意人名都挂到帝王上是伪关系（「许国王寅底石六世孙」
                        #   里的祖先不是臣子；蒙古首领也不是明帝的臣子）。
                        near = q[max(0, pos - 14):pos + len(nm) + 14]
                        if not has_grant_near(q, pos, nm):
                            stats['主体旁无授官动词'] += 1; bstats[sub_book]['主体旁无授官动词'] += 1
                            continue
                        # 引文：取含主体名 + 授官动词的最小片段（不跨句读）
                        quote = clip_sentence(t, pos, nm)
                        if ruler_in_text:
                            ev = 'quote'
                        else:
                            ev = 'context'
                        plan.append({
                            'from_id': pid, 'to_id': empid, 'subj_name': nm,
                            'emp_name': ruler_name, 'source_id': sid,
                            'passage_id': p['passage_id'], 'seq': p['seq'],
                            'quote': quote, 'evidence': ev,
                            'dynasty': dy, 'year': info['year'], 'era': info['era'],
                            'how': info['how'] or '继承',
                        })
                        have.add((pid, empid))
                        per_book[sub_book] += 1
                        stats['候选边'] += 1; bstats[sub_book]['候选边'] += 1
                        break
    return plan, stats, per_book, bstats


# ───────────────────────── 写库 ─────────────────────────

def apply_plan(con, plan):
    import hashlib
    import datetime

    def md5(s):
        return hashlib.md5(s.encode('utf-8')).hexdigest()

    now = datetime.datetime.now().isoformat(timespec='seconds')
    n_claim = 0
    n_rel = 0
    seen_claim = set()
    for it in plan:
        quote = it['quote']
        claim_id = 'cl-' + md5(f"{it['from_id']}|关系.君臣|{it['to_id']}|{quote}")[:16]
        if claim_id in seen_claim:
            continue
        seen_claim.add(claim_id)
        ex_ = con.execute('SELECT 1 FROM claim WHERE claim_id=?', (claim_id,)).fetchone()
        if not ex_:
            con.execute(
                "INSERT INTO claim (claim_id, subject_type, subject_id, predicate, "
                "object_type, object_id, object_value, strength, quote, passage_id, "
                "source_id, stance, confidence, extractor, review_state, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (claim_id, 'person', it['from_id'], '关系.君臣', 'person', it['to_id'],
                 it['emp_name'], 0.8, quote, it['passage_id'], it['source_id'],
                 '语境推定' if it['evidence'] == 'context' else '文引证',
                 0.7 if it['evidence'] == 'context' else 0.85,
                 'build_bio_relations', 'auto', now))
            n_claim += 1
        rel_id = 'rel-' + md5(f"{it['from_id']}|关系.君臣|{it['to_id']}|{claim_id}")[:16]
        con.execute(
            "INSERT OR REPLACE INTO relation (relation_id, from_type, from_id, rel_type, "
            "to_type, to_id, claim_id, weight, source_id, dynasty_id, evidence_type) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (rel_id, 'person', it['from_id'], '关系.君臣', 'person', it['to_id'],
             claim_id, 0.8 if it['evidence'] == 'context' else 1.0,
             it['source_id'], it['dynasty'], it['evidence']))
        n_rel += 1
    con.commit()
    return n_claim, n_rel


def purge_own_edges(con):
    """删除本脚本此前写入的边与 claim（extractor='build_bio_relations'）。

    规则迭代后必须重建，否则新旧规则的产物会混在一起 ——
    「已有边去重」会让旧规则留下的噪声边挡住新规则。
    只动本脚本自己的产物，不碰其他来源的边。
    """
    cids = [r[0] for r in con.execute(
        "SELECT claim_id FROM claim WHERE extractor='build_bio_relations'")]
    if not cids:
        return 0, 0
    n_rel = 0
    for i in range(0, len(cids), 500):
        chunk = cids[i:i + 500]
        q = ','.join('?' * len(chunk))
        n_rel += con.execute(f"DELETE FROM relation WHERE claim_id IN ({q})", chunk).rowcount
    n_claim = con.execute("DELETE FROM claim WHERE extractor='build_bio_relations'").rowcount
    con.commit()
    return n_rel, n_claim


def snapshot_own_edges(con):
    """快照本脚本此前写入的边与 claim，供 --merge 模式在重建后回填。

    返回 (claims, rels)；均为 sqlite3.Row。
    """
    cids = [r[0] for r in con.execute(
        "SELECT claim_id FROM claim WHERE extractor='build_bio_relations'")]
    if not cids:
        return [], []
    claims, rels = [], []
    for i in range(0, len(cids), 500):
        chunk = cids[i:i + 500]
        q = ','.join('?' * len(chunk))
        claims.extend(con.execute(
            f"SELECT claim_id, subject_type, subject_id, predicate, object_type, object_id, "
            f"object_value, strength, quote, passage_id, source_id, stance, confidence, "
            f"extractor, review_state, created_at FROM claim WHERE claim_id IN ({q})",
            chunk).fetchall())
        rels.extend(con.execute(
            f"SELECT relation_id, from_type, from_id, rel_type, to_type, to_id, claim_id, "
            f"weight, source_id, dynasty_id, evidence_type FROM relation WHERE claim_id IN ({q})",
            chunk).fetchall())
    return claims, rels


def restore_edges(con, claims, rels, keep_pairs):
    """回填旧边中**未被新规则覆盖**的部分（按 person 对去重）。

    keep_pairs = 新规则已覆盖的 (from_id, to_id) 集合 —— 这些不再回填旧边，
    因为新规则的引文/证据强度更可靠。
    """
    rel_by_claim = {r[6]: r for r in rels}
    n_c = n_r = 0
    for c in claims:
        if c[0] not in rel_by_claim:
            continue
        con.execute(
            "INSERT OR REPLACE INTO claim (claim_id, subject_type, subject_id, predicate, "
            "object_type, object_id, object_value, strength, quote, passage_id, source_id, "
            "stance, confidence, extractor, review_state, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", tuple(c))
        n_c += 1
    for r in rels:
        if (r[2], r[5]) in keep_pairs:
            continue
        con.execute(
            "INSERT OR REPLACE INTO relation (relation_id, from_type, from_id, rel_type, "
            "to_type, to_id, claim_id, weight, source_id, dynasty_id, evidence_type) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)", tuple(r))
        n_r += 1
    con.commit()
    return n_c, n_r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--sample', type=int, default=0)
    ap.add_argument('--books', default='')
    ap.add_argument('--rebuild', action='store_true',
                    help='先删除本脚本此前写入的边/claim，再用当前规则重建')
    ap.add_argument('--merge', action='store_true',
                    help='重建 + 回填：清除旧产物后用新规则重建，'
                         '再把新规则未覆盖的旧边原样回填（旧∪新）')
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    # ⚠ purge 只允许在 --apply 时执行。干跑阶段任何 DELETE + COMMIT 都会毁库
    #   （曾发生：干跑 --merge 清掉 2,113 条旧边且不可回滚）。
    global IGNORE_OWN
    IGNORE_OWN = args.merge or args.rebuild
    old_claims, old_rels = [], []
    if args.apply and args.merge:
        old_claims, old_rels = snapshot_own_edges(con)
        print(f'[合并] 快照旧产物：claim {len(old_claims)} 条 / relation {len(old_rels)} 条')
        n_rel, n_claim = purge_own_edges(con)
        print(f'[合并] 已清除旧产物：relation {n_rel} 条 / claim {n_claim} 条')
    elif args.apply and args.rebuild:
        n_rel, n_claim = purge_own_edges(con)
        print(f'[重建] 已清除旧产物：relation {n_rel} 条 / claim {n_claim} 条')
    plan, stats, per_book, bstats = collect(con)

    print('=' * 68)
    print('列传帝王—臣下专项边 · 候选采集')
    print('=' * 68)
    for k, v in stats.most_common():
        print(f'  {k:<24} {v}')
    print(f'\n候选边 {len(plan)} 条')
    print('分书：', dict(per_book))
    ev = collections.Counter(p['evidence'] for p in plan)
    print('证据强度：', dict(ev))
    for bk in sorted(bstats):
        cs = bstats[bk]
        print(f'  [{bk}] 候选{cs["候选边"]}｜无年份{cs["无年份/无帝王"]}｜追述{cs["追述标记跳过"]}'
              f'｜他朝年号{cs["他朝年号跳过"]}｜外交{cs["外交语境跳过"]}'
              f'｜无授官动词{cs["主体旁无授官动词"]}｜他朝人物{cs["他朝人物跳过"]}'
              f'｜泛称{cs["泛称/封号主体"]}')
    print('覆盖帝王：', len(set(p['to_id'] for p in plan)),
          '｜覆盖臣下：', len(set(p['from_id'] for p in plan)))

    if args.sample:
        import random
        rnd = random.Random(20261120)
        by_book = collections.defaultdict(list)
        for p in plan:
            by_book[p['source_id'].split('-')[0]].append(p)
        for bk in sorted(by_book):
            lst = by_book[bk]
            n = min(args.sample, len(lst))
            print(f'\n===== {bk}（{len(lst)} 条中抽 {n}）=====')
            for it in rnd.sample(lst, n):
                print(f"  {it['source_id']} seq={it['seq']} {it['era']}年={it['year']} "
                      f"帝王={it['emp_name']} 证据={it['evidence']}")
                print(f"      {it['subj_name']} → {it['emp_name']}：{it['quote'][:96]}")

    if args.apply:
        n_claim, n_rel = apply_plan(con, plan)
        print(f'\n已写入：claim {n_claim} 条 / relation {n_rel} 条')
        if args.merge:
            new_pairs = {(p['from_id'], p['to_id']) for p in plan}
            rc, rr = restore_edges(con, old_claims, old_rels, new_pairs)
            print(f'[合并] 回填旧边：claim {rc} 条 / relation {rr} 条'
                  f'（新规则已覆盖 {len(new_pairs)} 对）')
        print('relation 总数', con.execute('SELECT count(*) FROM relation').fetchone()[0])
    else:
        print('\n（干跑，未写库；加 --apply 落库）')


if __name__ == '__main__':
    main()
