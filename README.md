# Trae2API-Hub — 国际版、国内版双区多账号网关中枢

<p align="center">
  <img src="https://img.shields.io/badge/Release-v1.1.5-2496ED?style=flat-square" alt="Version 1.0.0">
  <img src="https://img.shields.io/badge/Python-3.11+-blue.svg?style=flat-square" alt="Python">
  <img src="https://img.shields.io/badge/API-OpenAI_Compatible-412991?style=flat-square" alt="OpenAI API">
  <img src="https://img.shields.io/badge/Dual_Realm-CN_%26_Intl-0DBD8B?style=flat-square" alt="Dual Realm">
  <img src="https://img.shields.io/badge/Docker-amd64_%7C_arm64-2496ED?style=flat-square" alt="Docker">
  <img src="https://img.shields.io/badge/License-MIT-green.svg?style=flat-square" alt="License">
  <img src="https://img.shields.io/badge/Zero-Dependency-ff69b4?style=flat-square" alt="Zero Dependency">
</p>

**Trae2API-Hub** 把 Trae **国际版**与**国内版**的原生模型服务封装成标准 **OpenAI 兼容 API**，支持 Chat Completions、Responses（Codex / Claude Code）与 Anthropic Messages。项目提供双区账号池、自动换区、模型目录、流式推理、工具调用，以及一套完整的 Web 监控看板。

> **1.1.5 的核心变化：模型状态更准确。** 官方客户端可用、但网关 raw_chat 未接入的模型标为「仅 App」，不再误显示为「不可用」；同 Key 模型行自动去重。 看板现在直接读取 Trae v2 entitlement 的 usage_summary，并同时展示国内版与国际版账号。 看板检测到新版本后会显示顶部徽标与「一键更新」按钮，点击即可下载、备份、替换并自动重启。
>
> **1.0.0 的基础：国际版不再需要 Trae 桌面版。**  
> 修复了旧版本头导致的 `4015` 和错误鉴权方案导致的 `4023`，国际版现在使用当前客户端版本头 + `Authorization: Bearer <access_token>` 直接调用官方 `llm_raw_chat`。**Docker / Linux 无桌面环境可以直接运行**，不需要启动 Trae、调试端口或 `websocket-client`。

---

## 🖼️ 看板预览

**网关总览** — 双区状态、账号池、调度器与实时请求：

![网关总览](docs/img/dashboard.png)

**模型库** — 双区模型、上下文/最大输出/思考档位、Free / 升级标记：

![模型库](docs/img/models.png)

**API Key 用量** — 按 Key 的 Token 趋势、模型分布、延迟、日配额与最近请求：

![Key 用量](docs/img/key-usage.png)

**设置** — API Key、模型白名单、日配额、自动降级、配置备份：

![设置](docs/img/settings.png)

---

## ✨ 功能矩阵

### 双区与直连

- 🌐 **国际版**：`core-normal.traeapi.us`，直接 HTTP，不依赖桌面版
- 🇨🇳 **国内版**：`api.trae.com.cn`，沿用成熟链路
- 🔁 **自动换区**：按模型归属自动路由，显式 `?realm=` / `X-Realm` 永远优先
- 🧠 **模型目录**：数量以各区目录快照为准，保留官方展示名、上下文、最大输出、思考档位。`/v1/models` 使用同区快照和本网关可用性，保持客户端模型 ID 稳定。面板会话可通过 `/models/available` 查看账号实时目录；异常时回落同区快照，目录独有模型仅供诊断。
- 🔒 **升级模型标记**：Claude Opus/Sonnet、GPT-6/GPT-5.5 等返回 `upgrade_required=true`，不会伪装成“风控”

### 账号与稳定性

**支持范围：国内版/国际版个人账号。Trae Enterprise/SaaS 尚未接入**，不是选择 `intl` 即可使用的同一协议；显式企业登录态会在导入、刷新和请求前报 `unsupported_enterprise_account`，不回退个人版主机。详见 [企业版支持说明](docs/ENTERPRISE.md)。

- **浏览器 OAuth 登录**：在「添加账号」选择国内版/国际版，打开官方授权页；支持本机自动回调、远程浏览器粘贴回调、取消与超时处理，详见 [OAuth 登录说明](docs/OAUTH.md)。
- 多账号池、权重、启停、冷却、失败重试与自动轮换
- 双区独立选号，Key 可绑定固定出口
- 会话亲和：同一对话优先固定账号，提升上游 prompt cache 命中
- 额度快照：解析 `notify_usage`，提供 `/quota`、`/v1/quota`
- **额度预警 + 自动降级**：额度耗尽或模型需升级时，自动切到备用模型/出口，响应头 `X-Trae-Degraded`
- **临期积分按份额派发**：`expiring_window_days` 圈定临期账号后，`expiring_max_share`（1~99）限制它们合计最多承接的新派发比例，份额按「到期前需消耗的积分/小时 ÷ 区域近期速率」分配、到期越早越大，其余流量照原权重给其它账号；留 0 保持「优先派发给临期账号」。只影响新会话选号，已绑定会话不变。

### API Key 治理

- 多 Key、独立出口、启停、随机生成、掩码展示
- **模型白名单**：`Gemini-*`、`Kimi-*` 等 fnmatch 通配
- **Key 级日配额**：`daily_requests` / `daily_tokens`，0 = 不限制
- 超限 429，模型不匹配 400，均带中文可执行说明
- 按 Key 的用量透视：请求、Token、缓存、平均延迟、模型分布、最近请求

### 协议与客户端

- OpenAI **Chat Completions**：`/v1/chat/completions`
- OpenAI **Responses**：`/v1/responses`（Codex / Claude Code）
- **Anthropic Messages**：`/v1/messages`
- 流式 SSE、`reasoning_content`、工具调用、DSML 回退解析
- 兼容 Cursor、Continue、Cline、Codex、Claude Code、OpenAI SDK 等

### 运维与部署

- 7×24 定时任务：Token 保活、用量刷新、签到、模型探测
- 看板可改每日随机签到窗口（北京时间 `HH:MM`）与账号间隔抖动：`POST /scheduler/config`，`GET /scheduler` 回读，非法值 400
- 看板「API 等价花费」：按 OpenRouter 公开价折算的参考花费，手填价可覆盖（见「API 等价花费」一节）
- 配置备份 / 恢复：`GET /config/export`、`POST /config/restore`
- 单进程、标准库实现，CN/INTL 推理链路零 pip 依赖
- Docker Compose / GHCR 多架构镜像（amd64 + arm64）
- 玻璃拟态看板：桌面 / 移动端自适应，8 个页签

---

## 🚀 快速开始

### 方式一：本机直接运行（推荐先试）

Windows：

`§bat
start-trae2api-hub.bat
`§

Linux / macOS：

`§bash
chmod +x start-trae2api-hub.sh
./start-trae2api-hub.sh
`§

- API Base：`http://127.0.0.1:8791/v1`
- 看板：`http://127.0.0.1:8791/`
- 面板默认密码：`admin`（登录后请立即修改）

### 方式二：Docker Compose

`§bash
git clone https://github.com/shuishuipingan/trae2api-hub.git
cd trae2api-hub
docker compose up -d --build
docker compose logs -f
`§

- 端口：`8791`
- 持久化：`./accounts`（凭证 / 设置）、`./usage`（用量流水）
- 首次以 LAN 模式启动会生成随机 API Key，打印在日志：

`§bash
docker compose logs trae2api-hub | grep -i "api key"
`§

### 方式三：GHCR 预构建镜像

`§bash
docker pull ghcr.io/shuishuipingan/trae2api-hub:latest

docker run -d --name trae2api-hub --restart unless-stopped \
  -p 8791:8791 \
  -v $(pwd)/accounts:/app/accounts \
  -v $(pwd)/usage:/app/usage \
  -e TZ=Asia/Shanghai \
  ghcr.io/shuishuipingan/trae2api-hub:latest
`§

- 包页面：[GHCR Packages](https://github.com/shuishuipingan/trae2api-hub/pkgs/container/trae2api-hub)
- 版本记录：[Releases](https://github.com/shuishuipingan/trae2api-hub/releases)

---

## 📡 调用示例

### Chat Completions

`§bash
curl http://127.0.0.1:8791/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer YOUR_API_KEY" \
  -d '{
    "model": "Gemini-3.1-Pro-Preview",
    "messages": [{"role": "user", "content": "用三句话介绍 Trae"}],
    "stream": true
  }'
`§

### OpenAI Python SDK

`§python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8791/v1",
    api_key="YOUR_API_KEY",
)

resp = client.chat.completions.create(
    model="Doubao-1.5-pro",
    messages=[{"role": "user", "content": "你好"}],
)
print(resp.choices[0].message.content)
`§

### 模型列表

`§bash
curl "http://127.0.0.1:8791/v1/models?realm=intl"
curl "http://127.0.0.1:8791/v1/models?realm=cn"
`§

---

### 本机网页搜索

网关固定使用 TRAE 国际版（`intl`）账号池调用原生网页搜索接口 `/api/ide/v1/web_search`。请求网关时，`Authorization` 使用看板里已启用的网关 API Key。网关按 Key 的账号与账号组限制选择国际账号。

```powershell
$gatewayKey = [System.Net.NetworkCredential]::new('', (Read-Host '网关 API Key' -AsSecureString)).Password
Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8791/v1/web_search' `
  -Headers @{ Authorization = "Bearer $gatewayKey" } -ContentType 'application/json' `
  -Body (@{ query = 'Python pathlib documentation'; count = 3 } | ConvertTo-Json -Compress)
```

接口仅接受从本网关回环地址发来的请求。`query` 为 1 到 500 个字符，`count` 可省略，默认为 5，允许 1 到 10。响应包含 `query` 和 `results`，结果项包含 `title`、`url`、`snippet`。没有可用的 TRAE 国际账号时返回 `503`。

`/v1/web_fetch` 对网页和浏览器资源都先直连。连接或下载响应体超时、中断时，在同一时间预算内，通过 `http://127.0.0.1:10808` 重试失败的请求一次。网页返回的 HTTP 错误直接报告。可用 `TRAE_WEB_FETCH_PROXY` 指定其他 HTTP CONNECT 代理。将该变量设置为空字符串可关闭代理重试。网关在连接前检查目标的公网地址，重定向后也会重新检查。

请求中的 `return_format` 可选 `text`（网关默认）或 `markdown`。响应的 `format` 字段标明正文格式。本机 `webReader` 默认请求 `markdown`。请求中另可传 `render: true`（仅认 JSON `true`）：目标返回 `401`/`403`/`429` 时改用 Playwright 整页渲染再提取正文；默认不传则这些状态直接按 `502` 报告，不会在请求路径上启动浏览器。渲染依赖缺失时返回渲染层的错误信息。

接口读取 HTML、纯文本、Markdown、JSON 和常见 XML 订阅源，支持 gzip 与 deflate。HTML 内页优先匹配站点规则和语义正文。无匹配时，可用 Readability 从段落中识别正文。对只返回导航或加载提示的页面，会尝试从页面现成数据提取正文，或用本地 Chromium 渲染后再提取。响应传输体和解压结果各限 2 MiB，输出超过 10 万字符时会标记截断。PDF 等二进制文档返回 `415`。

可用 `python -m pip install -r requirements-web-fetch.txt` 安装增强依赖，再用 `python -m playwright install chromium` 安装浏览器。站点规则默认读取相邻项目 `simpread/src/website_list.json`，也可用 `TRAE_WEB_FETCH_SITE_RULES` 指定文件。支持标签、属性和简单选择器，简悦插件及自定义 JavaScript 规则需逐条移植。缺少依赖时使用已有静态解析，`TRAE_WEB_FETCH_RENDER=0` 可关闭本地渲染。

## 🔀 Qoder CN 中转（可选）

除 Trae 双区外，网关还可以把 **Qoder CN** 当作第三个上游，与 Trae 并列共用
`/v1/chat/completions`。配置完整凭据后才可用；未配置时不读取桌面登录态、不访问 Qoder 上游。当前仅支持 Chat Completions，不支持 Qoder 的 Responses / Anthropic Messages。

### 模型命名

Qoder 的模型 id 一律带 `qoder/` 前缀。两家都有 GLM-5.3 / Kimi-K3，裸名会选到错的那一家：

| id | 模型 | id | 模型 |
|---|---|---|---|
| `qoder/auto` | Auto | `qoder/gmodel` | GLM-5.3 |
| `qoder/qmodel_latest` | Qwen4-Max-Preview | `qoder/gfmodel` | GLM-5.3-Flash |
| `qoder/qmodel_38max` | Qwen3.8-Max | `qoder/kmodel_latest` | Kimi-K3.1-Pro |
| `qoder/qfmodel` | Qwen3.8-Flash | `qoder/kmodel` | Kimi-K2.8-Preview |
| `qoder/dmodel` | DeepSeek-V4-Pro | `qoder/jmodel` | Step-5-Preview |
| `qoder/dfmodel` | DeepSeek-Flash | `qoder/mmodel` | MiniMax-M3.1-Flash |

**仅接受 `qoder/<key>`**。裸 key / 显示名不选择 Qoder，避免抢占 Trae 路由；以上为示例，实际可用模型以配置账号的 `/v1/models` 目录为准。Qoder 归属 CN：绑定国际出口的 Key 不可调用；既有模型白名单、封禁、日配额与本地上下文预算同样生效。`tool_choice` 仅支持省略或 `auto`，其他取值明确报错。

```bash
curl http://127.0.0.1:8791/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"qoder/gmodel","messages":[{"role":"user","content":"hi"}],"stream":false}'
```

### 凭据

推荐通过以下三个**必填**环境变量配置；任一认证变量存在即使用 env 模式，缺项明确失败，不从个人文件补齐。核心网络协议只用标准库。Windows 桌面导入默认关闭，须显式设置 `QODER_DESKTOP_IMPORT=1`；此可选路径使用 DPAPI，并额外需要 `pycryptodome`（`python -m pip install pycryptodome`），不包含在默认镜像中。

| 变量 | 用途 |
|---|---|
| `QODER_CN_TOKEN` | `dt-` 开头的访问令牌（给了就不读桌面端） |
| `QODER_CN_UID` | 账号 uid |
| `QODER_CN_MACHINE_ID` | 必填机器标识；env 模式不回退个人缓存 |
| `QODER_DESKTOP_IMPORT` | `1` 显式开启 Windows 桌面只读导入；默认关闭 |
| `QODER_CN_DATA_DIR` | 覆盖桌面端数据目录 |
| `QODER_DISABLE` | 设为 `1` 整体关闭 Qoder 通道 |

自检：`python trae_qoder.py`（打印凭据、模型列表，并跑一次对话）。

> 思考型模型（如 `qoder/kmodel_latest`）会先吐大量 `reasoning_content`，
> `max_tokens` 给小了会只拿到思考、`content` 为空。正文在 `message.content`，
> 思考过程在 `message.reasoning_content`。

---

## 🧭 国际版模型与额度

先在 Trae 国际版客户端打开模型列表，让客户端刷新本机缓存。在仓库根目录执行以下命令，预览并导出国际版快照。

```powershell
python -X utf8 _refresh_catalog.py --realm intl --dry-run
python -X utf8 _refresh_catalog.py --realm intl
```

脚本从 `%APPDATA%\Trae\User\globalStorage\state.vscdb` 读取模型目录并更新 `trae_catalog_intl.json`。用国际版或未绑定区域的 API Key 查询 `GET /v1/models?realm=intl`，缓存过期后即可看到新清单。若部署使用镜像内的快照，更新后重新构建并部署镜像。

实际可选模型以账号在 Trae 客户端显示的权限为准。

官方免费额度用尽时返回 `4008 quota exceeded`。网关结束当前请求并返回 **HTTP 429** 和 `Retry-After: 7200`。接下来的 2 小时内，选号会跳过这个账号的该模型，其他模型仍可使用。冷却期间再次收到额度错误时，`Retry-After` 显示剩余秒数。

`§http
HTTP/1.1 429 Too Many Requests
Retry-After: 7200

{
  "error": {
    "type": "quota_exceeded",
    "message": "Trae 免费额度已用尽（4008 quota exceeded）..."
  }
}
`§

上游按模型限额（Trae `3004` / `4007` / `4009` / `4021`，表现为 `We're sorry, your requests have exceeded the rate limit`）只冷却**命中账号的该模型**，账号的其它模型照常可用。网关当场换同区其它账号继续本次请求；模型规则不限区（自动双区）时，本区的该模型全部冷却后换另一个区。所有账号的该模型都在冷却时才返回 **HTTP 429**（`type: rate_limit_error`，`code` 为命中的业务码），`Retry-After` 为池内最短剩余冷却。同一账号同一模型每次冷却结束后再次命中，冷却递进：**2 小时 → 6 小时 → 24 小时**；冷却期间并发返回的限额算同一次事故，不重复升级。上一次冷却结束 1 小时后没有再命中则视为恢复，重新从 2 小时起。计数落盘，重启不清零。

查看剩余额度：

`§bash
curl -H "X-Panel-Token: $PANEL_TOKEN" http://127.0.0.1:8791/quota
`§

---

## 🛡️ API Key 配额与模型白名单

设置页「API Key 与出口绑定」每个 Key 支持：

`§json
{
  "name": "Cursor",
  "realm": "intl",
  "models": ["Gemini-*", "Kimi-*"],
  "daily_requests": 200,
  "daily_tokens": 2000000
}
`§

- `models`：大小写不敏感，支持 `*` 通配；空 = 不限制
- `daily_requests`：当日成功请求数；0 = 不限制
- `daily_tokens`：当日成功请求 token；0 = 不限制
- 计数来源：`usage.jsonl`，10 秒缓存，不增加上游调用

---

## 🪂 额度预警与自动降级

设置页可配置：

`§json
{
  "enabled": true,
  "fallback_model": "Doubao-1.5-pro",
  "fallback_realm": "cn",
  "on_quota": true,
  "on_upgrade": true,
  "warn_below": 10
}
`§

触发后自动换模型/出口：

`§http
X-Trae-Degraded: Gemini-3.1-Pro-Preview -> Doubao-1.5-pro (quota)
`§

- 面板顶部显示国际版额度告警
- 账号行显示 `INTL 额度已用尽`
- 自动降级默认关闭，可在设置页显式开启

---

## 💲 API 等价花费（参考 OpenRouter 价）

看板「用量洞察」的第一张卡片：把网关转发的 token 按 OpenRouter 公布价折算成美元，回答「这些 token 如果走 OpenRouter 大概值多少钱」。**只是参考估算，不是 Trae 账单**，也不能用于结算；官方积分消耗看同页的「官方积分消耗」。

- 计价口径：输入按缓存命中 / 未命中两档、输出一档，单位 USD / 1M tokens；长上下文阶梯价按 OpenRouter 的 `min_prompt_tokens` 生效；人民币按快照里的汇率折算。
- 价格来源（逐级回落）：`usage/pricing-overrides.json`（手填）→ `pricing/trae_pricing.json`（OpenRouter 快照）→ 内置静态表。模型名按目录真名 / 显示名 / 别名匹配，`cn:` / `intl:` 前缀与 `-solo` 后缀自动去掉；都找不到就**不计价**，不拿同族价格硬套。
- 刷新快照：`python _refresh_pricing.py`（联网读 `openrouter.ai/api/v1/models`）。
- 未定价的模型：卡片显示「N 个模型未定价」，鼠标悬停能看到是哪些；在覆盖表里补一行，历史用量会按新价补算。

`§json
{
  "Doubao-Seed-2.1-Pro": {"in": 0.5, "cached": 0.5, "out": 2.5},
  "my-private-model": [1.0, 0.1, 2.0]
}
`§

键写目录名或显示名都行（大小写不敏感）；`in` = 缓存未命中的输入价，`cached` = 缓存命中价（缺省同 `in`），`out` = 输出价。接口 `GET /pricing`（面板会话）返回实际用过的模型里哪些有价（`table`）、哪些没有（`unpriced`）。

---

## 💾 配置备份 / 恢复

设置页「配置备份 / 恢复」：

- 一键导出 `settings`（面板密码、API Key、limits、auto_degrade）+ 双区账号凭证
- 恢复前自动写 `accounts/config-backup-<时间>.json`
- 恢复后面板可能需要重新登录

接口：

`§http
GET  /config/export?download=1
POST /config/restore
`§

两者都需要 **面板 token**，不接受普通 API Key。

---

## 🔄 版本检测与一键更新

- 看板加载时强制检查 GitHub 最新 Release；有更新时顶部出现「有新版本 → 一键更新」。
- 设置 → 运行信息也会显示当前版本、最新版本与「一键更新」按钮。
- 点击后自动：下载 release tarball → 安全解压 → 备份到 `update-backups/` → 替换代码 → 重启网关。
- 页面轮询 `/health`，检测到新版本后自动刷新；进度与错误写入 `update.log`。
- 更新过程不会覆盖 `accounts/`、`usage/`、`.git/`、`update-backups/`。

回滚：停止网关，解压最近的 `update-backups/update-*.tar.gz` 覆盖项目目录，再重新启动。

> Docker 部署不支持容器内自更新（重建后文件会丢失）。请使用 `docker compose pull && docker compose up -d`。

## 🐳 Docker 说明

- 镜像内监听 `0.0.0.0:8791`
- 必须挂载 `/app/accounts` 和 `/app/usage`
- `HOST` / `PORT` / `API_KEY` / `TZ` 环境变量可覆盖
- 健康检查：`GET /ping`
- 数据目录 **不要提交到 Git**；`.gitignore` 已排除

---

## 🧱 项目结构

`§text
trae2api-hub/
├── trae_proxy.py          # HTTP 网关、路由、看板 API、SSE
├── trae_client.py         # CN / INTL 上游协议与流式解析
├── trae_accounts.py       # 账号池、凭证、冷却、导出
├── trae_catalog.py        # 双区模型目录与元数据
├── trae_anthropic.py      # Anthropic Messages 适配
├── trae_pricing.py        # 成本估算
├── trae_scheduler.py      # 定时任务
├── trae_tasks.py          # 签到 / 保活 / 刷新
├── dashboard.html         # 看板（8 页签）
├── dashboard-v3.js/.css   # 看板交互与玻璃拟态主题
├── dashboard-charts.js    # 零依赖 Canvas 图表
├── Dockerfile
├── docker-compose.yml
├── docs/img/              # 看板截图
└── .github/workflows/     # 测试 + GHCR 多架构构建
`§

---

## 🧪 自检

`§bash
python _test_trae.py
`§

当前基线：

`§text
PASS=204  FAIL=0  SKIP=0
`§

诊断：

`§bash
python _diag_gateway.py --chat
`§

---

## 🔐 数据与安全

- `accounts/` 内含 token、refresh token、面板密码哈希、API Key；**绝不要提交**
- `usage/` 含请求流水；同样不要提交
- 配置导出文件包含密钥，妥善保管
- 建议生产环境修改默认面板密码、启用 API Key、限制网络入口

---

## 🗺️ Roadmap

- [x] 国际版直连（无桌面 / Docker）
- [x] 双区账号池 / 自动换区
- [x] 模型目录与升级标记
- [x] 额度预警与自动降级
- [x] API Key 日配额 / 模型白名单
- [x] 按 Key 图形化用量页
- [x] 配置一键备份 / 恢复
- [x] 版本检测与一键自动更新
- [ ] 定时配置备份与保留策略
- [ ] Webhook / 飞书 / Telegram 告警
- [ ] 智能成本-延迟路由
- [ ] 多租户账单与预算


---

## Agent 通道（SOLO，1.4.3）

CN 的 SOLO/Agent 模型通过纯 HTTP 通道执行：

    POST https://trae-api-cn.mchost.guru/api/agent/v3/llm_utils_chat
    function = solo_agent_remote  # Seed-Code (Doubao-Seed-Code), Qwen3.8-Flash (qwen3.8-flash)
    function = solo_work_lite     # 其余已接入的 SOLO 模型

这条通道只需要：

    Authorization: Cloud-IDE-JWT <accessToken>
    X-Cloudide-Token / X-Ide-Token / X-Uid
    X-Machine-Id / X-Device-Id

不需要 SQLCipher、不需要 AHA、不需要本机 Trae CN 进程。

### 已接入

    /v1/chat/completions  -> 自动识别 20 个 SOLO 模型
    /v1/responses         -> 同一批国内版模型，支持 JSON 回复和流式 SSE
    /v1/agent/chat        -> 显式 Agent 入口

三个入口均支持上述两个 Agent 专有模型的目录别名，也接受这些名称加 `-solo` 后缀。

Codex 的自定义提供商可将 `base_url` 指向网关的 `/v1`，使用 `wire_api = "responses"` 和 `supports_websockets = false`。流式请求会逐段返回正文。函数工具和自由格式工具由客户端执行，工具结果使用同一个 `call_id` 回传。多轮请求需要把历史放在 `input` 中。

支持视觉的 SOLO 模型可在 `user` 消息中接收 `image_url`，其中 `image_url.url`
必须是 `data:image/png;base64,...` 等内联图片（PNG、JPEG、WebP 或 GIF）。
默认按 Base64 解码后的字节数计限：单图 5 MiB、整次请求 10 MiB（含历史消息中的图片）。图片过大时可以在发送端压缩或移除旧图；自管网关也可以在启动前通过环境变量调整：

```dotenv
TRAE_SOLO_MAX_IMAGE_BYTES=10485760
TRAE_SOLO_MAX_TOTAL_IMAGE_BYTES=25165824
```

上例分别设为 10 MiB 和 24 MiB。两个配置均须为正整数字节数，单图上限不能大于请求合计上限。使用本仓库 Compose 时，可把配置写入同目录的 `.env`，然后执行 `docker compose up -d --build trae2api-hub`。自定义 Compose 文件需在服务的 `environment` 中显式传入配置。JSON 请求体另受 `TRAE_MAX_PAYLOAD_BYTES` 限制（默认 50 MiB，按编码后大小，Base64 约增加三分之一）；提高网关上限不会改变上游模型的图片限制。SOLO 不接收远程图片 URL；这些请求会返回 400，而非静默丢图。
SOLO 不接收远程图片 URL；这些请求会返回 400，而非静默丢图。
上游只接受 `user` 消息里的图片：`tool` 回执（如 `/v1/responses` 的
`function_call_output` 里回图的工具）、`assistant` 或 `system` 消息带的图片，
会在原位替换为一行说明，并挪进紧随其后的一条 `user` 消息（排在整串工具回执之后），
而不是返回 400——否则这段历史每轮都会被拒，会话无法继续。

示例：

    curl -X POST http://127.0.0.1:8791/v1/chat/completions \
      -H "Content-Type: application/json" \
      -d "{\"model\":\"deepseek-v4.1-flash\",\"messages\":[{\"role\":\"user\",\"content\":\"只回答好\"}]}"

### 跨设备 / 跨账号

每个账号需要自己有效的 accessToken，以及该账号登录设备的：

    machine_id
    device_id

网关优先从账号 extra 的 machine_id/device_id 读取，其次读环境变量：

    TRAE_DEVICE_ID
    TRAE_MACHINE_ID

因此换设备时把该设备的 device_id/machine_id 写进账号或环境变量即可；换账号时导入该账号自己的 accessToken。不会再依赖本机 App 或 SQLCipher。

### 兼容层

旧的 UI/AHA 桥还保留在 tools/trae_ui_agent.mjs，只有在设置：

    TRAE_AGENT_UI_FALLBACK=1

且本机 Trae CN 以 CDP 9335 启动时才作为 fallback 使用。

### 边界

没有有效 CN accessToken，或 device_id/machine_id 与该账号设备不匹配时，SOLO 通道会被上游拒绝。这不是无账号方案。

---

## 📄 License

[MIT](LICENSE)

> Trae 是其所属公司的商标。本项目为个人学习与自托管网关实践，与官方无隶属关系；请遵守你所在地法律及官方服务条款，仅使用你拥有合法访问权的账号。
