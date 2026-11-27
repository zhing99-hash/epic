# 历史知识图谱 API · v1

## 启动

```bash
# 方式一：命令行
./.venv/Scripts/python.exe scripts/api_server.py            # 127.0.0.1:8700

# 方式二：双击
start_api.bat
```

首次启动自动在 `db/api.db` 生成两个 API key（admin / demo），打印在控制台。
交互式文档（OpenAPI）：启动后访问 `http://127.0.0.1:8700/docs`。

**查看器与 API 同源**：服务同时托管 `web/` 静态目录，浏览器打开
`http://127.0.0.1:8700` 即为查看器。页面本身只有 ~35KB，
所有数据（人物列表、档案、关系图、时间轴、事件）均由前端实时调用 API、
API 实时查询 SQLite —— 不再有内嵌 JSON 的静态快照。
首次打开需在页面顶部填入 `X-API-Key`（存于浏览器 localStorage）。

## 鉴权

所有 `/api/v1/*` 请求必须携带请求头：

```
X-API-Key: hk-xxxx...
```

- 无效/缺失 → `401`
- `POST /api/v1/key/create`（仅 admin）可签发新 key
- `GET  /api/v1/key/rotate` 轮换当前 key（旧 key 立即停用）

## 计费基础

每次调用自动记录到 `db/api.db` 的 `api_usage` 表（key、端点、参数、状态码、时间），
`GET /api/v1/usage` 按 key / 端点汇总。当前版本只记账不计费；
后续接入配额或付费时，直接以该表为结算数据源，接口层无需改动。

## 端点一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/person?name=项羽[&dim=性格]` | 人物档案：别名、生卒、claims（带原文引证/出处/立场/置信度）、六轴性格与三观加权汇总、关系边、参与事件。名字支持简繁体与别名 |
| GET | `/api/v1/persons?q=李&limit=100&offset=0` | 人物列表（默认仅有 claim 证据者，按证据数降序；`all=true` 含空卡人物）。查看器左侧列表数据源 |
| GET | `/api/v1/person/{person_id}` | 按 ID 直查，同上 |
| GET | `/api/v1/person/{person_id}/relations` | 关系边列表（含引文与出处） |
| GET | `/api/v1/graph?person=项羽&limit=120` | 关系子图（nodes + edges）：给 `person` 返回其 ego 网络，不给则返回全库度数最高子图。供力导向图渲染 |
| GET | `/api/v1/events?q=幽州&etype=战争&dated=true&limit=200` | 事件列表（搜索 / 类型 / 年份区间 / 分页），比 `/event` 更适合列表页 |
| GET | `/api/v1/search?q=鸿门&limit=10` | 原文段落全文检索（trigram + LIKE 兜底，简繁兼容） |
| GET | `/api/v1/passage/{passage_id}` | 段落原文（两次点击溯源的最后一步） |
| GET | `/api/v1/timeline?year_from=-202&year_to=-200&limit=5000` | 时间轴：带公元年份的事件（查看器一次取全量做密度直方图） |
| GET | `/api/v1/event?name=垓下` | 事件模糊查询 |
| GET | `/api/v1/stats` | 库统计（各表规模、已抽取书目） |
| GET | `/api/v1/usage` | 当前 key 的调用量统计 |

## 响应约定

- 每条 claim 均带：`quote`（原文逐字引文）、`book` / `chapter` / `passage_id` / `source_id`（出处）、
  `historiography`（史料分级）、`stance`（原文陈述 / 注文引证 / 编者推断）、`confidence`、`strength`（-1 ~ 1）
- 性格 / 三观 / 能力汇总按 claim 置信度与立场加权平均，多源矛盾记载并列保留，不强行统一
- 人物未找到 → `404`；检索词 ≥2 字即可（trigram 不足 3 字自动走 LIKE）

### 史料分级（historiography）

来源层标注，与 claim 层的 `stance` 组合使用，可区分「正史原文」与「正史注引野史」：

| 级别 | 含义 | 当前书目 |
|---|---|---|
| `正史` | 纪传体正史（二十四史 + 清史稿） | 史记、汉书 …… 明史、清史稿（25 部） |
| `编年` | 编年体史料 | 资治通鉴 |
| `别史` | 私修史/国别史（预留） | — |
| `杂史` / `野史` / `笔记` | 私家记述、笔记小说（预留，采集后在此登记） | — |
| `注引` | 正文小注引用的他书（预留；当前以 `stance="注文引证"` 表达） | — |

`GET /api/v1/stats` 返回 `historiography` 分布（各分级书数 / 篇数 / claim 数 / 段数）；
`person`、`passage`、`events` 响应均带该字段。新增书目只需在 `scripts/init_db.py`
的 `HISTIOGRAPHY` 映射登记级别，重建时会自动写入。

## 示例

```bash
KEY=hk-demo-xxxx

# 查人物（返回六轴性格汇总 + 66 条关系边 + 参与事件）
curl -H "X-API-Key: $KEY" "http://127.0.0.1:8700/api/v1/person?name=项羽"

# 只要性格维度
curl -H "X-API-Key: $KEY" "http://127.0.0.1:8700/api/v1/person?name=%E9%A1%B9%E7%BE%BD&dim=性格"

# 楚汉战争那几年发生了什么
curl -H "X-API-Key: $KEY" "http://127.0.0.1:8700/api/v1/timeline?year_from=-206&year_to=-202"

# 溯源到原文
curl -H "X-API-Key: $KEY" "http://127.0.0.1:8700/api/v1/passage/史记-007-p0018"
```

## 部署备注

- 服务对 `history.db` 一律只读（mode=ro），与抽取进程共存不抢写锁；
- 对外商用部署（公网 + HTTPS + 付费墙）是独立工程，本地版本已具备
  鉴权、用量记账、key 管理三件套，上云只需前置网关与结算系统对接。
