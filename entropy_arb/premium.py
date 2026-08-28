"""Premium statistics shared by tools/analyze.py and tools/monitor.py.

Both tools answer the same question from the same CSV — analyze.py once, by
hand, when you are choosing thresholds; monitor.py on a schedule, to tell you
when the ones you chose stopped being right. They therefore have to agree on
what "the premium" is, so the definitions live here rather than in each tool:
two implementations of one median drift apart, and the disagreement surfaces
as an alert that contradicts the analysis it told you to run.

Definitions match entropy_arb/recorder.py's columns and the engine's hurdles:

    premium    = (entropy_mid / hedge_mid - 1) * 1e4
    sell_edge  = (entropy_bid / hedge_ask - 1) * 1e4   fires vs midline+upper
    buy_edge   = (hedge_bid / entropy_ask - 1) * 1e4   fires vs lower-midline

All edges are PRE-fee, as recorded; every hurdle here is net-of-fee, as the
engine applies it, so fees are added before a comparison.
"""
from __future__ import annotations

import csv
import math
import random
import time
from dataclasses import dataclass, field
from typing import List, Optional, Tuple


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
