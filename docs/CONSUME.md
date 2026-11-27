# 消费端：怎么把这个库用起来

库里有 10.6 万条论断、16.3 万条提及、33.6 万段原文。这份文档只讲**怎么读**，
不讲怎么抽。抽取侧的方法论在 `README.md` 与 `.workbuddy/memory/` 的日志里。

---

## 一、三个入口，按场景选

| 场景 | 入口 | 启动方式 |
|---|---|---|
| 临时查一个人 / 一段话 / 一个数 | **命令行 `scripts/hq.py`** | 无需启动，直接跑 |
| 给程序用（前端、脚本、外部系统） | **API `scripts/api_server.py`** | `python scripts/api_server.py --port 8700` |
| 想双击就能看的图谱 | **离线快照 `web/snapshot.html`** | 双击打开，无需服务 |

线上入口是薄客户端 `web/index.html`（约 30KB，所有数据走 `/api/v1/*` 实时查库）。
`web/snapshot.html` 是 45MB 的单文件离线快照，数据冻结在导出那一刻，
只适合演示或断网环境；**日常用薄客户端**。

---

## 二、命令行（最常用）

```bash
./.venv/Scripts/python.exe scripts/hq.py stats                 # 全库 / 分书规模
./.venv/Scripts/python.exe scripts/hq.py stats --book 明史       # 单书逐卷明细
./.venv/Scripts/python.exe scripts/hq.py person 张居正           # 人物卡（简繁都可）
./.venv/Scripts/python.exe scripts/hq.py person 張居正 --json    # 同上，JSON 输出
./.venv/Scripts/python.exe scripts/hq.py place 武昌             # 地点相关事迹
./.venv/Scripts/python.exe scripts/hq.py event 武昌             # 事件
./.venv/Scripts/python.exe scripts/hq.py rel 朱温               # 人物关系边
./.venv/Scripts/python.exe scripts/hq.py claim 铁路国有 --book 清史稿
./.venv/Scripts/python.exe scripts/hq.py search 马关 --limit 10  # 原文检索
./.venv/Scripts/python.exe scripts/hq.py passage 清史稿-026-p0039  # 单段原文 + 该段全部抽取结果
./.venv/Scripts/python.exe scripts/hq.py qc                    # 质量校验报告
./.venv/Scripts/python.exe scripts/hq.py sql "select ..."      # 只读 SQL 直通
```

统一开关：`--json`（机读）、`--full`（引文不截断）、`--limit N`（默认 20，0 为不限），
写在子命令**前后都可以**。

几个已经踩过的点，用的时候注意：

- **简繁自动双向归一**。库内人名是简体，原文引文是繁体；`张居正` / `張居正` 都能命中。
- **人物名里的括号是消歧限定语**，不是名字的一部分：
  `黎元洪（第二十一混成协统领）` 里「第二十一混成协统领」是用来区分同名人的。
  CLI 会把它单独显示成「消歧限定」，**不要把它当成身份或删掉**，删了会把两个人并成一个。
- **2 字词搜原文会走 LIKE 全表扫**（trigram 索引至少要 3 个字），所以 `马关` 会连带
  命中「大司馬關內侯」这类噪声；搜 3 字以上才准。

---

## 三、视图层（SQL 直接查也行）

`scripts/build_consumer.py` 建的视图，都是幂等的，可反复重建：

| 视图 | 口径 |
|---|---|
| `v_claim` | 一条论断摊平：主语名 / 谓词 / 结果 / 引文 / 书名·篇名 / 段落号 |
| `v_person` | 人物卡：本名与消歧限定语拆开、朝代由其事迹所在书反推、论断数 |
| `v_person_claims` | 人物 × 事迹，按书卷段排序 |
| `v_place_claims` | 地点 × 事迹（靠 mention 把地名与同段论断连起来） |
| `v_event_claims` | 事件 × 事迹 |
| `v_relation_evidence` | 关系边 + 支撑引文 + 出处 |
| `v_stats_book` / `v_stats_chapter` / `v_stats_stance` | 分书 / 分卷 / 按标签的规模统计 |
| `v_qc_*` | 八项质量校验 + 逐卷覆盖率（见下节） |

`v_person.dynasty_id` 是**反推**的：`person.dynasty_id` 全库为空，所以取「其事迹所在
最多的那个朝代」。这是启发式，不是原始记载。

---

## 四、API

启动后看 `http://127.0.0.1:8700/docs`（自动生成的交互文档）。要点：

- 所有 `/api/v1/*` 需要 `X-API-Key` 头；首次启动会在控制台打印 admin / demo 两把。
- 每条约回都带 `quote` + `passage_id`，可 `GET /api/v1/passage/{id}` 取整段原文。
- `/api/v1/person/{id}` 每人最多返回 200 条 claim（`limit_claims` 写死），
  全量要走 `hq.py person <名> --limit 0`。

| 端点 | 用途 |
|---|---|
| `GET /api/v1/persons?q=&limit=` | 人物列表（默认只含有证据的） |
| `GET /api/v1/person?name=` | 按名查人物卡（简繁/别名） |
| `GET /api/v1/person/{id}` | 按 ID 查人物卡 |
| `GET /api/v1/graph?person=&limit=` | 关系子图（不给 person 则全库度数最高子图） |
| `GET /api/v1/timeline?year_from=&year_to=` | 按公元年取事件 |
| `GET /api/v1/events?q=` | 事件名检索 |
| `GET /api/v1/search?q=` | 原文检索 |
| `GET /api/v1/passage/{id}` | 单段原文 |
| `GET /api/v1/stats` | 全库统计 |

---

## 五、质量现状（2026-11-19 实测）

`python scripts/build_consumer.py --check` 的输出：

```text
主语指向不存在的人物        0
宾语指向不存在的人物        0
引文短于 4 字             486     早期批次残留（三国志 175 / 宋史 126）
人物无身份                473     早期批次未写 identity
同主语同谓词同引文重复          2     可忽略
既无论断也无事件的段        2,289   多为年表/志书等未抽篇目
谓词超过 14 字            7,083   元史 2,937 / 三国志 1,930 / 旧五代史 1,245
关系类型非规范               0
```

**真正的漏段**（逐卷覆盖率视图给出，只算本纪类）：

```text
19 卷覆盖不足 90%，合计缺 649 段
  晋书-003   缺 135    旧唐书-005 缺 51    晋书-004  缺 48
  旧唐书-003  缺 50     旧唐书-004 缺 41    晋书-010  缺 41
```

集中在最早做的**晋书（9 卷）、旧唐书（6 卷）、隋书（3 卷）**；
宋 / 元 / 明 / 清四部本纪全部达标。这是「早期方法论不成熟」的遗留，不是新问题。

判读口径提醒：本纪里大量句子只记事件不记人（「祀大社大稷」「河工成」），
这类段由事件登记覆盖、不产生 claim，**不能算漏段**。
最初的覆盖率视图没算事件，把明史 1,247 段误报成漏段，已修正。

---

## 六、本期修掉的两个数据缺陷

**1. 事件纪年静默丢失 9,450 条**

`scripts/ingest_agent.py` 读 `e.get("time_raw")`，而元史 / 明史 / 清史稿的 build 载荷
用的键是 `raw`。结果这三部 1 万多个事件的 `time_raw` 全是空。

原始载荷还在 `.tmp/ag_*.json`，所以没重跑抽取，直接按
`md5(norm_key(name)|source_id)` 复原 event_id 回填：

```bash
python scripts/fix_event_time.py           # 干跑
python scripts/fix_event_time.py --apply   # 写入，备份 .tmp/event_time_backup.csv
```

回填数：清史稿 4,625 / 明史 2,446 / 元史 1,432 / 宋史 947。`ingest_agent.py` 已改为两个键都读。

**2. 时间轴没年份**

`event.year_start` 原来只覆盖先秦到汉（1,848 条）。新增
`scripts/backfill_era_years.py`，把「年号＋年数」按规则换成公元年：

```bash
python scripts/backfill_era_years.py --apply   # 备份 .tmp/era_year_backup.csv
```

- 覆盖宋（960–1279）、元（1260–1368）、明（1368–1644）、清（1616–1912）四套年号表；
- 只填空值，年份必须落在该书窗口内，越界丢弃；干支纪年与「明年」「居数月」跳过；
- 结果：**公元年从 1,848 涨到 6,970 条**（清史稿 3,452 / 宋史 1,649）。

明史只有 17 条能解析，原因是它的 `raw` 常写成整句（「十年春正月丁亥朔，振京師貧民」），
裸年数不带年号，规则层无从判断。这批要靠带证据约束的模型回填
（`scripts/backfill_years.py`）。

---

## 七、已知局限

| 局限 | 影响 | 现状 |
|---|---|---|
| 关系表只覆盖早期批次 | `rel` / 关系网只有 5,719 条边，忽必烈这类本纪人物常为 0 | 未补 |
| 每人 claim 上限 200（API） | 大人物（忽必烈 3,423 条）网页只看到前 200 | CLI 可取全量 |
| 本纪外篇目未抽 | 志 / 表 / 列传基本为空（如新唐书 249 卷 0 条） | 未开始 |
| 晋书 / 旧唐书 / 隋书本纪有 649 段缺 | 这三部的早期叙事不完整 | 未补 |
| `person.dynasty_id` 全空 | 朝代是视图反推的 | 视图层解决 |
| 事件年份只有 6,970 / 34,494 | 时间轴只覆盖有明确纪年的 | 规则层已到极限 |
