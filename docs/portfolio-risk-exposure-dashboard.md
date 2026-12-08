# 组合风险与暴露看板

Web 持仓页新增“风险与暴露看板”，放在组合总览指标和持仓明细之间，用于提供一眼可读的组合风险状态。

## 风险旗标

| 旗标 | 数据来源 | 触发语义 |
| --- | --- | --- |
| 个股集中 | `risk.concentration` | Top1 个股权重触发 concentration alert |
| 行业集中 | `risk.sectorConcentration` | Top1 行业权重触发 sector alert |
| 回撤 | `risk.drawdown` | 当前或最大回撤触发 drawdown alert |
| 止损 | `risk.stopLoss` | 存在接近或已触发止损标的 |
| AI 信号 | `risk.decisionSignalRisk` | 存在 sell / reduce / alert 等防御型建议 |
| 价格质量 | `snapshot.accounts[].positions[]` | 缺价或价格过期 |

## 暴露看板

| 暴露维度 | 聚合方式 |
| --- | --- |
| 市场暴露 | 先将 `position.marketValueBase` 从账户基准币折算到快照聚合币种，再按 `position.market` 聚合 |
| 币种暴露 | 先将 `position.marketValueBase` 从账户基准币折算到快照聚合币种，再按 `position.currency` 聚合 |

权重使用当前快照 `totalMarketValue` 作为分母。快照请求失败时，看板总市值、持仓数量、明细数量和账户数显示 `--`，汇率状态不可用，持仓区域提示快照不可用，不将未知数据当作空组合；成功加载的空组合仍显示零与真正空态。
市场与币种暴露渲染全部非零分组，不截断 Top N，保证页面展示的权重不会因静默丢弃尾部分组而少于实际覆盖。
合法零市值账户不会阻断其他账户的暴露展示；持仓估值缺失、非有限或为负时，整个暴露降级为不可用，避免静默丢弃异常持仓。
缺价、过期汇率、缺少换算证据等降级场景显示“暴露不可用”；成功加载且汇率证据完整的空组合显示“暂无暴露数据”。

## 边界

- 数据来自 snapshot 和 risk 响应。snapshot 追加可选字段 `accounts[].totalMarketValueAggregate`（API 原始字段 `total_market_value_aggregate`），复用现有汇率换算结果，表示该账户以顶层 `snapshot.currency` 计价的市值；原有账户与持仓本币金额保持不变，无数据库变更。
- `/api/v1/portfolio/risk` 不可用或返回空风险块时，依赖服务端风险结果的旗标显示为“不可用”，不伪装成“正常”。
- 个股集中度只有在 `topWeightPct`、block-level `alert`、数组 `topPositions` 以及完整有效的 `topPositions` 同时存在时才可用：每行必须有有效 symbol 和有限非负权重，首行权重必须为正；后台四位小数舍入后的零权重尾行仍有效（绘图时省略零面积扇区），权重不超过 100，按权重降序排列，首行权重必须与 `topWeightPct` 一致；不得过滤坏行后将另一只股票冒充 Top1；不得在显示 `Top1: --` 时宣称“正常”或“需处理”。`UNCLASSIFIED`、非数组 `topSectors`、无效行业标签、非 number/非有限/负数的 `weightPct`、`coverage.unclassifiedCount`、`coverage.failedCount` 或行业错误表示行业分类覆盖不完整，不作为完整行业风险展示；`coverage.classifiedCount` 必须为正数，`unclassifiedCount` 和 `failedCount` 必须为零，三个 coverage counter 与 `errors` 数组都必须显式存在，缺字段也按不可用处理。全未分类、无效行或部分覆盖时，仅在个股集中度块自身完整可用时回退到个股饼图；个股集中度也缺字段时显示空态，避免把局部 `topPositions` 伪装成有效图表。行业行同样必须按权重降序，首行权重与 `sectorConcentration.topWeightPct` 一致且每行权重不超过 100，允许有效分类的舍入零权重尾行；乱序或不一致时行业旗标/图表降级，并仅在个股证据完整时显示个股饼图。行业风险 badge 与详情统一使用已校验的 block-level `sectorConcentration.alert`，不依赖可能缺失或不一致的 top-row `isAlert`。
- 市场与币种暴露在多账户基准币混合时，使用各账户 `totalMarketValueAggregate` 与持仓本币市值合计的比例，逐账户折算后聚合；单一估值币种兼容旧响应，使用快照总市值与持仓市值合计推算换算比例。仅在 `snapshot.fxStale=false`、每个 `snapshot.accounts[].fxStale=false`，并且所有持仓都显式满足 `priceAvailable=true`、`priceSource` 不是 `missing`、`lastPrice` 为有限正数时展示；多基准币账户的换算字段缺失（例如旧版后端）、持仓估值币种与账户基准币不一致，或任一持仓缺价时，暴露行降级为不可用；有效 CNY/USD 混合账户正常展示各市场和币种金额及权重。个股与行业集中度同样要求完整价格覆盖：后端会把缺价持仓用零市值占位，前端不能据此把剩余持仓误报为完整 Top1/行业风险。多基准币但 FX 和持仓价格证据完整时仍可展示；顶层或任一账户 FX stale 时均降级，避免 aggregate 未传播子账户质量时展示 fallback 1:1 产生的错误权重或告警。
- 原有持仓明细、集中度饼图、回撤、止损、AI 风险小卡继续保留。
- 价格质量使用与集中度、暴露及止损一致的报价校验：`priceAvailable=true`、`priceSource` 不是 `missing`、`lastPrice` 为有限正数；不满足时计为缺价，可用但 `priceStale=true` 时计为过期价。同一持仓只按“缺价或过期”计数一次，不额外请求行情；快照不可用时价格质量也显示“不可用”，不以空持仓误报为零问题。
- 止损计数只有在当前作用域内每个持仓都显式满足 `priceAvailable=true`、`priceSource` 不是 `missing`、`lastPrice` 为有限正数时展示；任一持仓缺价都会让止损旗标和详情降级为“不可用”，避免把占位价 `0` 误报为触发止损。历史收盘价仍属于可用但可能过期的证据，其时效性由独立价格质量旗标披露。
- 回撤至少需要两个估值观测点且历史估值未使用 stale/fallback FX；零个、单个观测点或 `fxStale=true` 都无法形成可靠比较，统一显示“不可用”。
- 回撤口径为 `funded_accounts` + TWR：只在「有权益的账户集合一致」的最近区间内比较（账户逐步建仓/清仓前后的日子不混算），并把外部出入金与买卖现金流从日收益中剔除后链接净值指数，取区间内最大回撤；因此出金不会被当成亏损（线上曾把 17,006 元、7,782 元两笔出金算成 60.07% 回撤，同一份 181 天数据剔除资金流后仅 0.52%）。`drawdown.coverage` 给出实际覆盖起止、参与账户与被剔除天数；每日摘要邮件的「近 N 日最大回撤」复用同一实现，两处数值一致。

## 行业口径与可选中间层

`sector_concentration` 的行业分类有两条来源，风险报告的其余部分不受影响：

- **本地口径（默认，零配置可用）**：按持仓 A 股代码查询板块归属（东财板块接口，走数据源限频）。
  ETF 与场外基金没有交易所板块归属，只能落到 `UNCLASSIFIED`；因此纯 ETF/基金组合的行业集中度会
  按“覆盖不完整”降级为不可用，个股集中度照常展示。
  该查询整批并行执行，并受墙钟预算 `PORTFOLIO_RISK_SECTOR_BUDGET_S`（默认 4 秒）约束：预算内没
  返回的标的一律按未分类处理，**不再阻塞整份风险报告**；空结果与失败进入 5 分钟负缓存，避免每次
  刷新都重新打一遍限频上游。历史实现是逐个标的串行查询（每个标的约 3.6 秒），一只 18 持仓的组合
  会耗时 30 秒以上，超过 Web 端 30 秒请求超时，导致整块风险区降级。
- **行业中间层（可选）**：配置 `PORTFOLIO_SECTOR_LAYER_URL` 后，`GET /api/v1/portfolio/risk` 会先
  取中间层结果——中间层用基金季报（天天基金 HYPZ）按“行业占净值比 × 持仓权重”重算行业口径，因此
  ETF / 场外基金 / 理财 / 黄金也能落到真实行业。中间层不可用、超时（`PORTFOLIO_SECTOR_LAYER_TIMEOUT_S`）、
  或返回结构不符合风险报告契约时**立即回退本地口径**，请求本身不会失败。
- **防递归**：中间层回源后端时附带 `sector_layer=local`，后端据此跳过中间层一跳。`GET /api/v1/portfolio/risk`
  新增同名查询参数：`proxy`（默认，优先中间层）与 `local`（强制本地口径，排障用）。
- **降级可见性**：中间层缺席时，持仓页只在行业区显示“行业数据暂不可用，当前展示个股集中度”，
  不会出现整块的“风险模块降级”提示；后者只表示风险接口整体不可用。
- **数据契约（中间层 → 风险接口）**：`_sector_layer.per_fund[symbol] = {as_of, category, coverage_pct}`，
  `category` 决定 `coverage_pct` 的语义：`lookthrough` 是季报占净值比（可小于 100，如 96.2%），
  `fixed_income`（纯债/货币，本就没有股票行业可穿透）与 `asset_class`（黄金、银行理财按资产类别归类）
  的 `coverage_pct` 为 `null`——表示**不适用**，不是缺失数据，更不能写成 `0.0`。
  `_sector_layer.industry_coverage.complete` 只有在「所有 lookthrough 标的都达到覆盖率阈值、
  且没有未分类标的」时才为 true；`sector_concentration.coverage.fixed_income_count` 单独统计固收标的，
  不把它们混进「未分类」。季报只披露了部分股票行业时，剩余部分标为「未穿透」，不伪装成现金。
  `_sector_layer.position_scope` 只描述持仓范围（`all_positions` / `backend_top_n`），与行业数据完整度无关。

## 持仓穿透卡片的数据来源

`GET /api/v1/portfolio/lookthrough` 为持仓页的「持仓穿透」卡片提供数据：把 ETF / 场外基金的
基金持仓折算成“理论个股头寸”（`stocks[].weight_pct` 与 `stocks[].via[]` 说明经由哪些基金持有）。
数据来源依次为：

1. **行业中间层（优先）**：配置 `PORTFOLIO_SECTOR_LAYER_URL` 后，后端请求
   `{PORTFOLIO_SECTOR_LAYER_URL}/api/v1/portfolio/lookthrough`，超时用
   `PORTFOLIO_SECTOR_LAYER_TIMEOUT_S`（默认 12 秒），仅透传 `Accept` 头，不转发任何 Cookie/Authorization。
2. **本地快照（回退）**：中间层未配置、不可用、超时、非 200 或返回结构不合法时，读取
   `PORTFOLIO_LOOKTHROUGH_PATH`（默认 `sector-layer/lookthrough.json`，相对应用工作目录；
   装机版随包发布该快照）。路径留空时依次尝试工作目录、可执行文件同级目录及其上级目录
   （装机版为 `resources/backend/stock_analysis` 与安装根目录），最后是仓库根目录。
3. **都没有**：返回 404，Web 卡片保持现有降级（显示「未启用持仓穿透」空态）。

行为约束：整条链路**永不返回 500**——任何异常都记日志后继续回退；返回体保持中间层/快照的
snake_case 原样透传（Web 端 `toCamelCase` 负责转换），不做字段裁剪。结构校验至少要求
`stock_count`（int）、`penetrated_weight_pct` / `total_market_value`（有限 number）、
`coverage`（dict）、`stocks`（list）；越界的数字（NaN/Infinity）视为不可序列化并降级为 404。

快照由仓库外的 `lookthrough-build.py`（需后端在跑）生成，属于外部数据产物；
不做定时刷新，过期数据由 `generated_at` 字段自行披露。

## 中文名称（持仓与穿透）

持仓明细与穿透卡片优先显示中文名，代码作为次要信息（例如「沪深300ETF华泰柏瑞 · 510300」）。

- `GET /api/v1/portfolio/snapshot` 的每个 position 追加可选字段 `name`（可为 `null`，追加字段，既有字段语义不变）。
  前端按 `name || symbol` 渲染名称单元格，`name` 为 `null` 时只显示代码；搜索同时匹配名称、代码与账户名；
  「名称」列按显示名排序（缺名时退回代码），默认仍是市值降序，显示名不会改变按市值排序的结果。
- `GET /api/v1/portfolio/lookthrough` 的 `stocks[].name` 在缺名或名称等于代码时补中文名（美股/港股走腾讯行情名称），
  取不到时保留代码，不伪造。
- 名称解析顺序：仓库内置人工核对表（`src/data/instrument_names.py`，银行理财/黄金/当前持仓基金与当前穿透美股）
  → 本地缓存 → 显式联网刷新。普通请求**不联网**，因此快照/穿透接口不会因为名称解析增加尾延迟。
- 缓存位置：`<数据库目录>/cache/portfolio_names.json`（装机版即 `data/cache/portfolio_names.json`，仓库内为
  `data/cache/`，均已 gitignore）。每条记录带 `fetched_at`；`CACHE_TTL_SECONDS`（7 天）内的记录视为新鲜，
  过期记录在 90 天内仍继续服务，超过 90 天回退到内置表/代码。
- 手动刷新：`GET /api/v1/portfolio/snapshot?refresh_names=true`、`GET /api/v1/portfolio/lookthrough?refresh_names=true`，
  或 `python -m src.services.portfolio_names --refresh`（默认读取当前组合，可加 `--symbols` / `--cache-path`）。
  联网失败只回退到缓存/代码并记英文日志，不影响接口本身。

## 后续扩展

- 按账户、行业、货币和市场增加可切换暴露视图。
- 接入 PersonalFinanceCalendar 后，在旗标中显示即将到期的分红、财报、期权或融资事件。
- 接入 ResearchArtifact 后，展示每只重仓股的 thesis 是否被风险旗标触发。

## 确定性视觉验证

`cd apps/dsa-web && npx playwright install chromium && npx playwright test --config playwright.fixture.config.ts`
运行真实组合页面的 mock API 浏览器用例，覆盖完整多市场数据、缺价、快照失败、错误个股/行业 Top1、真实空组合以及合法零权重尾行。
每种状态生成 1440px 桌面与 390px 窄屏截图，校验无页面横向溢出。截图前逐个验证完整数据、无效行业回退及舍入零尾行的扇区数量与最终 SVG 弧长，避免 Recharts JavaScript 动画的中间帧进入证据；无有效集中度的状态必须没有扇区。
产物在 `apps/dsa-web/test-results/fixtures/`，CI 的 `web-gate` 同步上传 `web-ui-evidence-<head SHA>` artifact；一次性截图不入库。
