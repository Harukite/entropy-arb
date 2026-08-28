#!/usr/bin/env python3
"""Watch recorded minute data and alert when config.yaml has gone stale.

The premium centre drifts. A midline that was right last week silently turns
the strategy one-sided: it keeps firing the easy direction, never unwinds, and
piles into its position caps. This script re-measures the premium on a
schedule, replays your CURRENT thresholds against the recorded data, and
raises an alert when something has moved.

定期重新测量溢价中枢，并用你 config.yaml 里当前的阈值回放采集数据，
在参数失效、行情断流或成交质量恶化时告警。

Usage:
    python3 tools/monitor.py                          # one shot (cron/systemd)
    python3 tools/monitor.py --interval 3600           # keep running, hourly
    python3 tools/monitor.py --webhook https://ntfy.sh/<topic>  # ntfy (auto-detected)
    python3 tools/monitor.py --webhook https://hooks.slack.com/...  # Slack/飞书 {"text"}
    python3 tools/monitor.py --exec 'notify-send "$ARB_TITLE"'
    python3 tools/monitor.py --json                    # machine-readable
    python3 tools/monitor.py --interval 3600 --record SNDK:lighter-rh
                                       # also run the recorder as a child

Exit code: 0 = clean, 1 = warnings, 2 = critical (usable as a cron gate).
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import random
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)


INFO, WARN, CRIT = "INFO", "WARN", "CRIT"
_RANK = {INFO: 0, WARN: 1, CRIT: 2}
_EXIT = {INFO: 0, WARN: 1, CRIT: 2}


# --------------------------------------------------------------------- model

@dataclass
class Thresholds:
    midline_bps: float
    upper_bps: float
    lower_bps: float

    @property
    def sell_hurdle(self) -> float:
        """Net hurdle for SELL entropy / BUY hedge (engine._eff_threshold)."""
        return self.midline_bps + self.upper_bps

    @property
    def buy_hurdle(self) -> float:
        """Net hurdle for BUY entropy / SELL hedge. May be negative by design:
        if entropy is persistently rich, buying it at par is already cheap."""
        return self.lower_bps - self.midline_bps


def pctl(sorted_vals: List[float], q: float) -> float:
    """Linear-interpolated percentile of a pre-sorted list, q in [0, 100]."""
    if not sorted_vals:
        return float("nan")
    k = (len(sorted_vals) - 1) * q / 100.0
    lo, hi = math.floor(k), math.ceil(k)
    if lo == hi:
        return sorted_vals[int(k)]
    return sorted_vals[lo] * (hi - k) + sorted_vals[hi] * (k - lo)


def block_bootstrap_ci(values: List[float], *, iters: int = 400,
                       alpha: float = 0.05, seed: int = 20240607):
    """(lo, hi) confidence interval for the median of an autocorrelated
    series, by moving-block bootstrap.

    Minute premiums are strongly autocorrelated, so the iid standard error
    understates the uncertainty badly. Blocks of ~sqrt(n) preserve the local
    dependence. The seed is fixed: a monitor whose alerts flip between runs on
    the same data is worse than no monitor.
    """
    n = len(values)
    if n < 30:
        return float("nan"), float("nan")
    block = max(5, min(int(math.sqrt(n)), n // 4))
    rng = random.Random(seed)
    n_blocks = math.ceil(n / block)
    meds = []
    for _ in range(iters):
        sample: List[float] = []
        for _ in range(n_blocks):
            i = rng.randrange(0, n - block + 1)
            sample.extend(values[i:i + block])
        sample.sort()
        meds.append(pctl(sample, 50))
    meds.sort()
    return pctl(meds, 100 * alpha / 2), pctl(meds, 100 * (1 - alpha / 2))


def load_rows(path: str, hours: float, min_samples: int,
              now: Optional[float] = None) -> List[dict]:
    """Minute rows from the recorder CSV, oldest first."""
    now = time.time() if now is None else now
    cutoff = now - hours * 3600 if hours > 0 else 0.0
    rows = []
    with open(path, newline="") as fh:
        for r in csv.DictReader(fh):
            try:
                ts = float(r["minute_ts"])
                if ts < cutoff or int(r["samples"]) < min_samples:
                    continue
                rows.append({
                    "ts": ts,
                    "prem": float(r["premium_close_bps"]),
                    "prem_mean": float(r["premium_mean_bps"]),
                    "std": float(r["premium_std_bps"]),
                    "sell_max": float(r["sell_edge_max_bps"]),
                    "buy_max": float(r["buy_edge_max_bps"]),
                    "samples": int(r["samples"]),
                })
            except (KeyError, ValueError):
                continue
    rows.sort(key=lambda r: r["ts"])
    return rows


@dataclass
class Stats:
    """Aggregates of one window of minute rows."""
    n: int = 0
    span_h: float = 0.0
    first_ts: float = 0.0
    last_ts: float = 0.0
    median: float = float("nan")
    mean: float = float("nan")
    std: float = float("nan")
    p5: float = float("nan")
    p95: float = float("nan")
    mean_samples: float = 0.0
    missing_frac: float = 0.0
    prem: List[float] = field(default_factory=list)      # in time order
    sell_max: List[float] = field(default_factory=list)
    buy_max: List[float] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.n > 0

    def median_ci(self):
        return block_bootstrap_ci(self.prem)


def summarize(rows: List[dict]) -> Stats:
    s = Stats()
    if not rows:
        return s
    prem = sorted(r["prem"] for r in rows)
    s.n = len(rows)
    s.first_ts, s.last_ts = rows[0]["ts"], rows[-1]["ts"]
    s.span_h = (s.last_ts - s.first_ts) / 3600.0 + 1 / 60.0
    s.mean = sum(prem) / s.n
    s.std = math.sqrt(max(sum(x * x for x in prem) / s.n - s.mean ** 2, 0.0))
    s.median, s.p5, s.p95 = pctl(prem, 50), pctl(prem, 5), pctl(prem, 95)
    s.mean_samples = sum(r["samples"] for r in rows) / s.n
    expected = round((s.last_ts - s.first_ts) / 60.0) + 1
    s.missing_frac = max(expected - s.n, 0) / expected if expected > 0 else 0.0
    s.prem = [r["prem"] for r in rows]
    s.sell_max = [r["sell_max"] for r in rows]
    s.buy_max = [r["buy_max"] for r in rows]
    return s


def firings(st: Stats, thr: Thresholds, fees_bps: float) -> Tuple[int, int]:
    """Minutes each direction would have crossed its hurdle.

    An UPPER BOUND on real executions: the replay cannot charge the engine's
    inventory ladder, which needs position history the CSV does not carry.
    """
    sell = sum(1 for x in st.sell_max if x >= thr.sell_hurdle + fees_bps)
    buy = sum(1 for x in st.buy_max if x >= thr.buy_hurdle + fees_bps)
    return sell, buy


def measure_midline(st: Stats) -> float:
    return round(st.median, 1) or 0.0


def rooms(st: Stats, fees_bps: float, midline: float):
    """Executable room beyond the midline each minute, net of fees — the
    quantity both the analyzer's frequency table and the band suggestion are
    computed from."""
    return ([x - midline - fees_bps for x in st.sell_max],
            [x + midline - fees_bps for x in st.buy_max])


def suggest(st: Stats, fees_bps: float,
            midline: Optional[float] = None) -> Thresholds:
    """Thresholds from recorded data.

    `midline` is passed in when it was measured on a longer window: the centre
    is a structural number, the band tracks the current regime.
    """
    midline = measure_midline(st) if midline is None else midline
    sell_room, buy_room = rooms(st, fees_bps, midline)

    def band(room: List[float]) -> float:
        p90 = pctl(sorted(room), 90)
        return 1.0 if math.isnan(p90) else max(round(p90 * 2) / 2, 1.0)

    return Thresholds(midline_bps=midline, upper_bps=band(sell_room),
                      lower_bps=band(buy_room))


# Bands the analyzer tabulates, and the horizon below which a midline measured
# from one window does not survive into the next (measured: one_sided
# mis-fires on ~65% of 6h windows against a known-good config, 0% at 24h).
CANDIDATE_BANDS = [1.0, 1.5, 2.0, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0, 15.0, 20.0]
MIDLINE_MIN_HOURS = 24.0



@dataclass
class Windows:
    """Three windows, because the parameters live on different timescales.

    long     the midline and whether round trips can complete at all —
             structural facts that a few hours cannot separate from intraday
             drift (measured: a 6 h window mis-fires one_sided on a KNOWN-good
             config two thirds of the time; 24 h does not).
    recent   band fit, data health, fill quality — these must react to the
             current regime, so a short window is the point.
    baseline the long volatility reference `recent` is compared against.
    """
    recent: Stats
    long: Stats
    baseline: Optional[Stats] = None


@dataclass
class Alert:
    rule: str
    severity: str
    title: str
    detail: str
    action: str = ""          # the concrete change to make


@dataclass
class Params:
    """config.yaml knobs an alert may need to name in its remedy."""
    take_fraction: float = 0.5
    max_order_notional: float = 500.0
    leg_slippage_bps: float = 50.0
    staleness_sec: float = 10.0
    floor_frac: float = 0.5
    scale_bps: float = 10.0


# --------------------------------------------------------------------- rules

def evaluate(w: Windows, thr: Thresholds, sug: Thresholds, params: Params,
             trades: Optional[dict], opt) -> List[Alert]:
    """All alert rules. Pure: no IO, no clock — everything comes from args.

    `sug` is the same window re-measured, so every remedy can name the number
    to type rather than telling the reader to go and measure again.
    """
    recent, baseline = w.recent, w.baseline
    # structural rules read the long window; anything regime-sensitive reads
    # `recent`. Falling back to `recent` keeps a short run usable, but the
    # long window is what makes midline/one_sided trustworthy.
    struct = w.long if w.long.ok and w.long.n >= opt.min_window_rows else recent
    # a structural claim needs a structurally long window. Below the bar the
    # measured skew is mostly intraday drift, so "never fires" is reported as
    # provisional and the milder ratio check is not reported at all.
    provisional = struct.span_h < opt.min_struct_hours
    prov_note = (f" — PROVISIONAL: only {struct.span_h:.1f}h of data, below "
                 f"the {opt.min_struct_hours:g}h needed to tell a wrong "
                 f"centre from intraday drift / 数据不足，结论暂定"
                 if provisional else "")

    out: List[Alert] = []

    def band_fix(zh: str) -> str:
        # the direction comes from the data (p90 of this window), never from
        # the rule name — saying "widen" while the number drops reads as a bug.
        # p90 is one point on a curve: the band IS the trade-off between how
        # often you fire and what a round trip earns, and only analyze.py
        # draws that curve — so point at it rather than presenting one number
        # as the answer. --fees-bps is spelled out because analyze.py defaults
        # it to 0 and cannot see the config: monitor knows both venues' taker
        # fees, so it fills them in rather than leaving the footgun loaded.
        return (f"re-fit the band to this window: upper_bps {thr.upper_bps:g} "
                f"-> {sug.upper_bps:g}, lower_bps {thr.lower_bps:g} -> "
                f"{sug.lower_bps:g} (p90); see the frequency/edge trade-off "
                f"with: python3 tools/analyze.py --csv {opt.csv} --hours "
                f"{opt.hours:g} --fees-bps {opt.fees_bps:g} / {zh}")

    # --- 5. data stale: the recorder or a feed died. Checked first: every
    # other rule reads numbers that are only meaningful if data is flowing.
    age_min = (opt.now - recent.last_ts) / 60.0 if recent.ok else float("inf")
    if not recent.ok:
        out.append(Alert(
            "data_stale", CRIT, "no usable minute data",
            f"no rows in the last {opt.hours:g}h of {opt.csv} — file missing "
            f"or the bot is not running (even --record-only writes it) / "
            f"无可用数据",
            "no parameter fixes this — start the bot and check both feeds in "
            "logs/engine.log; the recorder writes a row only when BOTH books "
            "are fresh / 先启动采集，再检查两路行情"))
        return out
    if age_min > opt.max_age_min:
        out.append(Alert(
            "data_stale", CRIT, "minute data has stopped",
            f"newest row is {age_min:.0f} min old (limit {opt.max_age_min:g}) "
            f"— recorder or feeds are down / 采集已停止",
            "no parameter fixes this — restart the bot and check both ws "
            "connections in logs/engine.log; every number below is from stale "
            "data / 先恢复采集，下面的数字都已过期"))

    # --- 6. sampling quality: a flapping ws makes every other number a lie.
    if recent.missing_frac > opt.gap_frac:
        out.append(Alert(
            "data_gaps", WARN, "gaps in recorded minutes",
            f"{recent.missing_frac * 100:.0f}% of minutes missing in the "
            f"window ({recent.n} rows over {recent.span_h:.1f}h) — a feed is "
            f"flapping / 行情断续",
            f"check ws stability in logs/engine.log; if a venue is genuinely "
            f"slow, raise execution.staleness_sec ({params.staleness_sec:g}s) "
            f"so fewer samples are discarded / 提高 staleness_sec"))
    if recent.mean_samples < opt.min_samples_mean:
        out.append(Alert(
            "data_quality", WARN, "thin per-minute sampling",
            f"{recent.mean_samples:.0f} of 60 samples/min on average "
            f"(limit {opt.min_samples_mean:g}) — books were stale much of "
            f"the time / 采样不足",
            f"same levers as data_gaps (execution.staleness_sec "
            f"{params.staleness_sec:g}s, feed stability) — do NOT retune "
            f"thresholds off this window / 本窗口数据不可信，先别调阈值"))

    # --- 1. midline drift: the number you typed vs the number the market
    # says. Two conditions, deliberately: the gap must be economically
    # material (drift_warn) AND the configured value must sit outside the
    # bootstrap interval. Either alone misfires — a wide interval means the
    # window cannot tell, and a tight one on a huge window would alert on
    # fractions of a bp.
    drift = struct.median - thr.midline_bps
    ci_lo, ci_hi = struct.median_ci()
    # too few rows for an interval at all. Without it the rule is back to the
    # single condition that measured a ~65% false alarm rate, so it must not
    # be allowed to reach CRIT on its own.
    no_ci = math.isnan(ci_lo)
    inside_ci = (not no_ci) and ci_lo <= thr.midline_bps <= ci_hi
    if abs(drift) >= opt.drift_warn and not inside_ci:
        sev = CRIT if abs(drift) >= opt.drift_crit and not no_ci else WARN
        way = ("configured midline is TOO LOW — the bot over-sells entropy"
               if drift > 0 else
               "configured midline is TOO HIGH — the bot over-buys entropy")
        ci_txt = (f"no CI: {struct.n} min is too few to bound the median, so "
                  f"this is PROVISIONAL / 数据不足，结论暂定" if no_ci else
                  f"95% CI {ci_lo:+.2f}..{ci_hi:+.2f}")
        out.append(Alert(
            "midline_drift", sev, f"midline drifted {drift:+.2f} bps",
            f"measured median {struct.median:+.2f} over {struct.span_h:.0f}h "
            f"({ci_txt}) vs config "
            f"{thr.midline_bps:+.2f} ({way}) / 中枢已漂移，请更新 config.yaml",
            f"set thresholds.midline_bps: {thr.midline_bps:g} -> "
            f"{sug.midline_bps:g} — with your current band that moves the "
            f"hurdles to SELL >= "
            f"{Thresholds(sug.midline_bps, thr.upper_bps, thr.lower_bps).sell_hurdle:+.2f}"
            f" / BUY >= "
            f"{Thresholds(sug.midline_bps, thr.upper_bps, thr.lower_bps).buy_hurdle:+.2f}"
            f" bps / 修改中枢"))

    # --- 2. one-sided firing: the failure mode that actually loses money —
    # a direction that never fires is a position that never unwinds.
    sell_n, buy_n = firings(struct, thr, opt.fees_bps)
    lo, hi = min(sell_n, buy_n), max(sell_n, buy_n)
    if hi >= opt.min_fires and lo == 0:
        dead = "BUY entropy" if buy_n == 0 else "SELL entropy"
        out.append(Alert(
            "one_sided", WARN if provisional else CRIT, f"{dead} never fires",
            f"under current thresholds: SELL {sell_n} / BUY {buy_n} minutes "
            f"in {struct.span_h:.1f}h — inventory can only accumulate and "
            f"will hit the position cap / 单边成交，仓位无法解开" + prov_note,
            (f"the midline is the cause — fix thresholds.midline_bps: "
             f"{thr.midline_bps:g} -> {sug.midline_bps:g} first / 先修中枢")
            if abs(drift) >= opt.drift_warn else
            band_fix("中枢无误，是带宽两侧不对称")))
    elif (not provisional and hi >= opt.min_fires and lo > 0
            and hi / lo >= opt.skew_ratio):
        rich = "SELL entropy" if sell_n > buy_n else "BUY entropy"
        out.append(Alert(
            "one_sided", WARN, f"firing skewed toward {rich}",
            f"SELL {sell_n} / BUY {buy_n} minutes ({hi / lo:.1f}x) in "
            f"{struct.span_h:.1f}h — inventory drifts one way / 触发严重失衡",
            (f"fix thresholds.midline_bps: {thr.midline_bps:g} -> "
             f"{sug.midline_bps:g} first / 先修中枢")
            if abs(drift) >= opt.drift_warn else
            band_fix("中枢无误，是带宽两侧不对称")))

    # --- 3/4. band vs current volatility — judged on the short window on
    # purpose: this is the one question that should react to the regime.
    r_sell, r_buy = firings(recent, thr, opt.fees_bps)
    if recent.n >= opt.min_window_rows:
        if r_sell < opt.min_fires and r_buy < opt.min_fires:
            out.append(Alert(
                "no_signal", WARN, "band no longer reached",
                f"SELL {r_sell} / BUY {r_buy} minutes in "
                f"{recent.span_h:.1f}h (premium std {recent.std:.2f} bps) — "
                f"the band is too wide "
                f"for this regime / 阈值过宽，几乎不触发",
                band_fix("按当前波动重算带宽")))
        elif max(r_sell, r_buy) > opt.overfire_frac * recent.n:
            side = "SELL" if r_sell > r_buy else "BUY"
            out.append(Alert(
                "overfiring", WARN, f"{side} fires almost continuously",
                f"SELL {r_sell} / BUY {r_buy} of {recent.n} minutes — the "
                f"band is too tight; expect adverse selection / 阈值过窄",
                band_fix("按当前波动重算带宽") + "; if midline_drift also "
                "fired, fix the midline first / 若中枢也报警则先修中枢"))

    # --- 7. volatility regime shift vs the long baseline
    if baseline is not None and baseline.ok and baseline.std > 0.05 \
            and baseline.n >= opt.min_window_rows:
        ratio = recent.std / baseline.std
        if ratio >= opt.vol_ratio_hi or ratio <= opt.vol_ratio_lo:
            out.append(Alert(
                "volatility_shift", WARN,
                f"premium volatility {ratio:.1f}x baseline",
                f"recent std {recent.std:.2f} bps vs {baseline.std:.2f} over "
                f"{baseline.span_h:.0f}h — the whole band needs retuning "
                f"/ 波动率切换",
                f"retune all three for this regime: midline_bps "
                f"{sug.midline_bps:g}, upper_bps {sug.upper_bps:g}, "
                f"lower_bps {sug.lower_bps:g} / 三个参数一起重算"))

    # --- 9. the band was crossed but nothing traded. Every other execution
    # rule is gated on having trades to look at, so a bot that has STOPPED
    # trading fires none of them — a halted engine (max_consecutive_errors),
    # a paused venue, exhausted margin and a filled position cap all look
    # exactly like a quiet market from the CSV alone. This is the rule that
    # tells them apart, and it is the one an operator actually needs.
    if trades is not None and trades.get("total", 0) > 0:
        quiet_min = (opt.now - trades.get("last_ts", 0.0)) / 60.0
        crossings = r_sell + r_buy
        if trades["n"] == 0 and crossings >= opt.min_fires \
                and quiet_min > opt.no_trade_min:
            out.append(Alert(
                "not_trading", CRIT, "signal fired but nothing traded",
                f"the band was crossed on {crossings} of the last "
                f"{recent.n} minutes, yet no execution in "
                f"{quiet_min:.0f} min (last one "
                f"{quiet_min / 60:.1f}h ago) — the engine is not acting on "
                f"its own signal / 有信号却无成交，引擎可能已停止交易",
                "not a threshold problem — check logs/engine.log for HALTED "
                "(max_consecutive_errors), a paused or rate-limited venue, "
                "margin rejections, or a position at max_position_usd / "
                "查看 engine.log：停机、场馆暂停、保证金不足或已打满仓位上限"))

    # --- 8. execution quality (only when trades.csv exists)
    if trades and trades["n"] >= opt.min_trades:
        exp, fill = trades["exp"], trades["fill"]
        if exp > 0 and fill < exp * opt.fill_ratio_warn:
            out.append(Alert(
                "fill_quality", WARN, "realized edge below expectation",
                f"${fill:.2f} realized vs ${exp:.2f} expected over "
                f"{trades['n']} executions ({fill / exp * 100:.0f}%) — "
                f"slippage or adverse selection / 实际收益远低于预期",
                f"take smaller clips: sizing.take_fraction "
                f"{params.take_fraction:g} -> {params.take_fraction / 2:.3g}, "
                f"sizing.max_order_notional_usd {params.max_order_notional:g} "
                f"-> {params.max_order_notional / 2:g}; and check "
                f"execution.leg_slippage_bps ({params.leg_slippage_bps:g}) is "
                f"not letting fills run past the edge / 减小单笔规模"))
        t_lo, t_hi = min(trades["sell"], trades["buy"]), \
            max(trades["sell"], trades["buy"])
        if t_hi >= opt.min_trades and (t_lo == 0 or t_hi / t_lo >= opt.skew_ratio):
            # the ladder has two knobs and which one is left depends on how it
            # is already set — halving a floor_frac of 0 is not a remedy
            if params.scale_bps <= 0:
                brake = ("the inventory ladder is OFF "
                         "(inventory.scale_bps 0) — turn it on, e.g. "
                         "scale_bps 10 with floor_frac 0.5 / 库存阶梯未启用")
            elif params.floor_frac > 0:
                brake = (f"lower inventory.floor_frac {params.floor_frac:g} -> "
                         f"{params.floor_frac / 2:.2g} so the ladder starts "
                         f"earlier, or raise inventory.scale_bps "
                         f"{params.scale_bps:g} -> {params.scale_bps * 2:g} / "
                         f"让库存阶梯更早或更陡")
            else:
                brake = (f"inventory.floor_frac is already 0, so the ladder is "
                         f"charging from the first unit — the only lever left "
                         f"is inventory.scale_bps {params.scale_bps:g} -> "
                         f"{params.scale_bps * 2:g} / 阶梯已全开，只能加陡")
            out.append(Alert(
                "trade_skew", WARN, "executed trades are one-sided",
                f"sell_entropy {trades['sell']} / buy_entropy {trades['buy']} "
                f"in the window — real inventory is drifting / 实际成交单边",
                f"the signal-layer fix is the midline above; to brake "
                f"accumulation meanwhile, {brake}"))
    return out


# ------------------------------------------------------------------- trades

def load_trades(path: str, hours: float, now: float) -> Optional[dict]:
    """Aggregate logs/trades.csv over the window (None when absent).

    `last_ts` is the newest execution in the WHOLE file, not just the window:
    without it, an engine that has stopped trading is indistinguishable from
    one that has never traded — and only the first is an emergency.
    """
    if not os.path.exists(path):
        return None
    cutoff = now - hours * 3600 if hours > 0 else 0.0
    agg = {"n": 0, "sell": 0, "buy": 0, "exp": 0.0, "fill": 0.0,
           "last_ts": 0.0, "total": 0}
    try:
        with open(path, newline="") as fh:
            for r in csv.DictReader(fh):
                try:
                    ts, ok = float(r["ts"]), int(r["ok"])
                    if ok == 1:
                        agg["total"] += 1
                        agg["last_ts"] = max(agg["last_ts"], ts)
                    if ts < cutoff or ok != 1:
                        continue
                    agg["n"] += 1
                    agg["sell" if r["direction"] == "sell_entropy" else "buy"] += 1
                    agg["exp"] += float(r["exp_edge_usd"])
                    agg["fill"] += float(r["fill_edge_usd"])
                except (KeyError, ValueError):
                    continue
    except OSError:
        return None
    return agg


# -------------------------------------------------------------------- report

def holdout(rows: List[dict], fees_bps: float, min_half: int = 60):
    """Fit thresholds on the first half of `rows`, count firings on the
    second. The in-sample count is not evidence: upper/lower ARE the p90 of
    the window they are quoted for, so it is ~10% by construction. This is
    the only number here that the procedure has not already seen.

    Returns (fitted, (sell, buy), n_test) or None when the window is too short.
    """
    if len(rows) < 2 * min_half:
        return None
    cut = len(rows) // 2
    fit = summarize(rows[:cut])
    test = summarize(rows[cut:])
    if not (fit.ok and test.ok):
        return None
    t = suggest(fit, fees_bps)
    return t, firings(test, t, fees_bps), test.n


SIGNAL_RULES = {"midline_drift", "one_sided", "no_signal", "overfiring",
                "volatility_shift"}
DATA_RULES = {"data_stale", "data_gaps", "data_quality"}


def render(w: Windows, thr: Thresholds, sug: Thresholds, trades,
           alerts: List[Alert], hold, opt, params: Optional[Params] = None,
           recorder: Optional[str] = None) -> str:
    recent = w.recent
    struct = w.long if w.long.ok and w.long.n >= opt.min_window_rows else recent
    sell_n, buy_n = firings(struct, thr, opt.fees_bps)
    L = [f"=== entropy-arb monitor — {recent.n} min over {recent.span_h:.1f}h "
         f"({opt.csv}) ==="]
    if recorder:
        L.append(recorder)
    L.append(f"premium   median {recent.median:+.2f}  mean {recent.mean:+.2f}  "
             f"std {recent.std:.2f}  p5 {recent.p5:+.2f}  p95 {recent.p95:+.2f} bps")
    if struct is not recent:
        lo, hi = struct.median_ci()
        L.append(f"midline   {struct.median:+.2f} over {struct.span_h:.0f}h "
                 f"({struct.n} min)   95% CI {lo:+.2f}..{hi:+.2f} "
                 f"(block bootstrap)   <- centre + one_sided judged here")
    fee_src = "from config" if getattr(opt, "fees_from_config", False) \
        else "--fees-bps"
    L.append(f"config    midline {thr.midline_bps:+.2f}  upper {thr.upper_bps:.2f}  "
             f"lower {thr.lower_bps:.2f}   -> hurdles SELL >= "
             f"{thr.sell_hurdle:+.2f}  BUY >= {thr.buy_hurdle:+.2f} bps "
             f"(+{opt.fees_bps:.1f} fees, {fee_src})")
    L.append(f"firing    SELL entropy {sell_n} min   BUY entropy {buy_n} min "
             f"(over {struct.span_h:.0f}h)")
    # the replay cannot see position history, so it cannot charge the ladder
    if params is not None and params.scale_bps > 0:
        L.append(f"          ^ UPPER BOUND: hurdles exclude the inventory "
                 f"ladder (inventory.scale_bps {params.scale_bps:g}, "
                 f"floor_frac {params.floor_frac:g}), which charges up to "
                 f"+{params.scale_bps:g} bps more as a position fills — the "
                 f"engine fires no more often than this, and less once "
                 f"inventory builds / 未含库存阶梯加价，实盘触发只会更少")
    if trades:
        L.append(f"trades    {trades['n']} exec (sell {trades['sell']} / buy "
                 f"{trades['buy']})  exp ${trades['exp']:.2f}  "
                 f"fill ${trades['fill']:.2f}")
    L.append(f"measured  midline_bps: {sug.midline_bps}  upper_bps: "
             f"{sug.upper_bps}  lower_bps: {sug.lower_bps}   <- this window")
    if not alerts:
        L.append("\nOK — no alerts / 一切正常")
    for a in alerts:
        L.append(f"\n[{a.severity}] {a.rule}: {a.title}\n        {a.detail}")
        if a.action:
            L.append(f"        fix: {a.action}")

    fired = {a.rule for a in alerts}
    if fired & SIGNAL_RULES and not fired & DATA_RULES:
        s_new, b_new = firings(recent, sug, opt.fees_bps)

        def line(key: str, now_v: float, new_v: float) -> str:
            note = (f"# was {now_v:g}" if abs(new_v - now_v) > 1e-9
                    else "# unchanged")
            return f"    {key + ':':<14}{new_v:<8g}{note}"

        L.append("\nsuggested config.yaml / 建议改为:\n  thresholds:")
        L.append(line("midline_bps", thr.midline_bps, sug.midline_bps))
        L.append(line("upper_bps", thr.upper_bps, sug.upper_bps))
        L.append(line("lower_bps", thr.lower_bps, sug.lower_bps))
        if hold is not None:
            _t, (hs, hb), hn = hold
            L.append(f"  -> out-of-sample: the same procedure fitted on the "
                     f"first half fired SELL {hs} / BUY {hb} of {hn} unseen "
                     f"minutes / 样本外验证")
            h_lo, h_hi = min(hs, hb), max(hs, hb)
            if h_hi >= opt.min_fires and (h_lo == 0
                                          or h_hi / h_lo >= opt.skew_ratio):
                L.append("     the procedure itself does not generalise here: "
                         "a centre fitted on one half is already lopsided on "
                         "the next. Re-measure more often, and fit on whole "
                         "days / 该方法在本数据上不泛化，需更频繁重测，并按整"
                         "天为单位拟合")
        else:
            L.append(f"  -> in-sample only, NOT validation: SELL {s_new} / BUY "
                     f"{b_new} (upper/lower are this window's own p90) — "
                     f"collect more data for an out-of-sample check / "
                     f"仅样本内，不构成验证")
    elif fired & SIGNAL_RULES:
        L.append("\nno threshold suggestion — the data-quality alerts above "
                 "mean this window cannot be trusted to retune on / "
                 "本窗口数据质量有问题，不建议据此调参")
    return "\n".join(L)


# ------------------------------------------------------- delivery + de-dupe

class AlertState:
    """Per-rule cooldown so a persistent condition does not spam every tick.

    Two things a single timer got wrong:

    CRIT and WARN are not the same news. A band that no longer fits can wait
    six hours; an engine that has stopped trading should keep saying so, or
    the most serious alert becomes the one least repeated.

    A condition that clears is not necessarily over. Anything measured
    against a threshold flaps across it — a skew ratio hovering at 5.0x
    alerted, cleared, and alerted again every other tick, because a cleared
    rule was forgotten immediately and its next appearance looked new. A rule
    is now only forgotten once its own cooldown has passed with the condition
    absent, so flapping is quiet while a genuine recurrence still pages.
    """

    def __init__(self, path: str, cooldown_sec: float,
                 crit_cooldown_sec: Optional[float] = None) -> None:
        self.path = path
        self.cooldown = cooldown_sec
        self.crit_cooldown = (cooldown_sec if crit_cooldown_sec is None
                              else crit_cooldown_sec)
        self.state: Dict[str, dict] = {}
        try:
            with open(path) as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                self.state = {k: v for k, v in loaded.items()
                              if isinstance(v, dict)}
        except (OSError, ValueError):
            pass

    def _cooldown_for(self, severity: str) -> float:
        return self.crit_cooldown if severity == CRIT else self.cooldown

    def filter(self, alerts: List[Alert], now: float) -> List[Alert]:
        fresh = []
        for a in alerts:
            prev = self.state.get(a.rule)
            escalated = prev is not None and \
                _RANK[a.severity] > _RANK.get(prev.get("sev", INFO), 0)
            due = prev is None or escalated or \
                now - prev.get("ts", 0) >= self._cooldown_for(a.severity)
            if due:
                fresh.append(a)
                self.state[a.rule] = {"ts": now, "sev": a.severity}
            else:
                # still true: keep the notified-at timestamp, but drop any
                # pending expiry left by an earlier lull — a stale `cleared`
                # would let the NEXT lull expire the rule instantly and put
                # the flapping back
                self.state[a.rule] = {"ts": prev.get("ts", now),
                                      "sev": a.severity}
        live = {a.rule for a in alerts}
        for rule, prev in list(self.state.items()):
            if rule in live:
                continue
            gone = prev.get("cleared")
            if gone is None:
                self.state[rule] = {**prev, "cleared": now}
            elif now - gone >= self._cooldown_for(prev.get("sev", WARN)):
                del self.state[rule]      # quiet long enough to count as new
        return fresh

    def save(self) -> None:
        try:
            d = os.path.dirname(self.path)
            if d:
                os.makedirs(d, exist_ok=True)
            with open(self.path, "w") as fh:
                json.dump(self.state, fh)
        except OSError as e:
            print(f"monitor: cannot write state {self.path}: {e}",
                  file=sys.stderr)


NTFY_MAX_BYTES = 4096          # ntfy.sh default; longer messages are dropped
NTFY_PRIORITY = {INFO: 3, WARN: 4, CRIT: 5}
NTFY_TAGS = {INFO: "information_source", WARN: "warning",
             CRIT: "rotating_light,warning"}


def is_ntfy_url(url: str) -> bool:
    """ntfy.sh (and *.ntfy.sh) topic URLs, as opposed to Slack-style webhooks."""
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return host == "ntfy.sh" or host.endswith(".ntfy.sh")


def truncate_utf8(text: str, n: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= n:
        return text
    marker = "\n… truncated"
    budget = max(n - len(marker.encode("utf-8")), 0)
    return raw[:budget].decode("utf-8", errors="ignore") + marker


def ntfy_payload(url: str, text: str, alerts: List[Alert]):
    """(url, body, headers) for a native ntfy publish. Pure: no IO.

    JSON-with-topic is posted at the server root (not the topic path): ntfy
    only parses title/priority/tags from a JSON object at `/`; the same
    blob posted to /<topic> shows up as a raw JSON notification. Slack-style
    {"text": ...} would do the same.
    """
    parsed = urllib.parse.urlparse(url)
    topic = parsed.path.strip("/")
    worst = max(alerts, key=lambda a: _RANK[a.severity]) if alerts else None
    sev = worst.severity if worst else INFO
    title = (f"entropy-arb [{sev}] {len(alerts)} alert(s)" if alerts
             else "entropy-arb")
    body = json.dumps({
        "topic": topic,
        "title": title,
        "message": truncate_utf8(text, NTFY_MAX_BYTES),
        "priority": NTFY_PRIORITY[sev],
        "tags": [t for t in NTFY_TAGS[sev].split(",") if t],
    }, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8"}
    token = os.environ.get("NTFY_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    # JSON-with-topic is published at the server root; posting it to the
    # topic URL makes ntfy treat the whole object as the message text.
    publish = urllib.parse.urlunparse((parsed.scheme, parsed.netloc, "/",
                                       "", "", ""))
    return publish, body, headers


def _ssl_context():
    """Prefer certifi: python.org macOS builds ship without a CA bundle, so
    urllib to ntfy.sh fails with CERTIFICATE_VERIFY_FAILED otherwise."""
    try:
        import ssl
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return None


def post_webhook(url: str, text: str, alerts: Optional[List[Alert]] = None,
                 timeout: float = 10.0) -> None:
    if is_ntfy_url(url):
        dest, body, headers = ntfy_payload(url, text, alerts or [])
    else:
        dest, body, headers = url, json.dumps({"text": text}).encode(), \
            {"Content-Type": "application/json"}
    req = urllib.request.Request(dest, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout,
                                    context=_ssl_context()) as r:
            r.read()
    except (urllib.error.URLError, OSError, ValueError) as e:
        print(f"monitor: webhook failed: {e}", file=sys.stderr)


# ------------------------------------------- optional recorder child process

RECORDER_PROBE_SEC = 3.0        # a bad --hedge or config dies well inside this
RECORDER_MIN_UPTIME = 60.0      # exiting sooner than this is a failed start
RECORDER_MAX_FAILS = 3


def parse_record(spec: str):
    """'SNDK:lighter-rh' -> ('SNDK', 'lighter-rh').

    The hedge name is checked by main.py's own --hedge choices rather than
    here: monitor deliberately imports nothing from entropy_arb, so it cannot
    see HEDGE_VENUES. A wrong name makes the child exit at once, which
    _spawn() reports as a CRIT within seconds.
    """
    symbol, _, hedge = spec.partition(":")
    symbol, hedge = symbol.strip(), hedge.strip()
    if not symbol or not hedge:
        raise SystemExit("monitor: --record wants SYMBOL:HEDGE, e.g. "
                         "--record SNDK:lighter-rh / 需要 品种:对冲腿")
    return symbol, hedge


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True                 # exists, just not ours to signal
    except OSError:
        return False
    return True


def pid_is_recorder(pid: int) -> bool:
    """Whether `pid` is actually a recorder, not a recycled pid.

    A pid file left behind by a hard kill, plus a pid the OS has since handed
    to something else, would otherwise stop every later monitor from starting
    a recorder. When `ps` cannot tell us, assume it is ours: refusing to
    start is the safe direction, since two writers corrupt the CSV.
    """
    if not pid_alive(pid):
        return False
    try:
        out = subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return True
    return "--record-only" in out.stdout if out.returncode == 0 else True


class Recorder:
    """The child that writes the CSV this tool reads: main.py --record-only.

    monitor is a reader by design, and --record does not change that: it just
    also owns the writer, for the one-command case. Restricted to --interval
    on purpose — a cron tick that spawned a recorder every run would leave
    several processes appending to the same CSV.

    The cwd is inherited rather than forced to REPO_ROOT: both processes have
    to agree on what a relative logs/minutes.csv means.
    """

    def __init__(self, symbol: str, hedge: str, opt) -> None:
        self.symbol, self.hedge = symbol, hedge
        # main() builds this before the first cycle, and --csv only resolves
        # to the config's recorder.csv inside cycle(). Read it late, or a
        # default --csv leaves this holding None.
        self.opt = opt
        self.log_path = opt.recorder_log
        self.pid_path = opt.recorder_pid
        self.max_age_min = opt.max_age_min
        # long enough for the child to have written its first minute row
        self.grace_sec = max(opt.max_age_min * 60.0, RECORDER_MIN_UPTIME)
        self.cmd = [sys.executable, os.path.join(REPO_ROOT, "main.py"),
                    "--record-only", "--symbol", symbol, "--hedge", hedge,
                    "--config", opt.config, "--no-dashboard"]
        self.proc: Optional[subprocess.Popen] = None
        self.log_fh = None
        self.started_at = 0.0
        self.fails = 0
        self.gave_up = False
        self.status = "recorder  not started"

    @property
    def csv(self) -> Optional[str]:
        return self.opt.csv

    def warming_up(self, now: float) -> bool:
        """True while our child is too young to have recorded anything."""
        return (self.proc is not None and self.proc.poll() is None
                and now - self.started_at < self.grace_sec)

    def ensure(self, now: float) -> Optional[Alert]:
        """Start, adopt or restart. Returns an Alert only when it is a problem
        worth notifying about — a healthy or adopted recorder is status only."""
        if self.gave_up:
            return None
        if self.proc is not None:
            if self.proc.poll() is None:
                self.status = (f"recorder  running (pid {self.proc.pid}, "
                               f"{(now - self.started_at) / 60:.0f} min) "
                               f"{self.symbol} / {self.hedge} -> {self.csv}")
                return None
            return self._after_exit(now)
        foreign = self._foreign_writer(now)
        if foreign:
            self.status = f"recorder  {foreign}"
            return None
        return self._spawn(now)

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            # SIGTERM, so main.py's handler flushes the partial minute
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None
        self._clear_pid()
        if self.log_fh is not None:
            try:
                self.log_fh.close()
            except OSError:
                pass
            self.log_fh = None

    # ------------------------------------------------------------- internals

    def _foreign_writer(self, now: float) -> str:
        """Reason to leave the recording to something else, if any.

        Two writers appending to one CSV produce duplicate minute rows, which
        quietly corrupts every statistic downstream — so when in doubt, do
        not start a second one.
        """
        try:
            with open(self.pid_path) as fh:
                pid = int(fh.read().strip())
        except (OSError, ValueError):
            pid = 0
        if pid and pid_is_recorder(pid):
            return (f"already running elsewhere (pid {pid} in "
                    f"{self.pid_path}) — not starting a second writer / "
                    f"已有采集进程，不再启动")
        if self.csv is None:
            return ""           # nothing resolved yet: cycle() sets it first
        try:
            age_min = (now - os.path.getmtime(self.csv)) / 60.0
        except OSError:
            return ""
        if age_min < self.max_age_min:
            return (f"{self.csv} was written {age_min:.0f} min ago, so "
                    f"something is already recording — not starting a second "
                    f"writer / 已有进程在写数据，不再启动")
        return ""

    def _spawn(self, now: float) -> Optional[Alert]:
        try:
            d = os.path.dirname(self.log_path)
            if d:
                os.makedirs(d, exist_ok=True)
            self.log_fh = open(self.log_path, "a", buffering=1)
            self.proc = subprocess.Popen(
                self.cmd, stdout=self.log_fh, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL)
        except OSError as e:
            self.proc = None
            self.status = f"recorder  cannot start: {e}"
            return Alert("recorder", CRIT, "cannot start the recorder",
                         f"{e} / 无法启动采集进程",
                         f"check {self.cmd[1]} is present and python can run "
                         f"it / 检查 main.py 路径")
        self.started_at = now
        try:
            rc = self.proc.wait(timeout=RECORDER_PROBE_SEC)
        except subprocess.TimeoutExpired:
            rc = None
        if rc is not None:
            self.proc = None
            self.fails += 1
            if self.fails >= RECORDER_MAX_FAILS:
                return self._give_up(f"rc={rc} within "
                                     f"{RECORDER_PROBE_SEC:g}s")
            self.status = f"recorder  failed to start (rc={rc})"
            return Alert(
                "recorder", CRIT, "recorder exited immediately",
                f"main.py --record-only exited rc={rc} within "
                f"{RECORDER_PROBE_SEC:g}s — see {self.log_path} / "
                f"采集进程启动即退出",
                f"check --record {self.symbol}:{self.hedge}; run it by hand "
                f"to see the error / 手动运行以查看报错")
        self._write_pid()
        self.status = (f"recorder  started (pid {self.proc.pid}) "
                       f"{self.symbol} / {self.hedge} -> {self.csv}")
        return None

    def _after_exit(self, now: float) -> Optional[Alert]:
        rc, up = self.proc.returncode, now - self.started_at
        self.proc = None
        self._clear_pid()
        self.fails = self.fails + 1 if up < RECORDER_MIN_UPTIME else 1
        if self.fails >= RECORDER_MAX_FAILS:
            return self._give_up(f"rc={rc} after {up / 60:.0f} min")
        died = Alert(
            "recorder", WARN, "recorder exited — restarting",
            f"main.py --record-only exited rc={rc} after {up / 60:.0f} min "
            f"(attempt {self.fails}) / 采集进程退出，正在重启",
            f"see {self.log_path} / 查看采集日志")
        return self._spawn(now) or died

    def _give_up(self, last: str) -> Alert:
        """Stop retrying. A recorder that cannot start is a configuration or
        environment problem; respawning it every tick fixes nothing."""
        self.gave_up = True
        self.status = f"recorder  gave up after {self.fails} failed starts"
        return Alert(
            "recorder", CRIT, "recorder keeps dying",
            f"main.py --record-only failed {self.fails} times (last {last}) "
            f"— not restarting / 采集进程反复失败，已停止重试",
            f"see {self.log_path}, fix it, then restart monitor / "
            f"查看采集日志后重启 monitor")

    def _write_pid(self) -> None:
        try:
            d = os.path.dirname(self.pid_path)
            if d:
                os.makedirs(d, exist_ok=True)
            with open(self.pid_path, "w") as fh:
                fh.write(str(self.proc.pid))
        except OSError:
            pass                    # advisory only; never fail a cycle for it

    def _clear_pid(self) -> None:
        try:
            os.remove(self.pid_path)
        except OSError:
            pass


def run_exec(cmd: str, alerts: List[Alert], text: str) -> None:
    worst = max(alerts, key=lambda a: _RANK[a.severity])
    env = dict(os.environ,
               ARB_SEVERITY=worst.severity,
               ARB_RULE=worst.rule,
               ARB_TITLE=worst.title,
               ARB_COUNT=str(len(alerts)))
    try:
        subprocess.run(cmd, shell=True, env=env, input=text.encode(),
                       timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"monitor: --exec failed: {e}", file=sys.stderr)


# ----------------------------------------------------------------- one cycle

def read_config(path: str, opt):
    """(Thresholds, Params, fees_bps, recorder_csv, retain_hours) from
    config.yaml. Missing sections fall
    back to the same defaults entropy_arb/config.py applies, so a remedy
    always has a real number to quote."""
    import yaml
    raw: dict = {}
    try:
        with open(path) as fh:
            raw = yaml.safe_load(fh) or {}
    except FileNotFoundError:
        if opt.midline is None:
            raise            # thresholds have nowhere else to come from
    if opt.midline is not None:
        thr = Thresholds(opt.midline, opt.upper, opt.lower)
    else:
        t = raw.get("thresholds") or {}
        missing = [k for k in ("midline_bps", "upper_bps", "lower_bps")
                   if k not in t]
        if missing:
            raise SystemExit(f"monitor: {path} has no thresholds."
                             f"{missing[0]} — pass --midline/--upper/--lower "
                             f"instead")
        thr = Thresholds(float(t["midline_bps"]), float(t["upper_bps"]),
                         float(t["lower_bps"]))

    def g(section: str, key: str, default: float) -> float:
        return float((raw.get(section) or {}).get(key, default))

    # Both venues' taker fees, summed, exactly as the engine charges them.
    # Not an option the caller has to remember: every hurdle replay is
    # net-of-fee, and a forgotten ~1 bp on a tradexyz hedge silently moves
    # firing counts — which is what one_sided and no_signal are read from.
    fees = g("entropy", "taker_fee_bps", 0.0) + g("hedge", "taker_fee_bps", 0.0)

    retain = float((raw.get("recorder") or {}).get("retain_hours", 48.0))
    return thr, Params(
        take_fraction=g("sizing", "take_fraction", 0.5),
        max_order_notional=g("sizing", "max_order_notional_usd", 500.0),
        leg_slippage_bps=g("execution", "leg_slippage_bps", 50.0),
        staleness_sec=g("execution", "staleness_sec", 10.0),
        floor_frac=g("inventory", "floor_frac", 0.5),
        scale_bps=g("inventory", "scale_bps", 10.0),
    ), fees, (raw.get("recorder") or {}).get("csv", "logs/minutes.csv"), retain


def cycle(opt, rec: Optional["Recorder"] = None) -> int:
    opt.now = time.time()
    try:
        thr, params, cfg_fees, rec_csv, retain_h = read_config(opt.config,
                                                              opt)
    except FileNotFoundError:
        raise SystemExit(f"monitor: config '{opt.config}' not found — copy "
                         f"config.example.yaml, or pass --midline/--upper/"
                         f"--lower / 未找到配置文件")
    # config.yaml's recorder.csv is where the bot — and any child started by
    # --record — actually writes. Reading a different file means healthy
    # recording gets reported as a permanent data_stale.
    if opt.csv is None:
        opt.csv = rec_csv
    elif os.path.abspath(opt.csv) != os.path.abspath(rec_csv):
        print(f"monitor: --csv {opt.csv} is not the recorder.csv in "
              f"{opt.config} ({rec_csv}) — watching {opt.csv} anyway / "
              f"监控的文件与配置中的采集文件不一致", file=sys.stderr)
    if opt.fees_bps is None:
        opt.fees_bps = cfg_fees
        opt.fees_from_config = True
    # recorder.retain_hours bounds what any window can possibly contain.
    # Asking for more is not an error — it just silently returns less data
    # than the flag says, which would make a 72h "baseline" a 48h one without
    # telling anyone. Clamp, and say so once.
    if retain_h > 0:
        for name in ("hours", "midline_hours", "baseline_hours"):
            want = getattr(opt, name)
            if want > retain_h:
                setattr(opt, name, retain_h)
                if not getattr(opt, "_clamped", False):
                    print(f"monitor: --{name.replace('_', '-')} {want:g}h "
                          f"exceeds recorder.retain_hours ({retain_h:g}h) — "
                          f"clamped / 窗口超过数据保留期，已收窄",
                          file=sys.stderr)
        opt._clamped = True
    try:
        rows = load_rows(opt.csv, opt.hours, opt.min_samples, opt.now)
        long_rows = load_rows(opt.csv, opt.midline_hours, opt.min_samples,
                              opt.now)
        recent, long = summarize(rows), summarize(long_rows)
        base = summarize(load_rows(opt.csv, opt.baseline_hours, opt.min_samples,
                                   opt.now)) if opt.baseline_hours > 0 else None
    except FileNotFoundError:
        # same condition as an empty window: data_stale CRIT, so --webhook
        # still fires. Raising here used to skip delivery entirely — a
        # resident --interval monitor then printed to stderr and never ntfy'd.
        recent, long, base = Stats(), Stats(), None
        long_rows = []
    w = Windows(recent=recent, long=long, baseline=base)

    trades = load_trades(opt.trades_csv, opt.hours, opt.now)
    # the centre comes from the long window, the band from the recent one
    sug = suggest(recent, opt.fees_bps,
                  measure_midline(long) if long.ok else None) \
        if recent.ok else thr
    alerts = evaluate(w, thr, sug, params, trades, opt)
    if rec is not None:
        rec_alert = rec.ensure(opt.now)
        if rec_alert is not None:
            alerts.append(rec_alert)
        # a recorder that started seconds ago cannot have written a row yet;
        # paging "no data" on every first run would train you to ignore it
        if rec.warming_up(opt.now):
            alerts = [a for a in alerts if a.rule != "data_stale"]
    hold = holdout(long_rows, opt.fees_bps) if long.ok else None

    state = AlertState(opt.state, opt.cooldown_sec, opt.crit_cooldown_sec)
    fresh = alerts if opt.no_cooldown else state.filter(alerts, opt.now)
    if not opt.no_cooldown:
        state.save()

    rec_status = rec.status if rec is not None else None
    if recent.ok:
        body = render(w, thr, sug, trades, alerts, hold, opt, params,
                      rec_status)
    else:
        lines = [f"[{a.severity}] {a.rule}: {a.title}\n        {a.detail}"
                 + (f"\n        fix: {a.action}" if a.action else "")
                 for a in alerts]
        if rec_status:
            lines.insert(0, rec_status)
        body = "\n".join(lines) or "OK — no alerts / 一切正常"
    if opt.json:
        print(json.dumps({
            "ts": opt.now,
            "window_hours": opt.hours,
            "midline_hours": opt.midline_hours,
            "minutes": recent.n,
            "midline_minutes": long.n,
            "premium": {"median": recent.median, "mean": recent.mean,
                        "std": recent.std, "p5": recent.p5, "p95": recent.p95},
            "midline_ci": dict(zip(("lo", "hi"), long.median_ci()))
            if long.ok else {},
            "holdout": {"fitted": hold[0].__dict__, "sell": hold[1][0],
                        "buy": hold[1][1], "test_minutes": hold[2]}
            if hold else None,
            "config": thr.__dict__,
            "measured": sug.__dict__,
            "firing": dict(zip(("sell", "buy"),
                               firings(recent, thr, opt.fees_bps)))
            if recent.ok else {},
            "would_fire": dict(zip(("sell", "buy"),
                                   firings(recent, sug, opt.fees_bps)))
            if recent.ok else {},
            "trades": trades,
            "alerts": [a.__dict__ for a in alerts],
            "notified": [a.rule for a in fresh],
        }, default=lambda o: None))
    elif not (opt.quiet and not fresh):
        print(body)

    sys.stdout.flush()          # keep --exec output after the report
    if fresh:
        head = (f"entropy-arb [{max(fresh, key=lambda a: _RANK[a.severity]).severity}] "
                f"{len(fresh)} alert(s)")
        if opt.webhook:
            post_webhook(opt.webhook, head + "\n" + body, fresh)
        if opt.exec_cmd:
            run_exec(opt.exec_cmd, fresh, head + "\n" + body)
    return _EXIT[max((a.severity for a in alerts), key=lambda s: _RANK[s])] \
        if alerts else 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="alert when recorded data says config.yaml has gone stale",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument("--csv", default=None,
                   help="minute data to read (default: recorder.csv from the "
                        "config, i.e. the file the bot actually writes)")
    p.add_argument("--trades-csv", default="logs/trades.csv")
    p.add_argument("--config", default="config.yaml")
    p.add_argument("--state", default="logs/monitor_state.json",
                   help="cooldown bookkeeping")
    p.add_argument("--hours", type=float, default=6.0,
                   help="short window: band fit, data health, fill quality")
    p.add_argument("--midline-hours", type=float, default=24.0,
                   help="long window for the midline and the one_sided check "
                        "— shorter windows cannot separate a wrong centre "
                        "from ordinary intraday drift")
    p.add_argument("--baseline-hours", type=float, default=48.0,
                   help="long window for the volatility comparison (0 = off)")
    p.add_argument("--min-samples", type=int, default=10,
                   help="skip minutes with fewer fresh samples")
    p.add_argument("--fees-bps", type=float, default=None,
                   help="SUM of both venues' taker fees; default is "
                        "entropy.taker_fee_bps + hedge.taker_fee_bps read "
                        "from the config (~1.0 with a tradexyz hedge)")
    p.set_defaults(fees_from_config=False)
    # thresholds override (when there is no config.yaml)
    p.add_argument("--midline", type=float, help="override config midline_bps")
    p.add_argument("--upper", type=float, default=4.0)
    p.add_argument("--lower", type=float, default=4.0)
    # rule tuning
    g = p.add_argument_group("alert thresholds")
    g.add_argument("--drift-warn", type=float, default=2.0)
    g.add_argument("--drift-crit", type=float, default=4.0)
    g.add_argument("--skew-ratio", type=float, default=5.0)
    g.add_argument("--min-fires", type=int, default=3)
    g.add_argument("--overfire-frac", type=float, default=0.5)
    g.add_argument("--min-window-rows", type=int, default=30)
    g.add_argument("--min-struct-hours", type=float, default=12.0,
                   help="below this much data the one_sided verdict is "
                        "reported as provisional (measured: a 6h window "
                        "mis-fires it on a known-good config ~65%% of the "
                        "time, a 24h window never)")
    g.add_argument("--max-age-min", type=float, default=10.0)
    g.add_argument("--gap-frac", type=float, default=0.2)
    g.add_argument("--min-samples-mean", type=float, default=45.0)
    g.add_argument("--vol-ratio-hi", type=float, default=2.0)
    g.add_argument("--vol-ratio-lo", type=float, default=0.5)
    g.add_argument("--min-trades", type=int, default=5)
    g.add_argument("--no-trade-min", type=float, default=30.0,
                   help="minutes without an execution, while the band is "
                        "being crossed, before not_trading fires")
    g.add_argument("--fill-ratio-warn", type=float, default=0.6)
    # optional child process
    r = p.add_argument_group("data recorder (optional child process)")
    r.add_argument("--record", metavar="SYMBOL:HEDGE",
                   help="also run main.py --record-only as a child, e.g. "
                        "--record SNDK:lighter-rh. Requires --interval: "
                        "monitor normally only reads the CSV, and a cron run "
                        "would start a new recorder every tick")
    r.add_argument("--recorder-log", default="logs/recorder.log",
                   help="where the recorder child's output goes")
    r.add_argument("--recorder-pid", default="logs/recorder.pid",
                   help="advisory pid file, so a restarted monitor adopts a "
                        "recorder that is still running instead of starting "
                        "a second writer")
    # delivery
    d = p.add_argument_group("delivery")
    d.add_argument("--interval", type=float, default=0.0,
                   help="seconds between checks (0 = run once and exit)")
    d.add_argument("--cooldown-sec", type=float, default=6 * 3600,
                   help="per-rule re-alert cooldown for warnings")
    d.add_argument("--crit-cooldown-sec", type=float, default=1800,
                   help="re-alert cooldown for CRIT rules — a stopped engine "
                        "should keep saying so, not go quiet for hours")
    d.add_argument("--no-cooldown", action="store_true",
                   help="notify on every occurrence")
    d.add_argument("--webhook",
                   help="ntfy.sh topic URL (native Title/Priority), or "
                        'Slack/Discord/飞书 POST {"text": ...}')
    d.add_argument("--exec", dest="exec_cmd", metavar="CMD",
                   help="shell command; report on stdin, ARB_SEVERITY / "
                        "ARB_RULE / ARB_TITLE / ARB_COUNT in the environment")
    d.add_argument("--json", action="store_true", help="machine-readable output")
    d.add_argument("--quiet", action="store_true",
                   help="print only when something fires")
    return p


def main() -> None:
    opt = build_parser().parse_args()
    rec = None
    if opt.record:
        if opt.interval <= 0:
            raise SystemExit(
                "monitor: --record needs --interval — a resident monitor can "
                "own the recorder, but a one-shot (cron) run would spawn a "
                "new one every tick and several processes would append to "
                "the same CSV / --record 必须配合 --interval 使用")
        rec = Recorder(*parse_record(opt.record), opt)
    if opt.interval <= 0:
        sys.exit(cycle(opt))

    stopping = False

    def request_stop(*_) -> None:
        nonlocal stopping
        stopping = True

    # Python terminates on SIGTERM without unwinding, which would skip the
    # finally below and leave an orphan recorder plus a stale pid file. SIGHUP
    # is left alone on purpose, so `nohup` keeps meaning what it means.
    try:
        signal.signal(signal.SIGTERM, request_stop)
    except (OSError, ValueError):
        pass                                        # not the main thread
    try:
        while not stopping:
            try:
                cycle(opt, rec)
            except SystemExit as e:
                msg = str(e)
                print(msg if msg.startswith("monitor:") else f"monitor: {msg}",
                      file=sys.stderr)
            except Exception as e:                  # never die on one bad tick
                print(f"monitor: cycle failed: {e!r}", file=sys.stderr)
            # slice the wait so a stop signal is noticed in about a second
            deadline = time.time() + opt.interval
            try:
                while not stopping:
                    left = deadline - time.time()
                    if left <= 0:
                        break
                    time.sleep(min(1.0, left))
            except KeyboardInterrupt:
                break
    finally:
        if rec is not None:
            rec.stop()


if __name__ == "__main__":
    main()
