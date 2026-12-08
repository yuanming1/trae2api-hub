## [Unreleased]

### 新增功能

- 新增 New API 兼容积分接口 `GET /api/usage/token`（尾斜杠同义）。默认复用 `/credits/summary` 本地快照，映射为 `data.total_available` / `total_used` / `total_granted` / `unlimited_quota`；快照超过 1 小时只放行一次 `/accounts/credits` 逐账号强刷，鉴权沿用现有 API Key / 面板会话。
- 新增 New API 余额换算所需的公开只读 `GET /api/status`，固定返回 `data.quota_per_unit: 1`，避免 Trae 积分被再次换算截断。
- 每日签到改为**每天随机时刻**：每个北京时间签到日在 `09:00~22:00` 窗口内随机抽一个时刻，到点只跑签到（账号间仍 45~120s 错峰）；时刻落盘、重启不重掷，到点时进程不在则当天恢复后补跑，跨日不补。`09:00 / 21:00` 维护巡检在该时刻之前不再跑签到，之后仅在本日签到未成功时兜底重试（`claim_checkin` 幂等，成功后不重复）。窗口用 `TRAE_CHECKIN_WINDOW_START` / `TRAE_CHECKIN_WINDOW_END`（`HH:MM`，北京时间）或 `Scheduler.configure(checkin_window_start=…, checkin_window_end=…)` 调整；起止相同即固定时刻。`GET /scheduler` 新增 `checkin_window_start/end`、`checkin_time`、`checkin_fired/ok/due`、`timezone`，看板调度栏显示「签到 09:00~22:00 随机（北京时间）· 今日 HH:MM:SS 待执行/待补跑/已执行」及保活窗口与时区。
- 看板「排程设置」不再是死 UI：Qoder 遗留的 24 小时圆环 + cron 编辑器（它 POST 的 `/scheduler/config` 后端从未实现，保存必 404）改为「随机签到窗口 起/止（`HH:MM`，北京时间）+ 账号间隔抖动 + 保存」，状态栏 30s 轮询回填、编辑中不覆盖。新增 `POST /scheduler/config` → `Scheduler.configure_from_payload()`：接受 `checkin_window_start` / `checkin_window_end`（只改一端另一端沿用，起止相同即固定时刻）、`checkin_jitter` / `checkin_interval` / `schedule_jitter_seconds`，缺省或 `null` = 不改；先全量校验再 `configure()`，非法 `HH:MM`、止点早于起点、未知键、负数 / 超上限秒数一律 400 + 中文原因且不落盘（`configure()` 本身只会静默回退默认窗口，直接暴露会把误填变成重置）；响应即 `status()`，与 `GET /scheduler` 同形；调度器未初始化 503。注意 `TRAE_CHECKIN_WINDOW_*` / `TRAE_CHECKIN_JITTER_SECONDS` 环境变量在重启时仍优先于落盘值。
- 临期积分派发新增**按份额模式**：限额 `expiring_max_share`（%，global / intl / cn）填 1~99 时，临期窗口内账号合计最多承接该比例的新派发——每个账号的份额 = 「到期前需消耗的积分/小时 × 1.5 ÷ 区域近 24h 积分速率」，按最近到期时间排序依次分配（先到期的先拿预算），其余流量按原权重分给其它账号；区域速率取不到（账号尚无 `credit_usage_samples`）时退化为「先到期的拿满上限」。`0`（缺省）或 `≥100` 保持原有的「优先派发给临期账号」硬过滤，升级后行为不变。只影响新会话的选号，已绑定会话沿用原号。`GET /accounts` 每行新增 `expiringWindowDays / inExpiringWindow / drainMode(off|legacy|proportional) / drainShare / drainNeedPerHour / drainRatePerHour`；看板「护栏」列对窗口内账号显示「临期派发」徽标并在悬停时给出份额（此前该列恒为「未启用」）。
- 看板「API 等价花费（参考 OpenRouter 价）」接通真实计价：价格按「`usage/pricing-overrides.json`（用户手填）→ `pricing/trae_pricing.json`（`python _refresh_pricing.py` 从 OpenRouter 拉的快照，按目录真名 / 显示名 / 别名匹配，含长上下文阶梯价）→ 内置静态表」逐级回落，输入按缓存命中 / 未命中、输出三档折算，人民币按快照汇率折算。未定价的模型不计价、名字列在卡片 tooltip 里（「N 个模型未定价」悬停可见），在覆盖表里补一行即计入历史用量。快照本次刷新到 2026-12-06（51 / 58 个目录模型有参考价），`_refresh_pricing.py` 里失效的 `gemini_3.1_pro` / `gemini_3_flash` / `step-5-preview` 映射同步更正。

### 修复

- 签到与福利中心：四张卡片此前没有一张在显示真实数据。连续签到天数在后端写死为 0；积分余额只认 `remain/balance`，读不到上游真实的 `total_balance` 而一律判「未知」；「Pro 福利包」是 Qoder 看板遗留，Trae 并无此物，卡片恒为「待确认」；`/diag/vm` 是不带 `is_vm` 的空壳，看板把「无数据」渲染成「物理机」。
- 积分余额按上游 `ide_user_ent_usage` 解析 `total_balance` 与 `usage_summary`（包内 `credits_limit − usage.credits_amount` 之和与之对账一致）。落盘快照判「未知」而账号当前权益可解析时以后者为准；国际版美元计费账号如实标「不适用」，不再显示成 0。
- 连续签到：`checkin_credits/status` 不返回历史，签到日取上游「签到奖励」包发放日与本地记录的并集，日界按北京时间。签到结果统一回写 `extra.checkin`，连续天数跨重启保留。
- 「Pro 福利包」卡片改为「今日签到」；「仅领 Pro 福利包」按钮改为「仅刷新权益余额」，如实描述 `/tasks/travel` 实际做的事，其 `ok` 不再写死为 `true`。
- 虚拟化检测恢复本机交叉校验。`vmbus.sys` 不再单独作为虚拟机依据（开启 Hyper-V / VBS 的物理机会被误判为 Hyper-V 虚拟机）；Linux 补充 DMI 与 hypervisor 标志。页面先于网关进程更新时提示「需重启网关」，不默认任何结论。
- 签到任务写入签到流水，`/accounts/activity` 返回 `summary`；`/accounts/credits/grants` 列出真实福利积分包（此前恒为空数组）。
- SOLO 流式出口遇到请求里未声明的工具名（服务端内置工具或模型臆造）不再整条 502 `SOLO returned a tool outside the requested tools`。按 OpenAI 语义照常透传 `tool_calls` 并记 WARN（含越界名与请求声明集），由客户端回 tool not found 让模型自纠；此前正文、reasoning 与其它合法调用一并丢失，且与非流式 `trae_solo_chat` 出口不一致。`arguments` 不完整、`finish_reason` 非 `stop` 的结构性校验保持 fail-closed。
- `open_upstream` 同步抛出的非终态 `UpstreamStatus(400, detail)` 在 `/v1/messages`、`/v1/responses` 与 chat 主链路上掉进泛型 `except`，变成 **502 `upstream unreachable: upstream status 400`**，detail 既不回客户端也不进 `usage.jsonl`。实测一夜 162 条此类记录（全部 `deepseek-v4.1-flash`，`elapsed_ms` 中位 14ms = 本地拒绝），真身是会话里一张 SOLO 不接受的图片（`SoloImageError`：外链 / 非用户消息 / 超 5MB），图留在历史里之后每轮都挂；同一错误走 `_handle_agent_solo` 却能正确回 400 + 原文。新增 `Handler._upstream_status_error`，三处调用点在 `TerminalProviderError` 之后接住它：按真实状态码返回、`record_error` 记 detail、本地校验文案标 `invalid_request_error` 而非 upstream。
- SOLO 回灌历史时剔掉引用了本次请求未声明工具的 `assistant.tool_calls` 及其 `tool` 回执（记 WARN）。这是防御性清理：真实上游直连 A/B 证明它**接受**带陌生工具名的历史，所以此前"陌生工具名回灌 → 上游 4001"的推断不成立，该过滤不是 162 条 502 的解药（上一条才是）。只在请求声明了 `tools` 时过滤，未声明的保持原样；剔掉后 `index` 重编，只有越界调用、无正文的 assistant 消息整条略去。
- SOLO 通道不再对「非 `user` 消息带图」回 400 `SOLO images are supported only in user messages`。Codex 的 `view_image` / 回图的 MCP 工具会把图放进 `function_call_output`（`/v1/responses` 入口，转成 chat 即 `role:"tool"`），而这段历史每轮都回灌，会话从此每轮必挂、只能重开（KR 2026-12-01、12-07 共 9 次，DeepSeek-V4.1-Flash / GLM-5.3-Flash 各有）。现在这类图在原位替换为一行说明，并挪进整串工具回执之后的一条 `user` 消息（不插在两条 `tool` 回执中间，只有图的回执也不会被当成空消息剔掉）；越界调用的回执被剔掉时图一并剔除；图片本身的校验（内联、格式、单张与总预算）不变，不识图名单里的模型仍在原位落占位文本。每次有图被挪动记一行 INFO `SOLO moved N image(s) ...`。
- 上游按模型限额 Trae `3004`（`REQUEST_LIMIT`，及同族的 `4007` / `4009` / `4021`）此前不在错误码表里，被兜底映射成 **502 `upstream_error`** 并只给账号 15 秒冷却：KR 实测唯一的国际版账号对 `Seed-2.1-Turbo` 连续 26 小时失败 23 次，每次白等约 123 秒后才报错，期间同模型的国内账号积分充足却没被用到。现在映射为 **429**，新增 `ProviderRateLimit`：只冷却命中账号的该模型（`Account.cool_model_limit`，其它模型照常可用），本次请求自动换同区其它账号；模型规则不限区（自动双区）时本区该模型全部冷却后换另一个区（`open_upstream_any_realm` + `Handler._routing_fallbacks`，仅对模型限额生效，4008 / 风控 / 瞬时故障保持单区语义）；全池冷却才返回 429，`type: rate_limit_error`、`code` 为命中的业务码（后续请求的短路 429 也报 3004 而不是 4008），`Retry-After` 取池内最短冷却。同一账号同一模型每次**冷却结束后再次命中**时冷却递进 **2h → 6h → 24h**——冷却还没结束时又收到限额只可能是并发里已在途的请求，算同一次事故，不升级、只把冷却从这一刻重新计时（否则首个事故的几个并发请求会把它直接顶到 6h/24h）；计数与业务码落盘到 `model_limit_strikes`，重启不清零；上次冷却结束 1 小时未再命中视为恢复。`/v1/messages` 流式补上与 chat / responses 一致的开流前重开（此前任何信封错误都直接发 error 事件），重开后不重复发送 `message_start`。SOLO 通道（`/v1/agent/chat`、国内 SOLO 模型）命中这些码同样按模型冷却并回 429，但不在本次请求内换号。普通 HTTP 429（无业务码）保持原有的账号级 60 秒冷却不变。
- 「API 等价花费」卡片此前恒为 **$0.0000 · 全部模型已定价**：记账调用的 `trae_pricing.compute_row` 并不存在，`AttributeError` 被 `except Exception` 静默吞掉，每一行都落成 `priced=False` / 花费 0；`/pricing` 返回的 `{prices, overrides}` 与面板读的 `table` / `unpriced` 对不上，「没有未定价模型」其实是「接口没说」；`pricing/trae_pricing.json` 快照运行时没有任何代码读它。现在 `compute_row` 落地并接上快照；`/usage`、`/usage/daily` 与用量分析三处统计统一走 `_row_cost`——写侧已计价的行取落盘值，功能上线前的旧行与当时未计价的行按当前价表现算，历史用量不再是 0；`/pricing` 返回实际用过的模型里哪些有价、哪些没有；面板在 `/pricing` 不可用或网关未重启到新版本时显示「参考价表暂不可用」而不是「全部模型已定价」；计价异常只告警一次、行照常落盘。旧实现的「`glm-` 前缀继承」会把 GLM-5.3-FlashX 套成 GLM-5.3 的整价，改为只认精确的目录名 / 显示名 / 别名，找不到就不计价。

### 合并上游 v1.9.0

- 保留本仓库的 SOLO 路由口径：`SOLO_AGENT_MODELS` 里的全部模型在 `/v1/chat/completions`、`/v1/responses`、`/v1/messages` 三个入口都走 SOLO 通道（上游只放行两个仅 SOLO 模型）。规则或 Key 把请求绑定到国际区时不强制进 CN SOLO 处理器——`Seed-2.1-Turbo` 在国际区是 Dola 模型，走 raw 传输；`/v1/responses` 的模型预检只在请求确实走 CN SOLO 时才带上 CN 别名。
- 同一请求只做一次区服决策：`do_POST` 已经决策过（高级规则下含一次随机选区），`_handle_agent_solo` 复用该结果，不再第二次随机。
- SOLO 通道的所有上游终态都保留业务码：`4008` 回 429，`4015` / `4019` 风控回 403，不再压成 502。记录终态只是簿记，账号对象没有冷却接口时跳过冷却，终态本身照常返回。
- SOLO 流在没有 `finish_reason` 也没有 `[DONE]` 就断开时按 502 处理，不再当成正常结束；用量帧里的 token 字段畸形时按「未上报」记（响应里不带 `usage`），不再伪造成 0。
- SOLO 图片限额改为服务端配置（上游）：`TRAE_SOLO_MAX_IMAGE_BYTES` / `TRAE_SOLO_MAX_TOTAL_IMAGE_BYTES`，默认单图 5 MiB、整次请求 10 MiB，超限文案区分单图与累计；不识图模型的占位文本、非 `user` 消息带图挪进后续 `user` 消息（本仓库）保持不变。
- `/v1/responses` 的 SOLO 请求不参与自动换区（SOLO 是 CN 专用传输），其余模型规则不变。

### 验证

- `test_issue_scheduling.py` 新增 `RandomCheckinScheduleTests`（16 例）：时刻按比例落在窗口内、跨重启不重掷、到点只跑一次、当天错过补跑、跨日不补、维护巡检时刻前不抢跑 / 失败后兜底重试、签到周期不动维护窗口、两者同时到点先巡检、环境变量与 `configure` 调窗口、v3 旧状态自动升级 v4。旧抖动测试把随机窗口挪到 23:00~24:00 隔离。整套在 `TZ=UTC0 / KST-9 / EST5 / NST-3:30` 下通过（签到日界按北京时间，与机器时区无关）。
- `test_issue_dashboard.js` 新增调度状态行回归：随机签到文案三态、旧后端 `checkin_times` 回退、国际版视图。
- 新增 `test_issue_checkin_center.py` / `test_issue_checkin_center.js` 与 HTTP 层回归并纳入 CI。夹具取自实测响应的裁剪版，不含真实账号标识；未使用真实账号触发签到。
- `_test_trae.py` [6] 新增 SOLO 流式未声明工具名透传回归。
- `test_issue_solo_images.py` 新增 7 例、扩展 1 例：tool 回执带图（流式 / 非流式）挪进后续 `user` 消息、`responses_to_chat -> _solo_messages` 组合（`function_call_output` 带 `input_image`）并记 INFO、并行回执时图排在整串回执之后且只有图的回执不丢、assistant / system 带图同样挪走、外链 / 坏 base64 的回执图照旧 400 不打上游、越界回执连图剔除、名单模型原位占位、挪走的图与 user 图共用总预算；原「assistant 带图 400」断言随之改写。`test_issue_solo_stray_tool.py` 新增 `/v1/responses` 真实 `open_upstream` 全链路一例。均为离线夹具，未发真实请求。
- 新增 `test_issue_credit_drain.py`（22 例）并纳入 CI：限额键往返与两种设置形态、`_weighted_pick` 权重覆盖的比值、份额 = need ÷ 速率、小包低于上限 / 巨大包触顶、EDF 顺序与预算剩余、速率未知时的退化、饱和号跳过、粘性会话不变、800 次 pick 分布 0.375±0.01、`list_public` 六字段与区域速率缓存 TTL、视图异常不影响列表。`test_issue_dashboard.js` 新增 `accountGuardBadge` / `limitNote` 回归；`test_issue_solo_groups.py::ExpiringCreditsRouting` 不改一字原样通过，作为旧路径守卫。
- 新增 `test_issue_solo_stray_tool.py`（纳入 CI）：真实 `ThreadingHTTPServer` + 真实 Handler，只换假上游吐出越界工具名，覆盖 `/v1/messages` 流式 / 带正文 / 非流式、`/v1/responses`、`/v1/chat/completions`（compact 别名进守卫、目录名短路到 `_handle_agent_solo`）。同一用例对旧守卫跑：非流式收到的正是线上原文 `上游瞬时故障 (HTTP 502)…SOLO returned a tool outside the requested tools`，且 502 被判为瞬时故障触发同账号自动重试；流式则 200 开流后中途断掉。另覆盖回灌过滤：混合历史只剔越界调用与回执、`index` 重编、合法往返原样、未声明 `tools` 不过滤、`/v1/chat/completions` 与 `/v1/messages` 发给上游的报文不含陌生名；以及本地校验拒绝：`/v1/messages`、`/v1/responses`、chat 别名三路的坏图片均回 400 + 原文并记入 `record_error`、不触上游，目录名对照路保持不变。`deepseek-v4.1-flash` 真实链路：基线 / 污染历史 / 3.2MB 大请求均 200，直连上游对带陌生工具名的历史同样 200。
- `test_issue_scheduling.py` 新增 `ConfigurePayloadTests`（4 例）：合法三字段生效并落盘、只改一端沿用与固定时刻、11 种非法值逐个返回错误且窗口 / 节流 / 状态文件字节不变、空 payload 不借 `configure()` 重掷维护抖动。`test_issue_http.py` 新增 [10]（19 项）：真实 Handler 上 `POST /scheduler/config` 的 503 / 401 不落盘 / 五类 400 / 生效 + `GET /scheduler` 回读 + `scheduler.json` 落盘 / 只改一端 / 固定时刻 / 空 payload。`test_issue_dashboard.js` 新增三例：圆环 / cron 标识符已清空、编辑器回填与 `_schedDirty` 守卫、`saveSchedule` 前端拦截 + 请求体 + 回读 + 400 透出。
- `test_issue_risk.py` 新增 6 例：`3004` 在 chat / responses / messages × 流式 / 非流式 × HTTP 429 / SSE 信封 12 种组合下只冷却命中账号的该模型并换号成功（会话绑定保留，Anthropic 流式重开后 `message_start` 不重复）；两账号都命中后 12 种组合回 429 + `Retry-After: 7200`，且下一次请求不打上游、仍报 `3004`；换号途中真遇 `4008` 仍按 4008 终态；冷却 2h → 6h → 24h 递进、落盘重载不清零、恢复后回到 2h；`open_upstream_any_realm` 只对模型限额换区、全区不可用时抛最初那条并取最短等待。`test_issue_solo_groups.py` 新增自动双区规则下 `intl` 限额后换 `cn`、冷却后后续请求只剩 `cn`、显式限区规则不换区三段回归。
- 新增 `test_issue_pricing.py`（27 例）并纳入 CI：快照键大小写不敏感、显示名经目录别名命中（FlashX 不再套 GLM-5.3 整价）、`cn:` / `intl:` 前缀与 `-solo` 后缀、未知模型不猜价、坏快照条目跳过、覆盖表优先且能给未知模型定价、覆盖表改动即时生效、静态表只做精确匹配、近似条目保留 note；缓存命中 / 未命中拆分、cached 不超过 prompt、阶梯价按 `min_prompt_tokens` 生效、脏 token 值不抛异常、`price_for` / `cost_of` 契约不变；读侧已计价行取落盘值、旧行现算、后补覆盖表计入历史；`table()` 两种口径。网关接线：`record_usage` 落盘 `priced` / `cost_usd` / `cost_cny` / `price_or_id`、计价异常只告警一次且行照常落盘、`/usage` 快照回填旧行、用量分析与 `/usage/daily` 同口径、`/pricing` 只列实际用过的模型。`test_issue_dashboard.js` 新增等价花费卡片回归：金额、未定价清单进 tooltip、进度条按已定价占比、旧网关响应显示「参考价表暂不可用」。


## [1.9.0] - 2026-12-07

### 新增

- #21：`/v1/responses` 将国内 SOLO 模型路由到 SOLO 上游，替代会返回 4023 的 IDE raw 通道。支持 JSON 与流式 SSE、函数工具与自由格式工具，工具结果可用原 `call_id` 回传；多轮历史放在 `input` 中，`previous_response_id` 明确返回 400。
- SOLO 流式响应先发送首个文本分片；工具参数完整聚合并通过 JSON 校验后才下发，截断或非法参数以失败终态结束，不产生可执行的空调用。

### 修复

- SOLO 图片限额改为服务端配置：默认单图 5 MiB、整次请求 10 MiB（按 Base64 解码后字节计），可通过 `TRAE_SOLO_MAX_IMAGE_BYTES` / `TRAE_SOLO_MAX_TOTAL_IMAGE_BYTES` 调整；错误信息区分单图与累计超限，Compose 默认透传这两个变量。
- SOLO Chat 与 `/v1/responses` 统一执行 CN 区服绑定：绑定国际出口的 Key 调用任何 SOLO 模型都会返回 400，不再静默走 CN 传输。上游 `4008` / `4015` / `4019` 保留业务码，分别返回 429 与 403，而非笼统 502。
- 上游用量的畸形字段不再中断 SOLO 流：按缺失记账，正文与终态事件照常完成。
- 启动端口探测只把本网关的 `/health` 认作已有实例。此前同机其它反代（如 wb-proxy）也带 `accounts` 字段，会被误报「已在运行」或导致绑定失败退出 1；现在明确报告占用端口的程序并给出排查命令。
- Windows 启动器显示并回传真实退出码，附带 `faulthandler`；控制台关闭/注销/关机与 Ctrl+C 会记录停止原因。

### 验证

- 本地完整回归、Python 3.11 / 3.13 / 3.14 CI 与 Node 面板回归通过。SOLO Responses 路由、工具回传、图片限额、端口探测均用本地 HTTP 与模拟上游验证；未用生产账号做端到端联调。

## [1.8.0] - 2026-12-05

### 修复

- #15 / #17：停用仍签到开关持久化，手动与定时签到遵守账号例外。停用账号不会恢复推理和其他维护任务资格。
- #16 / #17：签到徽标与上游确认状态一致；按服务端日期判断，重启可恢复，跨日不会把历史记录显示成今天已签到。

### 实时目录（#18 / #19）

- `/v1/models` 默认提供本区域的已知网关模型（快照与本地可用性），不读取上游账号目录、不改变推理路由。
- 面板模型库读取同区域官方实时目录，仅供诊断：新增模型标为 `catalog_only`；分组遗漏不代表模型下线，畸形或空目录回退本区域快照。实时结果按账号凭据隔离且不落盘。
- `?include_unavailable=1` 与 `/models/available` 需要面板会话。实时请求只使用该区域明确允许的 HTTPS 主机，不跟随重定向。

## [1.7.2] - 2026-11-23

### 修复

- #13 / #12：SOLO 流式响应在结束帧与 `[DONE]` 之间发送真实上游用量；未报告用量时不伪造。
- #14：SOLO 保留 `user` 消息中的内联 Base64 图片。限 PNG、JPEG、WebP、GIF，单图解码后 5 MiB、每请求 10 MiB；外链和不支持的格式返回 400。
- 两组 SOLO 流式用量及图片转发用本地 HTTP 和模拟上游验证，新增回归纳入 CI。

## [1.7.1] - 2026-11-21

### 修复

- SOLO 通道按模型所属分组选择 `function`。上游 `llm_utils_chat` 的 `solo_work_remote`（18 个）与 `solo_agent_remote`（20 个）模型集合不通用，`Doubao-Seed-Code`（显示名 Seed-Code）和 `qwen3.8-flash` 只在 agent 组。旧实现对所有模型统一发 `solo_work_lite`，这两个模型必被上游拒绝：`4001: We're sorry, the param is invalid`——错误文案容易被误判成 `max_tokens` / `messages` 问题，实际是模型与 function 不匹配。
- #10 补齐上述两个模型的目录别名和 `-solo` 入口，保留 Key 白名单规则，并检查模型封禁、上下文与出口绑定。
- #11 Trae 上游明确返回业务码 4015 / 4019 时终止本次请求，不再刷新凭据、换号或重开流；仅按对应冷却策略记录命中账号，普通 401 / 403 的处理保持不变。
- 上游配额耗尽（4008）不再误回 HTTP 502 或在 SSE 中反复重开。未发响应头时返回 429，已建 SSE 时发对应协议的错误终态；不冷却或换号。
- 新增 SOLO、风控与上游配额离线回归，纳入 CI；未使用真实账号触发风控。

## [1.7.0] - 2026-11-18

### 新增

- 合并经修复复审的 Qoder CN 第三上游（PR #8），仅通过显式 `qoder/<key>` 路由 Chat Completions，不抢占既有 Trae 模型。目录支持单区/合并视图，遵守 Key 与模型策略；Responses / Messages 明确返回不支持。
- 默认无配置时不读取桌面状态、不访问新上游。env 模式要求 TOKEN / UID / MACHINE_ID 三项完整；Windows 桌面只读导入须显式 QODER_DESKTOP_IMPORT=1，AES-GCM 路径额外需要可选 pycryptodome，核心 env 协议仍仅用标准库。

### 修复

- 接入统一模型封禁、Key 白名单、CN 出口约束、日配额与本地上下文预算；禁用开关覆盖显式请求，不因禁用或失败回落 Trae。
- 修复通用 Key 日配额读取10秒看板缓存导致连续请求超限仍放行：配额判断改为读取最新本地用量。
- 规范 Qoder 成功/错误记账为 canonical model + provider + CN realm + key/request id；保留真实流式用量，失败不再计成功。
- 流式首帧前错误保留 HTTP 状态，截断/空/非法 SSE 明确失败，客户端断连关闭上游；聚合分片工具调用并验证完整参数，截断不伪造可执行调用。
- 限制上游响应大小、脱敏错误，模型缓存按凭据指纹隔离；移除 fork 专用同步脚本，补 CI 与镜像资源自检。

### 验证与边界

- 新增适配器与真实本地 HTTP 隔离回归；不读取真实账号、不访问实际提供方。上游实时模型可用性以配置账号目录为准，不宣称已做真实账号端到端登录。
- #9 企业版仍缺少实际数据，继续保持开放；本版不虚构 Enterprise/SaaS 支持，保留 v1.6.1 的个人协议隔离。

## [1.6.1] - 2026-11-16

### 问题修复与支持范围

- 针对 #9，明确 Enterprise/SaaS 与个人 CN/INTL 为独立协议；增加账号类型识别及导入、加载、刷新、OAuth、raw/SOLO 的个人协议隔离。已知企业凭据不会回落到个人版默认主机，不会写入个人账号池。
- 修复 refreshToken 管理入口把未知/企业 realm 默认为 cn，以及鉴权头异常被内置 fallback 吞掉的问题。
- OAuth 授权页隐藏企业登录；面板、README 和 [企业版说明](docs/ENTERPRISE.md) 明确当前未实现企业租户代理。#9 的完整企业支持需求仍保留开放，不能把本次隔离修复视为企业端到端验收。
- 新增纯标准库账号类型辅助模块与企业隔离回归，保留协议客户端不可导入时的个人账号内置 fallback；镜像打包自检与 CI 同步覆盖。

### PR 审查

- PR #8（Qoder 第三上游）经隔离 AST/mock 复现存在模型/配额预检绕过、禁用开关失效、同名路由抢占、流式错误/成功重复记账、用量丢失及非流式工具调用丢失；已提交 changes requested，本次不合并、不打包未验收通道。

## [1.6.0] - 2026-11-12

### ✨ 新增功能

#### 浏览器 OAuth 登录

- 新增浏览器 native_ide + S256 PKCE 授权登录（CN / INTL），本机随机端口回调、面板会话绑定、一次性授权码交换、取消、过期及脱敏状态查询。
- 新增远程浏览器/容器部署的回调地址粘贴完成入口；移除旧设备授权探测，保留桌面、JSON 和 refreshToken 导入。
- OAuth 凭证先原子落盘再报告成功；重新登录保留账号启停、权重及路由配置；登录设备密钥与设备标识随账号持久化并用于后续请求。
- 新增隔离 OAuth 协议、真实本地 HTTP 和前端状态机回归，无真实账号登录；说明见 [docs/OAUTH.md](docs/OAUTH.md)。
- 安全约束：`state`/`login_trace_id` 双重绑定且单次消费，回调仅接受对应会话的 `127.0.0.1` 回环监听，交换与用户信息仅允许各区域官方主机，公共状态接口不返回任何令牌、PKCE verifier 或私钥。

## [1.5.1] - 2026-11-11

### 问题修复

- 修复添加账号读取不存在的 OAuth state 导致断连；不支持的设备授权返回 501 JSON，面板提供桌面凭证、JSON 和 refreshToken 三种真实导入入口（#2）。
- 修复桌面/JSON 导入返回结构不匹配、显式路径被忽略、macOS/Linux 凭证路径不正确及扫描结果被前端误过滤（#5）。
- 修复成功请求缺失 usage 时漏记、SOLO 未记账、未知缓存命中被算成 0%，以及用量统计日期窗口和日志路径不一致（#6）。
- 模型上下文配置实现持久化、读取/清除和模型列表回显，并在 raw/SOLO 入口实施本地 UTF-8 保守预算准入；不截断历史，不伪造上游窗口参数（#6）。
- 管理 POST 在执行前检查面板会话；SOLO 不再回退使用禁用账号，补齐成功/失败记账及配置预算检查。
- 修复所有 5 个 shell 启动/防火墙脚本的 Git 执行位；镜像增加脚本 chmod 和运行资源完整性检查（#4）。

### 运行参数与回归

- 每号默认并发由 8 调整为 2；后台签到默认错峰 45~120 秒，定时窗口增加 0~25 分钟抖动，保留手动同步接口短间隔兼容。
- 新增账号导入、上下文、用量、HTTP、SOLO、调度、前端和打包回归；CI 覆盖 Python 3.11 / 3.13 / 3.14。
- 本机离线回归：基线 240 项、上下文/桌面/调度 84 项、用量 64 项、HTTP 95 项、SOLO 52 项、前端 53 项、打包 63 项通过；Windows 下 5 项 POSIX 文件执行位检查跳过。

## [1.5.0] - 2026-11-09

### ✨ 新增功能

- **全新看板 UI 重构**：移植自包含单页 CPAMC 动效系统与仪表盘，支持流式吞吐监控、折线/柱状图表实时渲染。
- **路由与算力编排工作台**：新增账号编排优先层（Tiers）、调度策略（轮询 / 加权轮询 / 优先填满）、会话亲和性管理及模型决策实时命中预览。
- **深度用量统计分析**：单次日志扫描计算 6 大核心 KPI、Top 账号/提供商/模型贡献排行、近 24 小时缓存命中走势与 365 天活跃热力图。
- **多语言（i18n）动态切换**：新增国际化包结构，支持中/英双语无刷新即时切换。
- **Trae 业务深度适配**：完美融合国际版额度预警与自动降级至国内版备用模型，以及网关配置快照一键备份与恢复。

## [1.4.3] - 2026-11-05

### 问题修复
- SOLO 通道 device_id / machine_id 缺省值改为按账号 UID 派生，避免多个部署共用同一硬编码设备导致 4017 风控。
- 账号级 extra.device_id / machine_id 仍然优先。
- 版本号升级到 **1.4.3**。

## [1.4.2] - 2026-11-05

### 🐛 问题修复

- SOLO 通道（Agent 模型）遇到上游 `progress_notice` 的字符串 data 帧时抛
  `AttributeError: 'str' object has no attribute 'get'`，请求 502（实测 kimi-k3 连续 8 次失败 4 次）。
- 带 `tools` 的请求统一回 4001：上游 `FunctionDefinition.tools[].function.parameters` 要 string，
  网关直接送 OpenAI 的 dict。

### ✨ 新增功能

- SOLO 通道支持工具调用：上游 `tool_calls` 增量帧按 index 聚合，回填标准 OpenAI
  `tool_calls`（非流式）与 `delta.tool_calls`（流式），`finish_reason` 相应改为 `tool_calls`。
- SOLO 通道支持多轮工具往返：保留 `assistant.tool_calls` 消息，并给 `tool` 回执补上
  `tool_call_id` + `name`（name 由历史 `assistant.tool_calls` 的 id→name 映射）。
  修复第二轮回灌时报 `4027 tool_call_id is not found ... tool name: ''`。
- 工具调用严格校验：`arguments` 必须是**完整 JSON 对象**（截断/畸形直接报错，不自动修复）；
  上游 `finish_reason` 不是 `stop`（如 `length` 截断）时不再包装成可执行的 `tool_calls`。

### ✅ 测试

- `_test_trae.py` 新增 [6] SOLO 通道分组：非对象 data 帧、tools.parameters 归一、
  tool_calls 聚合、工具消息保留与各类缺字段报错，共 26 项断言。

- 版本号升级到 **1.4.2**。

## [1.4.1] - 2026-10-23

### 问题修复
- 账号测试不再使用非法 model=auto，CN/INTL 分别选择合法 raw 模型。
- 账号池装载时清理已过期冷却，避免 no usable account。
- 统计页补齐卡片、图表和热力图动效；日期区间可交互切换。
- 版本号升级到 1.4.1。

## [1.4.0] - 2026-10-23

### 新增功能
- 接入 Trae SOLO 纯 HTTP 通道：/api/agent/v3/llm_utils_chat。
- /v1/chat/completions 自动识别 20 个 SOLO/Agent 模型。
- 新增 /v1/agent/chat 显式入口，支持流式与非流式。
- 新增统计概览：KPI、Top 账号/提供商、365 天热力图、缓存窗口和趋势图。
- 版本号升级到 1.4.0。

## [1.1.5] - 2026-10-22

### ✨ 新增功能

- 模型页区分「网关可用」与「仅 App」：官方客户端目录存在、但 raw_chat model_list 未返回的模型不再标成「不可用」。
- 模型页统计改为「网关可用 N 个 · 仅 App M 个」。
- 前端按 upstream_key/id 去重，避免同一模型出现两行。
- 工具提示明确说明：官方 App 可见、网关 raw_chat 未接入、直接请求会 4023。

### 🐛 问题修复

- 修复国内版账号可在 App 使用、但看板显示「不可用」的误导。
- 修复 DeepSeek-V4-Flash / V4.1-Flash 等目录模型的状态文案不准确。
- 修复模型目录与动态清单叠加时可能出现重复行的问题。

### 🎨 体验优化

- 「仅 App」模型不再整体变灰，保留完整参数/价格/能力信息。
- 模型页统计更贴近真实：5 个网关可用 + 20 个仅 App。

### ⚠️ 其他变更

- 版本号升级到 **1.1.5**。
- 网关仍只支持 raw_chat 模型；仅 App 模型需要 Agent 通道，当前未接入。
## [1.1.4] - 2026-10-22

### ✨ 新增功能

- 账号页标题旁新增「总可用积分 899.61」，一眼可见。
- 积分汇总保留两位小数，不再把 899.61 截断为 899。

### 🐛 问题修复

- 修复账号页只有单个账号行显示积分、没有汇总入口的问题。
- 修复 `/credits/summary` 的 `by_realm` / `totals` 使用整数截断的问题。

### 🎨 体验优化

- 账号池始终展示国内版 + 国际版，区域徽标区分。
- 总积分、签到积分、套餐三个信息分层显示。

### ⚠️ 其他变更

- 版本号升级到 **1.1.4**。
## [1.1.3] - 2026-10-22

### ✨ 新增功能

- 账号行显示「总积分」：直接读取 Trae v2 `ide_user_ent_usage` 的 `usage_summary`。
- 总积分 = `total_amount - consumed_amount`（当前实测 900 - 0.39 = 899.61）。
- 保留签到积分与套餐展示，不再把签到积分误当总积分。
- 账号池同时显示国内版与国际版账号，不再只显示当前区域。

### 🐛 问题修复

- 修复只读取本地 entitlement、看不到 Trae 总可用积分的问题。
- 修复国内版使用 v1 entitlement 缺少 `usage_summary` 的问题；CN 改用 v2。
- 修复积分汇总把 899.61 截断成 899 的问题，保留两位小数。
- 修复账号池被当前视图过滤、国际版账号不显示的问题。

### 🎨 体验优化

- 账号行格式：`总积分 899.61 · 签到 100 · 免费`。
- 刷新权益覆盖双区全部账号。

### ⚠️ 其他变更

- 版本号升级到 **1.1.3**。
## [1.1.2] - 2026-10-22

### ✨ 新增功能

- 账号积分真实刷新：`/accounts/credits/fetch` 现在调用 Trae `fetch_usage` / `fetch_entitlement` 与国内版签到状态。
- 账号行显示签到积分、套餐、剩余/上限/已用额度。
- `/credits/summary` 增加 `checkin` / `checkin_at` 字段。

### 🐛 问题修复

- 修复「刷新权益」实际调用签到任务、从未刷新积分的错误。
- 修复 `Account.fetch_credits()` 只读本地快照、不请求上游的问题。
- 修复账号页 `credits` 字段缺失，导致积分显示不出来的问题。
- 修复刷新后上游 entitlement 未写回账号、重启后又变回旧值的问题。

### 🎨 体验优化

- 刷新按钮显示成功/失败账号数量与首个错误原因。
- 国际版无签到接口时仍展示套餐/额度，不误报失败。

### ⚠️ 其他变更

- 版本号升级到 **1.1.2**。

## [1.1.1] - 2026-10-20

### ✨ 新增功能

- 更新检测改为页面加载强制刷新，避免 6 小时缓存挡住新 Release。
- 后端检查缓存缩短为 5 分钟；顶部徽标与设置页会更快出现更新提示。

### 🐛 问题修复

- 修复 1.1.0 中自动检查命中旧缓存、发布新版本后不能立即提示的问题。

### 🎨 体验优化

- 更新提示与一键更新流程保持同一入口，减少等待。

### ⚠️ 其他变更

- 版本号升级到 **1.1.1**。

## [1.1.0] - 2026-10-20

### ✨ 新增功能

- 看板自动检测 GitHub 最新 Release，有更新时顶部显示「有新版本 → 一键更新」。
- 设置页「运行信息」增加一键更新按钮，展示当前版本与目标版本。
- 一键更新流程：下载 release tarball → 安全解压 → 自动备份 → 替换代码 → 自动重启网关。
- 更新完成后页面自动轮询 `/health`，版本一致后自动刷新。
- 更新失败时保留 `update.log` 与 `update-backups/update-*.tar.gz`，可手动回滚。
- Docker 部署检测：容器内拒绝自更新，提示使用 `docker compose pull`。

### 🐛 问题修复

- 修复 GitHub tarball 下载 `415 Unsupported Media Type`：改用 `application/vnd.github+json`。
- 修复更新检查没有返回 `tarball_url`，导致无法一键下载的问题。
- 修复看板顶部更新徽标只能跳 Releases、不能直接更新的问题。

### 🎨 体验优化

- 更新按钮显示目标版本号；下载、重启、完成都有状态提示。
- 更新包解压排除 `accounts/`、`usage/`、`.git/`、`update-backups/`，不会碰账号数据。
- 更新前自动生成 tar.gz 备份，更新日志写入 `update.log`。

### ⚠️ 其他变更

- 版本号升级到 **1.1.0**。
- 更新源固定为 `shuishuipingan/trae2api-hub` 的 GitHub Release。

# Changelog

所有重要变更都记录在这里。版本号遵循 [Semantic Versioning](https://semver.org/)。

## [1.0.0] - 2026-10-19

### ✨ 新增功能

- 国际版直连：使用当前客户端版本头 + `Authorization: Bearer`，不再依赖 Trae 桌面版、调试端口或 Agent 桥。
- 双区账号池：国内版 / 国际版独立选号、权重、冷却、会话亲和与自动换区。
- 模型目录：国内 25 个 / 国际 10 个，保留官方展示名、上下文、最大输出、思考档位与 Free / 升级标记。
- API Key 治理：模型白名单、每日请求上限、每日 Token 上限，超限返回 429。
- 额度预警：`/quota` / `/v1/quota` 暴露 `notify_usage` 剩余额度，面板顶部与账号行告警。
- 自动降级：额度耗尽或模型需升级时自动切换备用模型/出口，响应头 `X-Trae-Degraded`。
- 按 Key 图形化用量页：Token 趋势、模型分布、缓存命中率、平均延迟、日配额进度与最近请求。
- 配置备份 / 恢复：`/config/export` 与 `/config/restore`，恢复前自动写回滚备份。
- Docker / GHCR：多架构镜像（linux/amd64 + linux/arm64），Compose 一键部署。
- 8 页签玻璃拟态看板：总览、账号池、模型库、数据指标、Key 用量、维护任务、运行日志、设置。

### 🐛 问题修复

- 修复国际版旧版本头导致的 `4015`。
- 修复国际版使用 `Cloud-IDE-JWT` 导致的 `4023 model_unknown`。
- 修复 `4008 quota exceeded` 被误判为上游瞬态故障的问题；现在映射为 429 + `Retry-After: 60`，不冷却账号。
- 修复额度错误导致账号被错误冷却、模型被误标不可用的问题。
- 修复国际版免费额度耗尽后无法区分“风控”和“额度”的问题。
- 修复配置恢复时先写 settings、后校验账号可能导致半恢复的问题。
- 修复 API Key 编辑保存时模型白名单被静默丢弃的问题。

### 🎨 体验优化

- 看板新增额度告警条与 Key 用量页，移动端导航支持 8 个页签。
- 模型表增加「升级 / 目录」徽标与官方禁用原因。
- API Key 编辑行增加模型白名单、每日请求、每日 Token 三个可视化字段。
- 账号行显示国际版剩余额度与「额度已用尽」状态。
- README 重构，补充看板预览、Docker、模型状态、Key 配额与自动降级文档。
- 增加 `tests` 与 `docker-publish` GitHub Actions。

### ⚠️ 其他变更

- 项目版本从内部迭代版本统一为 **1.0.0**。
- 国际版 Agent 桥保留为可选排障 fallback，默认关闭。
- 免费额度、模型可用性与升级策略以 Trae 官方实时返回为准。
- 使用本项目即表示你理解并遵守 Trae 官方服务条款及所在地法律。
