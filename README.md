# entropy-arb

**[中文文档 / Chinese documentation → README.zh-CN.md](README.zh-CN.md)**

Open-source two-venue perp arbitrage bot. One leg is always **Entropy**
(the `io` builder dex on Hyperliquid); the other leg — the hedge — is one of:

| `--hedge` | venue | quote | taker fee | protocol |
|---|---|---|---|---|
| `lighter` | Lighter mainnet | USDC | 0 bps | zkLighter ws (diff books, async settle) |
| `lighter-rh` | Lighter Robinhood chain | **USDG** | 0 bps | zkLighter ws |
| `tradexyz` | Hyperliquid trade.xyz dex | USDC | ~1 bps | HL l2Book, sync IOC settle |

> **Referral links** — signing up through these supports this project:
> - Entropy — Tier 4 referral, 100% rebates: <https://entropy.io/?r=yourquantguy>
> - Lighter Robinhood chain: <https://robinhoodchain.lighter.xyz/?referral=QUANT>
> - trade.xyz (Hyperliquid): <https://app.hyperliquid.xyz/join/QUANTGUY>

When the same symbol trades rich on one venue and cheap on the other, the bot
simultaneously sells the rich book and buys the cheap book with taker orders,
carrying a delta-neutral position until the premium reverts and the opposite
crossing unwinds it. Every price it acts on is the **actual order book of the
exchange that will fill the order** — Hyperliquid books come from the official
websocket (`wss://api.hyperliquid.xyz/ws`), Lighter books from Lighter's
official websocket.

While it runs — even with no credentials and no strategy — it records both
books to **1-minute CSV bars**, and the bundled analyzer turns that data into
the three numbers that define the whole strategy.

## The signal

The band is three numbers in `config.yaml`, derived by you from recorded
data:

```
premium_bps = (Entropy price / hedge price − 1) × 10 000

                          ┌──────────────  SELL entropy + BUY hedge
midline + upper  ───────────────────────────────────────────────────
                                       ▲
midline          ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ┼ ─ ─   the premium's usual level
                                       ▼
midline − lower  ───────────────────────────────────────────────────
                          └──────────────  BUY entropy + SELL hedge
```

- `midline_bps` — where the premium normally sits. Cross-venue premiums are
  rarely centered at zero (different oracles, different quote assets, listing
  premia), so a zero-centered band would fire one direction only, cap out and
  never unwind. Measure where the premium actually sits and type it in.
- `upper_bps` / `lower_bps` — the entry bands on each side of the midline.

Both hurdles are applied to **executable** prices (entropy bid vs hedge ask,
and vice versa) and are **net of both venues' taker fees** — the engine adds
fees on top before a slice qualifies. A full round trip therefore nets
**≥ upper + lower bps after fees by construction**.

One consequence worth understanding: with `midline_bps: 5`, the buy-entropy
hurdle is `lower − midline`, which can be **negative**. That is intentional —
if entropy is persistently 5 bps rich, buying it at a 0 bps premium is 5 bps
cheap versus its own equilibrium, and that trade is the profitable unwind of
an earlier sell at `midline + upper`. It also means a **wrong midline loses
money**: if you type `midline_bps: 5` while the true premium sits at 0, the
bot happily buys entropy at fair value all day. Measure first, then trade —
that is what the recorder and analyzer are for.

## Quick start

```bash
git clone https://github.com/your-quantguy/entropy-arb.git && cd entropy-arb
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt          # data collection needs only this

cp config.example.yaml config.yaml       # the strategy (thresholds, sizing, risk)
cp .env.example .env                     # credentials — required to trade
```

The markets are **not** in the config file — you state them explicitly on
every start: `--symbol` (traded on both venues) and `--hedge` (one of
`lighter`, `lighter-rh`, `tradexyz`; Entropy is always the
other leg).

There is **no paper mode** — the bot either collects data (`--record-only`)
or trades live. Validate with recorded data and tiny position caps, not with
simulated fills.

**1. Collect data first** (no credentials needed):

```bash
python3 main.py --record-only --symbol SNDK --hedge lighter-rh
```

Let it run for at least a few hours (a day is better — premiums have
intraday regimes). It writes `logs/minutes.csv`.

**2. Analyze and set your thresholds:**

```bash
python3 tools/analyze.py
```

It prints the premium distribution, how often each candidate band would have
fired, and a ready-to-paste `thresholds:` block for `config.yaml`.

**3. Go live** — fill in `.env`, install the signing SDKs, and start with
the smallest position caps that clear the venue minimums:

```bash
pip install -r requirements-live.txt
python3 main.py --symbol SNDK --hedge lighter-rh
```

Running without `--record-only` sends real orders immediately once both
feeds are fresh and the band is crossed.

**Dashboard.** On a terminal the bot shows a live Rich dashboard: both
books with age/spread, positions and caps, equity and session PnL, the
executable premium of each direction against its full hurdle (fees and
inventory surcharge included, ● = armed), recorder progress, the last
executions, and a tail of the log (the full log goes to `logging.file`,
default `logs/engine.log`). It works in `--record-only` too. Add `--cn` to
display the dashboard in Chinese. Use `--no-dashboard` for plain console
logs (nohup/systemd — off-terminal runs fall back automatically), or set
`logging.dashboard: false`.

## Data collection & analysis

The recorder runs automatically in every mode (`recorder.enabled: true`).
Once per second it samples both live books; once per minute it writes a row:

| column | meaning |
|---|---|
| `minute_ts`, `time_utc` | minute start (epoch seconds, ISO UTC) |
| `entropy_bid/ask`, `hedge_bid/ask` | last fresh top-of-book of the minute |
| `premium_open/high/low/close/mean/std_bps` | mid-to-mid premium of Entropy over the hedge |
| `sell_edge_mean/max_bps` | executable premium for SELL entropy (entropy bid / hedge ask − 1) |
| `buy_edge_mean/max_bps` | executable premium for BUY entropy (hedge bid / entropy ask − 1) |
| `samples` | how many of the ~60 seconds both books were fresh |

Recorded edges are pre-fee; the analyzer subtracts `--fees-bps` (pass the
**sum** of both venues' taker fees — default 0.0 for the zero-fee venues,
~1.0 with a `tradexyz` hedge) before counting firings, so its table and
suggestions translate directly into config values. `--hours 24` restricts to
recent data; premiums drift, so re-run it regularly and update
`config.yaml`.

**Retention.** `recorder.retain_hours` (default 48) bounds the file: rows
older than that are dropped by the recorder itself, roughly once an hour. It
has to be the recorder that does it — the file is held open in append mode, so
an outside pruner either replaces the inode (and every later row is written to
a file nothing can read) or truncates under a stale offset (and the next append
leaves a hole of NULs). 48 h covers the 24 h the midline is measured over with
room to spare. `logs/trades.csv` is never pruned: it is the execution record,
one row per fill, and `not_trading` reads its last entry to tell an engine that
has stopped from one that never started.

Windows wider than the retention are clamped, with a note on stderr — a `72h`
baseline against a 48 h file is a 48 h baseline, and should say so.

### Staying current: `tools/monitor.py`

Re-measuring by hand is the step everyone skips. `tools/monitor.py` does it
on a schedule: it re-derives the premium from recent minute data, replays
your **current** `config.yaml` thresholds against that data, and alerts when
something has moved.

```bash
python3 tools/monitor.py                        # one shot (cron/systemd)
python3 tools/monitor.py --interval 3600        # keep running, hourly
python3 tools/monitor.py --webhook https://ntfy.sh/harukiCrypto
```

monitor **reads** `logs/minutes.csv`; it is the bot (`--record-only` or live)
that writes it. For the single-command case, `--record SYMBOL:HEDGE` also runs
the recorder as a child process:

```bash
python3 tools/monitor.py --interval 3600 --record SNDK:lighter-rh \
        --webhook https://ntfy.sh/harukiCrypto
```

That requires `--interval`: a one-shot or cron run would spawn a new recorder
every tick, and two processes appending to one CSV duplicate minute rows.
The child's output goes to `logs/recorder.log`, its pid to
`logs/recorder.pid`, and it is stopped with the monitor (SIGINT or SIGTERM).
If a recorder is already running — its pid file is live, or the CSV was
written in the last `--max-age-min` — monitor leaves the recording alone
rather than starting a second writer. A child that exits is restarted, and
after `3` failed starts monitor stops retrying and says so, since a recorder
that cannot start is a configuration problem.

`--webhook` auto-detects ntfy.sh topic URLs and publishes with a title,
priority (WARN=high, CRIT=urgent) and tags; other URLs still POST
`{"text": ...}` for Slack / Discord / 飞书. A public ntfy.sh topic is
unauthenticated — anyone who knows the name can subscribe or publish; lock
it with a token (`NTFY_TOKEN`) if that matters. The report is truncated at
4 KB, ntfy's default message cap.

It exits 0 clean / 1 warnings / 2 critical, so cron can gate on it. Alerts
carry a per-rule cooldown so a standing condition does not notify every tick,
and escalate immediately when a warning becomes critical. CRIT repeats on its
own, shorter timer (`--crit-cooldown-sec`, default 30 min) — a stopped engine
should keep saying so, while a band that no longer fits can wait out
`--cooldown-sec` (6 h). A rule that clears is only forgotten once its cooldown
has passed with the condition absent, so a value flapping across a threshold
stays quiet instead of paging on every reappearance.

| rule | fires when | severity |
|---|---|---|
| `midline_drift` | measured median (24 h) differs by ≥ 2 / 4 bps **and** the configured value is outside the bootstrap interval | WARN / CRIT |
| `one_sided` | replaying your thresholds over 24 h, one direction fires ≥ 5× the other — or never | WARN / CRIT |
| `no_signal` | neither direction reaches the band any more (band too wide for the regime) | WARN |
| `overfiring` | one direction fires in > 50% of minutes (band too tight — adverse selection) | WARN |
| `not_trading` | the band was crossed repeatedly yet nothing executed, and the bot has traded before | CRIT |
| `data_stale` | newest minute row older than 10 min — recorder or feeds are down | CRIT |
| `data_gaps` / `data_quality` | > 20% of minutes missing, or < 45 of 60 samples/min | WARN |
| `volatility_shift` | recent premium std is < 0.5× or > 2× the long baseline | WARN |
| `fill_quality` / `trade_skew` | with `logs/trades.csv`: realized edge < 60% of expected, or executions heavily one-sided | WARN |

`one_sided` is the one to watch. A midline that is merely a little wrong
still drifts slowly; a midline that kills one direction outright means
inventory can only accumulate until it hits `max_position_usd` — and the
premium round trip that was supposed to pay for it never happens. The rule
catches that from the recorded data before the position cap does.

Every alert says what to change, not just what is wrong. Each carries a
`fix:` line naming the key and the number to type — computed from the same
window, so `sizing.take_fraction 0.5 -> 0.25` quotes *your* current value:

```
[CRIT] midline_drift: midline drifted +5.12 bps
        measured median +5.12 vs config +0.00 (configured midline is TOO LOW …)
        fix: set thresholds.midline_bps: 0 -> 5.1 — with your current band that
             moves the hurdles to SELL >= +12.10 / BUY >= +1.90 bps
```

When a signal-layer rule fires, the report ends with a ready-to-paste block
and the evidence for it — what the same window would have done under the new
numbers:

```
suggested config.yaml:
  thresholds:
    midline_bps:  5.1     # was 0
    upper_bps:    7       # unchanged
    lower_bps:    7       # unchanged
  -> this window would have fired SELL 125 / BUY 152 minutes (now SELL 1383 / BUY 0)
```

That block is **withheld** whenever a data-quality rule also fired: a window
full of gaps or stale samples is not something to retune against, and the
report says so instead of suggesting numbers derived from it.

### How much to trust the numbers

Not all of the report is equally reliable, and the tool is built around that:

- **Two windows, two timescales.** The midline and the `one_sided` verdict
  are measured on `--midline-hours` (default 24 h); band fit, data health and
  fill quality on `--hours` (default 6 h). This is not cosmetic: replaying a
  *known-correct* config over rolling windows, `one_sided` mis-fires on ~65%
  of 6 h windows and on none of the 24 h ones. A few hours cannot separate a
  wrong centre from ordinary intraday drift.
- **The midline carries a confidence interval.** A moving-block bootstrap
  (blocks of ~√n, so autocorrelation is preserved — the iid standard error
  understates the uncertainty badly) gives a 95% interval, printed on the
  `midline` line. `midline_drift` fires only when the configured value is both
  materially far (`--drift-warn`) *and* outside that interval. A window that
  cannot tell does not alert.
- **Short windows say so.** Below `--min-struct-hours` (12 h) the `one_sided`
  verdict is labelled `PROVISIONAL` and capped at WARN, and the milder skew
  check is not reported at all.
- **Validation is out-of-sample.** `upper`/`lower` *are* the p90 of the window
  they are quoted for, so an in-sample firing count is ~10% by construction
  and proves nothing. The suggestion block instead fits on the first half of
  the long window and reports firings on the unseen second half — and says so
  plainly when even that fails to generalise.
- **Fees are not yours to remember.** The hurdle replay is net-of-fee, and
  `entropy.taker_fee_bps + hedge.taker_fee_bps` is read straight from the
  config — the `config` line names the source. A forgotten ~1 bp on a
  `tradexyz` hedge would move every firing count, which is what `one_sided`
  and `no_signal` are read from. `--fees-bps` still overrides.
- **Firing counts are an upper bound.** The engine's real hurdle is
  `midline ± band` *plus* the inventory ladder (`_inv_add_bps`), which charges
  up to `inventory.scale_bps` more for adding to a position past
  `floor_frac` of its cap. Replaying books cannot reproduce that — it would
  need the position history. So the engine fires no more often than the report
  says, and less once inventory builds; the report labels the line accordingly
  whenever the ladder is on.

What remains optimistic, by construction: recorded edges are top-of-book, so
real fills that walk depth are worse; a minute counts as "firing" if the edge
cleared at any point in it, so `execution.premium_persist_sec` and
`cooldown_sec` can only make the engine fire less; funding is not modelled at
all. Treat `midline` as the trustworthy output, `upper`/`lower` as a starting
point to tune from the firing table, and the position caps as the thing that
actually bounds your risk.

**It does not replace `tools/analyze.py`, it points at it.** A band remedy
quotes the p90, but p90 is one point on a curve — the band *is* the trade-off
between how often you fire and what a round trip earns, and only analyze.py
tabulates that curve. So the remedy prints the exact command to see it, with
`--fees-bps` filled in from your config (analyze.py defaults it to 0 and
cannot read the config, so monitor spells it out rather than leaving the
footgun loaded). The two hold separate implementations of the same
statistics, and `tests/test_analyze_agreement.py` runs analyze.py as a black
box and pins its output to monitor's, so they cannot drift apart.

Every threshold above is a flag (`--drift-warn`, `--skew-ratio`,
`--max-age-min`, …); `--json` emits the same report machine-readably, with
each alert's `action` string and a `would_fire` count beside `measured`.

## Configuration

Strategy lives in `config.yaml` (validated — unknown keys are startup
errors), credentials in `.env`, and the markets on the command line
(`--symbol`, `--hedge`). Full commented reference:
[config.example.yaml](config.example.yaml). The essentials:

| key | meaning | default |
|---|---|---|
| `thresholds.midline_bps` | premium center (measure it!) | — |
| `thresholds.upper_bps` / `lower_bps` | entry bands (> 0) | — |
| `entropy.dex` | Entropy's dex name on Hyperliquid | `io` |
| `*.taker_fee_bps` | per-venue taker fee | 0.0 (tradexyz hedge: 1.0) |
| `*.max_position_usd` | per-venue position cap | 1000 |
| `*.max_orders_per_min` | per-venue send budget (sliding 60 s) | 120; lighter hedges 30 |
| `sizing.take_fraction` | fraction of crossable depth taken | 0.5 |
| `sizing.max_order_notional_usd` | per-slice cap | 500 |
| `inventory.scale_bps` / `floor_frac` | inventory ladder (extra bps past `floor_frac` of the cap) | 10 / 0.5 |
| `execution.premium_persist_sec` | edge must persist before firing | 0.3 |
| `execution.*` | slippage bounds, timeouts, reconcile cadence… | see file |
| `recorder.*` | minute-data recorder; `retain_hours` bounds the file (0 = keep everything) | on, `logs/minutes.csv`, 48 h |
| `logging.dashboard` / `logging.file` | Rich dashboard on a tty; log file while it runs | on, `logs/engine.log` |

## Credentials (`.env`, live only)

- **Entropy / tradexyz (Hyperliquid)** — create an API ("agent") wallet at
  <https://app.hyperliquid.xyz/API>. `HL_PRIVATE_KEY` is the **agent** key,
  `HL_ACCOUNT_ADDRESS` your main account address. With `--hedge tradexyz`
  both legs share this account by default (one nonce sequence is handled
  internally); set `HL_PRIVATE_KEY_XYZ` / `HL_ACCOUNT_ADDRESS_XYZ`
  to split them. Fund the dex-specific clearinghouses you trade.
- **Lighter** — `LIGHTER_ACCOUNT_INDEX`, `LIGHTER_API_KEY_INDEX`,
  `LIGHTER_API_PRIVATE_KEY`, registered on the **same deployment** as your
  `--hedge` flag (mainnet and the Robinhood chain are separate accounts and
  keys — see [lighter-python](https://github.com/elliottech/lighter-python)).

## How execution works

- Both legs are **taker** orders sent concurrently: Lighter market orders
  with average-price protection settling on the authenticated account
  websocket; Hyperliquid IOC limits settling synchronously (with
  orderStatus polling for unknown outcomes).
- A **persistence gate** (`premium_persist_sec`) arms each direction and only
  fires if the edge survives — one-tick phantoms are filtered.
- **Inventory ladder**: past `floor_frac` of a venue's cap, adding to the
  position requires linearly more edge, up to `scale_bps` extra at the cap.
- **Net-delta hedge**: if legs fill unevenly, the imbalance is immediately
  reduced (reduce-only, price-protected), and positions are reconciled
  against the chain every `reconcile_sec`.
- **Failure containment**: a rate-limited venue pauses briefly; an
  unreachable venue (e.g. exchange maintenance) pauses trading and is probed
  every `venue_probe_sec` until it recovers; `max_consecutive_errors`
  execution pathologies halt the engine entirely.
- **Live-only**: there is no simulated-fill mode. `--record-only` is the
  risk-free way to run it; anything else trades real money.

## Layout

```
main.py                  entry point (--record-only, or live by default)
entropy_arb/config.py    YAML + .env contract, validation
entropy_arb/book.py      order books + fee-aware crossing/sizing math
entropy_arb/feeds.py     official HL ws + zkLighter ws book feeds
entropy_arb/venue_hl.py  Hyperliquid dex adapter (Entropy, tradexyz)
entropy_arb/venue_lighter.py  zkLighter adapter (mainnet, Robinhood chain)
entropy_arb/engine.py    the two-venue strategy loop
entropy_arb/dashboard.py Rich terminal dashboard
entropy_arb/recorder.py  1-minute orderbook bars
tools/analyze.py         minutes.csv -> suggested thresholds
tools/monitor.py         alerts when config.yaml has gone stale
tests/                   python3 -m pytest tests/
```

## Known risks

- **A wrong midline is a losing strategy.** The premium center drifts;
  re-measure regularly and keep `config.yaml` current.
- **USDG basis** (`lighter-rh`): the hedge quotes in USDG. Part of any
  persistent premium is the stablecoin itself; your midline absorbs the
  level, but a USDG *move* is real PnL.
- **Funding**: two venues, two independent funding rates; carry is not
  modeled. Position caps bound it — keep them modest.
- **Thin books**: Entropy depth can be tiny; `take_fraction` and notional
  caps keep clips small, but slippage on the hedge leg after a partial fill
  is real.
- **Market hours**: for equity perps (e.g. SNDK), off-hours oracle regimes
  differ per venue; consider wider bands or not trading them.
- **One-leg risk**: a leg can fail after the other filled. The bot hedges
  and reconciles automatically, but you should still watch it.

Use at your own risk. This is trading software operating with real money;
nothing here is investment advice. Start with tiny position caps.

## License

[MIT](LICENSE)
