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
    python3 tools/monitor.py --webhook https://...     # POST {"text": ...}
    python3 tools/monitor.py --exec 'notify-send "$ARB_TITLE"'
    python3 tools/monitor.py --json                    # machine-readable

Exit code: 0 = clean, 1 = warnings, 2 = critical (usable as a cron gate).
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Dict, List, Optional

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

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
        """Net hurdle for BUY entropy / SELL hedge. May be negative by design."""
        return self.lower_bps - self.midline_bps


@dataclass
class Alert:
    rule: str
    severity: str
    title: str
    detail: str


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
    sell_max: List[float] = field(default_factory=list)
    buy_max: List[float] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.n > 0


# ----------------------------------------------------------------- utilities

def pctl(sorted_vals: List[float], q: float) -> float:
    """Linear-interpolated percentile of a pre-sorted list, q in [0, 100]."""
    if not sorted_vals:
        return float("nan")
    k = (len(sorted_vals) - 1) * q / 100.0
    lo, hi = math.floor(k), math.ceil(k)
    if lo == hi:
        return sorted_vals[int(k)]
    return sorted_vals[lo] * (hi - k) + sorted_vals[hi] * (k - lo)


def load_rows(path: str, hours: float, min_samples: int,
              now: Optional[float] = None) -> List[dict]:
    """Minute rows from the recorder CSV, newest last."""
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
                    "std": float(r["premium_std_bps"]),
                    "sell_max": float(r["sell_edge_max_bps"]),
                    "buy_max": float(r["buy_edge_max_bps"]),
                    "samples": int(r["samples"]),
                })
            except (KeyError, ValueError):
                continue
    rows.sort(key=lambda r: r["ts"])
    return rows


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
    s.sell_max = [r["sell_max"] for r in rows]
    s.buy_max = [r["buy_max"] for r in rows]
    return s


def firings(st: Stats, thr: Thresholds, fees_bps: float) -> tuple:
    """Minutes each direction would have fired under `thr` (same arithmetic as
    the engine: recorded edges are pre-fee, thresholds are net-of-fee)."""
    sell = sum(1 for x in st.sell_max if x >= thr.sell_hurdle + fees_bps)
    buy = sum(1 for x in st.buy_max if x >= thr.buy_hurdle + fees_bps)
    return sell, buy


def suggest(st: Stats, fees_bps: float) -> Thresholds:
    """Re-derive thresholds from this window, exactly like tools/analyze.py."""
    midline = round(st.median, 1) or 0.0
    sell_room = sorted(x - midline - fees_bps for x in st.sell_max)
    buy_room = sorted(x + midline - fees_bps for x in st.buy_max)
    return Thresholds(
        midline_bps=midline,
        upper_bps=max(round(pctl(sell_room, 90) * 2) / 2, 1.0),
        lower_bps=max(round(pctl(buy_room, 90) * 2) / 2, 1.0),
    )


# --------------------------------------------------------------------- rules

def evaluate(recent: Stats, baseline: Optional[Stats], thr: Thresholds,
             trades: Optional[dict], opt) -> List[Alert]:
    """All alert rules. Pure: no IO, no clock — everything comes from args."""
    out: List[Alert] = []

    # --- 5. data stale: the recorder or a feed died. Checked first: every
    # other rule reads numbers that are only meaningful if data is flowing.
    age_min = (opt.now - recent.last_ts) / 60.0 if recent.ok else float("inf")
    if not recent.ok:
        out.append(Alert("data_stale", CRIT, "no usable minute data",
                         f"no rows in the last {opt.hours:g}h of "
                         f"{opt.csv} — is the bot running? / 无可用数据"))
        return out
    if age_min > opt.max_age_min:
        out.append(Alert(
            "data_stale", CRIT, "minute data has stopped",
            f"newest row is {age_min:.0f} min old (limit {opt.max_age_min:g}) "
            f"— recorder or feeds are down / 采集已停止"))

    # --- 6. sampling quality: a flapping ws makes every other number a lie.
    if recent.missing_frac > opt.gap_frac:
        out.append(Alert(
            "data_gaps", WARN, "gaps in recorded minutes",
            f"{recent.missing_frac * 100:.0f}% of minutes missing in the "
            f"window ({recent.n} rows over {recent.span_h:.1f}h) — a feed is "
            f"flapping / 行情断续"))
    if recent.mean_samples < opt.min_samples_mean:
        out.append(Alert(
            "data_quality", WARN, "thin per-minute sampling",
            f"{recent.mean_samples:.0f} of 60 samples/min on average "
            f"(limit {opt.min_samples_mean:g}) — books were stale much of "
            f"the time / 采样不足"))

    # --- 1. midline drift: the number you typed vs the number the market says
    drift = recent.median - thr.midline_bps
    if abs(drift) >= opt.drift_warn:
        sev = CRIT if abs(drift) >= opt.drift_crit else WARN
        way = ("configured midline is TOO LOW — the bot over-sells entropy"
               if drift > 0 else
               "configured midline is TOO HIGH — the bot over-buys entropy")
        out.append(Alert(
            "midline_drift", sev, f"midline drifted {drift:+.2f} bps",
            f"measured median {recent.median:+.2f} vs config "
            f"{thr.midline_bps:+.2f} ({way}) / 中枢已漂移，请更新 config.yaml"))

    # --- 2. one-sided firing: the failure mode that actually loses money —
    # a direction that never fires is a position that never unwinds.
    sell_n, buy_n = firings(recent, thr, opt.fees_bps)
    lo, hi = min(sell_n, buy_n), max(sell_n, buy_n)
    if hi >= opt.min_fires and lo == 0:
        dead = "BUY entropy" if buy_n == 0 else "SELL entropy"
        out.append(Alert(
            "one_sided", CRIT, f"{dead} never fires",
            f"under current thresholds: SELL {sell_n} / BUY {buy_n} minutes "
            f"in {recent.span_h:.1f}h — inventory can only accumulate and "
            f"will hit the position cap / 单边成交，仓位无法解开"))
    elif hi >= opt.min_fires and lo > 0 and hi / lo >= opt.skew_ratio:
        rich = "SELL entropy" if sell_n > buy_n else "BUY entropy"
        out.append(Alert(
            "one_sided", WARN, f"firing skewed toward {rich}",
            f"SELL {sell_n} / BUY {buy_n} minutes ({hi / lo:.1f}x) in "
            f"{recent.span_h:.1f}h — inventory drifts one way / 触发严重失衡"))

    # --- 3/4. band vs current volatility
    if recent.n >= opt.min_window_rows:
        if sell_n < opt.min_fires and buy_n < opt.min_fires:
            out.append(Alert(
                "no_signal", WARN, "band no longer reached",
                f"SELL {sell_n} / BUY {buy_n} minutes in {recent.span_h:.1f}h "
                f"(premium std {recent.std:.2f} bps) — the band is too wide "
                f"for this regime / 阈值过宽，几乎不触发"))
        elif max(sell_n, buy_n) > opt.overfire_frac * recent.n:
            side = "SELL" if sell_n > buy_n else "BUY"
            out.append(Alert(
                "overfiring", WARN, f"{side} fires almost continuously",
                f"SELL {sell_n} / BUY {buy_n} of {recent.n} minutes — the "
                f"band is too tight; expect adverse selection / 阈值过窄"))

    # --- 7. volatility regime shift vs the long baseline
    if baseline is not None and baseline.ok and baseline.std > 0.05 \
            and baseline.n >= opt.min_window_rows:
        ratio = recent.std / baseline.std
        if ratio >= opt.vol_ratio_hi or ratio <= opt.vol_ratio_lo:
            out.append(Alert(
                "volatility_shift", WARN,
                f"premium volatility {ratio:.1f}x baseline",
                f"recent std {recent.std:.2f} bps vs {baseline.std:.2f} over "
                f"{baseline.span_h:.0f}h — re-run tools/analyze.py, the whole "
                f"band needs retuning / 波动率切换"))

    # --- 8. execution quality (only when trades.csv exists)
    if trades and trades["n"] >= opt.min_trades:
        exp, fill = trades["exp"], trades["fill"]
        if exp > 0 and fill < exp * opt.fill_ratio_warn:
            out.append(Alert(
                "fill_quality", WARN, "realized edge below expectation",
                f"${fill:.2f} realized vs ${exp:.2f} expected over "
                f"{trades['n']} executions ({fill / exp * 100:.0f}%) — "
                f"slippage or adverse selection / 实际收益远低于预期"))
        t_lo, t_hi = min(trades["sell"], trades["buy"]), \
            max(trades["sell"], trades["buy"])
        if t_hi >= opt.min_trades and (t_lo == 0 or t_hi / t_lo >= opt.skew_ratio):
            out.append(Alert(
                "trade_skew", WARN, "executed trades are one-sided",
                f"sell_entropy {trades['sell']} / buy_entropy {trades['buy']} "
                f"in the window — real inventory is drifting / 实际成交单边"))
    return out


# ------------------------------------------------------------------- trades

def load_trades(path: str, hours: float, now: float) -> Optional[dict]:
    """Aggregate logs/trades.csv over the window (None when absent)."""
    if not os.path.exists(path):
        return None
    cutoff = now - hours * 3600 if hours > 0 else 0.0
    agg = {"n": 0, "sell": 0, "buy": 0, "exp": 0.0, "fill": 0.0}
    try:
        with open(path, newline="") as fh:
            for r in csv.DictReader(fh):
                try:
                    if float(r["ts"]) < cutoff or int(r["ok"]) != 1:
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

def render(recent: Stats, thr: Thresholds, sug: Thresholds, trades,
           alerts: List[Alert], opt) -> str:
    sell_n, buy_n = firings(recent, thr, opt.fees_bps)
    L = [f"=== entropy-arb monitor — {recent.n} min over {recent.span_h:.1f}h "
         f"({opt.csv}) ==="]
    L.append(f"premium   median {recent.median:+.2f}  mean {recent.mean:+.2f}  "
             f"std {recent.std:.2f}  p5 {recent.p5:+.2f}  p95 {recent.p95:+.2f} bps")
    L.append(f"config    midline {thr.midline_bps:+.2f}  upper {thr.upper_bps:.2f}  "
             f"lower {thr.lower_bps:.2f}   -> hurdles SELL >= "
             f"{thr.sell_hurdle:+.2f}  BUY >= {thr.buy_hurdle:+.2f} bps "
             f"(+{opt.fees_bps:.1f} fees)")
    L.append(f"firing    SELL entropy {sell_n} min   BUY entropy {buy_n} min")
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
    return "\n".join(L)


# ------------------------------------------------------- delivery + de-dupe

class AlertState:
    """Per-rule cooldown so a persistent condition does not spam every tick.
    Re-alerts when the cooldown lapses or the severity escalates."""

    def __init__(self, path: str, cooldown_sec: float) -> None:
        self.path = path
        self.cooldown = cooldown_sec
        self.state: Dict[str, dict] = {}
        try:
            with open(path) as fh:
                self.state = json.load(fh)
        except (OSError, ValueError):
            pass

    def filter(self, alerts: List[Alert], now: float) -> List[Alert]:
        fresh = []
        for a in alerts:
            prev = self.state.get(a.rule)
            if prev is None or now - prev.get("ts", 0) >= self.cooldown \
                    or _RANK[a.severity] > _RANK.get(prev.get("sev", INFO), 0):
                fresh.append(a)
                self.state[a.rule] = {"ts": now, "sev": a.severity}
        live = {a.rule for a in alerts}
        for rule in [r for r in self.state if r not in live]:
            del self.state[rule]          # cleared: next occurrence alerts again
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


def post_webhook(url: str, text: str, timeout: float = 10.0) -> None:
    body = json.dumps({"text": text}).encode()
    req = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read()
    except (urllib.error.URLError, OSError, ValueError) as e:
        print(f"monitor: webhook failed: {e}", file=sys.stderr)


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

def read_thresholds(path: str, opt) -> Thresholds:
    if opt.midline is not None:
        return Thresholds(opt.midline, opt.upper, opt.lower)
    import yaml
    with open(path) as fh:
        raw = yaml.safe_load(fh) or {}
    thr = raw.get("thresholds") or {}
    missing = [k for k in ("midline_bps", "upper_bps", "lower_bps")
               if k not in thr]
    if missing:
        raise SystemExit(f"monitor: {path} has no thresholds.{missing[0]} — "
                         f"pass --midline/--upper/--lower instead")
    return Thresholds(float(thr["midline_bps"]), float(thr["upper_bps"]),
                      float(thr["lower_bps"]))


def cycle(opt) -> int:
    opt.now = time.time()
    try:
        thr = read_thresholds(opt.config, opt)
    except FileNotFoundError:
        raise SystemExit(f"monitor: config '{opt.config}' not found — copy "
                         f"config.example.yaml, or pass --midline/--upper/"
                         f"--lower / 未找到配置文件")
    try:
        recent = summarize(load_rows(opt.csv, opt.hours, opt.min_samples, opt.now))
        base = summarize(load_rows(opt.csv, opt.baseline_hours, opt.min_samples,
                                   opt.now)) if opt.baseline_hours > 0 else None
    except FileNotFoundError:
        raise SystemExit(f"monitor: {opt.csv} not found — run the bot (even "
                         f"--record-only) first / 未找到采集数据")

    trades = load_trades(opt.trades_csv, opt.hours, opt.now)
    alerts = evaluate(recent, base, thr, trades, opt)
    sug = suggest(recent, opt.fees_bps) if recent.ok else thr

    state = AlertState(opt.state, opt.cooldown_sec)
    fresh = alerts if opt.no_cooldown else state.filter(alerts, opt.now)
    if not opt.no_cooldown:
        state.save()

    body = render(recent, thr, sug, trades, alerts, opt) if recent.ok else \
        "\n".join(f"[{a.severity}] {a.rule}: {a.title}\n        {a.detail}"
                  for a in alerts)
    if opt.json:
        print(json.dumps({
            "ts": opt.now,
            "window_hours": opt.hours,
            "minutes": recent.n,
            "premium": {"median": recent.median, "mean": recent.mean,
                        "std": recent.std, "p5": recent.p5, "p95": recent.p95},
            "config": thr.__dict__,
            "measured": sug.__dict__,
            "firing": dict(zip(("sell", "buy"), firings(recent, thr, opt.fees_bps)))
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
            post_webhook(opt.webhook, head + "\n" + body)
        if opt.exec_cmd:
            run_exec(opt.exec_cmd, fresh, head + "\n" + body)
    return _EXIT[max((a.severity for a in alerts), key=lambda s: _RANK[s])] \
        if alerts else 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="alert when recorded data says config.yaml has gone stale",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument("--csv", default="logs/minutes.csv")
    p.add_argument("--trades-csv", default="logs/trades.csv")
    p.add_argument("--config", default="config.yaml")
    p.add_argument("--state", default="logs/monitor_state.json",
                   help="cooldown bookkeeping")
    p.add_argument("--hours", type=float, default=6.0,
                   help="recent window to judge")
    p.add_argument("--baseline-hours", type=float, default=72.0,
                   help="long window for the volatility comparison (0 = off)")
    p.add_argument("--min-samples", type=int, default=10,
                   help="skip minutes with fewer fresh samples")
    p.add_argument("--fees-bps", type=float, default=0.0,
                   help="SUM of both venues' taker fees (~1.0 with tradexyz)")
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
    g.add_argument("--max-age-min", type=float, default=10.0)
    g.add_argument("--gap-frac", type=float, default=0.2)
    g.add_argument("--min-samples-mean", type=float, default=45.0)
    g.add_argument("--vol-ratio-hi", type=float, default=2.0)
    g.add_argument("--vol-ratio-lo", type=float, default=0.5)
    g.add_argument("--min-trades", type=int, default=5)
    g.add_argument("--fill-ratio-warn", type=float, default=0.6)
    # delivery
    d = p.add_argument_group("delivery")
    d.add_argument("--interval", type=float, default=0.0,
                   help="seconds between checks (0 = run once and exit)")
    d.add_argument("--cooldown-sec", type=float, default=6 * 3600,
                   help="per-rule re-alert cooldown")
    d.add_argument("--no-cooldown", action="store_true",
                   help="notify on every occurrence")
    d.add_argument("--webhook", help='POST {"text": ...} (Slack/Discord/飞书)')
    d.add_argument("--exec", dest="exec_cmd", metavar="CMD",
                   help="shell command; report on stdin, ARB_SEVERITY / "
                        "ARB_RULE / ARB_TITLE / ARB_COUNT in the environment")
    d.add_argument("--json", action="store_true", help="machine-readable output")
    d.add_argument("--quiet", action="store_true",
                   help="print only when something fires")
    return p


def main() -> None:
    opt = build_parser().parse_args()
    if opt.interval <= 0:
        sys.exit(cycle(opt))
    while True:
        try:
            cycle(opt)
        except SystemExit as e:
            print(f"monitor: {e}", file=sys.stderr)
        except Exception as e:                      # never die on one bad tick
            print(f"monitor: cycle failed: {e!r}", file=sys.stderr)
        try:
            time.sleep(opt.interval)
        except KeyboardInterrupt:
            return


if __name__ == "__main__":
    main()
