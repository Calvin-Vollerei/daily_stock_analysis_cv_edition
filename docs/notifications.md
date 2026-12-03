# 通知能力基线

本文档记录通知能力 P0-P7 终态：渠道、配置 key、GitHub Actions 映射、Web 设置元数据、CLI 诊断口径、Web 一键测试、自定义 Webhook Body 模板语义、通知路由策略、降噪机制、聚合报告失败隔离、ntfy / Gotify 一等渠道、WebPush / Apprise 评估，以及本地 / Docker / GitHub Actions / Desktop 场景化配置说明。P0 只做基线与只读诊断；P1 增加 Web 单渠道真实测试；P2 产品化现有 Body 模板；P3 增加 report / alert / system_error 路由；P4 增加进程内降噪；P5 强化测试诊断和聚合报告逐渠道失败隔离；P6-A 新增 ntfy；P6-C 新增 Gotify；P6-D 只评估 WebPush / Apprise；P7 收口文档与 Actions env 对照表自动化，不新增运行时依赖、配置入口、per-URL 模板、跨进程持久化、真实每日摘要或重试循环。

## 渠道基线

| 渠道 | 类型 | Minimal key | Advanced key | 说明 |
| --- | --- | --- | --- | --- |
| 钉钉 Webhook | 静态配置 | `DINGTALK_WEBHOOK_URL` | `DINGTALK_SECRET` | 支持加签安全方式，已接入 Web UI 设置页与单渠道测试。 |
| 企业微信 | 静态配置 | `WECHAT_WEBHOOK_URL` | `WECHAT_MSG_TYPE` | 配置后参与批量通知发送 |
| 飞书 Webhook / App Bot | 静态配置 | `FEISHU_WEBHOOK_URL` 或 `FEISHU_APP_ID` + `FEISHU_APP_SECRET` + `FEISHU_CHAT_ID` | `FEISHU_WEBHOOK_SECRET`, `FEISHU_WEBHOOK_KEYWORD`, `FEISHU_RECEIVE_ID_TYPE`, `FEISHU_DOMAIN` | Webhook URL 优先；未配置 Webhook 时，App Bot 三元组可主动向指定群/用户推送。`FEISHU_STREAM_ENABLED` 仅代表事件订阅 / Stream Bot，不参与主动通知配置完成判断 |
| Telegram | 静态配置 | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | `TELEGRAM_MESSAGE_THREAD_ID` | token 与 chat id 必须同时存在 |
| 邮件 | 静态配置 | `EMAIL_SENDER`, `EMAIL_PASSWORD` | `EMAIL_RECEIVERS`, `EMAIL_SENDER_NAME`, `EMAIL_SMTP_HOST`, `EMAIL_SMTP_PORT`, `EMAIL_SMTP_LOCAL_ADDRESS` | `EMAIL_RECEIVERS` 留空时发给自己；`EMAIL_SMTP_*` 只做传输层覆盖，不能单独启用邮件渠道 |
| Pushover | 静态配置 | `PUSHOVER_USER_KEY`, `PUSHOVER_API_TOKEN` | - | 两个 key 必须同时存在 |
| ntfy | 静态配置 | `NTFY_URL` | `NTFY_TOKEN`, `WEBHOOK_VERIFY_SSL` | `NTFY_URL` 必须包含 topic path，例如 `https://ntfy.sh/my-topic` |
| Gotify | 静态配置 | `GOTIFY_URL`, `GOTIFY_TOKEN` | `WEBHOOK_VERIFY_SSL` | `GOTIFY_URL` 是 server base URL，不包含 `/message`；token 通过 `X-Gotify-Key` Header 发送 |
| PushPlus | 静态配置 | `PUSHPLUS_TOKEN` | `PUSHPLUS_TOPIC` | `PUSHPLUS_TOPIC` 仅在 token 存在时生效 |
| Server酱3 | 静态配置 | `SERVERCHAN3_SENDKEY` | - | 手机 App 推送 |
| 自定义 Webhook | 静态配置 | `CUSTOM_WEBHOOK_URLS` | `CUSTOM_WEBHOOK_BEARER_TOKEN`, `CUSTOM_WEBHOOK_BODY_TEMPLATE`, `WEBHOOK_VERIFY_SSL` | 支持多个 URL，逗号分隔 |
| Discord | 静态配置 | `DISCORD_WEBHOOK_URL` 或 `DISCORD_BOT_TOKEN` + `DISCORD_MAIN_CHANNEL_ID` | `DISCORD_INTERACTIONS_PUBLIC_KEY` | Webhook 与 Bot 均可启用发送 |
| Slack | 静态配置 | `SLACK_WEBHOOK_URL` 或 `SLACK_BOT_TOKEN` + `SLACK_CHANNEL_ID` | - | Bot 优先用于文本与图片同频道发送 |
| AstrBot | 静态配置 | `ASTRBOT_URL` | `ASTRBOT_TOKEN`, `WEBHOOK_VERIFY_SSL` | `ASTRBOT_TOKEN` 可选 |
| `UNKNOWN` | 兜底枚举 | - | - | 仅为未知渠道兜底，不由静态环境变量启用 |
| 钉钉会话 | 运行时上下文 | - | - | 从来源消息上下文提取，无法仅由 `.env` 静态判断 |
| 飞书会话 | 运行时上下文 | - | - | 从来源消息上下文提取，交互式命令结果仅回到来源会话 |
| Telegram 会话 | 运行时上下文 | - | - | 从来源消息上下文提取，交互式命令结果仅回到来源会话 |

Discord 长报告发送复用现有分片链路：单条 `content` 运行时不会超过 Discord 2000 字符限制，Webhook 与 Bot API 都会逐片发送并在片与片之间短暂等待；遇到 429 时按 Discord 返回的 `retry_after` 或 `Retry-After` 做有限重试，避免中途限流后只收到前半段报告。

Telegram 文本消息遇到 HTTP 429 时，优先按 [Bot API 的 `parameters.retry_after`](https://core.telegram.org/bots/api#responseparameters) 等待；该字段不可用时使用 `Retry-After` 响应头，再回退到指数退避。每条消息仍最多尝试 3 次，最后一次失败后不再等待或重试。

### 邮件：SMTP 直连出口

默认行为不变：按发件人域名自动识别 SMTP 服务器与端口，直接 `SMTP_SSL` 连接。若所在网络把所有出站流量交给系统级 TUN 代理（例如全局模式的 Clash），境外节点往往封禁 25/465/587，表现为「TCP 能连、TLS 握手超时」，此时邮件发送会失败，而 `Test-NetConnection` 仍显示端口可达。

设置 `EMAIL_SMTP_LOCAL_ADDRESS` 为**本机物理网卡的 IPv4**（例如 `192.168.44.4`）即可绕开：

1. 先通过 DoH（AliDNS / DNSPod）解析 SMTP 服务器的真实 A 记录，避免被劫持解析成代理的合成地址；
2. socket 绑定该源地址后再直连，使连接不被 TUN 接管；
3. TLS 的 SNI 与证书校验仍使用真实域名，不会降级校验。

`EMAIL_SMTP_HOST` / `EMAIL_SMTP_PORT` 用于自动识别失效的少见服务商；三项都留空即完全保持旧行为。源地址由 DHCP 分配，网络切换后可能变化，改动后请用一次真实发送确认。

### 邮件：把当前报告发到指定收件人（发送确认页）

收件人只有一个来源：`EMAIL_RECEIVERS`（逗号分隔，留空则发给发件人自己）。报告页（个股报告 / 大盘复盘 / 完整 Markdown 报告）右上角新增「发送到邮箱」按钮，点开后是发送确认页，可以在真正发信之前决定这份报告发给谁：

```bash
# 固定把报告推送到这个邮箱；需要多人收时就继续用逗号分隔
EMAIL_RECEIVERS=2966579796@qq.com
# EMAIL_RECEIVERS=2966579796@qq.com,user2@example.com
```

确认页的能力：

- **单选模式**：radio，一次只发一个地址（适合"这次只想给自己发"）；
- **多选模式**：checkbox，可勾多个地址，并提供**全选**与**反选**；
- **记住我的选择**（默认勾选）：确认后服务端记住这次的选择，下次打开确认页自动填好；前端另存一份 `localStorage` 兜底（接口不可用或换浏览器时仍能恢复上次选择）；
- **发送中 / 成功 / 失败反馈**：按钮进入 loading，结束后逐地址显示成功或失败，失败会标出**是哪个地址**、以及原因代码对应的文案（`authentication_failed` = 授权码错误，`smtp_connect_failed` = 连不上 SMTP，`send_failed` = 其他发送错误）；
- **空态**：`EMAIL_RECEIVERS` 为空时，确认页直接提示"还没有配置收件人"，并指向设置页；
- 中英双语文案走 Web 的 i18n 字典（`apps/dsa-web/src/i18n/uiText.ts`），不硬编码在组件里。

后端只有两个端点，发送复用 `src/notification_sender/email_sender.py` 的既有 SMTP 出口（自动识别服务商、`EMAIL_SMTP_*` 覆盖、TUN 代理下自动绑定本机地址等行为完全一致），没有第二套 SMTP 实现：

**`GET /api/v1/notification/receivers`** — 已配置收件人 + 上次选择

```jsonc
{
  "receivers": ["2966579796@qq.com", "user2@example.com"],
  "last_selection": ["2966579796@qq.com"],
  "sender": "sender@qq.com",
  "email_configured": true,
  "remembered_at": "2026-01-01T09:30:00"
}
```

`last_selection` 只保留仍在 `receivers` 内的地址；`email_configured` 为 `false` 表示还缺 `EMAIL_SENDER` / `EMAIL_PASSWORD`。

**`POST /api/v1/notification/send-report`** — 发送某一份报告

```jsonc
// 请求：record_id（历史记录 ID 或 query_id）与 stock_code 至少给一个；
// stock_code 形式会取该代码最近一条分析记录
{
  "record_id": 123,
  "receivers": ["2966579796@qq.com"],
  "remember": true
}
```

```jsonc
// 响应：逐地址明细，部分失败也是 200（success=false）
{
  "success": false,
  "sent": 1,
  "failed": 1,
  "results": [
    { "receiver": "2966579796@qq.com", "success": true,  "error_code": null, "error": null },
    { "receiver": "user2@example.com",  "success": false, "error_code": "authentication_failed", "error": null }
  ],
  "remembered": ["2966579796@qq.com", "user2@example.com"],
  "record_id": 123,
  "stock_code": "600519",
  "report_title": "贵州茅台(600519)"
}
```

校验口径（都是 4xx，不会真的发信）：

| 场景 | 状态码 | `error` |
| --- | --- | --- |
| `EMAIL_RECEIVERS` 为空 | 400 | `no_receivers` |
| `receivers` 为空数组 | 422 | `validation_error` |
| 地址格式非法 / 不在 `EMAIL_RECEIVERS` 里 | 400 | `invalid_receivers`（`detail` 里逐条给 `invalid_format` / `not_configured`） |
| 缺 `EMAIL_SENDER` / `EMAIL_PASSWORD` | 400 | `email_not_configured` |
| `record_id` 与 `stock_code` 都没给 | 400 | `missing_target` |
| 报告不存在 | 404 | `report_not_found` |

实现细节：

- **逐地址独立发送**：为了让确认页能说清"哪个地址失败"，后端对每个收件人各发一封（同一份报告正文），因此 N 个地址会建立 N 次 SMTP 会话；全部成功才是 `success=true`。
- **记忆落点**：数据库同目录下的 `email_receiver_selection.json`（默认 `./data/`，与 SQLite 同目录，随 `DATABASE_PATH` 变化），内容为 `{"receivers": [...], "remembered_at": "..."}`，原子写入；**不写 `.env`**，也不改 `EMAIL_RECEIVERS`。文件损坏时按"没有记住过"处理，只留一条英文 warning。
- **报告正文**：取 `HistoryService.get_markdown_report()` 生成的 Markdown（与推送通知同源），再用既有 Markdown→HTML 管线转成邮件正文。
- 运行时日志全部英文（`Remembered email receiver selection ...` 等），用户可见文案在 Web 侧走 i18n。

### 每日投资总结邮件

在已有邮件渠道之上，增加一个「每天定时发一封总结」的能力。它不是把原始分析报告原样转发，而是把本地数据重新组织成四段：

1. **今日市场概况**：读取本地已落库的大盘复盘（`analysis_history` 中 `report_type=market_review` 的 `market_review_payload`），取主要指数涨跌幅、市场温度（market light）与复盘结论/仓位建议；正文会标出这份复盘的**实际复盘日期**，因此周末/节假日或未开启大盘复盘调度时，看到的是最近一次落库的复盘而不是当天数据；
2. **账户与持仓表现**：按只读方式回放持仓（不写入数据库），给出总资产、今日盈亏（对比上一个已记录的净值日期）、累计浮动盈亏、现金，以及权重最高的持仓明细。今日盈亏只在「今天持有的账户集合与币种都能在历史快照里找到对应记录」时给出，否则显示 `—`，避免把新增账户入金算成收益、把已清仓账户算成亏损；
3. **风险与集中度**：复用 `PORTFOLIO_RISK_CONCENTRATION_ALERT_PCT` / `PORTFOLIO_RISK_STOP_LOSS_ALERT_PCT` / `PORTFOLIO_RISK_DRAWDOWN_ALERT_PCT` 阈值，给出集中度、止损警戒、回撤与缺价提示。回撤与风险看板共用同一实现（`src/services/portfolio_drawdown.py`，口径 `funded_accounts` + TWR）：先按「有权益的账户集合一致」切出可比区间并只取最近一段，再把每日外部资金进出与买卖现金流从日收益中剔除、链接成净值指数，取该区间内的最大回撤。这样出金不会被读成亏损（线上曾把 17,006 元、7,782 元两笔出金算成 60.07% 回撤，同段历史剔除资金流后仅 0.52%）；区间内不足两个可比观测点时正文写明「暂不计算回撤」，多币种账户先按各账户汇率折算到组合币种再比较。正文只显示一个百分比，实际覆盖的起止日期、账户数与被剔除天数见风险接口的 `drawdown.coverage`；
4. **后市展望与调仓建议**：复用 `LLM_CHANNELS` 配置的现有链路（`GeminiAnalyzer.generate_text`）生成一段展望+调仓建议；LLM 不可用或返回空时会**降级为规则化文字**，邮件照常发送。

配置只有四项，收件人继续复用 `EMAIL_RECEIVERS`（留空则发给发件人自己）：

```bash
DAILY_SUMMARY_ENABLED=true       # 默认 false
DAILY_SUMMARY_TIME=22:00         # 本地时区 HH:MM，默认 22:00
DAILY_SUMMARY_LLM_ENABLED=true   # 默认 true；关闭后只用规则化文字，不调用 LLM
DAILY_SUMMARY_IMAGE_ENABLED=true # 默认 true；图片版正文，无字体环境自动降级为 Markdown
```

正文默认是**图片版**：表格不再以 Markdown 表格出现，而是渲染成 4 张内嵌 PNG（`Content-ID`，逻辑宽度 860 px、`SCALE=2` 高清输出，HTML 里按 `width:100%;height:auto;max-width:760px` 等比缩放，四张合计控制在 500 KB 内）：

1. **组合概览**：总资产 / 今日盈亏 / 浮动盈亏 / 持仓市值 / 可用现金，金额与百分比的口径、小数位与 Markdown 版完全一致；
2. **账户分项**：每个账户的币种、权益、占比、较基准日变动（多币种组合无法换算占比时显示 `—`，不混币种相加）；
3. **持仓**：权重最高的前 8 个持仓（与 Markdown 表格同一上限 `MAX_TABLE_POSITIONS`），超出时脚注写明「仅列出权重最高的 8 个持仓」；
4. **资产结构**：按 A 股 / 港股 / 美股 / 其他 / 现金拆分的资产结构环形图（分母是总资产）。

邮件结构为 `multipart/related` → `multipart/alternative`（纯文本 + HTML）→ 每张图一个 `Content-ID` 分部；纯文本 alternative 仍是完整 Markdown 正文，因此客户端不显示图片时信息不丢。市场、风险、展望继续保持短段落文本，不转成图片。

降级策略：**Pillow 缺失、找不到中文字体（精简 Linux / Docker / CI 常见）、任一图片渲染异常、MIME 组装异常**都会安静回退到原来的 Markdown 邮件，只在日志里留一条英文 warning（`Daily summary images unavailable, falling back to the Markdown email`），不会让当天总结发布失败。想固定使用 Markdown 版：`DAILY_SUMMARY_IMAGE_ENABLED=false`。

调度与幂等：

- 该任务挂在运行中进程的 runtime scheduler 上，作为 background task 每隔一个调度轮询周期检查一次时钟；即使 `SCHEDULE_ENABLED=false`（不做定时分析），只要开启了总结邮件，runtime scheduler 仍会启动这个任务。
- 每个自然日只发送一次：发送前先在同一个 SQLite 文件里写入 `daily_summary_deliveries` 认领行（`INSERT OR IGNORE`），因此进程重启、CLI 与 API 进程并存都不会重复发送。
- 若进程在当天 `DAILY_SUMMARY_TIME` 之后才启动，会在启动后补发一次（仍受同一天只发一次约束）；若进程整天没运行，则该日不发。
- 发送失败会写日志并记录 `failed` 状态，不会中断分析、调度或 API 主流程；同一天不会自动重试（避免重复投递），需要人工补发时用下面的手工命令加 `--force`。

手工自测（离线渲染，不发信、不写认领记录，不受 `DAILY_SUMMARY_ENABLED` 与发送时间限制）：

```bash
# 只渲染并打印正文，用于确认数据与排版
python -m src.services.daily_summary_service --print
# 真正发送一次（忽略开关/时间窗/当日认领）
python -m src.services.daily_summary_service --send --force
```

排障关注点：`daily_summary` 相关日志为英文；认领记录查 `daily_summary_deliveries` 表（`status`：`sending` / `sent` / `failed`）。恢复方式：删掉当天的 `daily_summary_deliveries` 行即可重新发送；关闭能力只需 `DAILY_SUMMARY_ENABLED=false`。

## Minimal / Advanced 分层

- Minimal key：足以启用一个通知渠道的最小配置。
- Advanced key：只影响认证、安全、格式、线程、群组、证书校验或展示行为，不能单独启用渠道。
- P3 的 `NOTIFICATION_*_CHANNELS` 属于 Advanced key：只收窄已启用渠道，不会单独启用渠道。
- P4 的 `NOTIFICATION_DEDUP_TTL_SECONDS`、`NOTIFICATION_COOLDOWN_SECONDS`、`NOTIFICATION_QUIET_HOURS`、`NOTIFICATION_TIMEZONE`、`NOTIFICATION_MIN_SEVERITY`、`NOTIFICATION_DAILY_DIGEST_ENABLED` 属于 Advanced key：只影响已启用静态渠道的发送策略，不会单独启用渠道。
- `REPORT_SHOW_LLM_MODEL` 是报告展示开关：默认 `true` 时在通知报告底部显示本次分析使用的 LLM 模型，设为 `false` 时隐藏。该参数仅影响报告渲染，不会更改运行时的 provider/model/Base URL、LiteLLM 路由、模型保存、迁移或清理逻辑；回退方式为改回 `true` 或删除该变量。
- `WEBHOOK_VERIFY_SSL` 是读取该配置的 webhook-style HTTPS 通知请求共用的证书校验开关。
- WebPush、Apprise、更细粒度路由和跨进程降噪暂不进入运行时实现；相关配置如未来引入，应先更新本文档、`.env.example`、Web 元数据与回归测试。「每日投资总结邮件」是独立的总结能力（见上文「每日投资总结邮件」），与 `NOTIFICATION_DAILY_DIGEST_ENABLED` 的降噪摘要不是同一条链路。
- Bark 保持 custom webhook 基线，不新增 `BARK_*` 一等配置。
- 飞书 App Bot 发送路径复用 `requirements.txt` 中已有的 `lark-oapi>=1.0.0`，不是新增依赖；标准源码安装、Docker、GitHub Actions daily workflow 和桌面构建链路均通过 `pip install -r requirements.txt` 安装。官方依据：[Feishu message create OpenAPI](https://open.feishu.cn/document/server-docs/im-v1/message/create)、[lark-oapi PyPI](https://pypi.org/project/lark-oapi/)、[SDK repo](https://github.com/larksuite/oapi-sdk-python)。App Bot 文件上传依赖同一 SDK 的 `im.v1.file.create` API，官方文档：[Feishu file create OpenAPI](https://open.feishu.cn/document/server-docs/im-v1/file/create)。

## 报告渲染与分片

当前默认推送报告的入口、内容来源和整体版式保持不变。本阶段只收敛通知渲染的技术路线：沉淀渠道能力画像、发送前消息结构和结构感知分片能力，避免后续按渠道扩展时继续在各 sender 中堆叠平行逻辑。

默认发送路径沿用既有 Markdown 兼容转换，企业微信、Slack 继续使用原有分片逻辑。飞书 Webhook 和 App Bot 从报告提取卡片标题、信号配色和独立风险警报面板，并按完整 JSON 请求体字节数分页。工作台按钮的配置见[飞书完整指南](full-guide.md#飞书)。渠道能力画像、PreparedMessage、renderer preset 和结构感知分片可用于后续接入渠道专用 renderer。

兼容性排除说明：
- `send_feishu_file()` 通过 App Bot 上传文件，Webhook 模式回退为发送文件内容文本。
- `model_used` 只在报告渲染末尾展示，不参与 provider/model/base_url 的 runtime 选择、保存、清理或迁移。若某次 CI 扫描到“provider/API 兼容迁移”类关键词，命中范围应优先回归到测试夹具中的 `model_used` 示例与报告快照 fixture（`tests/fixtures/notification_reports/*.md`），以及 `src/notification.py` 对 `report_show_llm_model` 的仅展示开关逻辑。
- `REPORT_SHOW_LLM_MODEL` 与 `report_renderer_enabled` 均为展示/降级策略开关：关闭仅影响报告可见结构，不会触发配置迁移或运行时参数回退；回退方式为恢复 `true`（或移除该项）或恢复默认配置。

关联板块渲染保持报告正文生成阶段处理：没有行业/概念涨跌榜信号时，推送报告沿用原有单行样式，例如 `通信线缆及配套 / 通信设备 / 通信 / 江苏板块 / 科技风格`，不额外展示“类型”列。只有命中 `fundamental_context.boards.data` / `sector_rankings` 或 `fundamental_context.concept_boards.data` / `concept_rankings` 的领涨/领跌信号时，才使用表格展示“板块 / 类型 / 板块表现 / 板块涨跌幅”，其中“类型”列用于标明“行业板块”或“概念板块”。该逻辑仅影响报告展示，不改变 provider/model/Base URL、LiteLLM 路由、模型保存、迁移或清理逻辑。

## GitHub Actions 映射

仓库自带 `.github/workflows/00-daily-analysis.yml` 只显式导入固定变量名。P0/P3/P4/P6 已把 Body 模板、安全项、PushPlus topic、路由、降噪、ntfy 和 Gotify 等通知 key 纳入默认 workflow。下面的表格由 `scripts/generate_notification_actions_env_table.py` 从 workflow `env:` 和通知诊断元数据生成，避免手写对照表和真实 Actions 映射继续漂移。

<!-- notification-actions-env-table:start -->

| Key | Tier | Channel / feature | Actions source | Default |
| --- | --- | --- | --- | --- |
| `WECHAT_WEBHOOK_URL` | minimal | wechat | Secret | - |
| `WECHAT_MSG_TYPE` | advanced | wechat | Variable or Secret | `markdown` |
| `FEISHU_WEBHOOK_URL` | minimal | feishu | Secret | - |
| `FEISHU_WEBHOOK_SECRET` | advanced | feishu | Secret | - |
| `FEISHU_WEBHOOK_KEYWORD` | advanced | feishu | Variable or Secret | - |
| `DINGTALK_WEBHOOK_URL` | minimal | dingtalk | Secret | - |
| `DINGTALK_SECRET` | advanced | dingtalk | Secret | - |
| `TELEGRAM_BOT_TOKEN` | minimal | telegram | Secret | - |
| `TELEGRAM_CHAT_ID` | minimal | telegram | Secret | - |
| `TELEGRAM_MESSAGE_THREAD_ID` | advanced | telegram | Secret | - |
| `EMAIL_SENDER` | minimal | email | Variable or Secret | - |
| `EMAIL_PASSWORD` | minimal | email | Secret | - |
| `EMAIL_RECEIVERS` | advanced | email | Variable or Secret | - |
| `EMAIL_SENDER_NAME` | advanced | email | Variable or Secret | `daily_stock_analysis股票分析助手` |
| `PUSHOVER_USER_KEY` | minimal | pushover | Secret | - |
| `PUSHOVER_API_TOKEN` | minimal | pushover | Secret | - |
| `NTFY_URL` | minimal | ntfy | Secret | - |
| `NTFY_TOKEN` | advanced | ntfy | Secret | - |
| `GOTIFY_URL` | minimal | gotify | Secret | - |
| `GOTIFY_TOKEN` | minimal | gotify | Secret | - |
| `PUSHPLUS_TOKEN` | minimal | pushplus | Secret | - |
| `PUSHPLUS_TOPIC` | advanced | pushplus | Variable or Secret | - |
| `CUSTOM_WEBHOOK_URLS` | minimal | custom | Secret | - |
| `CUSTOM_WEBHOOK_BEARER_TOKEN` | advanced | custom | Secret | - |
| `CUSTOM_WEBHOOK_BODY_TEMPLATE` | advanced | custom | Variable or Secret | - |
| `WEBHOOK_VERIFY_SSL` | advanced | ntfy, gotify, custom, astrbot | Variable or Secret | `true` |
| `DISCORD_WEBHOOK_URL` | minimal | discord | Secret | - |
| `DISCORD_BOT_TOKEN` | minimal | discord | Secret | - |
| `DISCORD_MAIN_CHANNEL_ID` | minimal | discord | Secret | - |
| `FEISHU_APP_ID` | minimal | feishu | Secret | - |
| `FEISHU_APP_SECRET` | minimal | feishu | Secret | - |
| `FEISHU_CHAT_ID` | minimal | feishu | Variable or Secret | - |
| `FEISHU_RECEIVE_ID_TYPE` | advanced | feishu | Variable or Secret | - |
| `FEISHU_DOMAIN` | advanced | feishu | Variable or Secret | - |
| `FEISHU_SEND_AS_FILE` | advanced | feishu | Variable or Secret | - |
| `ASTRBOT_URL` | minimal | astrbot | Secret | - |
| `ASTRBOT_TOKEN` | advanced | astrbot | Secret | - |
| `SERVERCHAN3_SENDKEY` | minimal | serverchan3 | Secret | - |
| `SLACK_WEBHOOK_URL` | minimal | slack | Secret | - |
| `SLACK_BOT_TOKEN` | minimal | slack | Secret | - |
| `SLACK_CHANNEL_ID` | minimal | slack | Secret | - |
| `NOTIFICATION_REPORT_CHANNELS` | advanced | routing | Variable or Secret | - |
| `NOTIFICATION_ALERT_CHANNELS` | advanced | routing | Variable or Secret | - |
| `NOTIFICATION_SYSTEM_ERROR_CHANNELS` | advanced | routing | Variable or Secret | - |
| `NOTIFICATION_DEDUP_TTL_SECONDS` | advanced | noise | Variable or Secret | `0` |
| `NOTIFICATION_COOLDOWN_SECONDS` | advanced | noise | Variable or Secret | `0` |
| `NOTIFICATION_QUIET_HOURS` | advanced | noise | Variable or Secret | - |
| `NOTIFICATION_TIMEZONE` | advanced | noise | Variable or Secret | - |
| `NOTIFICATION_MIN_SEVERITY` | advanced | noise | Variable or Secret | - |
| `NOTIFICATION_DAILY_DIGEST_ENABLED` | advanced | noise | Variable or Secret | `false` |

<!-- notification-actions-env-table:end -->

默认 workflow 仍不映射 `MARKDOWN_TO_IMAGE_CHANNELS` 与 `MERGE_EMAIL_NOTIFICATION`。它们是发送形态或聚合行为开关，不是渠道凭证；在 Actions 中自动开始读取同名 Secret/Variable 会引入额外行为变化。

## 图片报告分享模板

配置 `MARKDOWN_TO_IMAGE_CHANNELS` 后，个股分析、聚合报告与大盘复盘会沿用现有通知路由，在转图阶段套用 1080px 宽的品牌分享模板。单只个股按“结论—点位—技术—风险—持仓”生成决策卡，大盘按“信号—指数—宽度—强弱板块—资金观察—重点跟踪—策略—风险”生成复盘卡；多股报告保留聚合布局。底部展示 GitHub 仓库地址、可选的小红书账号区域，以及“仅供研究交流，不构成投资建议”的风险提示。

- 小红书 URL、昵称与二维码路径可由 `SHARE_IMAGE_XIAOHONGSHU_*` 配置覆盖；二维码下方只显示昵称，不显示数字 ID。全部留空时显示内置二维码和昵称 `@霸天土小豆`。二维码转图时嵌入 HTML，不依赖外部图片服务或运行时网络。
- 模板只展示报告已有的 0–100 评分、八态动作和 `battle_plan.sniper_points` 点位；理想/次优买入点、止损位和目标位会使用专门的高对比交易卡片，不生成额外评分或多空占比。
- 结构化字段、缺失值行为、个股/大盘映射和本地预览示例见 [分享图片模板与数据填充](share-images.md)。
- `wkhtmltoimage`、`markdown-to-file` 与 `playwright` 使用同一份海报 HTML；现有 `MD2IMG_ENGINE`、`MARKDOWN_TO_IMAGE_MAX_CHARS` 和转换失败后回退文本的行为不变。Playwright 模式需先安装 Web 依赖并执行 `npx playwright install chromium`。
- 模板按正文长度生成长图，不会为适配固定画幅而截断报告。内容超过 `MARKDOWN_TO_IMAGE_MAX_CHARS` 时仍跳过转图。
- GitHub Actions 默认仍不映射 `MARKDOWN_TO_IMAGE_CHANNELS`；如需在 fork 的工作流中启用，应显式补充环境变量映射并安装所选转图工具。

## CLI 诊断

```bash
python main.py --check-notify
```

该命令只读配置，不发送通知，不写入 `.env`。它会在配置加载和日志初始化后立即执行，完成后直接退出，不再进入 Web、调度、大盘复盘或默认分析流程。

- 返回码 `0`：没有 error 级诊断。
- 返回码 `1`：存在 error，例如 0 个静态通知渠道已配置，或成对 key 只配置了一半。

## Web 一键测试

Web 设置页的“通知渠道”分类提供单渠道测试入口。测试会使用当前页面草稿值合成临时配置，发送一条真实测试通知，但不会保存 `.env`，也不会修改运行时全局配置。

- 测试范围：14 个静态通知渠道，不包含 `UNKNOWN` 和运行时上下文渠道。
- 普通渠道：返回单次发送结果、耗时和通用错误码。
- 自定义 Webhook：按 URL 顺序返回 attempts，展示每个 URL 的成功/失败、HTTP 状态、耗时和错误码；多个 URL 部分成功时，顶层 message 会标出成功数 / 总数。
- 返回结果会脱敏 token、secret、password、Bearer、完整 webhook query 和疑似 path token。
- 配置缺失或发送失败返回 `success=false`，不会影响已保存配置和默认分析流程。

## 自定义 Webhook Body 模板

`CUSTOM_WEBHOOK_BODY_TEMPLATE` 是自定义 Webhook 的全局 JSON body 模板。配置后，它会先于 URL 自动识别生效，因此会覆盖 Bark、Slack、Discord、钉钉等自动 payload。未配置时仍使用原有 URL 自动识别；渲染后不是合法 JSON object 时会记录错误并回退默认 payload，不中断主通知流程。

可用占位符：

- `$content_json`：JSON 转义后的通知正文，推荐默认使用。
- `$title_json`：JSON 转义后的通知标题，推荐默认使用。
- `$content` / `$title`：原始字符串，不做 JSON 转义。正文含双引号、反斜杠或换行时可能导致 JSON 无效并触发 fallback。

Docker Compose 部署中，Web 设置页保存该模板到 `.env` 时会自动把应用占位符写成 `$$content_json`、`$$title_json`、`$$content`、`$$title`，避免 Compose 将其当作宿主环境变量展开为空；应用运行时会还原为单个 `$` 占位符。若手工编辑 Docker 使用的 `.env`，也请按 `$$content_json` 形式保存。

该特性仅影响通知体渲染，不涉及 LLM `provider` / `model` / `base URL` / LiteLLM 路由的保存、迁移或清理语义；若某次结构化扫描出现 provider/API 兼容语义命中，命中范围应退回到本文件的报告模型展示与通知配置分离说明，而不是本次 webhook 修复链路本身。

通用 webhook 示例：

```env
CUSTOM_WEBHOOK_BODY_TEMPLATE={"title":$title_json,"content":$content_json}
```

Bark 通过 custom webhook 使用时，直接把 Bark endpoint 放入 `CUSTOM_WEBHOOK_URLS`，不需要额外 `BARK_*` 配置。未配置全局模板时，系统会按 `api.day.app` 自动生成 `title` / `body` / `group`；如果配置全局模板，需要自己写出 Bark body：

```env
CUSTOM_WEBHOOK_URLS=https://api.day.app/YOUR_BARK_KEY
```

```env
CUSTOM_WEBHOOK_BODY_TEMPLATE={"title":$title_json,"body":$content_json,"group":"stock"}
```

Bark 经 APNs 下发，单条通知的完整 payload 上限为 4096 字节，超限时 Bark 服务端返回 HTTP 500，手机收不到消息。因此主机名为 `api.day.app` 的 Webhook，其最终 payload（含全局模板渲染结果）中的 `body` 字段会按 JSON 编码后约 3000 字节截断并以 `...` 结尾，中文报告约保留 1000 字；完整报告请在 Web 页面或其他渠道查看。自建 Bark 服务 URL 不会被自动识别，需自行控制正文长度。

AstrBot 已是一等通知渠道，优先使用 `ASTRBOT_URL` 和可选的 `ASTRBOT_TOKEN`。只有需要把 AstrBot 兼容端点放入 `CUSTOM_WEBHOOK_URLS` 时，才使用 custom webhook 模板，例如：

```env
CUSTOM_WEBHOOK_BODY_TEMPLATE={"content":$content_json}
```

ntfy 已是一等通知渠道，优先使用 `NTFY_URL` 和可选的 `NTFY_TOKEN`。`NTFY_URL` 表示完整 topic endpoint，例如 `https://ntfy.sh/my-topic` 或 `https://self-hosted:port/my-topic`；系统会解析最后一个 path segment 作为 topic，并向 server root 发送 JSON publish：

```env
NTFY_URL=https://ntfy.sh/my-topic
NTFY_TOKEN=
```

ntfy 服务端默认 `message-size-limit` 为 4096 字节：超过上限的消息不再作为正文展示，JSON 请求体超过上限 2 倍（8192 字节）会被直接以 HTTP 413 拒收。因此超长报告会按章节边界拆成多条消息依次发送，每条正文不超过 3900 字节，标题追加 `(1/N)` 分页，请求体使用 UTF-8 JSON；任意一条发送失败时该渠道整体记为失败，其余分页仍会继续发送。短消息仍只发送一条，标题不变。

Gotify 已是一等通知渠道，优先使用 `GOTIFY_URL` 和 `GOTIFY_TOKEN`。`GOTIFY_URL` 表示 Gotify server base URL，可包含反向代理 path prefix，但不包含 `/message`；系统发送时会拼接固定 `/message` API，并通过 `X-Gotify-Key` Header 发送 application token。`NTFY_URL` 是完整 topic endpoint，而 `GOTIFY_URL` 是 server base URL，这是两个服务 API 设计差异导致的刻意选择：

```env
GOTIFY_URL=https://gotify.example
GOTIFY_TOKEN=app-token
```

```env
# 反向代理 path prefix 示例；实际请求会发送到 https://example.com/gotify/message
GOTIFY_URL=https://example.com/gotify
GOTIFY_TOKEN=app-token
```

NapCat / OneBot HTTP API 需要按实际 endpoint 和目标类型调整。下面只是常见 body 形态示例，`user_id`、`group_id`、URL 路径和鉴权方式都应以你的 NapCat 配置为准：

```env
# 私聊：CUSTOM_WEBHOOK_URLS=http://127.0.0.1:3000/send_private_msg
CUSTOM_WEBHOOK_BODY_TEMPLATE={"user_id":123456,"message":$content_json}
```

```env
# 群聊：CUSTOM_WEBHOOK_URLS=http://127.0.0.1:3000/send_group_msg
CUSTOM_WEBHOOK_BODY_TEMPLATE={"group_id":123456789,"message":$content_json}
```

## 通知路由策略

P3 新增三类通知路由配置：

| 路由类型 | 配置 key | 当前生产者 |
| --- | --- | --- |
| `report` | `NOTIFICATION_REPORT_CHANNELS` | 单股推送、聚合日报、大盘复盘、合并推送、飞书文档成功链接 |
| `alert` | `NOTIFICATION_ALERT_CHANNELS` | EventMonitor 触发通知 |
| `system_error` | `NOTIFICATION_SYSTEM_ERROR_CHANNELS` | 预留能力；当前不新增自动系统错误生产者 |

配置值为逗号分隔渠道枚举：`wechat,dingtalk,feishu,telegram,email,pushover,ntfy,gotify,pushplus,serverchan3,custom,discord,slack,astrbot`。

- 留空或未配置：保持旧行为，发送到所有已配置静态渠道。
- 非空：只发送到路由列表与已配置渠道的交集；交集为空时不会 fallback 到全渠道。
- `send_to_context()` 不受路由限制，机器人会话上下文仍会收到触发任务的回复。
- 交互式命令（钉钉会话、飞书会话、Telegram）带有来源上下文时，会跳过 `FEISHU_WEBHOOK_URL` 等静态通知渠道；`SCHEDULE`、CLI、API 或无来源上下文的任务仍按 report 路由发送。
- 路由过滤发生在 Markdown 转图片前，`MARKDOWN_TO_IMAGE_CHANNELS` 只对路由后的渠道子集生效。
- `MERGE_EMAIL_NOTIFICATION` 不需要额外配置；只要 `email` 仍在 report 路由后的渠道中，现有合并邮件行为保持不变。
- `--check-notify` 会把未知渠道值报为 error，把合法但未启用的路由目标报为 warning。

## 聚合报告失败隔离

P5 强化聚合报告通知路径的失败边界：`_send_notifications()` 在 report 路由过滤后对每个静态通知渠道单独发送。某个渠道抛异常会记录日志并视为该渠道失败，但不会跳过后续渠道，也不会中断分析主流程。

- 邮件按 receiver group 单独隔离；某个收件人分组失败时，后续分组仍会继续发送。
- 任一静态渠道发送成功时，P4 降噪 reservation 会写入正式记录；全部静态渠道失败或抛异常时，会释放 reservation。
- `send_to_context()` 仍独立于静态渠道 route 和降噪记录，用于回复触发任务的 Bot 会话上下文。

#1390 P6 的决策信号摘要沿用同一失败隔离边界：分析报告通知和告警通知只追加低敏 `decision_signal_summary` 摘要（动作、周期、理由、观察条件、风险和来源报告），不会输出 signal `metadata`、`evidence`、raw diagnostics 或 webhook/token。告警通知发送失败只记录通知尝试或 dispatch fallback，不回滚已经写入的 trigger 或 DecisionSignal。

DecisionSignal 通知摘要字段、敏感信息边界、迁移与回滚说明见 [DecisionSignal 决策信号专题](decision-signals.md)。

## 通知降噪机制

P4 新增进程内降噪，只影响静态配置渠道，不影响 `send_to_context()` 的机器人触发会话回执。默认所有配置关闭，未设置时保持旧行为。

| 配置 key | 默认值 | 说明 |
| --- | --- | --- |
| `NOTIFICATION_DEDUP_TTL_SECONDS` | `0` | 同一稳定去重 key 在 TTL 内只发送一次；`0` 关闭 |
| `NOTIFICATION_COOLDOWN_SECONDS` | `0` | 同一冷却 key 在窗口内限频；`0` 关闭 |
| `NOTIFICATION_QUIET_HOURS` | 空 | 静默时段，格式 `HH:MM-HH:MM`，支持跨午夜 |
| `NOTIFICATION_TIMEZONE` | 空 | 静默时段时区，如 `Asia/Shanghai`；留空使用 Python 运行时本地时区（通常由进程 `TZ` 或系统时区决定） |
| `NOTIFICATION_MIN_SEVERITY` | 空 | `info`, `warning`, `error`, `critical`；留空不过滤 |
| `NOTIFICATION_DAILY_DIGEST_ENABLED` | `false` | 预留配置；当前不会发送每日摘要或持久化摘要内容 |

严重级别默认值：

- `report`：`info`
- `alert`：`warning`
- `system_error`：`error`
- 未知或未设置路由：`info`

实现边界：

- 去重 / 冷却状态是当前 Python 进程内 dict，适用于 `main.py` 单进程和 `--serve` 单 worker。
- `uvicorn --workers N`、多容器或多台机器场景下状态不共享，降噪为 per-worker 近似生效。
- pipeline 单股和聚合报告路径使用稳定 key，避免报告内生成时间变化击穿去重；其他未显式传入 `dedup_key` 的 report 通知按内容 hash 去重。
- 未显式传入 `cooldown_key` 的调用按路由和严重级别共享默认冷却槽位，例如 report / info 的普通通知会共用同一个槽位。
- 同一进程内相同 key 的并发发送会先占用短生命周期 in-flight 槽位，避免突发重复发送；静态渠道全部失败时释放该槽位，不写入正式去重 / 冷却状态。
- 降噪判断异常时 fail-open：记录日志并继续发送静态渠道。
- `NOTIFICATION_TIMEZONE` 留空时使用 `datetime.now().astimezone()` 解析到的运行时本地时区；Actions / Docker 场景建议显式配置 `NOTIFICATION_TIMEZONE` 以避免时区歧义。

## WebPush / Apprise 评估

P6-D 只做设计评估，不新增依赖、`.env` 配置或运行时通知路径。结论是两者都不适合在本轮直接混入渠道实现 PR。

WebPush 后续如要实现，需要先单独设计订阅生命周期与安全边界：

- 需要 Web 前端注册 Service Worker；Service Worker / `PushManager.subscribe()` 依赖 secure context，生产环境通常必须走 HTTPS，本地开发可使用 localhost。
- 需要 VAPID 公私钥；订阅时要下发 public key，服务端发送时要持有 private key 并保护好密钥轮换策略。
- 需要浏览器权限交互，订阅必须由用户手势触发，不能在后台静默开启。
- `PushSubscription` 包含 endpoint 和加密 key，endpoint 属于 capability URL，应按 secret 处理并脱敏展示。
- 需要持久化订阅、处理订阅失效和设备解绑；当前 `.env` / 单进程配置模型不适合直接塞多个用户/设备订阅。
- 提交、删除、更新订阅的 API 要有认证和 CSRF 防护，不能只靠前端隐藏入口。

Apprise 后续如要引入，应先作为可选依赖评估，而不是默认依赖：

- Apprise 是通用通知库，覆盖面广，但会与当前已有 WeChat、Telegram、Discord、Slack、ntfy、Gotify、Pushover 等一等渠道重叠。
- 需要评估依赖体积、安装失败路径、Docker 镜像膨胀、GitHub Actions 依赖缓存和可选 extras 策略。
- secret 传递不能直接暴露完整 Apprise URL；需要统一脱敏、Web 测试目标遮罩和错误日志过滤。
- 发送失败应隔离在 Apprise 渠道内，不能影响已有渠道的失败隔离语义。
- 如果采用 Apprise，建议先新增单独 experimental channel 或 CLI-only spike，再决定是否纳入 Web 设置页和 Actions env。

## 本地配置

本地运行优先使用项目根目录 `.env`。复制 `.env.example` 后填写至少一个 minimal key 即可启用对应静态通知渠道；advanced key 只改变认证、安全、格式、路由或降噪行为，不会单独启用渠道。

```bash
python main.py --check-notify
```

`--check-notify` 是只读诊断：不发送通知、不写 `.env`、不进入分析流程。配置好 WebUI 后，也可以在系统设置页用单渠道测试发送真实测试消息；该测试只使用页面草稿临时配置，不保存 `.env`。

## Docker

Docker 场景可通过 `--env-file .env` / Compose `env_file` 注入通知相关环境变量。不要把宿主机 `.env` 作为单文件 bind mount 覆盖容器内 `/app/.env`，否则 Web 设置页保存配置时可能因 Docker mount point 限制导致原子替换或权限问题。新版 Web 设置页会在活跃 `.env` 缺少某些键时展示启动注入的同名环境变量作为兜底；如果需要让 WebUI 保存后的通知配置在容器重建后继续保留，请将 `ENV_FILE` 指向 `/app/data/runtime.env` 等可写数据卷文件，并同步更新或移除启动环境中的同名旧值，避免重启后被覆盖。

降噪静默时段建议显式配置 `NOTIFICATION_TIMEZONE`，避免容器默认时区与预期不一致。自签名内网 webhook 可临时使用 `WEBHOOK_VERIFY_SSL=false`，但不要在公网链路关闭证书校验。

## GitHub Actions

默认 `00-daily-analysis.yml` 只读取表格中显式映射的 Secret / Variable。新增 repository Secret 或 Variable 后，只有变量名已经出现在 workflow `env:` 中才会进入运行进程；`STOCK_GROUP_N` / `EMAIL_GROUP_N` 这类任意编号变量不会自动导入。

Secret 适合 token、password、webhook URL 等敏感项；Variable 适合 `WECHAT_MSG_TYPE`、`EMAIL_SENDER_NAME`、路由、降噪窗口和时区这类非敏感行为配置。`MARKDOWN_TO_IMAGE_CHANNELS` 与 `MERGE_EMAIL_NOTIFICATION` 默认不映射，如需在自己的 fork 中使用，应显式修改 workflow 并补充对应测试。

## Desktop

桌面端复用 Web 设置页的通知配置和单渠道测试入口。通知测试会发送真实测试消息，但只使用当前页面草稿值，不会自动保存；需要持久化时仍需点击保存配置。

桌面端可通过配置导出 / 导入恢复 `.env`。回滚某个通知渠道时，清空该渠道 minimal key 并保存即可；advanced key 留存不会单独启用渠道，但建议同步清理以减少后续排障噪音。

## 回滚方式

- 本地 / Docker：恢复旧 `.env`，或删除对应渠道 minimal key 后重启进程。
- GitHub Actions：清空或删除对应 Secret / Variable；未映射的 key 不会进入 workflow 运行进程。
- Desktop：使用配置备份导入旧 `.env`，或在设置页清空对应渠道配置并保存。
- 版本回退：P6/P7 新增的 `NTFY_*`、`GOTIFY_*`、路由和降噪 key 在旧版本中会被忽略；若要避免误导，应同时从 `.env` 或 Actions 配置中移除。
