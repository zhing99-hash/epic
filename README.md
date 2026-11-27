# 历史知识图谱系统

把公版史书里的人物、事件、时间串成一张**可回溯到原文**的图。
每一条关于人的判断（性格、三观、能力、关系）都必须挂在原文引文上，
没有引文的判断进不了库——这条由数据库约束强制，不靠自觉。

---

## 一、这套东西现在有什么

| 层 | 内容 | 规模 |
|---|---|---|
| 语料 | 汉典古籍 27 部史书，先秦至清 | 4,159 篇 / 3,765 万字 |
| 原文层 | 段落切分 + 简体镜像 + trigram 全文索引 | 24.5 万段 |
| 实体层 | 人物 / 事件 / 地点 / 关系 / 论断 | 见 `python scripts/audit.py` |
| 证据层 | 每条 claim 带 quote + 出处段落，可点回原文 | — |
| 视图层 | 人物卡 / 关系网 / 时间轴 / 事件列表（前端实时调 API 取数） | `web/index.html` + `scripts/api_server.py` |

> **架构（2026-11 起）**：数据只存 SQLite（`db/history.db`），不写进 HTML。
> 查看器是一个 ~35KB 的薄客户端，浏览器里所有视图都通过 `/api/v1/*` 实时查询数据库；
> API 服务同时托管页面，`start_api.bat` 一键启动 → 打开 `http://127.0.0.1:8700`。
> 旧的「内嵌 graph.json 单文件」已废弃（8.8MB 且随数据线性膨胀），`scripts/build_viewer.py`
> 仅保留作离线快照导出用。

---

## 二、最快上手

```bash
# 启动服务（API + 查看器同源），或直接双击 start_api.bat
./.venv/Scripts/python.exe scripts/api_server.py --port 8700
# 浏览器打开 http://127.0.0.1:8700 ，首次填入 X-API-Key（控制台会打印 admin/demo）
# API 文档：http://127.0.0.1:8700/docs

# 建消费端（索引 + 可读视图 + 校验视图，幂等可重跑）
./.venv/Scripts/python.exe scripts/build_consumer.py

# 命令行查一个人（推荐；简繁/别名自动匹配）
./.venv/Scripts/python.exe scripts/hq.py person 项羽
./.venv/Scripts/python.exe scripts/hq.py qc          # 质量校验

# 查原文
./.venv/Scripts/python.exe scripts/search.py kw 鸿门宴
```

---

## 三、数据流

```
data/raw/<书>/*.txt            繁体原文（采集，永不修改）
      │
      ├─→ data/raw_s/          简体镜像（只供检索，不可用于抽取）
      │
      ├─→ db/history.db        passage 表 + trigram 全文索引
      │        │
      │        ├─→ scripts/extract.py      LLM 抽取 → person/event/place/claim/relation
      │        │       └─ 本地 quote 校验闸：引文必须在原文逐字存在，否则丢弃
      │        │
      │        ├─→ scripts/backfill_years.py   纪年表述 → 公元年份
      │        ├─→ scripts/resolve.py          别名清洗 + 保守实体合并
      │        └─→ scripts/audit.py            七项质量审计
      │
      └─→ data/raw_jz/         《史记三家注》正文/注文分离（注文＝后世评价来源）
               │
               ├─→ scripts/build_consumer.py → 索引 + v_* 可读/校验视图（消费端）
               │
               └─→ scripts/export.py → web/data/graph.json
                        └─→ scripts/build_viewer.py → web/snapshot.html（离线快照）

消费方式见 docs/CONSUME.md：命令行 hq.py / API / 薄客户端 web/index.html。
```

---

## 四、脚本清单

| 脚本 | 作用 | 典型用法 |
|---|---|---|
| `zdic.py` | 采集汉典古籍 | `fetch 汉书` / `toc 史记` / `discover` |
| `to_simplified.py` | 生成简体镜像 | `to_simplified.py 史记` |
| `init_db.py` | 原文入库 | `--keep --skip-existing`（增量） |
| `extract.py` | LLM 抽取实体与论断 | `--book 史记 --batch 5` |
| `backfill_years.py` | 纪年→公元年份 | `--book 史记 --batch 20` |
| `resolve.py` | 消歧与合并 | `--dry-run` 先看清单，再执行 |
| `split_commentary.py` | 三家注拆分 | 无参数 |
| `export.py` | 导出图谱 JSON | `--min-claims 1` |
| `build_viewer.py` | 生成离线快照 `web/snapshot.html` | 无参数 |
| `build_consumer.py` | 建索引与视图（可读 / 统计 / 校验） | `--check` 只跑校验 |
| `hq.py` | 消费端查询 CLI | `person` / `place` / `event` / `rel` / `claim` / `search` / `passage` / `stats` / `qc` / `sql` |
| `fix_event_time.py` | 从载荷回填 event.time_raw | `--apply` |
| `backfill_era_years.py` | 年号→公元年（宋元明清） | `--apply` |
| `search.py` | 旧版检索脚本 | `person` / `rel` / `kw` / `event` / `stats` |
| `finalize_corpus.py` | 重算语料清单与朝代状态 | 无参数 |
| `audit.py` | 质量审计 | `--sample 200` |

---

## 五、三条硬规则（破坏它们，库就废了）

**1. 原文永远不改。**
异体字（`亖`=四、`羣`=群）、通假、繁简都保留原样。规范化只在检索层和消歧层做。

**2. 没有 quote 的论断不入库。**
`claim` 表的 `quote` 字段有 `CHECK(length(quote) > 0)`，且 `passage_id` 外键指向真实段落。
模型返回的 quote 会在本地逐字比对原文，对不上直接丢弃——不用"模型说它在哪一段"作为依据。

**3. 简体只用于检索。**
繁简转换不可逆：`髮/發→发`、`後/后→后`、`鬥/斗→斗`。抽取读繁体，检索走简体镜像。

---

## 六、人物画像怎么来的

不是给人物表加一个 `personality` 字段，而是全部写成带证据的论断：

```
主体 = 项羽     谓词 = 性格.刚柔     强度 = -0.4
引文 = "項籍少時，學書不成，去，學劍，又不成"
出处 = 史记-007-p0002    立场 = 原文陈述
```

六轴性格：`刚柔 / 决疑 / 疑信 / 进取 / 义利 / 雅俗`
三观维度：`政治 / 价值 / 人生`
另加 `能力.*`（军事/谋略/政治）、`关系.*`、`官职.*`

一个维度下往往有互相矛盾的论断——**这是特性不是脏数据**。史书本身立场冲突
（《史记》与《资治通鉴》对秦始皇评价完全不同），系统做多源并列 + 立场标注，
不追求唯一答案。

### 史料分级（正史 / 野史）

出处有两个正交维度，可精确表达"谁说的、什么性质的书说的"：

| 维度 | 取值 | 存在位置 |
|---|---|---|
| `historiography` | 正史 / 编年 / 别史 / 杂史 / 野史 / 笔记 / 注引 | `source` 表（来源级） |
| `stance` | 原文陈述 / 注文引证 / 编者推断 | `claim` 表（论断级） |

组合示例：`正史 + 原文陈述` = 纪传正文原文；`正史 + 注文引证` = 正史小注里引的
《北梦琐言》之类他书内容（注文不独立成篇，所以落在正史 source 下，靠 stance 区分）；
未来采集私家笔记、别史时在 `scripts/init_db.py` 的 `HISTIOGRAPHY` 映射登记，
重建后自动带级别，`野史 + 原文陈述` 即可与正史记载并列对照。

当前库：正史 25 部 3,730 篇 + 编年 1 部 294 篇（资治通鉴）。

---

## 七、界面怎么用

- **人物档案**：左侧按证据数排序，点开任一判断展开整段原文，引文高亮
- **关系网**：力导向图，只画有边的人，按关系类型分色，可拖拽缩放
- **时间轴**：按年分桶（1/5/10/25/50/100 年可切），点竖条看该时段事件与涉及人物
- **事件**：按出现段落数排序

---

## 八、已知边界

| 项 | 现状 |
|---|---|
| 源站残页 | 后汉书 4 篇、清史稿 104 篇，源站本身无正文，不可修复 |
| 上古纪年 | 五帝/夏/商无绝对纪年，年份字段留空，不用后世推定值冒充 |
| 事件合并 | 同名事件按「名称+出处」区分，跨书同一事件暂不合并 |
| 实体漏并 | 宁可漏合并（如阖闾/阖庐），不可错合并 |

---

## 九、进度

抽取是逐篇进行的，可断点续传：

```bash
# 续跑（自动跳过已完成篇目）
./.venv/Scripts/python.exe scripts/extract.py --book 史记 --batch 5
```

会话结束会挂起后台进程，重跑同一条命令即接着下，已完成部分不重做、不重复计费。
