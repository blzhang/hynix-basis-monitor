# 7709.HK 与正股 SK 海力士的基差监控 — 设计

日期：2026-08-26
状态：待实现

## 一句话

把港股单股杠杆产品 **7709.HK**（南方东英 SK 海力士每日杠杆最多 2x）与其正股 **000660.KS**（KOSPI，SK hynix）做 10 秒级连续比对，落库、统计、可视化，用来回答**偏离何时大到足以覆盖富途实际交易成本**。

结构与口径沿用 `gold-basis-monitor`，但标的性质完全相反：3030.HK 是极薄盘 ETF，7709.HK 日成交 HK$36.8 亿、盘口只有 1 个 tick 宽。

## 为什么不能照搬价格对比

**一、价格水平不可比。** 7709 是**每日**杠杆产品，只承诺跟踪正股**单日**收益的 2 倍，不承诺累计收益。持有多日会产生路径依赖的杠杆衰减。任何"7709 价格 vs 正股价格"的直接对比都是错的，必须比日内收益率：

```
basis(t) = 1e4 · [ r_7709(t) − 2 · r_hynix(t) ]      单位 bps
```

**二、两条腿的交易日起点差 1.5 小时。** KRX 09:00–15:30 KST = 08:00–14:30 HKT（无午休）；HK 09:30–12:00 / 13:00–16:00 HKT。于是：

| HKT 区间 | 状态 |
|---|---|
| 08:00–09:30 | 正股开、7709 未开 —— HK 开盘要补 1.5h 的缺口 |
| 09:30–12:00 | 双开 |
| 12:00–13:00 | HK 午休、正股照常交易 |
| 13:00–14:30 | 双开 |
| **14:30–16:00** | **正股已收盘、7709 独自裸奔 1.5h** |

真正同时报价的窗口只有 3.5 小时/天。

## 数据源

| 源 | 通道 | 采样 | 状态 |
|---|---|---|---|
| 7709.HK 五档盘口 | Futu OpenD（复用 `goldmon-opend`） | 10s + push 全 tick | 已实测通过 |
| 000660.KS 现价 | Naver polling API | 10s；韩休市降 60s | 已实测，`delayTime: 0` |
| USD/KRW | Yahoo `USDKRW=X` | 60s | 已实测，1m 线 380/381 有值 |
| USD/HKD | frankfurter.app | 15min | 联汇制，日频足够 |
| 韩国市场状态 / 盘后价 | Naver 同一响应内 | 随正股 | `marketStatus` / `overMarketPriceInfo` |
| HK 市场状态 | OpenD `get_global_state` | 40s | |
| 历史回补 | Yahoo chart API | 一次性 + 每日增量 | 1m 约 7 天；日线回溯至 2025-11-10 |

**已验证的负面结论：富途 OpenAPI 不提供韩股行情。** 富途 2026-07 已上线韩股直连交易，但 futu-api 10.10.7008 的 `Market` 枚举仍只有 `HK/US/SH/SZ/JP/SG/AU/MY/CA/FX/CC/EC`，`get_global_state()` 也没有 `market_kr`。正股只能走外部源，这是本项目与 gold-basis-monitor 最大的架构差异——**基差的两条腿来自两个互不相干的时间戳域**，对齐误差必须显式记录并可审计。

**不起第二个 OpenD 实例。** `auto_hold_quote_right=1` 会让两端互抢行情权限（见 `futu-opend-vultr` 备忘）。7709 的订阅挂到现有 `goldmon-opend.service` 上，代价是 goldmon 重启会短暂影响本项目采集，已接受。

## 口径

### 日基准（分母）

韩国交易日 D 的重置时刻 `T_reset(D) = KRX 收盘 15:30 KST = 14:30 HKT`。

**口径 K（韩国日对齐，默认）** —— 两条腿都从"韩国昨日收盘那一刻"起算，是产品 NAV 真实的重置点，apples-to-apples：

```
r_7709(t)  = P_7709(t) / P_7709(T_reset(D−1)) − 1
r_hynix(t) = P_hynix(t) / Close_hynix(D−1) − 1
```

**口径 O（各自官方昨收，对照）** —— 贴近行情软件上显示的涨跌幅：

```
r_7709(t)  = P_7709(t) / PrevClose_HKEX(7709) − 1
r_hynix(t) = P_hynix(t) / Close_KRX(D−1) − 1
```

### 汇率

产品是否对冲汇率未知（CSOP 官网 WAF 403，招募书取不到）。**不查文件，直接测**：

```
basis_krw = 1e4 · [ r_7709 − 2 · r_hynix_krw ]        不含汇率
basis_hkd = 1e4 · [ r_7709 − 2 · r_hynix_hkd ]        含汇率
r_hynix_hkd = (P_hynix · fx) / (Close_hynix · fx_ref) − 1,   fx = KRW→HKD
```

因为 `r_hynix_hkd = (1 + r_hynix_krw)(1 + r_fx) − 1 ≈ r_hynix_krw + r_fx`，两式相减得恒等式：

```
basis_krw − basis_hkd = 2 · 1e4 · (r_hynix_hkd − r_hynix_krw) ≈ +2 · 1e4 · r_fx
```

汇率贡献从两条曲线之差直接读出。该恒等式（用精确形式，不用一阶近似）作为分析层的断言测试。

再跑最小二乘 `r_7709 = α + β₁·r_krw + β₂·r_fx`：

- β₁ 应 ≈ 2 —— 偏离量就是杠杆跟踪误差
- β₂ ≈ 0 → 已对冲汇率；β₂ ≈ 1 或 2 → 裸汇率敞口

**这条回归是本项目的核心产出之一**：它让"招募书拿不到"从阻塞项变成一个可测量的结论。

页面提供两个 toggle：日基准 K/O × 汇率口径 KRW/HKD，共 4 条 basis 曲线。

## 成本模型（富途实际费率）

用户指定用富途费率。以下为 2026-08-26 从富途证券（香港）帮助中心抓取。

### 港股腿 7709.HK

| 项 | 费率 | 收费方 |
|---|---|---|
| 佣金 | 0.03%，每笔最低 3.00 HKD | 富途 |
| 平台使用费 | 固定式 15 HKD/笔；阶梯式随月累计单数递减至 1 HKD/笔 | 富途 |
| 交收费 | 0.0042% | 香港结算所 |
| 交易费 | 0.00565%，每次成交最低 0.01 HKD | HKEX |
| 证监会交易征费 | 0.0027%，每次成交最低 0.01 HKD | SFC |
| 财汇局交易征费 | 0.00015% | AFRC |
| 印花税 | **不收取**（ETF/ETP 豁免） | — |
| 交易系统使用费 | **已于 2023-01-01 取消** | — |

免印花税经 HKEX《List of Securities》独立核对：7709 / 3030 / 2800 的 "Subject to Stamp Duty" 列为空，00700 为 `Y`。这一项单边省 10 bps，对本策略是决定性的。

单边比例费 = 0.03% + 0.0042% + 0.00565% + 0.0027% + 0.00015% = **4.27 bps**；往返 **8.54 bps**。
平台费是**固定费**，其 bps 成本随名义金额摊薄——所以**成本带宽度是名义金额的函数**，不是常数。

### 韩股腿 000660.KS

| 项 | 费率 | 收费方 |
|---|---|---|
| 佣金 | 0.08%，每笔最低 2,000 KRW | 富途 |
| 平台使用费 | 3,000 KRW/笔 | 富途 |
| 证券交易税 | KOSPI **0.2%，仅卖出时收取** | 韩国政府 |

往返比例费 = 0.08%×2 + 0.2% = **36 bps**。

### 两种执行口径

**单腿（默认）** —— 只交易 7709，赌 basis 均值回复，不碰韩国：

价差成本按**两边都吃对价（taker）**计，往返恰好付掉一个完整价差：1 tick 0.02 HKD @ 38.5 = 5.2 bps。若一边挂单成交则更低，页面上该项可切换 taker/maker。

| 名义 (HKD) | 平台费 | 比例费 | 价差(taker 往返 5.2bps) | 往返合计 |
|---|---|---|---|---|
| 10 万 | 3.00 | 8.54 | 5.2 | **16.7 bps** |
| 50 万 | 0.60 | 8.54 | 5.2 | **14.3 bps** |
| 100 万 | 0.30 | 8.54 | 5.2 | **14.0 bps** |
| 100 万（阶梯式 1 HKD/笔） | 0.02 | 8.54 | 5.2 | **13.8 bps** |

**双腿（对照，标注为基本不可行）** —— 2x 杠杆意味着对冲 1 元 7709 需要 2 元正股名义，韩国腿成本要乘 2 才能与 7709 名义同分母：

```
HK 腿往返            ≈ 14.0 bps
KR 腿往返 42.5 × 2   ≈ 85.0 bps      （36 比例费 + 0.6 平台费 + 5.9 价差，tick 1000 KRW @ 1,703,000）
合计                 ≈ 99 bps ≈ 1%
```

**结论：跨市场双腿套利在富途费率下是死的**，单一项韩国 0.2% 卖出交易税经 2 倍名义放大即 40 bps。单腿均值回复往返 14 bps 才是可行区间。这个对比会写进 README 的"已观测到的结果"。

另需自行确认：韩国市场对个人投资者的做空限制，会进一步削弱双腿口径的可行性。本项目不对此下结论，仅在文档中标注为未核实前提。

### 成本参数化

所有费率进 `collector/costs.py` 的一个 dataclass，页面上名义金额可调、套餐（固定式/阶梯式）可切。README 明确声明：**成本是输入参数不是测量值**，实际以券商账单为准。

## 采集节奏

主格 **10 秒**。理由：

- Naver 自家前端 `pollingInterval: 7000`，取 10s 比它慢，行为得体不至于被封 —— 数据源被封是本项目最大的单点风险
- 7709 tick 5.2 bps、正股 tick 5.9 bps，而 basis 的 σ 预期在几十 bps 量级，10s 分辨率远超需要
- 有信息量的事件（韩国开盘跳空、14:30 交接、HK 开盘补涨）都是分钟级

分层（`every` = 每隔几轮）：

```
7709 盘口 (OpenD)        every 1    10s     + ORDER_BOOK push 全 tick 旁录
000660   (Naver)         every 1    10s     韩国休市时 every 6 → 60s
USD/KRW  (Yahoo)         every 6    60s     失败回退 Naver 韩亚银行牌价
USD/HKD  (frankfurter)   every 90   15min
HK 市场状态 (OpenD)       every 4    40s
```

任一源失败绝不中断整轮，记 `error` 入库。

## 数据模型

沿用长表（加源不改 schema），新增两张表：

```sql
-- 与 gold-basis-monitor 相同
snapshots(id, slot_ts, ts, source, value, ccy, source_ts, age_sec, meta, error)
book_ticks(id, ts, code, bid, ask, bid_vol, ask_vol, bid_orders, ask_orders)

-- 新增：Yahoo 回补的历史 OHLC
bars(id, ts, symbol, interval, o, h, l, c, v, origin)
  UNIQUE(symbol, interval, ts)          -- 增量回补幂等

-- 新增：日基准锚点
daily_ref(trade_date, symbol, ref_kind, value, ccy, origin)
  ref_kind ∈ {'krx_close','hkex_close','hk_at_krx_close'}
  PRIMARY KEY(trade_date, symbol, ref_kind)
```

设计要点：

- **回补数据与自采数据分表**。分辨率（1m vs 10s）、时间戳语义（bar 起点 vs 采集时刻）、价格类型（成交 OHLC vs 盘口中价）三者都不同，混进一张表就是给自己挖坑。页面必须标注哪一段是回补。
- **`origin` 字段贯穿**，`'yahoo'` / `'opend'` / `'naver'`，任何统计都能按来源切开重算。
- **`daily_ref` 单独存**是因为口径 K 的锚点 `hk_at_krx_close`（7709 在 14:30 HKT 的价）是派生量，需要固化下来，否则每次重算历史都要回溯扫描。
- 采集层不做任何换算，原始值、原始币种、源时间戳原样入库。

## 对齐误差

两条腿来自不同时间戳域，这是本项目区别于 gold-basis-monitor 的核心风险。处理方式：

- `slot_ts`（对齐格）与 `ts`（实际采集时刻）分开存
- 每个正股读数记录 Naver 的 `localTradedAt` 作为 `source_ts`，`age_sec = ts − source_ts` 即正股报价的陈旧度
- **所有 basis 统计必须按 `age_sec` 分层**。正股陈旧 30 秒时算出来的 basis，主体是时间错配不是定价偏离——这与 gold-basis-monitor 里 Chainlink 陈旧度的教训完全同构
- 页面上对陈旧样本做视觉降权

## 输出

### 图

1. **basis 主图** —— 4 条曲线（K/O × KRW/HKD toggle），叠加 **±往返成本带**（随名义金额实时重算），穿带时刻高亮
2. **双腿价格归一图** —— r_7709 与 2·r_hynix 叠在同一张图，直观看跟踪
3. **盘口深度与可执行量** —— 用 OpenD 五档算"吃掉 N 档的加权滑点 vs 可做名义"，回答"这个偏离能做多少钱"
4. **裸奔段散点** —— 14:30–16:00 HKT 的 7709 漂移 vs 次日韩国开盘跳空，含回归线与 R²
5. **长周期** —— 195 个交易日的收盘口径跟踪误差与累计杠杆衰减（仅口径 O）

### 统计

- β₁ / β₂ 回归结果与置信区间（汇率对冲问题的答案）
- basis 的 mean / σ / p5 / p50 / p95 / |max|，按 age_sec 分层、按时段分桶
- 穿出 ±成本带的频次、持续时长
- 均值回复：穿带后 T+n 分钟的回复幅度与半衰期
- 采集健康度：各源失败率、对齐误差分布

## 架构

```
collector/sources.py     数据源适配层，每源一函数，只取原始值
collector/collect.py     分层采样主循环 + 7709 盘口 push 旁录 → SQLite
collector/backfill.py    Yahoo 历史回补（一次性 + 每日增量），写 bars / daily_ref
collector/costs.py       富途费率模型，名义金额 → 往返成本 bps
collector/analyze.py     只读库出统计，可对任意历史区间重跑
collector/export_web.py  导出网页数据，复用 analyze 口径
web/index.html           零依赖单页看板（原生 SVG，不走 CDN）
deploy/                  systemd units + nginx 片段
```

沿用 gold-basis-monitor 的铁律：**采集层不做单位换算**，口径参数（日基准、汇率源、成本费率）全部留在分析层，因为这些一定会反复调，"调一次口径就得重采数据"不可接受。

## 部署

同一台 Vultr（大阪 64.176.50.243），shadowjacob.shop 已解析到该机。

```
/opt/hynixmon/{collector,data,venv}
/var/www/shadowjacob.shop/7709/          静态页 + data.json + data_long.json
systemd: hynixmon-collector.service, hynixmon-export.service
复用:    goldmon-opend.service（不新起 OpenD 实例）
```

nginx 已有 catch-all 覆盖 `/var/www/shadowjacob.shop/`，只需补一个 location 块给 `/7709/data*.json` 加 `Cache-Control: no-store`（`00-static-compression.conf` 可能对 JSON 设了缓存，实现时须核对）。

环境变量：`HYNIXMON_DB` 指定库路径，`HYNIXMON_WEB` 指定输出目录。

## 测试

- `costs.py` 纯函数，对上表每一行做已知输入/输出的单元测试（含最低收费、阶梯档边界、免印花税）
- `analyze.py` 的口径换算用构造数据测：给定 r_7709 与 r_hynix，basis 必须等于手算值；`basis_krw − basis_hkd = −2e4·r_fx` 恒等式必须成立
- 回补幂等性：同一区间跑两次，`bars` 行数不变
- 数据源适配层对每个源存一份真实响应样本，解析逻辑离线可测（不依赖网络）
- 端到端：空库启动采集器，验证任一源人为失败时其余源照常入库

## 已知限制

1. **Naver 是非官方接口**，可能变更结构或封 IP。必须有 Yahoo 兜底路径，且单源失败不停机。
2. **195 天日线只能做口径 O**。日线没有 14:30 HKT 的价格，口径 K 只覆盖 Yahoo 1m 线的最近约 7 天加上自采期。
3. **成本参数是输入不是测量**。富途费率会调整，阶梯式档位取决于用户当月单数，实际以账单为准。
4. **7709 上市仅 10 个月**（2025-10-16），长周期样本天然有限。
5. **日内汇率用 Yahoo 中间价**，与产品实际结算所用的定盘汇率不同，含汇率口径的绝对水平须标注此项误差。
6. **韩国做空限制未核实**，双腿口径的可行性结论仅基于费率，未计入借券可得性。
7. **7709 tick = 5.2 bps**，比这更细的价差结构观测不到。
