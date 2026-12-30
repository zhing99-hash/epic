# 历史图谱访问统计上线与回退

**本站代码已开启，正式计数待 proim 发布和验收。** 发布前先确认接收端版本、正式 HTTPS、网关范围和 STTP 试点进度。GitHub 合并不会自行发布站点，也不会修改服务器。

| 核对项 | 本次交付 |
| --- | --- |
| 站点及项目 | [历史图谱](https://epic.io011.com/) · `epic` |
| 关闭版基线 | [PR #1](https://github.com/zhing99-hash/epic/pull/1) 合并提交 `ab6ea5fa45dba9b0b97a9b8550772a494f6e34aa` |
| 改动 | [web/index.html](../web/index.html) 的统计设置、用户选择与 `io011PageView`，以及本文档 |
| 有效入口 | 顶层公开页的 `/` 与 `/index.html`，一律记为 `/` |
| 加载方式 | 页面加载完成后按条件异步加载一次，关闭脚本自动计数，手动调用一次 `track()` |
| 开关 | `const enabled = true;`，仅在访客允许后加载。无须配置密钥或迁移历史人物数据库 |
| 接收端 | 仅允许官方脚本向 `https://io011.com/api/v1/projects/epic/visits` 上报 |

## 一、给 proim 发布人员

使用具备分批开通能力的 proim 0.30.1 配套命令行或兼容新版，在包含 `scripts` 和 `src` 的发布工具目录操作。每步检查退出码，出现错误立即停止。保留原先关联的历史图谱目录及 `db/history.db`，确认有一致性备份。发布器从 GitHub 的 `main` 读取业务代码，从本机提取公开索引。不要将站点指向没有业务库的新克隆。

**先判断当前阶段**。记录历史图谱当前版本和回退点。执行以下只读检查。

```powershell
.\scripts\io011.cmd status
.\scripts\io011.cmd check all
.\scripts\io011.cmd verify
```

- 首次接入或 `verify` 未通过时，按发布工具的 `docs/io011-intake.md` 先准备接收端、存储和四站 HTTPS。旧版发布器会移除脚本，且不支持所需的写入转发。不要跳过验收。
- **当前 main 已经是开启版。** 首次准备 CSP 时如果要求子站保持完全静默，请先通过单独变更临时将开关恢复为 `false`，发布关闭版，验收通过后再恢复开启版。已完成关闭版部署的站点不需要重复这一步。网关处于 `off` 只能阻止写入，无法阻止获准的浏览器加载脚本。
- 已完成第一阶段且范围为 `sttp` 时，确认科学公式试点成功，执行下面的第二阶段命令。若已是 `sttp-epic` 或 `all`，跳过第一条，避免缩小已开通范围。若为 `unknown` 或 `pending`，按发布工具恢复流程处理。

```powershell
.\scripts\io011.cmd sttp-epic
.\scripts\io011.cmd status
.\scripts\io011.cmd check all
.\scripts\io011.cmd deploy history
.\scripts\io011.cmd check history
.\scripts\io011.cmd verify
```

核对回执中的 Git 提交和版本。通过正式入口检查朝代、人物档案、关系网和时间轴。若出现跳转提示、要求输入密钥或可读取原文，停止发布并回退。避免两台电脑同时发布。

## 二、正式放行检查

本次核对的公开预览目录含 `epic`。本机只读检查未能确认正式 HTTPS，服务器实际版本和跨域写入需在 proim 上线时验收。

- [ ] 发布维护者先完成接收端和两层网关升级。确认正式域名的 HTTPS、目标版本和 [项目目录](https://io011.com/api/v1/projects) 中的 `epic`。核对上游与入口返回的跨域头，避免重叠。
- [ ] [统计脚本](https://io011.com/tracker.js) 返回 HTTP 200、JavaScript 正文及允许匿名跨域加载的响应头。按下文校验 SHA-384。禁止使用被 CDN 改写的内容，摘要不符时先复核脚本版本。
- [ ] 子站网关在原有 `connect-src` 上增加 `https://io011.com`。如有脚本源限制，在适用的脚本指令中精确放行该来源。保留 `Referrer-Policy: no-referrer`，同时检查文档和脚本请求。禁止整体放宽 CSP。
- [ ] 在隔离环境验证仅允许来源 `https://epic.io011.com` 对应本项目写入路径。预检 OPTIONS 返回 204，允许 POST 和 Content-Type。实际响应返回匹配的 `Access-Control-Allow-Origin` 和 `Vary: Origin`。两层网关只转发规定大小内的 JSON（最多 8 KiB），不转发凭据。错项目、未知来源、总站写入与管理写入仍被拒绝。
- [ ] 确认统计库与去重盐跨版本保留。用独立库完成升级和回退演练，验证新增记录不会丢失。确认网关超时、连接重置时的重复计数风险已评估。
- [ ] 在隔离环境复核用户选择。首次未选、拒绝、撤回后新打开的页面以及 GPC、DNT 生效时，`tracker.js` 和 `/projects/epic/visits` 均为 0 次。点击“允许统计”时才加载。拒绝或允许会保存在当前浏览器。撤回时清除本站随机访客号，不会撤销已入库的历史汇总。
- [ ] 确认试点通过，发布窗口和统计写入范围正确。只在允许真实访问后核对正式计数，不制造测试流量。

用户可随时从顶部“统计设置”更改选择。浏览器存储无法读取时不初始化。官方脚本会在本站 localStorage 保存随机访客号，发送时区和语言。服务端按项目加盐摘要，访客号不可用时会用 IP 与浏览器标识组合估计访客数。UV 只适合项目内估算，不宜跨站相加。页面只提供固定路径和空来源，不附加人物、搜索、原文、令牌、查询串或哈希。

### 只读检查脚本

以下 PowerShell 命令只下载脚本并计算摘要，不执行脚本，不写入访问记录。需在正式域名接通后运行。还要在浏览器核对 MIME、跨域响应头及实际 CSP。

```powershell
Add-Type -AssemblyName System.Net.Http
$client = [System.Net.Http.HttpClient]::new()
$hash = [System.Security.Cryptography.SHA384]::Create()
try {
    $bytes = $client.GetByteArrayAsync('https://io011.com/tracker.js').GetAwaiter().GetResult()
    $sri = 'sha384-' + [Convert]::ToBase64String($hash.ComputeHash($bytes))
    if ($sri -cne 'sha384-JD65KGX9xsGpGHbiecfSEqEH9e5j6bf6Qzco0KVfA7KP2qtAlFIZf150Sjq5Tz6F') {
        throw '脚本摘要与审核版本不一致，保持关闭'
    }
    Write-Output '脚本完整性校验通过'
} finally {
    $hash.Dispose()
    $client.Dispose()
}
```

## 三、构建和隔离验收回执

使用 proim `c373885` 的 `publicViewer()` 和 `history()` 离线打包通过。移除统计初始化后，公开页的主脚本与原始基线一致。鉴权入口、原文过滤和深链清理保持原行为。公开索引在临时目录生成并清理。接收端的路径处理与官方脚本摘要也通过该版发布器检查。

复核时在 epic 仓库根目录运行以下命令，使用 Node.js 24 和 proim 发布源码。将环境变量指向本机 proim 源码根目录。直接读取 Windows 工作区中的 CRLF 文件可能导致该版发布器的鉴权检查失败，以下命令与发布器一样从 Git 读取 LF 原文。

```powershell
$env:PROIM_SOURCE = (Read-Host '请输入 proim 源码根目录')
@'
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { execFileSync } from 'node:child_process';
import assert from 'node:assert/strict';
const mod = path.join(process.env.PROIM_SOURCE, 'src/deploy/sites/history.js');
const { publicViewer } = await import(pathToFileURL(mod).href);
const src = execFileSync('git', ['show', 'HEAD:web/index.html'], { encoding: 'utf8' });
const page = publicViewer(src);
assert.equal(page.split('function io011PageView()').length, 2);
assert(page.includes('async function boot()') && page.includes('const enabled = true;'));
assert(page.includes('id="visitChoice"') && page.includes('id="visitSettings"'));
assert(!page.includes('id="keybox"') && !page.includes('data-tab="text"'));
console.log('PASS');
'@ | node --input-type=module
```

浏览器测试使用 Edge、合成图谱接口、两个仅监听回环地址的不同端口和空的临时 SQLite 库。使用 io011 `02ea51f` 的真实统计脚本及计数服务。测试代理在本机映射浏览器来源并校验接收端响应头。只在内存中替换测试源、接收地址及回退开关。未向正式站发送测试访问。

| 隔离测试 | 实测结果 |
| --- | --- |
| 空库 → 首次打开 → 同浏览器刷新 → 新浏览器上下文打开 | PV/UV 从 0/0 到 1/1、2/1、3/2。3 次 POST 均为 201，`recorded: true`，项目为 `epic`。2 次 OPTIONS 204，预检不计入 PV |
| 初始化两次，切换朝代、搜索“孔子”、档案、关系网、时间轴、哈希 | 首次打开共 1 次 POST，所有交互新增 0 次 |
| 关闭开关、非指定源、原始鉴权页、iframe、管理路径、回调路径、GPC、DNT、无法读取存储 | 即便已有许可，脚本和上报请求均为 0 |
| 未选择、拒绝后刷新、撤回后刷新 | 脚本和上报请求均为 0，撤回时清除访客号。手机宽度下两种选择均可见 |
| 脚本仍在加载时从本页或另一标签页撤回 | 脚本加载完成后未发出 POST |
| 深链、模拟查询参数和来源 | 只含 `visitorId`、`timezone`、`locale`、`path`、`referrer`。路径为 `/`，来源为空，未发送 Referer 或凭据 |
| 脚本被拦、传输中断、摘要错误或加载超过 8 秒 | 上报 0 次，图谱操作正常 |
| 接口返回 429、响应体中断 | 每页 1 次调用，无应用重试，图谱操作正常 |
| 恢复关闭版 | 新页面无统计请求，原计数仍为 3/2。项目汇总与明细一致，其他项目、io011 项目行和总站汇总增量均为 0 |

**连接异常的边界**　在测试代理收到请求后、返回响应头前强制断开连接，页面只调用 1 次 fetch，浏览器网络面板记录 1 次请求，代理收到 2 次 POST。该场景在代理层终止，未写入计数库。前端无法保证网络层只投递一次。上线前请在隔离环境验证代理不会重试写请求，并由接收端评估去重方案。不要在子站自行追加访客字段或重放。

## 四、开启后观察和回退

只观察已获允许的真实流量。通过 [项目明细](https://io011.com/api/v1/projects/epic/stats) 查看 `totals.visits` 和 `totals.uniqueVisitors`，对照 [项目汇总](https://io011.com/api/v1/stats/projects) 中的 `projectId = epic`，另查 [总站汇总](https://io011.com/api/v1/visits/summary)。不要用打开总站页面的方式检查隔离，也不要给生产库发测试 POST。

| 现象 | 处理 |
| --- | --- |
| 脚本加载失败或 404 | 核对正式域名、项目 ID、打包清单、脚本正文、摘要与 CSP |
| 405 或预检失败 | 检查两层网关路由和实际响应的跨域头 |
| 413 / 415 | 检查请求大小、JSON 类型和代理转发 |
| 202 且 `recorded: false` / 429 | 未计入或限流，停止重试，检查过滤和限流 |

统计异常时先将开关恢复为 `false`，合并到 `main` 并重新发布历史图谱。新开页面验证两类请求均为 0。紧急时发布维护者可执行 `.\scripts\io011.cmd off` 并核对 `status`，这会暂停三个子站的写入。原范围仅为 `sttp-epic` 且需保留科学公式时，可恢复到 `sttp`。变更网关前评估对其他站点的影响。

若站点本身异常且有已验证的上一版，在 proim 进入 **上线 → 发布范围与恢复 → 回退上一版**。确认恢复的是配套的网页与公开数据版本。没有上一版时重新发布已验证的关闭版。保留已有统计库及去重盐，切勿用旧快照覆盖新增访问。
