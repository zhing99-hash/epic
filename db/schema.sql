-- 历史知识图谱 · SQLite Schema v1
-- 设计原则：
--   1. 一切评价性内容（性格/三观/关系）都是 claim，带原文引用，不做实体字段
--   2. 原文永久保留繁体，简体只在 passage.text_s 做检索镜像
--   3. mention 是「原文提及」与「消歧后实体」的中间层，消歧错了好回滚

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- ============ 一、文献层 ============

CREATE TABLE IF NOT EXISTS source (
    source_id      TEXT PRIMARY KEY,          -- shiji-007
    book           TEXT NOT NULL,             -- 史记
    chapter_no     INTEGER,
    chapter_title  TEXT NOT NULL,             -- 项羽本纪
    volume_label   TEXT,                      -- 卷七
    dynasty_id     TEXT,                      -- 所记内容所属朝代
    text_path      TEXT,
    simpl_path     TEXT,
    char_count     INTEGER DEFAULT 0,
    historiography TEXT,                       -- 史料分级：正史/编年/别史/杂史/野史/笔记/注引
    created_at     TEXT DEFAULT (datetime('now','localtime'))
);

CREATE INDEX IF NOT EXISTS idx_source_book ON source(book, chapter_no);

-- 段落 = 最小可寻址单元，所有 quote 都指到这里
CREATE TABLE IF NOT EXISTS passage (
    passage_id  TEXT PRIMARY KEY,             -- shiji-007-p012
    source_id   TEXT NOT NULL REFERENCES source(source_id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL,             -- 篇内段落序号，从 1 起
    text        TEXT NOT NULL,                -- 繁体原文，一字不改
    text_s      TEXT,                         -- 简体镜像，仅供检索
    is_table    INTEGER DEFAULT 0,            -- 1 = 年表类表格行
    UNIQUE(source_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_passage_source ON passage(source_id, seq);

-- 全文检索（对简体镜像建索引，查询时把查询词也转简体）
-- 必须用 trigram：unicode61 把整句中文当成一个 token，搜「项羽」只命中 6 条（实测），
-- 等于检索层作废。trigram 支持任意子串，但要求查询词 >=3 字，
-- 2 字词（项羽、刘邦这类人名）由 scripts/search.py 自动降级为 LIKE。
CREATE VIRTUAL TABLE IF NOT EXISTS passage_fts USING fts5(
    text_s,
    content='passage',
    content_rowid='rowid',
    tokenize='trigram'
);

-- ============ 二、实体层 ============

CREATE TABLE IF NOT EXISTS dynasty (
    dynasty_id  TEXT PRIMARY KEY,             -- pre-qin / qin / han ...
    name        TEXT NOT NULL,
    order_no    INTEGER,
    year_start  INTEGER,                      -- 负数表示公元前
    year_end    INTEGER,
    parent_id   TEXT                          -- 用于「西汉/东汉」挂在「汉」下
);

CREATE TABLE IF NOT EXISTS person (
    person_id      TEXT PRIMARY KEY,
    canonical_name TEXT NOT NULL,             -- 规范名：项籍
    display_name   TEXT,                      -- 常用名：项羽
    surname        TEXT,
    given_name     TEXT,
    courtesy       TEXT,                      -- 字
    posthumous     TEXT,                      -- 谥号
    aliases        TEXT,                      -- JSON 数组：["项羽","项王","籍"]
    birth_year     INTEGER,
    death_year     INTEGER,
    birth_raw      TEXT,                      -- 原文表述：「初起时，年二十四」
    death_raw      TEXT,
    native_place_id TEXT,
    dynasty_id     TEXT REFERENCES dynasty(dynasty_id),
    identity       TEXT,                      -- 帝王/将相/文士/游侠/方士
    is_disputed    INTEGER DEFAULT 0,         -- 生卒或身份存疑
    note           TEXT
);

CREATE INDEX IF NOT EXISTS idx_person_name ON person(canonical_name);
CREATE INDEX IF NOT EXISTS idx_person_dynasty ON person(dynasty_id);

CREATE TABLE IF NOT EXISTS event (
    event_id    TEXT PRIMARY KEY,
    name        TEXT NOT NULL,                -- 巨鹿之战
    event_type  TEXT,                         -- 战争/政变/改革/灾荒/著作/制度/外交
    year_start  INTEGER,
    year_end    INTEGER,
    time_raw    TEXT,                         -- 「秦二世三年」
    place_id    TEXT,
    dynasty_id  TEXT REFERENCES dynasty(dynasty_id),
    summary     TEXT,
    is_disputed INTEGER DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_event_year ON event(year_start);
CREATE INDEX IF NOT EXISTS idx_event_type ON event(event_type);

CREATE TABLE IF NOT EXISTS place (
    place_id     TEXT PRIMARY KEY,
    name         TEXT NOT NULL,               -- 下相
    name_modern  TEXT,                        -- 今地：江苏宿迁
    admin_region TEXT,                        -- 所属政区（该朝代）
    lon REAL, lat REAL,
    note         TEXT
);

CREATE TABLE IF NOT EXISTS office (
    office_id    TEXT PRIMARY KEY,
    name         TEXT NOT NULL,               -- 上将军
    office_type  TEXT,                        -- 文/武/监察/宫廷
    rank_label   TEXT,                        -- 品级（原文表述）
    dynasty_id   TEXT,
    valid_from   INTEGER, valid_to INTEGER,
    note         TEXT
);

-- 时间点：中国史的四重历法必须能互相映射，不能只存公元年
CREATE TABLE IF NOT EXISTS timepoint (
    timepoint_id TEXT PRIMARY KEY,
    year_ad      INTEGER,                     -- 公元前用负数
    era_name     TEXT,                        -- 年号：建元
    era_year     INTEGER,                     -- 年号第几年
    ganzhi       TEXT,                        -- 干支：辛丑
    month        INTEGER, day INTEGER,
    is_intercalary INTEGER DEFAULT 0,         -- 闰月
    raw          TEXT NOT NULL,               -- 原文表述，永不丢
    is_uncertain INTEGER DEFAULT 0            -- 无法定位时标 1，不许猜
);

-- ============ 三、证据层（中枢） ============

-- claim：一条「某主体在某方面如此」的论断，必须挂原文
CREATE TABLE IF NOT EXISTS claim (
    claim_id     TEXT PRIMARY KEY,
    subject_type TEXT NOT NULL,               -- person/event/place/office
    subject_id   TEXT NOT NULL,
    predicate    TEXT NOT NULL,               -- 性格.刚毅 / 关系.师承 / 官职.授 / 三观.政治
    object_type  TEXT,                        -- person/event/place/text
    object_id    TEXT,                        -- 实体类宾语
    object_value TEXT,                        -- 文本类宾语（如强度、观点描述）
    strength     REAL,                        -- -1.0 ~ 1.0，用于性格轴加权
    quote        TEXT NOT NULL,               -- 原文摘句，必填
    passage_id   TEXT NOT NULL REFERENCES passage(passage_id),
    source_id    TEXT NOT NULL REFERENCES source(source_id),
    stance       TEXT,                        -- 时人评价/后世评价/编者推断/史官评论
    confidence   REAL DEFAULT 1.0,
    extractor    TEXT,                        -- llm:model@version 或 manual
    review_state TEXT DEFAULT 'auto',         -- auto/confirmed/rejected
    created_at   TEXT DEFAULT (datetime('now','localtime')),
    CHECK (length(trim(quote)) > 0),
    CHECK (typeof(strength) <> 'real' OR (strength >= -1.0 AND strength <= 1.0))
);

CREATE INDEX IF NOT EXISTS idx_claim_subject ON claim(subject_type, subject_id, predicate);
CREATE INDEX IF NOT EXISTS idx_claim_passage ON claim(passage_id);
CREATE INDEX IF NOT EXISTS idx_claim_review ON claim(review_state);

-- 关系边：从 claim 派生，用于图查询加速（真值仍在 claim）
CREATE TABLE IF NOT EXISTS relation (
    relation_id TEXT PRIMARY KEY,
    from_type   TEXT NOT NULL,
    from_id     TEXT NOT NULL,
    rel_type    TEXT NOT NULL,                -- 亲属.父/师承/举荐/君臣/敌对/同僚/姻亲
    to_type     TEXT NOT NULL,
    to_id       TEXT NOT NULL,
    claim_id    TEXT NOT NULL REFERENCES claim(claim_id),
    weight      REAL DEFAULT 1.0,
    UNIQUE(from_type, from_id, rel_type, to_type, to_id, claim_id)
);

CREATE INDEX IF NOT EXISTS idx_rel_from ON relation(from_type, from_id);
CREATE INDEX IF NOT EXISTS idx_rel_to ON relation(to_type, to_id);

-- ============ 四、消歧中间层 ============

-- mention：原文里出现的一个名字，消歧前是字面，消歧后指向实体
CREATE TABLE IF NOT EXISTS mention (
    mention_id  TEXT PRIMARY KEY,
    passage_id  TEXT NOT NULL REFERENCES passage(passage_id) ON DELETE CASCADE,
    surface     TEXT NOT NULL,                -- 原文写法：項籍 / 籍 / 项羽
    entity_type TEXT,                         -- person/place/event/office
    entity_id   TEXT,                         -- NULL = 未消歧
    span_start  INTEGER,
    span_end    INTEGER,
    confidence  REAL,
    resolution  TEXT                          -- exact/alias/context/manual/unresolved
);

CREATE INDEX IF NOT EXISTS idx_mention_surface ON mention(surface);
CREATE INDEX IF NOT EXISTS idx_mention_entity ON mention(entity_type, entity_id);
-- 导出「事件涉及人物」要在 passage_id 上做 mention 自连接；缺此索引会全表×全表扫描
-- （实测 4.2 万行耗时 193s，补索引后 0.06s）
CREATE INDEX IF NOT EXISTS idx_mention_passage ON mention(passage_id, entity_type);

-- ============ 五、运行记录 ============

CREATE TABLE IF NOT EXISTS extraction_run (
    run_id      TEXT PRIMARY KEY,
    source_id   TEXT REFERENCES source(source_id),
    model       TEXT,
    started_at  TEXT DEFAULT (datetime('now','localtime')),
    finished_at TEXT,
    passages_in INTEGER DEFAULT 0,
    claims_out  INTEGER DEFAULT 0,
    dropped     INTEGER DEFAULT 0,            -- 无 quote 被丢弃的条数
    notes       TEXT
);

-- 便利视图：人物画像一览
CREATE VIEW IF NOT EXISTS v_person_trait AS
SELECT p.person_id,
       p.canonical_name,
       c.predicate,
       c.object_value,
       c.strength,
       c.quote,
       c.stance,
       s.book || '·' || s.chapter_title AS from_text
FROM claim c
JOIN person p ON c.subject_type = 'person' AND c.subject_id = p.person_id
JOIN source s ON c.source_id = s.source_id
WHERE c.predicate LIKE '性格.%' OR c.predicate LIKE '三观.%';
