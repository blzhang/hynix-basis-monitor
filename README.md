# hynix-basis-monitor

> Continuously measures the basis between a HK-listed 2x daily leveraged single-stock
> product (7709.HK, CSOP SK Hynix Daily Leveraged Max 2x) and its Korean underlying
> (000660.KS, SK hynix on KOSPI) at 10-second resolution — across two markets whose
> trading days are offset by 1.5 hours.

把港股单股杠杆产品 **7709.HK**（南方东英 SK 海力士每日杠杆最多 2x）与正股
**000660.KS**（KOSPI，SK hynix）做 10 秒级连续比对，落库、统计、可视化。

看板：**https://shadowjacob.shop/7709/**

姊妹项目 [gold-basis-monitor](https://github.com/blzhang/gold-basis-monitor) 的同构应用，
但标的性质完全相反：3030.HK 是日成交 HK$13 万的极薄盘 ETF，7709.HK 日成交
**HK$36.8 亿**、盘口只有 1 个 tick 宽。

## 为什么不能直接比价格

**一、价格水平根本不可比。** 7709 是**每日**杠杆产品，只承诺跟踪正股**单日**收益的
2 倍，不承诺累计收益，多日持有会产生路径依赖的杠杆衰减。任何"7709 价格 vs 正股价格"
的直接对比都是错的。必须比日内收益率：

```
basis(t) = 1e4 · [ r_7709(t) − 2 · r_hynix(t) ]      单位 bps
```

**二、两条腿的交易日起点差 1.5 小时。** KRX 09:00–15:30 KST = 08:00–14:30 HKT（无午休）；
HK 09:30–12:00 / 13:00–16:00 HKT。真正同时报价的窗口只有 3.5 小时/天：

| HKT | 状态 | 标签 |
|---|---|---|
| 08:00–09:30 | 正股开、7709 未开 | `pre_hk` |
| 09:30–12:00 | 双开 | `both` |
| 12:00–13:00 | HK 午休、正股照常 | `hk_lunch` |
| 13:00–14:30 | 双开 | `both` |
| **14:30–16:00** | **正股已收盘、7709 独自裸奔 1.5h** | `hk_solo` |

## 已观测到的结果

### 1. 招募书拿不到，就把它测出来

CSOP 官网被 WAF 挡住（403），产品是否对冲汇率无从查证。改用回归直接测量：

```
r_7709 = α + β₁·r_正股(KRW) + β₂·r_汇率
```

实测（14 天窗口，仅双开时段 n=1431）：

| 参数 | 估计值 | 含义 |
|---|---|---|
| **β₁** | **1.972 ± 0.003** | 杠杆倍数，名义 2.0 |
| **β₂** | **+0.003 ± 0.059** | 汇率敞口，与 0 无显著差异 |
| R² | 0.9964 | |

**结论：产品对冲了汇率**，因此 KRW 口径才是正确口径。有一条独立的交叉验证——
KRW 口径的 σ = 79.6 bps，HKD 口径 σ = 102.7 bps，把汇率算进去反而更差，
与 β₂ ≈ 0 指向同一结论。

### 2. 裸奔段在为次日韩国定价

正股收盘后 7709 独自交易的那 1.5 小时，漂移不是噪声：

| 日期 | 正股当日 | 7709 裸奔段 14:30→16:00 | 次一交易日正股 |
|---|---|---|---|
| 2026-08-18 | — | −1.44% | −9.75% |
| **2026-08-19** | **−9.75%** | **+19.46%** | **+12.73%** |
| 2026-08-20 | +12.73% | −0.48% | +2.31% |
| 2026-08-21 | +2.31% | −0.70% | −3.41% |
| 2026-08-24 | −3.41% | −0.54% | +0.42% |
| 2026-08-25 | +0.42% | −0.85% | +1.43% |

08-19 韩国收盘暴跌 9.75% 后，7709 在 HK 盘后独自涨了 **19.46%**（隐含正股 +9.73%），
次日韩国实际开出 **+12.73%**。其余日子漂移都在 1% 以内——**这是信息事件而非噪声**。
样本只有 6 对，回归线仅供看形态。

### 3. 双腿跨市场套利在富途费率下是死的

| 名义 (HKD) | 单腿往返（只做 7709） | 双腿往返 | 倍数 |
|---|---|---|---|
| 10 万 | 16.8 bps | 103.9 bps | 6.2× |
| 50 万 | 14.4 bps | 98.8 bps | 6.9× |
| 100 万 | 14.1 bps | 98.2 bps | 7.0× |
| 500 万 | 13.8 bps | 97.7 bps | 7.1× |

主因是**韩国 0.2% 卖出证券交易税经杠杆放大**：7709 是 2x 产品，对冲 1 元 7709
需要 2 元正股名义，这一项就是 40 bps。相对地，港股腿因为 7709 是 ETP
**免印花税**（已由 HKEX《List of Securities》核对：7709 / 3030 / 2800 的
"Subject to Stamp Duty" 列为空，00700 为 `Y`），单边省 10 bps。

所以看板默认口径是**单腿均值回复**，双腿仅作对照。

### 4. 时段效应

basis（口径 K / KRW，bps）：

| 时段 | n | mean | σ |
|---|---|---|---|
| 正股开 / 7709 未开 | 540 | +240.4 | 779.0 |
| **双开** | **1431** | **−6.1** | **79.5** |
| HK 午休 / 正股开 | 360 | −81.6 | 188.3 |
| 正股收 / 7709 裸奔 | 540 | +306.9 | 506.7 |

只有双开时段的数字是"跟踪误差"，其余时段总有一条腿是冻结的前向填充值。
**汇总统计必须分时段，不能池化。**

## 架构

```
collector/costs.py       富途费率模型，名义金额 → 往返成本 bps（纯函数，无 IO）
collector/store.py       SQLite schema + 读写，采集器与回补器共用
collector/sources.py     数据源适配层，每源一函数，只取原始值
collector/collect.py     10 秒分层采样主循环 + 盘口 push 旁录
collector/backfill.py    Yahoo 历史回补，写 bars / daily_ref
collector/analyze.py     口径换算 + 统计，只读库，可对任意区间重跑
collector/export_web.py  导出看板 JSON，复用 analyze 口径
web/                     零依赖单页看板（原生 SVG，不走 CDN）
```

**核心约束：采集层不做任何单位换算。** 原始值、原始币种、源时间戳原样入库，
口径换算（日基准、汇率、杠杆倍数、成本费率）全部留在分析层——
这些参数一定会反复调整，"调一次口径就得重采数据"的设计不可接受。

## 数据源

| 源 | 通道 | 采样 | 备注 |
|---|---|---|---|
| 7709.HK 五档盘口 | Futu OpenD 本地网关 | 10s + tick 旁录 | 需富途账号与港股行情权限 |
| 000660.KS 现价 | Naver polling API | 10s；韩休市降 60s | 免 key，`delayTime: 0` |
| USD/KRW | Yahoo `USDKRW=X` | 60s | 免 key，失败回退 Naver 韩亚银行牌价 |
| USD/HKD | frankfurter.app | 15min | 免 key，联汇日频源 |
| 历史回补 | Yahoo chart API | 一次性 + 每日增量 | 1m 约 7 天；日线回溯至 2025-11-10 |

**已验证的负面结论：富途 OpenAPI 不提供韩股行情。** 富途 2026-07 已上线韩股直连
交易，但 futu-api 10.10.7008 的 `Market` 枚举仍只有
`HK/US/SH/SZ/JP/SG/AU/MY/CA/FX/CC/EC`，`get_global_state()` 也没有 `market_kr`。
正股只能走 Naver——这意味着**基差的两条腿来自两个互不相干的时间戳域**，
对齐误差必须显式记录并可审计。

**采样定 10 秒的依据不是限频，是信息增益与对数据源的礼貌边界。** Naver 自家前端
`pollingInterval=7000`，取 10s 比它慢，不至于被封——数据源被封是本项目最大的
单点风险。而 7709 tick 5.2bps、正股 tick 5.9bps，basis 的 σ 在几十 bps 量级，
10s 分辨率远超需要。

## 两套日基准 × 两套汇率口径

韩国交易日的重置时刻 `T_reset = KRX 15:30 KST = 14:30 HKT`。

**口径 K（韩国日对齐，默认）** —— 两条腿都从"韩国上一次收盘那一刻"起算，
是产品 NAV 的真实重置点。14:30 HKT 之后锚点滚到当天，于是裸奔段的 basis
恰好等于 7709 的独自漂移（此时 `r_hynix ≡ 0`）——**时段语义由口径定义自然导出，
不需要特判**。

**口径 O（各自官方昨收，对照）** —— 7709 用 HKEX 16:00 收盘、正股用 KRX 15:30 收盘，
贴近行情软件显示的涨跌幅。代价是那 1.5 小时的缺口会灌进 basis：08-19 裸奔段涨了
19.46%，于是 08-20 两个口径的分母差 19.5%，σ 从 79 bps 涨到 786 bps。
**这正是口径 K 该作默认的理由。**

汇率两套口径满足恒等式

```
basis_krw − basis_hkd = 2e4 · r_fx · (1 + r_krw)
```

分析层每轮断言其残差（实测 |max| = 8.5e-12），非零即口径实现有 bug。

## 数据模型

```sql
snapshots(slot_ts, ts, source, value, ccy, source_ts, age_sec, meta, error)
book_ticks(ts, code, bid, ask, bid_vol, ask_vol, bid_orders, ask_orders)
bars(ts, symbol, interval, o,h,l,c,v, origin)          UNIQUE(symbol,interval,ts)
daily_ref(trade_date, symbol, ref_kind, value, ccy, origin)
```

- **长表而非宽表** —— 加一个源不改 schema，缺一个源不产生空列
- **`bars` 与 `snapshots` 分表** —— 回补数据的分辨率（1m vs 10s）、时间戳语义
  （bar 起点 vs 采集时刻）、价格类型（成交 OHLC vs 盘口中价）三者都与自采不同，
  混表就是给自己挖坑。`origin` 字段贯穿，页面必须标注哪段是回补
- **`daily_ref` 单独存** —— 口径 K 的锚点 `hk_at_krx_close`（7709 在 14:30 HKT 的价）
  是派生量，固化下来才不用每次重算历史都回溯扫描
- **任一源失败绝不中断整轮** —— 记 `error` 入库，缺格好过停机

## 快速开始

```bash
pip install pandas numpy pytest
python -m pytest tests/ -q                      # 87 个测试，不联网

python -m collector.backfill --full             # Yahoo 回补，立刻有数据
python -m collector.analyze --interval 1m       # 出统计报告
python -m collector.export_web                  # 生成 web/data*.json
cd web && python -m http.server 8080
```

实时采 7709 盘口需要富途 OpenD：安装并登录，确认 `127.0.0.1:11111` 可连，
然后 `pip install futu-api`。连不上时该源记 `error`，其余源照常采集。

环境变量：`HYNIXMON_DB` 指定数据库路径，`HYNIXMON_WEB` 指定看板输出目录。

## 部署

`deploy/` 下是 systemd 单元与 nginx 片段：

```
hynixmon-collector.service   10 秒分层采集
hynixmon-export.service      看板导出 daemon
hynixmon-backfill.timer      每日 09:30 UTC（17:30 HKT，港韩都已收盘）增量回补
```

**复用已有的 OpenD 实例，不新起。** `auto_hold_quote_right=1` 会让两端互抢行情权限，
所以 collector 单元里写的是 `Requires=goldmon-opend.service`。

## 设计决策与踩过的坑

**锚点汇率必须取锚定时刻的值，不能取当日最后一个。** FX 是 24 小时市场，
"当日最后一个"落在 23:59 HKT，与 14:30 HKT 的锚点差 9.5 小时。用错的后果不是
差一点，而是把一整晚的汇率漂移灌进 HKD 口径，β₂ 直接变成 −5.2 的垃圾值。

**Yahoo 的日线会缺根。** 实测 7709.HK 缺 2026-08-25 一根，而同日的 1m 线与正股日线
都有。缺口会让"取上一交易日收盘"静默回退到更早的日子，口径 O 整体错 200+ bps
且毫无提示。修法有两层：有 1m 数据的日子用 1m 末根兜底；以及给"取上一交易日"
加最大间隔护栏（5 天），超过就给 NaN——**宁可缺值也不给错值**。

**汇总统计必须先剔除双市场休市的时刻。** 隔夜与周末两条腿价格都冻结，前向填充会把
同一个数重复几千遍。不剔除的话 σ 从 79 bps 被压成 652 bps，β₁ 从 1.97 掉到 1.63。

**β 必须全局统一，不能随时间范围各算各的。** 短窗口里 r_fx 变异极小且与 r_正股
共线，8 小时窗口给出 β₂ = +0.50 ± 0.19（看着还显著），14 天窗口给出 +0.003 ± 0.059。
只报点估计会让页面结论随范围翻转。所以长窗口算一次，两个 JSON 共用——
这与 gold-basis-monitor 里"含金量 `k` 必须全局统一"是同一个教训。
**且必须报标准误**，否则无从区分"真的等于 0"和"根本估不准"。

**Naver 的 `localTradedAt` 是响应生成时刻，不是最后成交时刻。** 它带微秒且实测
`age_sec` 常为负——量到的是网络延迟加时钟偏差，不是报价陈旧度。真陈旧度只能从
自己的采样序列推（价格连续多少秒没变）。分层统计显示陈旧样本（>300s）的 basis
σ 是新鲜样本（<60s）的 2.6 倍，这个分层不能省。

**SVG 要按容器真实像素宽绘制，不能设 `min-width` 让容器横向滚。**
gold-basis-monitor 的页面是 `svg{width:100%;min-width:560px}` 配 `overflow-x:auto`，
结果 375px 的手机上图被撑到 560px 只能拖着看。正确做法是读
`getBoundingClientRect().width` 当 viewBox 宽度并用 `ResizeObserver` 重绘，
窄屏另外降低刻度密度。另外容器宽度量到 0 时（隐藏 tab、首帧未布局）必须**先不画**，
否则 fallback 宽度会被 CSS `width:100%` 连字号一起拉伸成一坨。

**触屏要用 Pointer Events。** `mousemove` 的 tooltip 在手机上完全不触发。
`pointerdown/move/up` 一套代码覆盖两者，并给 SVG 设 `touch-action: pan-y`
保证纵向滑动仍能滚页面。

**导出 JSON 前必须把 NaN/Inf 清成 null。** `json.dumps` 默认写出 `NaN` 字面量，
那不是合法 JSON，浏览器 `JSON.parse` 直接抛错。用 `allow_nan=False` 让它在
服务端就炸，而不是到浏览器才炸。

**`latest` 的键必须与数组的键一致。** 一处用列名 `spread_7709_bps`、
一处用短键 `spread_7709`，页面取值全是 `undefined`，卡片显示成一片"—"
而没有任何报错。

## 已知限制

1. **Naver 是非官方接口**，可能变更结构或封 IP。有 Yahoo 兜底路径，单源失败不停机。
2. **回补段与自采段不同源。** 回补是 Yahoo 1 分钟成交收盘，自采是富途 10 秒盘口中价。
   回补段的 σ 含时间戳错配噪声，应视为上界。页面上分别标注。
3. **口径 K 只覆盖最近约 7 天加自采期。** 锚点需要 7709 在 14:30 HKT 的价，
   Yahoo 只给最近 7 天的 1m 线；更早的日线区间只能用口径 O。
4. **成本参数是输入不是测量。** 富途费率会调整，阶梯式平台费取决于当月单数，
   实际以账单为准。
5. **7709 上市仅 10 个月**（2025-10-16），长周期样本天然有限；裸奔段散点目前只有 6 对。
6. **日内汇率用 Yahoo 中间价**，与产品实际结算所用的定盘汇率不同。
7. **韩国对个人投资者的做空限制未核实**，双腿口径的不可行结论仅基于费率。
8. **7709 最小变动 0.02 HKD ≈ 5.2 bps**，比这更细的价差结构观测不到。

## License

MIT
