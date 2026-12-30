# 同花顺官方数据接口：检测、取数与降级

本技能取数时**先检查并优先使用同花顺官方数据接口**；只有官方接口在本机当前不可用、或确实不提供所需字段时，才用其他来源补缺。这里的“官方”仅指同花顺官方仓库 [Hithink-Tech-Org/Financial-API](https://github.com/Hithink-Tech-Org/Financial-API) 所描述的 REST、官方 CLI、官方 DSH 插件和官方 Python SDK/MCP，不是任何名称带“同花顺”的第三方爬虫接口。

## 1. 适用范围与文档基准

- 官方产品页：<https://fuyao.aicubes.cn/>；REST Base：`https://fuyao.aicubes.cn`；API Key 管理入口：<https://fuyao.aicubes.cn/admin/>。
- 本参考的接口契约按官方仓库 `main` 的提交 `cb8ea21d0a66863ab5824921a38a34d9c58e534f`（2026-12-25）核对，核对日 **2026-12-30**。文档可能继续变化；真实调用前以当前安装版本的 `capabilities` / `schema`、MCP 工具说明或仓库当前文档为准，不凭本文件硬猜新参数。
- 本技能**不捆绑**同花顺 SDK/CLI，也不保存任何 Key。技能编写环境当时没有可用的官方插件工具、`hithink-finance` 命令、官方 Python 包、凭据文件或环境变量，因此本次只完成了官方文档核对与降级流程设计，**未实测官方实盘返回，也未安装任何软件**。后续运行必须重新检测，不能把编写环境的结论当永久状态。
- 官方 API 是结构化数据商接口，不等于公司原始披露。行情/估值快照、财报接口和公告摘要可提高效率；关键会计事实仍以交易所/巨潮/公司正式报告为准并抽样对账。取数失败、缺字段或单位不明时不得估算补齐。

## 2. 先检测，选一个实际可用的官方通道

按以下顺序检查；找到已经可用且通过最小真实查询的官方通道即可，不必重复安装。检测时不要输出任何 Key、Token、Cookie 或带凭据的完整请求。

1. **会话已暴露的官方工具/插件。** 检查当前可用工具和技能里是否有同花顺金融数据官方插件（DSH 包名 `@hithink-tech/dsh-finance`）或官方 MCP 工具。若已启用，优先按其自带工具说明/技能取数，并记录工具名与提供方；若只是出现第三方“同花顺”数据接口，不算官方。不要为了本次取数擅自安装插件、改 profile 或重启宿主。
2. **官方 CLI。** 用 `Get-Command hithink-finance`（POSIX 用 `command -v hithink-finance`）查找，再用 `hithink-finance version --format json`、`auth status --format json` 检查版本与本地登录状态。`connected` 只说明本机有登录记录，不代表远端凭据有效；用下面的 `capabilities` 和一个有权限的最小真实只读查询验证。不得用命令行参数传递明文 Key。需要用户 OAuth 授权时，先说明并取得同意。
3. **已配置的 REST 凭据。** 若进程环境变量 `HITHINK_FINANCE_API_KEY` 已存在且非空（官方也兼容 `FUYAO_TOKEN`、`API_KEY`），或用户级凭据文件 `%APPDATA%\hithink-finance\credentials.env`（Windows；其他系统按官方文档）已存在，可使用官方 REST；也可在用户同意后用官方 Python SDK。环境变量只检查“是否存在”，不要整表打印。官方 Python SDK 要求 Python ≥ 3.11；是否安装用 `importlib.util.find_spec` 检查，不靠猜测。
4. **官方 MCP。** 当前会话若已配置官方 MCP `https://fuyao.aicubes.cn/mcp/a-share`（Header `X-api-key`），可直接用其只读工具。未配置时按第 5 节降级，不要在用户未同意时改配置；也不要把官方文档里的示例 Key/示例数字当真。

如果第 1–4 项均无可用通道，直接进入第 5 节，不联网探测无凭据端点、不尝试找 Key、不自动安装、不把“未安装”说成“接口返回了 0”。如果已安装但未登录、无权限、超时或额度不足，记录具体原因；能在不改变本机配置的前提下用已有授权恢复就恢复，否则用备选源补缺并标注。用户只要求只读分析时，不擅自做登录、安装、升级或数据同步等有副作用操作。

### 2.1 CLI 的基本顺序

版本要求与运行前提以官方当前 README 为准（本次文档为 Node `^22.13.0 || >=24.0.0`）。

```powershell
hithink-finance version --format json
hithink-finance auth status --format json
hithink-finance capabilities --format json
hithink-finance schema <capability> --format json
```

- 先 `capabilities` 看当前账号实际可用能力，再 `schema` 查准确参数/返回字段，最后取数；能力名或字段随版本变化时不得照搬旧命令。
- 官方 CLI 文档示例：`market snapshot --thscodes 600519.SH --format json`、`market history-batch --thscodes ... --start-ms ... --end-ms ... --interval 1d --adjust forward --output file.json --format json`、`financials income --thscode ... --limit 4 --format json`、`valuation snapshot --thscodes ... --format json`、`symbol search --q ... --limit 5 --format json`。这些是调用形状示例，不是实际结果；先以当前 `schema` 核对。
- CLI 远端取数成功应同时核对进程退出码 `0` 与 JSON `ok=true`，不能只看有 stdout。`--source remote` 强制远端；本地 DuckDB/同步类命令可能有写入或耗时，仅在用户同意且确认本地数据覆盖时使用，正常优先无副作用远端只读。CLI 的 `--output` 会在用户同意的工作目录写缓存。
- 不输出 `doctor`/日志中的原始凭据；若报错包含 Key/Token，先脱敏再记录。

### 2.2 REST 基本契约

- 公开行情/财务端点为 HTTPS `GET`，Base `https://fuyao.aicubes.cn`，Header `X-api-key: <从安全环境读取的 Key>`。
- 成功条件是 **HTTP 200 且响应 JSON 的 `code == 0`**；信封形如 `{code, message, request_id, data}`，CLI 是 `ok=true`，两种协议不要混淆。
- 把 Key 从环境安全读取到内存/临时 Header，不写进脚本、URL、命令行、缓存原文或报告。落盘前去除认证 Header；仅保存研究需要的响应和获取时间、URL、参数。
- 官方说明能力、时间范围与频率限制由账号授权和具体接口决定。使用前读对应端点当前文档；不要用其他平台的参数或返回字段套用。

## 3. 官方接口速查（本次文档已核对）

所有 `/api/...` 都相对 REST Base。金额原始单位是人民币元，转成本技能输入的“亿元”要除以 `1e8`；成交量/股和成交额/元不要混。下面只列估值取数关键字段，完整字段以当前官方文档/CLI schema 为准。

| 需求 | 官方端点（GET） | 关键参数与返回/边界 |
| :--- | :--- | :--- |
| 股票检索与消歧 | `/api/meta/tickers/search` | `q`、`asset_type=a-share`、`limit`（默认 10、最大 50）；`data.item[]` 含 `thscode`（如 `600519.SH`）、`ticker`、`name`、`exchange`、`asset_type`、`currency`、`list_date`。先确认代码后缀和 A 股资产类型，不猜后缀。 |
| 最新行情快照 | `/api/a-share/prices/snapshot` | `thscodes` 逗号分隔；`data.timestamp` 毫秒、`item[]` 含 `thscode/ticker/last_price/prev_price/open_price/high_price/low_price/volume/turnover/price_change_ratio_pct`。快照**不返回 name**，用检索补；是查询时点快照，不能冒充历史 `as_of` 收盘价。 |
| 单只历史日 K | `/api/a-share/prices/historical` | `thscode`、`interval`（当前 `1d`）、`start/end` 毫秒、`adjust=none/forward/backward`（默认 `forward`）；窗口 ≤10 年。`data.item[]` 为 `date_ms/open/high/low/close_price/volume/turnover`。 |
| 批量历史 K | `/api/a-share/prices/historical-batch` | 最多 10 个原始代码共享条件；`interval=1d/1w/1mo`；`start/end` 毫秒；`adjust=forward/none/backward`（默认 `forward`）；窗口 ≤10 自然年。`data.item[]` 按代码分组，`item` 可合法为空；空组不是 0 元价格，也不是“亏损”。 |
| 利润表 | `/api/a-share/financials/income-statements`（批量 `.../income-statements-batch`） | 单只或最多 10 只；`period=annual/quarterly`、`limit`（默认 4、1–20，`annual` 只含年末/Q4）或互斥的 `start/end` 毫秒（闭区间、≤10 年）。有 `report_date_ms`（披露日）与 `period_end_ms`（报告期末）。归母字段是 `parent_holder_net_profit`，营业收入 `operating_income`；金额为元。 |
| 资产负债表 | `/api/a-share/financials/balance-sheets`（批量 `.../balance-sheets-batch`） | 参数/批量/单位同上。常用：`cash`、`accounts_receivable`、`assets_total`、`total_current_assets`、`non_current_nets_total`、`total_debt`、`holder_equity_total`。**`total_debt` 是负债合计，不等于有息债务；`holder_equity_total` 是所有者权益合计，不等于归母普通股权益**；需查附注明细，不硬套。 |
| 现金流量表 | `/api/a-share/financials/cash-flow-statements`（批量 `.../cash-flow-statements-batch`） | 参数/批量/单位同上。常用 `act_cash_flow_net`、`invest_cash_flow_net`、`financing_cash_flow_net`、`pay_fixed_assets_etc_cash`、`cash_equivalents_net_addition`。`pay_dividends_profits_interest_cash` 包含利息，不等于纯现金股利；`pay_fixed_assets_etc_cash` 不等于全部资本开支；简表未必能拆出 D&A。 |
| 财务指标 | `/api/a-share/financials/indicators` | 单只、`report=yyyy-1/2/3/4`，返回成长/盈利/偿债/营运/现金流等比率，`value` 是原始字符串且可为 `null`。用于核对/辅助，不能替代报表绝对科目，也不能把指标名自行改成另一口径。 |
| 最新估值快照 | `/api/a-share/valuations/snapshot` | 默认最多 100 个原始代码；`data.timestamp` 与 `item[]` 含 `name/pe_ttm/pe_mrq/pb_mrq/ps_ttm/pcf_ttm`。空值和负值原样保留，不补 0。`timestamp` 是元数据最大时间，不保证每项同一时点。 |
| 复权事件/因子 | `/api/a-share/corporate-actions/adjustment-factors` | 单只，`from/to=YYYY-MM-DD`；`item[]` 含 `ex_date_ms/dividend_per_share/per_share_bonus`，通常降序。接口不直接返回 `event_type/record_date/adjust_factor`，需要推断的字段要谨慎标注；只做前/后复权价时优先用历史 K 自带的 `adjust`。 |
| 公告列表与摘要 | `/api/news/notice/list`、`/api/news/notice/detail` | 列表用 `thscode/ctime/limit/classify`，`next_ctime` 原样回传作游标，空 `items` 才结束；详情用 `seq`。可辅助核验报告期、分红、股本、审计意见；返回第三方摘要而非公告 PDF 全文，关键事实仍看交易所/巨潮原文。 |

财报三大表单只和批量接口的参数要逐项核对；批量是“共享条件”，不适合把不同报告期混在一组。官方检索字段 `asset_type=a-share` 可过滤标的；接口示例里的数字仅是契约示意，不能当真实行情。

## 4. 映射到估值与图表时的硬口径

### 4.1 股价、总市值与股本

- 估值现价用基准日真实未复权价：当日是交易日优先 `prices/historical` 的 `adjust=none` 日收盘；若基准日是周末/节假日，取此前最近交易日并令 `price_as_of` 为该交易日，图注写实际日期。`prices/snapshot` 只适合当前时点，不用于重构过去。
- 图 1 可用 `historical-batch` 的 `interval=1w`、`adjust=forward` 周线，并明确标“前复权周收盘价”；周频取每周最后一个交易日。PE（图 2）用 PE(TTM) 周序列，不能拿前复权价乘当前股本临时凑历史市值。
- 本次核对的官方字段**没有直接给出 A+H/B 多类别总股本、各类别股数或总市值**；`valuations/snapshot` 也没有市值绝对值。`total_shares/market_cap` 需要最新公告/交易所/其他有来源数据；多类别股份分别计价折人民币。没有核实总股本时，不得用 `price × 流通股` 或自己假设的股本填 `total_shares`。`price × total_shares` 与 `market_cap` 的偏差 >5% 是脚本闸门而不是可忽略噪声。
- 历史股价若用复权价只能做总回报观察，不能配未复权 EPS/DPS 做估值。未复权历史价遇到除权除息跳空要解释。

### 4.2 财报、TTM、PE/PB/PS

- 三大表字段为原始报表金额（元）；定期报告累计口径与单季口径要先核对。TTM 仍按 `data-guide.md`：最新累计 + 上年年报 − 上年同期累计（或最近四个单季，只要期间和口径确实一致）。季报/年报缺失、并表口径断裂或累计数直接相加都不叫 TTM，改标“最近年度”或缺失。
- 归母净利润用 `parent_holder_net_profit`；收入用 `operating_income`。归母普通股权益需从 `holder_equity_total` 扣除少数股东权益、其他权益工具等，官方简表若没有明细不能拿合计直接冒充；有永续债/优先股/库存股时查原始报告。`basic_eps` 是披露的每股收益，不等于“价格/PE 反推”或未来预测。
- `pe_ttm`、`pb_mrq`、`ps_ttm` 等仅是最新快照；本接口**不提供历史 PE/PB/PS 序列**。图 2 历史 PE 必须另取有来源、同时点、口径一致的历史序列（例如官方或其他数据商的历史指标，或按同时点未复权总市值 ÷ TTM 归母自算，前提是历史股本和 TTM 均可核）。亏损/零净利润对应 PE ≤0 或无效，不能填成便宜的低 PE，也不能拿现在的 PE 倒推历史。
- 官方快照在本次文档中没有 PEG、EV/EBITDA、股息率、自由现金流等直接字段。PEG 的可持续增速、EV 桥的有息债务/受限现金/少数股东权益/优先股、EBITDA 的折旧摊销、FCFF 的 D&A 与资本开支、DDM 的常态现金股利都要从原始报表附注、公告或明确标注的可靠来源补齐；**不能把负债合计当有息债务、把所有者权益合计当归母普通股权益、把经营现金流当 FCFF、把含利息的现金流科目当纯股利**。
- DDM/股息率：优先用已宣告/已实施的年度、中期、特别分红公告逐项汇总，区分税前/税后及是否属于最近完整年度；`adjustment-factors` 的现金分红字段是辅助。不要把 `pay_dividends_profits_interest_cash` 当股息总额，也不要重复计中期+年度。

### 4.3 公告与点时

- `report_date_ms` 是披露日、`period_end_ms` 是报告期末；图表业绩柱按报告期末，严格历史回测/基准日选数据时必须只取 `report_date` 不晚于 `as_of` 的版本，并保存原始响应/获取日期。后续重述、业绩快报与正式年报区分标注。
- 公告详情是摘要不是审计报告；重要会计判断、非经常性损益、审计意见、分红方案以交易所/巨潮原文为准。

## 5. 官方不可用时的备选源与留痕

### 5.1 何时降级

以下任一情况成立才降级，并在报告中写实际原因，不得笼统写“官方无数据”：当前会话没有官方工具/插件；本机没有官方 CLI、SDK 或可用凭据；已安装但未授权/登录过期/该账号无能力；接口超时、限流、服务错误且一次有限重试仍失败；官方接口未提供所需字段（如历史 PE、股本、有息债务明细）或数据为空。官方可用部分与备选部分可以混用，但每项字段分别标注来源，不把备选数据包装成同花顺官方数据。

### 5.2 备选优先级

1. **公司/交易所/巨潮等一手原始披露**：财报、股本变动、分红、回购、公告与招股书。用于核心事实和最终核验，能拿到原文就不要只引用摘要。抓到的公告 URL/标题/披露日记录下来。
2. **已授权且可靠的终端/数据商/券商研究终端**：确认字段定义、复权方式、更新时点与是否点时可得；第三方口径标“第三方，待核验”。
3. **开源接口（如 akshare、baostock 等）**：只是备选取数工具，先查当前安装版本、函数签名和字段；不把接口名当保证，不把失败的返回当 0。项目工作区的 `.venv` 或文档指定的环境优先；本技能的 `valuation.py`/`history_charts.py` 本身不联网也不依赖它们。
4. 无论用哪一个备选，找不到就写“缺失/未披露/接口不可得”，绝不从旧训练记忆、其他公司、估算值或模拟数字补齐。数据不全时只做已取得数据的单方法/框架分析，不包装成最新全面估值。

### 5.3 取数记录写法

- 在 `meta.data_sources` 的 `source` 或报告来源索引里写清通道，例如 `同花顺官方API｜REST｜valuations/snapshot`、`同花顺官方CLI｜market snapshot`；备选写 `akshare 1.x｜函数名`、`公司2025年年报｜报表页码/URL`。禁止只写“同花顺”“网络”“公开数据”。
- 报告/工作底稿单列“取数通道记录”：官方是否已安装并成功调用；若降级，写原因、实际备选来源、哪些字段仍缺。`meta.note`/图注空间有限时放不下就放正文，不要为了塞来源删掉口径说明。
- 任何来源的 `date` 区分数据日期/报告期末/披露日/获取时间；跨源冲突时列出两边并按原始披露核验，不静默选一个好看的值。

## 6. 错误与限流处理

- REST 错误：`2001` 未认证，`2003` Key 无效/无权限，`2004` 未授权该能力，`3002` 未准备，`3004` 标的不支持；`1001` 缺参、`1002` 格式错、`1003` 范围错、`1004` 冲突；`5001–5003` 服务/上游错误。不要靠重复请求或换参数绕过权限。
- HTTP 429 且业务码 `4001` 是限流：先降低频率、做有限退避；若响应明确 `daily_limited` 就停止自动重试，记录额度用尽并进入备选。网络超时/临时 5xx 只做有上限的重试；认证/权限/参数错误不自动重试。每项失败写进数据缺口，不让一个失败字段阻断已成功的其他字段，也不把失败当零。
- 所有实际计算仍交给 `scripts/valuation.py` / `scripts/history_charts.py`（或另跑可复核的计算脚本），官方接口只负责取数。落盘原始数据与分析产物在工作目录，不写进技能目录或 `assets/`。
