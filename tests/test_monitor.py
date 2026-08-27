"""Monitor rules: drift, one-sided firing, band fit, data health, fills.

Run:  python3 -m pytest tests/  (or  python3 tests/test_monitor.py)
"""
import csv
import math
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from tools.monitor import (  # noqa: E402
    AlertState, Params, Stats, Thresholds, Windows, block_bootstrap_ci,
    build_parser, evaluate, firings, holdout, load_rows, load_trades,
    measure_midline, read_config, render, suggest, summarize)
from entropy_arb.recorder import HEADER  # noqa: E402

T0 = 1_700_000_000 // 60          # some minute boundary
E_SPREAD, H_SPREAD = 3.0, 1.2     # bps, split around each mid


def write_csv(path, prems, *, samples=60, start=T0, px=100.0, step=1):
    """Minute rows whose executable edges are consistent with `prems`."""
    with open(path, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(HEADER)
        for i, prem in enumerate(prems):
            h_bid, h_ask = px * (1 - H_SPREAD / 2e4), px * (1 + H_SPREAD / 2e4)
            e_mid = px * (1 + prem / 1e4)
            e_bid, e_ask = e_mid * (1 - E_SPREAD / 2e4), e_mid * (1 + E_SPREAD / 2e4)
            sell = (e_bid / h_ask - 1) * 1e4
            buy = (h_bid / e_ask - 1) * 1e4
            ts = (start + i * step) * 60
            w.writerow([ts, "x", f"{e_bid:.10g}", f"{e_ask:.10g}",
                        f"{h_bid:.10g}", f"{h_ask:.10g}",
                        prem, prem, prem, prem, prem, 0.0,
                        f"{sell:.4f}", f"{sell:.4f}",
                        f"{buy:.4f}", f"{buy:.4f}", samples])
    return path


def opts(**kw):
    o = build_parser().parse_args([])
    o.now = (T0 + 200) * 60          # "now" sits just past the fixtures
    o.csv = "logs/minutes.csv"
    o.fees_bps = 0.0                 # cycle() fills this in from config.yaml
    for k, v in kw.items():
        setattr(o, k, v)
    return o


def ev(st, base, thr, trades, o, params=None, long=None):
    """evaluate() over a Windows built from one short window (and, unless
    given, the same rows standing in for the long one)."""
    sug = suggest(st, o.fees_bps) if st.ok else thr
    w = Windows(recent=st, long=long if long is not None else st, baseline=base)
    return evaluate(w, thr, sug, params or Params(), trades, o)


def rules(alerts):
    return {a.rule for a in alerts}


def sev(alerts, rule):
    return next(a.severity for a in alerts if a.rule == rule)


# ------------------------------------------------------------------- loading

def test_load_and_summarize():
    path = os.path.join(tempfile.mkdtemp(), "m.csv")
    write_csv(path, [1.0, 3.0, 5.0, 7.0, 9.0])
    rows = load_rows(path, hours=0, min_samples=10, now=(T0 + 10) * 60)
    st = summarize(rows)
    assert st.n == 5
    assert abs(st.median - 5.0) < 1e-9
    assert abs(st.mean - 5.0) < 1e-9
    assert st.mean_samples == 60
    assert st.missing_frac == 0.0
    # sell edge is the premium minus both half-spreads; buy edge is its mirror
    assert abs(st.sell_max[-1] - (9.0 - E_SPREAD / 2 - H_SPREAD / 2)) < 0.05
    assert abs(st.buy_max[-1] - (-9.0 - E_SPREAD / 2 - H_SPREAD / 2)) < 0.05


def test_hours_window_and_min_samples():
    path = os.path.join(tempfile.mkdtemp(), "m.csv")
    write_csv(path, [1.0] * 10, samples=5)          # all below min_samples
    assert load_rows(path, 0, 10, now=(T0 + 10) * 60) == []
    write_csv(path, [1.0] * 120)
    now = (T0 + 120) * 60
    assert len(load_rows(path, hours=1.0, min_samples=10, now=now)) == 60


def test_missing_minutes_detected():
    path = os.path.join(tempfile.mkdtemp(), "m.csv")
    write_csv(path, [1.0] * 20, step=2)             # every other minute only
    st = summarize(load_rows(path, 0, 10, now=(T0 + 40) * 60))
    assert 0.45 < st.missing_frac < 0.55


# --------------------------------------------------------------------- rules

def test_firing_math_matches_engine_hurdles():
    st = Stats(n=3, sell_max=[5.0, 9.0, 12.0], buy_max=[0.0, 2.0, 4.0])
    thr = Thresholds(midline_bps=5.0, upper_bps=4.0, lower_bps=4.0)
    # SELL hurdle 9.0, BUY hurdle -1.0
    assert firings(st, thr, fees_bps=0.0) == (2, 3)
    assert firings(st, thr, fees_bps=1.0) == (1, 3)   # fees raise both hurdles


def test_midline_drift_warn_and_crit():
    path = os.path.join(tempfile.mkdtemp(), "m.csv")
    write_csv(path, [5.0] * 60)
    st = summarize(load_rows(path, 0, 10, now=(T0 + 60) * 60))
    o = opts(hours=0)
    o.now = (T0 + 60) * 60
    a = ev(st, None, Thresholds(2.5, 4.0, 4.0), None, o)
    assert sev(a, "midline_drift") == "WARN"
    assert "TOO LOW" in next(x for x in a if x.rule == "midline_drift").detail
    a = ev(st, None, Thresholds(10.0, 4.0, 4.0), None, o)
    assert sev(a, "midline_drift") == "CRIT"
    assert "TOO HIGH" in next(x for x in a if x.rule == "midline_drift").detail
    # a midline that matches the data raises nothing
    assert "midline_drift" not in rules(
        ev(st, None, Thresholds(5.0, 4.0, 4.0), None, o))


def test_one_sided_is_critical_only_on_a_long_enough_window():
    """Premium parked at +5: with midline 0 only SELL can ever fire. The
    verdict is CRIT only once the window is long enough to mean it."""
    o = opts(hours=0)
    thr = Thresholds(0.0, 1.0, 1.0)

    short_path = os.path.join(tempfile.mkdtemp(), "m.csv")
    write_csv(short_path, [5.0 + (i % 5) for i in range(60)])       # 1h
    short = summarize(load_rows(short_path, 0, 10, now=(T0 + 60) * 60))
    o.now = (T0 + 60) * 60
    a = ev(short, None, thr, None, o)
    assert sev(a, "one_sided") == "WARN"
    detail = next(x for x in a if x.rule == "one_sided").detail
    assert "PROVISIONAL" in detail

    long_path = os.path.join(tempfile.mkdtemp(), "m.csv")
    write_csv(long_path, [5.0 + (i % 5) for i in range(24 * 60)])   # 24h
    long = summarize(load_rows(long_path, 0, 10, now=(T0 + 24 * 60) * 60))
    o.now = (T0 + 24 * 60) * 60
    a = ev(short, None, thr, None, o, long=long)
    assert sev(a, "one_sided") == "CRIT"
    assert "BUY entropy never fires" in next(
        x for x in a if x.rule == "one_sided").title
    assert "PROVISIONAL" not in next(
        x for x in a if x.rule == "one_sided").detail


def test_skew_ratio_is_not_reported_on_a_short_window():
    """The milder ratio check is pure intraday noise below the bar."""
    path = os.path.join(tempfile.mkdtemp(), "m.csv")
    write_csv(path, [5.0 + (i % 9) - 2 for i in range(120)])        # 2h
    st = summarize(load_rows(path, 0, 10, now=(T0 + 120) * 60))
    o = opts(hours=0)
    o.now = (T0 + 120) * 60
    a = ev(st, None, Thresholds(3.0, 1.0, 3.0), None, o)
    one = [x for x in a if x.rule == "one_sided"]
    assert not one or "never fires" in one[0].title


def test_balanced_thresholds_are_quiet():
    path = os.path.join(tempfile.mkdtemp(), "m.csv")
    prems = [5.0 + 4.0 * (1 if i % 2 else -1) for i in range(60)]
    st = summarize(load_rows(path if write_csv(path, prems) else path, 0, 10,
                             now=(T0 + 60) * 60))
    o = opts(hours=0)
    o.now = (T0 + 60) * 60
    a = ev(st, None, Thresholds(5.0, 1.5, 1.5), None, o)
    assert rules(a) == set(), [x.title for x in a]


def test_band_too_wide_and_too_tight():
    path = os.path.join(tempfile.mkdtemp(), "m.csv")
    write_csv(path, [5.0 + (i % 3) * 0.1 for i in range(60)])
    st = summarize(load_rows(path, 0, 10, now=(T0 + 60) * 60))
    o = opts(hours=0)
    o.now = (T0 + 60) * 60
    assert "no_signal" in rules(ev(st, None, Thresholds(5.0, 50.0, 50.0),
                                         None, o))
    # midline 0 against a premium parked at +5: SELL clears its hurdle
    # every single minute
    assert "overfiring" in rules(ev(st, None, Thresholds(0.0, 1.0, 1.0),
                                          None, o))


def test_data_stale_short_circuits_everything():
    st = summarize(load_rows(write_csv(os.path.join(tempfile.mkdtemp(), "m.csv"),
                                       [5.0] * 60), 0, 10, now=(T0 + 60) * 60))
    o = opts(hours=0)
    o.now = (T0 + 60 + 120) * 60          # two hours later: nothing recorded
    a = ev(st, None, Thresholds(5.0, 4.0, 4.0), None, o)
    assert sev(a, "data_stale") == "CRIT"
    # empty window is critical on its own and suppresses the rest
    a = ev(Stats(), None, Thresholds(5.0, 4.0, 4.0), None, o)
    assert [x.rule for x in a] == ["data_stale"]


def test_data_quality_rules():
    path = os.path.join(tempfile.mkdtemp(), "m.csv")
    write_csv(path, [5.0] * 40, samples=20, step=3)
    st = summarize(load_rows(path, 0, 10, now=(T0 + 120) * 60))
    o = opts(hours=0)
    o.now = (T0 + 120) * 60
    got = rules(ev(st, None, Thresholds(5.0, 4.0, 4.0), None, o))
    assert "data_gaps" in got and "data_quality" in got


def test_volatility_shift_against_baseline():
    o = opts(hours=0)
    recent = Stats(n=60, std=6.0, span_h=1.0, sell_max=[], buy_max=[],
                   median=5.0, mean=5.0, mean_samples=60, last_ts=o.now)
    base = Stats(n=600, std=2.0, span_h=72.0, sell_max=[], buy_max=[],
                 median=5.0, mean=5.0, mean_samples=60, last_ts=o.now)
    a = ev(recent, base, Thresholds(5.0, 4.0, 4.0), None, o)
    assert "volatility_shift" in rules(a)
    base.std = 5.5                                  # comparable regime
    assert "volatility_shift" not in rules(
        ev(recent, base, Thresholds(5.0, 4.0, 4.0), None, o))


def test_fill_quality_and_trade_skew():
    o = opts(hours=0)
    st = Stats(n=60, std=3.0, span_h=1.0, median=5.0, mean=5.0,
               mean_samples=60, last_ts=o.now,
               sell_max=[9.0] * 30 + [0.0] * 30, buy_max=[2.0] * 30 + [0.0] * 30)
    thr = Thresholds(5.0, 4.0, 4.0)
    poor = {"n": 20, "sell": 10, "buy": 10, "exp": 100.0, "fill": 20.0}
    assert "fill_quality" in rules(ev(st, None, thr, poor, o))
    good = {"n": 20, "sell": 10, "buy": 10, "exp": 100.0, "fill": 95.0}
    assert "fill_quality" not in rules(ev(st, None, thr, good, o))
    skewed = {"n": 20, "sell": 20, "buy": 0, "exp": 100.0, "fill": 95.0}
    assert "trade_skew" in rules(ev(st, None, thr, skewed, o))


def test_load_trades_filters_window_and_failures():
    path = os.path.join(tempfile.mkdtemp(), "t.csv")
    now = 1_700_000_000.0
    with open(path, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["ts", "direction", "exp_edge_usd", "fill_edge_usd", "ok"])
        w.writerow([now - 100, "sell_entropy", "1.0", "0.9", 1])
        w.writerow([now - 200, "buy_entropy", "2.0", "1.8", 1])
        w.writerow([now - 300, "sell_entropy", "5.0", "0.0", 0])   # failed
        w.writerow([now - 99999, "sell_entropy", "9.0", "9.0", 1])  # too old
    got = load_trades(path, hours=1.0, now=now)
    assert got == {"n": 2, "sell": 1, "buy": 1, "exp": 3.0, "fill": 2.7}
    assert load_trades(path + ".missing", 1.0, now) is None


# ------------------------------------------------------- statistical honesty

def test_bootstrap_ci_brackets_the_median_and_is_deterministic():
    vals = [5.0 + (i % 7) - 3 for i in range(300)]
    lo, hi = block_bootstrap_ci(vals)
    assert lo <= pctl_median(vals) <= hi
    assert (lo, hi) == block_bootstrap_ci(vals)      # fixed seed: no flapping
    # a short series cannot support an interval
    assert all(math.isnan(x) for x in block_bootstrap_ci(vals[:10]))


def pctl_median(v):
    v = sorted(v)
    return v[len(v) // 2] if len(v) % 2 else (v[len(v) // 2 - 1]
                                              + v[len(v) // 2]) / 2


def test_drift_cannot_reach_crit_without_an_interval():
    """A window too short to bound the median is exactly the regime the 65%
    false alarm rate came from. It may warn; it may not shout CRIT."""
    o = opts(hours=0)
    tiny = Stats(n=8, span_h=0.13, median=9.0, mean=9.0, std=1.0,
                 mean_samples=60, last_ts=o.now, prem=[9.0] * 8,
                 sell_max=[9.0] * 8, buy_max=[2.0] * 8)
    assert all(math.isnan(x) for x in tiny.median_ci())
    # long window unusable -> struct falls back to the tiny recent one
    a = evaluate(Windows(recent=tiny, long=Stats()), Thresholds(0.0, 4.0, 4.0),
                 Thresholds(9.0, 4.0, 4.0), Params(), None, o)
    drift = next(x for x in a if x.rule == "midline_drift")
    assert drift.severity == "WARN"          # +9 bps would otherwise be CRIT
    assert "PROVISIONAL" in drift.detail
    assert "nan" not in drift.detail         # never print a nan interval


def test_drift_is_suppressed_while_config_sits_inside_the_interval():
    """A gap the window is too noisy to resolve is not a drift alert."""
    import random as _r
    rng = _r.Random(11)
    path = os.path.join(tempfile.mkdtemp(), "m.csv")
    write_csv(path, [rng.gauss(5.0, 25.0) for _ in range(200)])
    st = summarize(load_rows(path, 0, 10, now=(T0 + 200) * 60))
    o = opts(hours=0)
    o.now = (T0 + 200) * 60
    lo, hi = st.median_ci()
    assert hi - lo > 2 * o.drift_warn, (lo, hi)   # genuinely undecidable

    # a value at least drift_warn away from the median but still inside the
    # interval — take whichever side of the (asymmetric) interval has room
    gap = o.drift_warn + 0.1
    inside = st.median - gap if st.median - gap >= lo else st.median + gap
    assert lo <= inside <= hi and abs(inside - st.median) >= o.drift_warn
    assert "midline_drift" not in rules(ev(st, None, Thresholds(inside, 4, 4),
                                           None, o))
    outside = hi + 10.0                           # material AND resolvable
    assert "midline_drift" in rules(ev(st, None, Thresholds(outside, 4, 4),
                                       None, o))


def test_structural_rules_read_the_long_window():
    """one_sided must judge on the long window even when the short one is
    lopsided — that skew is what a 6h window looks like in a normal day."""
    path = os.path.join(tempfile.mkdtemp(), "m.csv")
    short = summarize(load_rows(write_csv(path, [12.0] * 40), 0, 10,
                                now=(T0 + 40) * 60))
    path2 = os.path.join(tempfile.mkdtemp(), "m.csv")
    long = summarize(load_rows(write_csv(path2, [5.0 + 8.0 * (1 if i % 2 else -1)
                                                 for i in range(400)]), 0, 10,
                               now=(T0 + 400) * 60))
    o = opts(hours=0)
    o.now = (T0 + 400) * 60
    thr = Thresholds(5.0, 1.0, 1.0)
    # short window alone: SELL only -> would look one-sided
    s_only, b_only = firings(short, thr, 0.0)
    assert b_only == 0 and s_only > 0
    # with the long window supplying the structural view, it is not
    assert "one_sided" not in rules(ev(short, None, thr, None, o, long=long))


def test_holdout_is_out_of_sample():
    path = os.path.join(tempfile.mkdtemp(), "m.csv")
    write_csv(path, [5.0 + (i % 13) - 6 for i in range(260)])
    rows = load_rows(path, 0, 10, now=(T0 + 300) * 60)
    got = holdout(rows, fees_bps=0.0)
    assert got is not None
    fitted, (sell, buy), n_test = got
    assert n_test == len(rows) - len(rows) // 2
    # thresholds were fitted on the first half only
    assert fitted.midline_bps == measure_midline(summarize(rows[:len(rows) // 2]))
    assert holdout(rows[:50], 0.0) is None      # too short to split


# ------------------------------------------------------------------ remedies

def test_every_alert_carries_an_action():
    """No rule may fire without telling the reader what to change."""
    path = os.path.join(tempfile.mkdtemp(), "m.csv")
    write_csv(path, [5.0 + (i % 7) - 3 for i in range(70)], samples=20, step=3)
    st = summarize(load_rows(path, 0, 10, now=(T0 + 210) * 60))
    o = opts(hours=0)
    o.now = (T0 + 210) * 60
    trades = {"n": 20, "sell": 20, "buy": 0, "exp": 100.0, "fill": 10.0}
    got = ev(st, None, Thresholds(0.0, 1.0, 1.0), trades, o)
    assert len(got) >= 4, [a.rule for a in got]
    for a in got:
        assert a.action, a.rule


def test_actions_name_the_numbers_to_type():
    path = os.path.join(tempfile.mkdtemp(), "m.csv")
    write_csv(path, [5.0] * 60)
    st = summarize(load_rows(path, 0, 10, now=(T0 + 60) * 60))
    o = opts(hours=0)
    o.now = (T0 + 60) * 60
    a = ev(st, None, Thresholds(0.0, 4.0, 4.0), None, o)
    drift = next(x for x in a if x.rule == "midline_drift")
    assert "midline_bps: 0 -> 5" in drift.action
    # the quoted hurdles are what the engine would use after the change
    assert "SELL >= +9.00" in drift.action and "BUY >= -1.00" in drift.action
    # fill_quality halves the configured clip size, not a hardcoded one
    st2 = Stats(n=60, std=3.0, span_h=1.0, median=5.0, mean=5.0,
                mean_samples=60, last_ts=o.now, sell_max=[9.0] * 60,
                buy_max=[2.0] * 60)
    poor = {"n": 20, "sell": 10, "buy": 10, "exp": 100.0, "fill": 10.0}
    fq = next(x for x in ev(st2, None, Thresholds(5.0, 4.0, 4.0), poor, o,
                            Params(take_fraction=0.4, max_order_notional=800))
              if x.rule == "fill_quality")
    assert "take_fraction 0.4 -> 0.2" in fq.action
    assert "max_order_notional_usd 800 -> 400" in fq.action


def test_trade_skew_remedy_is_never_a_no_op():
    """Every branch of the ladder remedy must name a change that changes
    something — 'floor_frac 0 -> 0' is not a fix."""
    o = opts(hours=0)
    st = Stats(n=60, std=3.0, span_h=1.0, median=5.0, mean=5.0,
               mean_samples=60, last_ts=o.now, prem=[5.0] * 60,
               sell_max=[9.0] * 60, buy_max=[2.0] * 60)
    thr = Thresholds(5.0, 4.0, 4.0)
    skewed = {"n": 20, "sell": 20, "buy": 0, "exp": 100.0, "fill": 95.0}

    def action(params):
        return next(x for x in ev(st, None, thr, skewed, o, params)
                    if x.rule == "trade_skew").action

    # config.example.yaml ships floor_frac: 0 — the ladder is already fully on
    a0 = action(Params(floor_frac=0.0, scale_bps=10.0))
    assert "floor_frac 0 -> 0" not in a0
    assert "scale_bps 10 -> 20" in a0
    # a positive floor can be lowered
    a1 = action(Params(floor_frac=0.5, scale_bps=10.0))
    assert "floor_frac 0.5 -> 0.25" in a1
    # ladder disabled entirely -> say so rather than doubling zero
    a2 = action(Params(floor_frac=0.0, scale_bps=0.0))
    assert "scale_bps 0 -> 0" not in a2
    assert "OFF" in a2


def test_fees_default_to_the_configured_taker_fees():
    """A forgotten ~1 bp on a tradexyz hedge moves every firing count, so the
    fee comes from config.yaml rather than from the caller's memory."""
    import textwrap
    d = tempfile.mkdtemp()
    cfg = os.path.join(d, "config.yaml")
    with open(cfg, "w") as fh:
        fh.write(textwrap.dedent("""
            thresholds:
              midline_bps: 5.0
              upper_bps: 4.0
              lower_bps: 4.0
            entropy:
              taker_fee_bps: 0.0
            hedge:
              taker_fee_bps: 1.0
        """))
    o = opts()
    thr, params, fees = read_config(cfg, o)
    assert thr.midline_bps == 5.0
    assert fees == 1.0                       # summed across both venues
    # and the parser no longer pretends zero is the answer
    assert build_parser().parse_args([]).fees_bps is None

    # that 1 bp is enough to flip a firing count sitting near the hurdle:
    # SELL needs 9.0, so 9.4 clears it pre-fee and misses it net of fees
    st = Stats(n=2, sell_max=[9.4, 9.4], buy_max=[-5.0, -5.0])
    assert firings(st, thr, 0.0) == (2, 0)
    assert firings(st, thr, fees) == (0, 0)


def test_report_flags_firings_as_an_upper_bound():
    """The replay cannot charge the inventory ladder, so it must not read as
    if it were the engine's own count."""
    o = opts(hours=0)
    path = os.path.join(tempfile.mkdtemp(), "m.csv")
    write_csv(path, [5.0] * 60)
    st = summarize(load_rows(path, 0, 10, now=(T0 + 60) * 60))
    o.now = (T0 + 60) * 60
    thr = Thresholds(5.0, 4.0, 4.0)
    body = render(Windows(st, st), thr, suggest(st, 0.0), None, [], None, o,
                  Params(floor_frac=0.0, scale_bps=10.0))
    assert "UPPER BOUND" in body
    assert "inventory.scale_bps 10" in body
    # ladder off -> no caveat to make
    body_off = render(Windows(st, st), thr, suggest(st, 0.0), None, [], None, o,
                      Params(scale_bps=0.0))
    assert "UPPER BOUND" not in body_off


def test_suggestion_block_is_withheld_on_untrustworthy_data():
    o = opts(hours=0)
    path = os.path.join(tempfile.mkdtemp(), "m.csv")
    # clean data -> a signal alert gets a ready-to-paste block
    write_csv(path, [5.0 + (i % 9) - 4 for i in range(90)])
    st = summarize(load_rows(path, 0, 10, now=(T0 + 90) * 60))
    o.now = (T0 + 90) * 60
    thr = Thresholds(0.0, 1.0, 1.0)
    body = render(Windows(st, st), thr, suggest(st, 0.0), None,
                  ev(st, None, thr, None, o), None, o)
    assert "suggested config.yaml" in body
    # too few rows to hold out -> the in-sample count must say so explicitly
    assert "in-sample only, NOT validation" in body

    # same signal problem, but the window is full of gaps -> no suggestion
    write_csv(path, [5.0 + (i % 9) - 4 for i in range(90)], samples=20, step=3)
    st2 = summarize(load_rows(path, 0, 10, now=(T0 + 270) * 60))
    o.now = (T0 + 270) * 60
    alerts = ev(st2, None, thr, None, o)
    assert rules(alerts) & {"data_gaps", "data_quality"}
    body2 = render(Windows(st2, st2), thr, suggest(st2, 0.0), None, alerts,
                   None, o)
    assert "suggested config.yaml" not in body2
    assert "cannot be trusted to retune on" in body2


# ------------------------------------------------------------ suggest/cooldown

def test_suggest_reproduces_analyze_shape():
    path = os.path.join(tempfile.mkdtemp(), "m.csv")
    write_csv(path, [5.0 + (i % 11) - 5 for i in range(110)])
    st = summarize(load_rows(path, 0, 10, now=(T0 + 200) * 60))
    s = suggest(st, fees_bps=0.0)
    assert abs(s.midline_bps - 5.0) < 0.6
    assert s.upper_bps >= 1.0 and s.lower_bps >= 1.0


def test_cooldown_suppresses_then_escalates():
    path = os.path.join(tempfile.mkdtemp(), "state.json")
    a_warn = [type("A", (), {"rule": "midline_drift", "severity": "WARN"})()]
    st = AlertState(path, cooldown_sec=3600)
    assert len(st.filter(a_warn, 1000.0)) == 1
    st.save()
    st = AlertState(path, cooldown_sec=3600)
    assert st.filter(a_warn, 1600.0) == []            # inside the cooldown
    a_crit = [type("A", (), {"rule": "midline_drift", "severity": "CRIT"})()]
    assert len(st.filter(a_crit, 1700.0)) == 1        # escalation always fires
    st.save()
    # condition clears -> state forgets it -> next occurrence alerts again
    st = AlertState(path, cooldown_sec=3600)
    assert st.filter([], 1800.0) == []
    st.save()
    assert len(AlertState(path, 3600).filter(a_warn, 1900.0)) == 1


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"{name:50s} OK")
