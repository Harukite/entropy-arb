#!/usr/bin/env python3
"""Analyze recorded minute data and suggest config.yaml thresholds.

Reads the CSV written by the built-in recorder (logs/minutes.csv by default)
and prints:

  * the premium distribution (midline candidates),
  * how often each candidate upper/lower band would have fired,
  * a ready-to-paste `thresholds:` snippet.

分析机器人自动采集的分钟级盘口数据，输出溢价分布、各档阈值的触发频率，
以及可直接粘贴进 config.yaml 的 thresholds 建议值。

Usage:
    python3 tools/analyze.py                    # logs/minutes.csv
    python3 tools/analyze.py --csv path.csv --hours 24 --min-samples 10
"""
from __future__ import annotations

import argparse
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from entropy_arb.premium import (  # noqa: E402
    CANDIDATE_BANDS, MIDLINE_MIN_HOURS, load_rows, measure_midline, pctl,
    rooms, suggest, summarize)


def config_fees(path: str) -> float:
    """Both venues' taker fees, summed, from config.yaml.

    Recorded edges are pre-fee and every threshold is net-of-fee, so a
    forgotten ~1 bp on a tradexyz hedge shifts every firing count in the table
    below. Reading it from the config the bot runs on removes the footgun; a
    missing file just means the zero-fee default.
    """
    try:
        import yaml
        with open(path) as fh:
            raw = yaml.safe_load(fh) or {}
    except (OSError, ImportError):
        return 0.0
    return sum(float((raw.get(v) or {}).get("taker_fee_bps", 0.0))
               for v in ("entropy", "hedge"))


def main() -> None:
    p = argparse.ArgumentParser(description="suggest thresholds from recorded "
                                            "minute data")
    p.add_argument("--csv", default="logs/minutes.csv")
    p.add_argument("--config", default="config.yaml",
                   help="read both venues' taker fees from here")
    p.add_argument("--hours", type=float, default=0.0,
                   help="only use the last N hours (0 = all data)")
    p.add_argument("--min-samples", type=int, default=10,
                   help="skip minutes with fewer fresh samples than this")
    p.add_argument("--fees-bps", type=float, default=None,
                   help="SUM of both venues' taker fees in bps; recorded "
                        "edges are pre-fee, so this is subtracted before "
                        "counting firings. Default: read from --config, so "
                        "the table matches the bot you actually run")
    args = p.parse_args()

    try:
        rows = load_rows(args.csv, args.hours, args.min_samples)
    except FileNotFoundError:
        print(f"{args.csv} not found — run the bot (even --record-only) to "
              f"collect data first / 未找到数据文件，请先运行机器人采集数据",
              file=sys.stderr)
        sys.exit(1)
    if len(rows) < 30:
        print(f"only {len(rows)} usable minute(s) in {args.csv} — collect at "
              f"least a few hours before trusting the numbers / 数据太少，"
              f"建议至少采集数小时", file=sys.stderr)
        if not rows:
            sys.exit(1)

    fees = config_fees(args.config) if args.fees_bps is None else args.fees_bps
    src = f"from {args.config}" if args.fees_bps is None else "from --fees-bps"
    st = summarize(rows)

    print(f"\n=== {args.csv}: {st.n} minutes over {st.span_h:.1f}h ===\n")
    print("premium of Entropy over hedge, minute close (bps) / "
          "Entropy 相对对冲腿的溢价:")
    print(f"  mean {st.mean:+.2f}   std {st.std:.2f}   median {st.median:+.2f}")
    prem = sorted(st.prem)
    print(f"  p5 {st.p5:+.2f}   p25 {pctl(prem, 25):+.2f}   "
          f"p75 {pctl(prem, 75):+.2f}   p95 {st.p95:+.2f}")
    ci_lo, ci_hi = st.median_ci()
    if not math.isnan(ci_lo):
        print(f"  median 95% CI {ci_lo:+.2f}..{ci_hi:+.2f} (block bootstrap) "
              f"— the midline below is only as sharp as this / 中枢的可信区间")

    midline = measure_midline(st)
    sell_room, buy_room = rooms(st, fees, midline)
    sell_room.sort(reverse=True)
    buy_room.sort(reverse=True)

    print(f"\nwith midline_bps = {midline:+.1f} (median) and {fees:.1f} bps "
          f"round-trip taker fees ({src}), minutes each band would have "
          f"fired / 各档净阈值触发的分钟数:")
    print(f"  {'band bps':>9} | {'SELL entropy':>17} | {'BUY entropy':>17}")
    print(f"  {'':>9} | {'minutes':>8} {'per day':>8} | "
          f"{'minutes':>8} {'per day':>8}")
    per_day = 24.0 / st.span_h if st.span_h > 0 else 0.0
    for t in CANDIDATE_BANDS:
        s_hits = sum(1 for x in sell_room if x >= t)
        b_hits = sum(1 for x in buy_room if x >= t)
        print(f"  {t:>9.1f} | {s_hits:>8} {s_hits * per_day:>8.1f} | "
              f"{b_hits:>8} {b_hits * per_day:>8.1f}")
    print("  ^ an UPPER BOUND: this replay cannot charge the engine's "
          "inventory ladder / 未含库存阶梯，实盘触发只会更少")

    sug = suggest(st, fees, midline)
    print(f"""
suggested starting point (fires ~10% of minutes, already net of the
{fees:.1f} bps fees; a full round trip nets >= upper+lower bps after fees) /
建议起点（约 10% 的分钟触发；已扣除 {fees:.1f} bps 手续费，
一次完整往返扣费后净赚 >= upper+lower bps）:

thresholds:
  midline_bps: {sug.midline_bps}
  upper_bps: {sug.upper_bps}
  lower_bps: {sug.lower_bps}

Pick upper/lower from the table above rather than taking these as given — the
band IS the trade-off between how often you fire and what each round trip
earns. / 请对照上表自行选择带宽：带宽本身就是「触发频率」与「每次往返收益」
之间的取舍。""")

    if st.span_h < MIDLINE_MIN_HOURS:
        print(f"""
WARNING: {st.span_h:.1f}h of data. Rolling-window measurement on this repo's
own data shows a midline fitted on a short window is dominated by intraday
drift, not by sampling noise — a band derived from it is already lopsided by
the next window. Collect {MIDLINE_MIN_HOURS:.0f}h+ before trading these. /
警告：数据仅 {st.span_h:.1f} 小时。短窗口拟合的中枢主要反映日内漂移而非真实
中枢，据此设定的带宽在下一个窗口就会失衡。建议采集满 {MIDLINE_MIN_HOURS:.0f}
小时以上再使用。""")

    print("""
Then keep them current automatically:
    python3 tools/monitor.py --interval 3600
which replays THESE thresholds against new data and alerts when they stop
fitting. / 之后用 monitor.py 定时回放这组阈值，失效时自动告警。
""")


if __name__ == "__main__":
    main()
