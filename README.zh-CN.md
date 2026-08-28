# entropy-arb

**[English documentation / 英文文档 → README.md](README.md)**

开源双交易所永续合约套利机器人。其中一条腿永远是 **Entropy**（Hyperliquid 上的
`io` builder dex）；另一条腿（对冲腿）三选一：

| `--hedge` | 交易所 | 计价货币 | 吃单费 | 协议 |
|---|---|---|---|---|
| `lighter` | Lighter 主网 | USDC | 0 bps | zkLighter ws（增量订单簿，异步结算） |
| `lighter-rh` | Lighter Robinhood 链 | **USDG** | 0 bps | zkLighter ws |
| `tradexyz` | Hyperliquid trade.xyz dex | USDC | ~1 bps | HL l2Book，IOC 同步结算 |

> **推荐链接** —— 通过以下链接注册即可支持本项目：
> - Entropy — Tier 4 推荐，100% 返佣：<https://entropy.io/?r=yourquantguy>
> - Lighter Robinhood 链：<https://robinhoodchain.lighter.xyz/?referral=QUANT>
> - trade.xyz（Hyperliquid）：<https://app.hyperliquid.xyz/join/QUANTGUY>

当同一品种在一边贵、另一边便宜时，机器人同时在贵的一边卖出、便宜的一边买入
（均为吃单），持有 delta 中性仓位，等溢价回归后反向平仓。所有交易决策使用的
价格都来自**将要实际成交的那个交易所的真实订单簿**——Hyperliquid 的盘口来自
官方 websocket（`wss://api.hyperliquid.xyz/ws`），Lighter 的盘口来自 Lighter
官方 websocket。

机器人运行期间（即使没有密钥、没有开策略）会自动把两边盘口记录成**分钟级
CSV 数据**，配套的分析工具可以直接把这些数据变成策略所需的三个核心参数。

## 信号逻辑

整个信号就是 `config.yaml` 里三个数字，由你根据采集的数据自己设定：

```
premium_bps =（Entropy 价格 / 对冲腿价格 − 1）× 10 000

                          ┌──────────────  卖出 Entropy + 买入对冲腿
midline + upper  ───────────────────────────────────────────────────
                                       ▲
midline          ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ┼ ─ ─   溢价的长期中枢
                                       ▼
midline − lower  ───────────────────────────────────────────────────
                          └──────────────  买入 Entropy + 卖出对冲腿
```

- `midline_bps` —— 溢价的常态水平。跨所溢价几乎从不以零为中心（预言机不同、
  计价货币不同、新上市溢价等），零中心的带只会朝一个方向开仓、打满仓位上限、
  永远无法平仓。请实际测量溢价所在的位置，然后填入。
- `upper_bps` / `lower_bps` —— 中枢上下两侧的入场带宽。

两个方向的门槛都作用于**可实际成交的价格**（Entropy 买一 对 对冲腿卖一，
反之亦然），并且是**扣除双边吃单手续费之后的净门槛**——引擎会在阈值之上
另行叠加手续费。因此一次完整往返扣费后**净赚 ≥ upper + lower bps**，这是
结构上保证的。

有一点必须理解：当 `midline_bps: 5` 时，买入 Entropy 的门槛是
`lower − midline`，可能为**负数**。这是有意为之——如果 Entropy 长期贵 5 bps，
那么在溢价为 0 时买入它，相对其自身均衡水平就是便宜了 5 bps，这笔交易正是
此前在 `midline + upper` 处卖出的获利平仓。这同时意味着**中枢填错就是亏钱
策略**：若真实溢价中枢是 0 而你填了 5，机器人会整天以公允价买入 Entropy。
先测量、再交易——数据采集器和分析工具就是为此而生。

## 快速开始

```bash
git clone https://github.com/your-quantguy/entropy-arb.git && cd entropy-arb
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt          # 数据采集只需要这些

cp config.example.yaml config.yaml       # 策略配置（阈值、规模、风控）
cp .env.example .env                     # 密钥——交易必填
```

交易哪个市场**不在**配置文件中——每次启动时用命令行参数显式指定：
`--symbol`（两个交易所共同交易的品种）和 `--hedge`（三选一：
`lighter`、`lighter-rh`、`tradexyz`；Entropy 永远是
另一条腿）。

本机器人**没有模拟盘**——要么采集数据（`--record-only`），要么实盘交易。
请用采集的数据和最小的仓位上限来验证策略，而不是模拟成交。

**第一步：先采集数据**（不需要任何密钥）：

```bash
python3 main.py --record-only --symbol SNDK --hedge lighter-rh
```

至少运行几个小时（最好一整天——溢价存在日内规律），数据写入
`logs/minutes.csv`。

**第二步：分析数据、设定阈值：**

```bash
python3 tools/analyze.py
```

它会输出溢价分布、各档带宽的历史触发频率，以及可直接粘贴进
`config.yaml` 的 `thresholds:` 配置块。

**第三步：实盘** —— 填写 `.env`，安装签名 SDK，仓位上限从刚好满足
交易所最小名义的水平开始：

```bash
pip install -r requirements-live.txt
python3 main.py --symbol SNDK --hedge lighter-rh
```

不带 `--record-only` 运行时，只要两边行情就绪且溢价越过带宽，就会立即
发送真实订单。

**仪表盘。** 在终端运行时会显示实时 Rich 仪表盘：两边盘口（含数据龄/点差）、
持仓与上限、账户权益与本次会话盈亏、两个方向的可成交溢价对比完整门槛
（已含手续费与库存加价，● 表示已武装）、数据采集进度、最近成交，以及日志
尾部（完整日志写入 `logging.file`，默认 `logs/engine.log`）。`--record-only`
模式同样可用。加 `--cn` 参数可使仪表盘全部以中文显示。`--no-dashboard`
可切换为纯日志输出（nohup/systemd 等非终端环境会自动退回纯日志），也可
设置 `logging.dashboard: false`。

## 数据采集与分析

采集器在所有模式下自动运行（`recorder.enabled: true`）：每秒采样一次两边
的真实盘口，每分钟写一行：

| 列 | 含义 |
|---|---|
| `minute_ts`, `time_utc` | 分钟起点（epoch 秒 / ISO UTC） |
| `entropy_bid/ask`, `hedge_bid/ask` | 该分钟最后一次有效盘口 |
| `premium_open/high/low/close/mean/std_bps` | Entropy 相对对冲腿的中间价溢价 |
| `sell_edge_mean/max_bps` | 卖出 Entropy 方向的可成交溢价（Entropy 买一 / 对冲腿卖一 − 1） |
| `buy_edge_mean/max_bps` | 买入 Entropy 方向的可成交溢价（对冲腿买一 / Entropy 卖一 − 1） |
| `samples` | 该分钟约 60 秒中两边盘口同时有效的秒数 |

采集的 edge 为费前口径；分析工具在统计触发频率前会先扣除 `--fees-bps`
（请传入**两边吃单费之和**——零费交易所默认 0.0，对冲腿为 `tradexyz` 时
约为 1.0），因此其表格与建议值可直接填入配置。`--hours 24`
可只分析最近数据；溢价中枢会漂移，请定期重新分析并更新 `config.yaml`。

**数据保留。** `recorder.retain_hours`（默认 48）限制文件大小：超期的行由
采集器自己删除，约每小时一次。**必须由采集器来做**——该文件被以追加模式持有，
外部进程裁剪它，要么替换 inode（此后写入的每一行都进了一个没人读得到的文件），
要么在陈旧的偏移量上截断（下次追加会先补一段 `\0` 空洞）。48 小时足以覆盖中枢
所需的 24 小时窗口。`logs/trades.csv` 不做清理：它是成交记录，每笔一行，而且
`not_trading` 要读它的最后一条来区分「引擎停了」和「从未启动」。

超过保留期的窗口会被自动收窄并在 stderr 提示——48 小时的数据配 `72h` 基线，
实际就是 48 小时基线，那就应该说出来。

### 参数保鲜：`tools/monitor.py`

「定期重新测量」是最容易被忽略的一步。`tools/monitor.py` 把它自动化：
用最近的分钟数据重新测量溢价中枢，并用你**当前** `config.yaml` 里的阈值
回放这段数据，一旦参数失效就告警。

```bash
python3 tools/monitor.py                        # 跑一次（配合 cron/systemd）
python3 tools/monitor.py --interval 3600        # 常驻，每小时检查
python3 tools/monitor.py --webhook https://ntfy.sh/harukiCrypto
```

monitor 只**读** `logs/minutes.csv`，写这个文件的是机器人本身
（`--record-only` 或实盘）。如果想一条命令跑起来，用
`--record SYMBOL:HEDGE` 让 monitor 顺带把采集器作为子进程拉起：

```bash
python3 tools/monitor.py --interval 3600 --record SNDK:lighter-rh \
        --webhook https://ntfy.sh/harukiCrypto
```

这个参数必须配合 `--interval`：一次性运行或 cron 每次都会新起一个采集器，
两个进程往同一个 CSV 追加会产生重复的分钟行。子进程输出写到
`logs/recorder.log`，pid 写到 `logs/recorder.pid`，并随 monitor 一起停止
（SIGINT 或 SIGTERM）。如果已经有采集器在跑——pid 文件里的进程还活着，或
CSV 在 `--max-age-min` 内被写过——monitor 就不会再起第二个写入者。子进程
退出会被自动重启；连续 `3` 次启动失败后停止重试并告警，因为起不来的采集器
是配置问题，重试解决不了。

`--webhook` 会识别 ntfy.sh 的 topic URL，按 ntfy 原生格式发送标题、优先级
（WARN=high、CRIT=urgent）和标签；其它 URL 仍 POST `{"text": ...}`，给
Slack / Discord / 飞书用。ntfy.sh 的公开 topic 没有鉴权——知道名字的人都能
订阅或推送；需要的话用 token（`NTFY_TOKEN`）锁上。报告超过 4 KB 会被截断
（ntfy 默认上限）。

退出码 0 正常 / 1 警告 / 2 严重，可直接被 cron 判断。每条规则带独立冷却，
持续存在的问题不会每次都轰炸；级别从警告升为严重时会立即再次通知。
CRIT 使用单独的、更短的冷却（`--crit-cooldown-sec`，默认 30 分钟）——引擎停了
就该反复提醒，而带宽不合适可以等满 `--cooldown-sec`（6 小时）。另外，某条规则
消失后要等它自己的冷却期满才会被真正遗忘，因此在阈值附近来回抖动的条件不会
每次重现都告警一次。

| 规则 | 触发条件 | 级别 |
|---|---|---|
| `midline_drift` | 24h 实测中位数与配置相差 ≥ 2 / 4 bps，**且**配置值落在 bootstrap 区间之外 | WARN / CRIT |
| `one_sided` | 用你的阈值在 24h 上回放，一个方向触发数 ≥ 另一方向的 5 倍，或某方向从不触发 | WARN / CRIT |
| `no_signal` | 两个方向都几乎不再触发（相对当前波动，带宽过宽） | WARN |
| `overfiring` | 某方向在超过 50% 的分钟触发（带宽过窄，易吃逆向选择） | WARN |
| `not_trading` | band 被反复穿越却没有任何成交，且此前有过成交记录 | CRIT |
| `data_stale` | 最新一行数据超过 10 分钟未更新——采集器或行情已断 | CRIT |
| `data_gaps` / `data_quality` | 窗口内缺失分钟 > 20%，或每分钟平均采样 < 45/60 | WARN |
| `volatility_shift` | 近期溢价标准差低于基线 0.5 倍或高于 2 倍 | WARN |
| `fill_quality` / `trade_skew` | 存在 `logs/trades.csv` 时：实际收益 < 预期的 60%，或实际成交严重单边 | WARN |

其中最值得盯的是 `one_sided`。中枢只是略微偏离时，仓位只会缓慢漂移；
而一旦某个方向彻底打不开，仓位就只能单向堆积直到打满 `max_position_usd`，
本该赚钱的那次溢价往返永远不会发生。这条规则能在持仓上限被打满之前，
直接从采集数据里把它看出来。

每条告警都会告诉你**该改什么**，而不只是哪里不对。每条都带一行 `fix:`，
直接给出要改的配置项和目标数值——数值由同一段数据算出，且引用的是**你当前
配置里的值**（例如 `sizing.take_fraction 0.5 -> 0.25`）：

```
[CRIT] midline_drift: midline drifted +5.12 bps
        measured median +5.12 vs config +0.00 (configured midline is TOO LOW …)
        fix: set thresholds.midline_bps: 0 -> 5.1 — with your current band that
             moves the hurdles to SELL >= +12.10 / BUY >= +1.90 bps
```

只要信号层规则被触发，报告末尾还会给出一段可直接粘贴的配置，以及支撑它的
证据——同一段数据在新参数下本该是什么表现：

```
suggested config.yaml / 建议改为:
  thresholds:
    midline_bps:  5.1     # was 0
    upper_bps:    7       # unchanged
    lower_bps:    7       # unchanged
  -> this window would have fired SELL 125 / BUY 152 minutes (now SELL 1383 / BUY 0)
```

如果同时还报了数据质量类告警，这段建议会被**主动隐藏**：一段满是缺口或采样
不足的数据不配用来调参，此时报告会直接说明原因，而不是给出基于坏数据算出的
数字。

### 这些数字有多可信

报告里各项的可信度并不一样，工具本身就是围绕这一点设计的：

- **两个窗口，两种时间尺度。** 中枢和 `one_sided` 判定用 `--midline-hours`
  （默认 24 小时）；带宽拟合、数据健康、成交质量用 `--hours`（默认 6 小时）。
  这不是可有可无的区分：拿一份**已知正确**的配置在滚动窗口上回放，
  `one_sided` 在约 65% 的 6 小时窗口上误报，而在 24 小时窗口上一次都不报。
  几个小时的数据分不清「中枢配错了」和「现在正好处在日内的某一段」。
- **中枢带置信区间。** 采用移动分块 bootstrap（块长约 √n，以保留自相关——
  独立同分布假设下的标准误会严重低估不确定性）给出 95% 区间，打印在
  `midline` 那一行。只有当配置值**既**偏离足够大（`--drift-warn`）**又**落在
  区间之外时，`midline_drift` 才会报警。分辨不出来的窗口不报警。
- **窗口太短会明说。** 数据不足 `--min-struct-hours`（12 小时）时，
  `one_sided` 结论标记为 `PROVISIONAL` 并降级为 WARN，较弱的失衡比检查则
  完全不报。
- **验证是样本外的。** `upper`/`lower` 本身**就是**所引用窗口的 p90，样本内
  触发率必然约 10%，什么也证明不了。建议块改为用长窗口的前一半拟合、在
  未见过的后一半上统计触发——并且在连这一步都无法泛化时直接说明。
- **手续费不需要你记。** 门槛回放是扣费口径，
  `entropy.taker_fee_bps + hedge.taker_fee_bps` 直接从配置读取，`config`
  那一行会标明费用来源。用 tradexyz 对冲却忘了扣那约 1 bp，会改变所有触发
  计数——而 `one_sided`、`no_signal` 全都是从触发计数读出来的。仍可用
  `--fees-bps` 覆盖。
- **触发次数是上界。** 引擎真正的门槛是 `midline ± band` **再加**库存阶梯
  （`_inv_add_bps`）：持仓超过上限的 `floor_frac` 后继续同向加仓，最多要多付
  `inventory.scale_bps`。只回放盘口无法复现这一项——那需要持仓历史。所以引擎
  的实际触发不会多于报告里的数字，且仓位一旦堆积就会更少；阶梯启用时报告会
  在该行明确标注。

以下几处按构造就偏乐观：采集的 edge 是盘口顶档，真实成交要走深度，只会更差；
只要一分钟内任一瞬间 edge 达标，该分钟就计为「触发」，因此
`execution.premium_persist_sec` 与 `cooldown_sec` 只会让引擎触发得更少；
资金费根本没有建模。请把 `midline` 当作可信输出，把 `upper`/`lower` 当作起点
并对照触发频率表自行调整，并且记住真正给风险兜底的是持仓上限。

**它不替代 `tools/analyze.py`，而是指向它。** 带宽建议给的是 p90，但 p90 只是
曲线上的一个点——**带宽本身就是「触发频率」与「每次往返收益」之间的取舍**，
而只有 analyze.py 会把这条曲线列成表。所以告警里会直接打印查看该表的完整命令，
并且把 `--fees-bps` 按你的配置填好（analyze.py 该参数默认为 0 且不读取配置，
monitor 替你写上，免得这个坑一直开着）。两者各自实现同一套统计，
`tests/test_analyze_agreement.py` 会把 analyze.py 当黑盒运行并断言其输出与
monitor 一致，确保二者不会漂移。

上表所有阈值都可以用命令行参数调整（`--drift-warn`、`--skew-ratio`、
`--max-age-min` 等）；加 `--json` 可输出同样内容的机器可读格式，其中每条告警
带 `action` 字段，`measured` 旁边还多一个 `would_fire`（改后触发数）。

## 配置说明

策略在 `config.yaml`（严格校验——未知键名直接报错），密钥在 `.env`。
交易市场由命令行指定（`--symbol`、`--hedge`）。完整的双语注释参考：
[config.example.yaml](config.example.yaml)。核心项：

| 键 | 含义 | 默认值 |
|---|---|---|
| `thresholds.midline_bps` | 溢价中枢（必须实测！） | — |
| `thresholds.upper_bps` / `lower_bps` | 入场带宽（> 0） | — |
| `entropy.dex` | Entropy 在 Hyperliquid 上的 dex 名 | `io` |
| `*.taker_fee_bps` | 各所吃单费 | 0.0（tradexyz 对冲腿：1.0） |
| `*.max_position_usd` | 各所持仓上限 | 1000 |
| `*.max_orders_per_min` | 各所每分钟下单预算（滑动 60 秒） | 120；Lighter 对冲腿 30 |
| `sizing.take_fraction` | 吃掉可套利深度的比例 | 0.5 |
| `sizing.max_order_notional_usd` | 单笔名义上限 | 500 |
| `inventory.scale_bps` / `floor_frac` | 库存阶梯（仓位超过上限的 `floor_frac` 后额外加价） | 10 / 0.5 |
| `execution.premium_persist_sec` | 信号需持续多久才触发 | 0.3 |
| `execution.*` | 滑点保护、超时、对账周期等 | 见配置文件 |
| `recorder.*` | 分钟数据采集器；`retain_hours` 限制文件大小（0 = 永久保留） | 开启，`logs/minutes.csv`，48 小时 |
| `logging.dashboard` / `logging.file` | 终端仪表盘；开启时日志写入文件 | 开启，`logs/engine.log` |

## 密钥配置（`.env`，仅实盘需要）

- **Entropy / tradexyz（Hyperliquid）** —— 在
  <https://app.hyperliquid.xyz/API> 创建 API（agent）钱包。`HL_PRIVATE_KEY`
  填 **agent 钱包私钥**，`HL_ACCOUNT_ADDRESS` 填主账户地址。当
  `--hedge tradexyz` 时两条腿默认共用该账户（内部自动共享 nonce 序列）；
  如需分开，设置 `HL_PRIVATE_KEY_XYZ` / `HL_ACCOUNT_ADDRESS_XYZ`。注意给
  所交易的各 dex 分别充入保证金。
- **Lighter** —— `LIGHTER_ACCOUNT_INDEX`、`LIGHTER_API_KEY_INDEX`、
  `LIGHTER_API_PRIVATE_KEY`，必须注册在与启动参数 `--hedge` **相同的部署**上
  （主网与 Robinhood 链是两套独立的账户和密钥——参见
  [lighter-python](https://github.com/elliottech/lighter-python)）。

## 执行机制

- 两条腿**同时发出吃单**：Lighter 用带均价保护的市价单，在鉴权 websocket
  上异步确认成交；Hyperliquid 用 IOC 限价单同步结算（结果未知时轮询
  orderStatus 兜底）。
- **持续性闸门**（`premium_persist_sec`）：信号先"武装"，持续存在才触发，
  过滤单 tick 的假信号。
- **库存阶梯**：仓位超过上限的 `floor_frac` 后，同方向加仓需要线性递增的
  额外溢价，满仓时最高加 `scale_bps`。
- **净敞口对冲**：两腿成交不对等时立即用 reduce-only 单（带滑点保护）
  削减敞口，并每 `reconcile_sec` 与链上仓位对账。
- **故障隔离**：被限频的交易所短暂暂停；交易所不可达（如例行维护）时暂停
  交易并每 `venue_probe_sec` 探测直至恢复；连续 `max_consecutive_errors`
  次执行异常则整体停机。
- **仅实盘**：没有模拟成交模式。`--record-only` 是唯一无风险的运行方式，
  其余都是真金白银。

## 目录结构

```
main.py                  入口（--record-only，默认即实盘）
entropy_arb/config.py    YAML + .env 配置契约与校验
entropy_arb/book.py      订单簿 + 含手续费的套利规模计算
entropy_arb/feeds.py     官方 HL ws + zkLighter ws 行情
entropy_arb/venue_hl.py  Hyperliquid dex 适配器（Entropy、tradexyz）
entropy_arb/venue_lighter.py  zkLighter 适配器（主网、Robinhood 链）
entropy_arb/engine.py    双交易所策略主循环
entropy_arb/dashboard.py Rich 终端仪表盘
entropy_arb/recorder.py  分钟级盘口数据采集
tools/analyze.py         minutes.csv -> 阈值建议
tools/monitor.py         配置失效告警
tests/                   python3 -m pytest tests/
```

## 已知风险

- **中枢填错就是亏钱策略。** 溢价中枢会漂移，请定期重新测量并保持
  `config.yaml` 与市场同步。
- **USDG 基差**（`lighter-rh`）：对冲腿以 USDG 计价，持续溢价中有
  一部分是稳定币本身的基差；midline 吸收其水平，但 USDG 的*变动*是真实盈亏。
- **资金费**：两个交易所、两套独立的资金费率，持仓成本未建模——仓位上限
  请设小一些。
- **薄盘口**：Entropy 深度可能很小；`take_fraction` 与名义上限控制单笔规模，
  但部分成交后对冲腿的滑点是真实存在的。
- **交易时段**：股票类永续（如 SNDK）盘后各所预言机行为不同，建议加宽带宽
  或避开盘后。
- **单腿风险**：一条腿成交后另一条可能失败。机器人会自动对冲并对账，但
  仍需人工关注。

风险自负。本软件直接操作真实资金，本文档不构成任何投资建议。请从最小的
仓位上限开始。

## 开源协议

[MIT](LICENSE)
