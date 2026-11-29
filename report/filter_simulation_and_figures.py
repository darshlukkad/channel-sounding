"""Filter simulation, field-data analysis and figures for the CMPE-286 report.

RangeFilter below is a line-for-line port of ios/MyApp/RangeFilter.swift.
Needs numpy and matplotlib.
Run: python filter_simulation_and_figures.py  (writes PNGs + results.json next to this file)
"""
import json
import math
from pathlib import Path

import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch, FancyArrowPatch

OUT = Path(__file__).parent
BLUE, ORANGE, AQUA = "#2a78d6", "#eb6834", "#1baf7a"   # validated categorical slots 1-3
INK, INK2, GRID = "#0b0b0b", "#52514e", "#d9d8d4"
plt.rcParams.update({
    "font.family": "serif", "font.serif": ["Liberation Serif"], "font.size": 8,
    "axes.edgecolor": INK2, "axes.labelcolor": INK, "xtick.color": INK2, "ytick.color": INK2,
    "axes.grid": True, "grid.color": GRID, "grid.linewidth": 0.5,
    "axes.spines.top": False, "axes.spines.right": False, "legend.frameon": False,
    "savefig.dpi": 300, "savefig.bbox": "tight", "savefig.pad_inches": 0.02,
})
COL_W = 3.45  # IEEE column width, inches


def median(v):
    s = sorted(v)
    m = len(s) // 2
    return (s[m - 1] + s[m]) / 2 if len(s) % 2 == 0 else s[m]


class RangeFilter:
    """Port of RangeFilter.swift. jump_threshold=inf disables the gate."""

    def __init__(self, median_window=7, process_noise=0.05, measurement_noise=0.04,
                 jump_threshold=1.0, rssi_flat_threshold=3.0, confirm_count=6, rssi_lookback=1.0):
        self.median_window, self.process_noise, self.measurement_noise = median_window, process_noise, measurement_noise
        self.jump_threshold, self.rssi_flat_threshold = jump_threshold, rssi_flat_threshold
        self.confirm_count, self.rssi_lookback = confirm_count, rssi_lookback
        self.window, self.estimate, self.variance, self.last_time = [], None, 0.0, None
        self.pending, self.rssi_history = [], []

    def _accept(self, value, t):
        self.estimate, self.variance, self.last_time, self.pending = value, self.measurement_noise, t, []

    def _record_rssi(self, rssi, t):
        if rssi is None:
            return
        self.rssi_history.append((t, rssi))
        self.rssi_history = [(tt, r) for tt, r in self.rssi_history if not (t - tt > self.rssi_lookback * 3)]

    def _rssi_flat(self, rssi, t):
        if rssi is None:
            return True
        ref = next(((tt, r) for tt, r in reversed(self.rssi_history) if t - tt >= self.rssi_lookback), None)
        if ref is None and self.rssi_history:
            ref = self.rssi_history[0]
        if ref is None:
            return True
        return abs(rssi - ref[1]) < self.rssi_flat_threshold

    def update(self, meters, rssi, t):
        self.window.append(meters)
        self.window = self.window[-self.median_window:]
        med = median(self.window)
        flat = self._rssi_flat(rssi, t)
        self._record_rssi(rssi, t)
        if self.estimate is None or self.last_time is None:
            self._accept(med, t)
            return med, False
        cur = self.estimate
        self.variance += self.process_noise * max(t - self.last_time, 0.001)
        self.last_time = t
        if abs(med - cur) > self.jump_threshold and flat:
            self.pending.append(med)
            if len(self.pending) < self.confirm_count:
                return cur, True
            if max(self.pending) - min(self.pending) > self.jump_threshold:
                self.pending.pop(0)
                return cur, True
            target = median(self.pending)
            self.window = list(self.pending)
            self._accept(target, t)
            return target, False
        if abs(med - cur) > self.jump_threshold:
            self._accept(med, t)
            return med, False
        self.pending = []
        gain = self.variance / (self.variance + self.measurement_noise)
        self.estimate = cur + gain * (med - cur)
        self.variance *= 1 - gain
        return self.estimate, False


# ---------------------------------------------------------------- simulation
RATE, DURATION, STEP_T, D0, D1 = 10.0, 30.0, 15.0, 2.0, 4.0
JITTER, P_OUT = 0.25, 0.06
RSSI_1M, PATH_N, RSSI_SIGMA, RSSI_DT, RSSI_ALPHA = -59.0, 2.0, 2.5, 0.5, 0.3


def simulate(rng, bursty):
    t = np.arange(0, DURATION, 1 / RATE)
    truth = np.where(t < STEP_T, D0, D1)
    meas = truth + rng.normal(0, JITTER, t.size)
    hit = np.zeros(t.size, bool)
    if bursty:   # one reflection path persists for 3-6 readings; ~6 % of readings affected
        i = 0
        while i < t.size:
            if rng.random() < P_OUT / 4.5:
                n = int(rng.integers(3, 7))
                meas[i:i + n] += rng.uniform(1.5, 4.5)
                hit[i:i + n] = True
                i += n
            else:
                i += 1
    else:
        hit = rng.random(t.size) < P_OUT
        meas[hit] += rng.uniform(1.5, 4.5, hit.sum())
    # RSSI read every 0.5 s and smoothed exactly like the app (EMA, weight 0.3).
    rssi_at, smoothed, next_read = [], None, 0.0
    for ti, di in zip(t, truth):
        while ti >= next_read:
            sample = RSSI_1M - 10 * PATH_N * math.log10(di) + rng.normal(0, RSSI_SIGMA)
            smoothed = sample if smoothed is None else smoothed + RSSI_ALPHA * (sample - smoothed)
            next_read += RSSI_DT
        rssi_at.append(smoothed)
    return t, truth, meas, rssi_at


VARIANTS = {
    "Raw reading": None,
    "Median of 7 only": "median",
    "Kalman only": dict(median_window=1, jump_threshold=math.inf),
    "Median + Kalman": dict(jump_threshold=math.inf),
    "Full filter (median + gate + Kalman)": dict(confirm_count=3),   # original app setting
    "Full filter, confirmCount = 6": dict(),                         # current app default
}


def run_variant(spec, t, meas, rssi):
    if spec is None:
        return meas.copy()
    if spec == "median":
        return np.array([median(meas[max(0, i - 6):i + 1]) for i in range(meas.size)])
    f = RangeFilter(**spec)
    return np.array([f.update(m, r, ti)[0] for ti, m, r in zip(t, meas, rssi)])


def metrics(t, truth, est):
    still = (t >= 2) & (t < STEP_T)
    err = est[still] - truth[still]
    after = t >= STEP_T
    inside = np.abs(est[after] - D1) <= 0.2
    settle = float(t[after][np.argmax(inside)] - STEP_T) if inside.any() else math.nan
    return math.sqrt(float(np.mean(err ** 2))), float(np.percentile(np.abs(err), 99)), settle


def monte_carlo(bursty, runs=300):
    rng = np.random.default_rng(286 + bursty)
    acc = {k: [] for k in VARIANTS}
    for _ in range(runs):
        t, truth, meas, rssi = simulate(rng, bursty)
        for name, spec in VARIANTS.items():
            acc[name].append(metrics(t, truth, run_variant(spec, t, meas, rssi)))
    out = {}
    for name, rows in acc.items():
        a = np.array(rows)
        out[name] = dict(rms=float(np.mean(a[:, 0])), p99=float(np.mean(a[:, 1])),
                         settle=float(np.nanmedian(a[:, 2])))
    return out


def sim_figure():
    rng = np.random.default_rng(11)   # a bursty run with ~18 multipath readings
    t, truth, meas, rssi = simulate(rng, bursty=True)
    shipped = run_variant(VARIANTS["Full filter (median + gate + Kalman)"], t, meas, rssi)
    tuned = run_variant(VARIANTS["Full filter, confirmCount = 6"], t, meas, rssi)
    fig, ax = plt.subplots(figsize=(COL_W, 2.2))
    ax.plot(t, meas, color="#9a9994", lw=0.5, marker="o", ms=1.4, label="Raw reading")
    ax.plot(t, truth, color=INK, lw=1, ls="--", label="True distance")
    ax.plot(t, shipped, color=ORANGE, lw=1.4, label="Filter, confirmCount = 3")
    ax.plot(t, tuned, color=BLUE, lw=2, label="Filter, confirmCount = 6")
    ax.set(xlabel="Time (s)", ylabel="Distance (m)", xlim=(0, DURATION), ylim=(0, 10.5))
    ax.legend(loc="upper left", ncol=2, fontsize=7, handlelength=1.6, columnspacing=1)
    fig.savefig(OUT / "fig_sim.png")
    plt.close(fig)


# ---------------------------------------------------------------- field data
# Transcribed from the app's screen recording in Channel-sounding_video_demo.mp4,
# one frame every 3 s while ranging: (time s, raw CS distance m, spread cm, smoothed RSSI dBm).
FIELD = [(3, 6.82, None, -59), (6, 6.38, 11, -62), (9, 6.15, 16, -65), (12, 6.18, 16, -63),
         (15, 5.11, 48, -64), (18, 4.64, 44, -64), (21, 4.76, 15, -63), (24, 4.97, 7, -61),
         (27, 5.04, 7, -59), (30, 4.46, 32, -62), (33, 4.20, 15, -62), (36, 4.62, 14, -64),
         (39, 4.56, 25, -63), (42, 4.71, 28, -61), (45, 3.42, 43, -62), (48, 3.48, 30, -59),
         (51, 3.67, 20, -58), (54, 3.34, 19, -60), (57, 3.66, 14, -60), (60, 2.37, 51, -55),
         (63, 2.12, 22, -53), (66, 2.11, 6, -52), (69, 1.50, 29, -50), (72, 1.32, 21, -47),
         (75, 1.40, 35, -48)]


def field_analysis():
    t = np.array([r[0] for r in FIELD], float)
    d = np.array([r[1] for r in FIELD])
    s = np.array([np.nan if r[2] is None else r[2] for r in FIELD])
    rssi = np.array([r[3] for r in FIELD], float)
    # Log-distance path loss fit: RSSI = P0 - 10 n log10(d)
    A = np.column_stack([np.ones_like(d), -10 * np.log10(d)])
    (p0, n), *_ = np.linalg.lstsq(A, rssi, rcond=None)
    resid = rssi - (p0 - 10 * n * np.log10(d))
    d_rssi = 10 ** ((p0 - rssi) / (10 * n))
    rel = np.abs(d_rssi - d) / d
    res = dict(samples=len(FIELD), d_min=float(d.min()), d_max=float(d.max()),
               spread_median_cm=float(np.nanmedian(s)), spread_min_cm=float(np.nanmin(s)),
               spread_max_cm=float(np.nanmax(s)), rssi_min=float(rssi.min()), rssi_max=float(rssi.max()),
               p0=float(p0), n=float(n), resid_sigma_db=float(np.std(resid, ddof=2)),
               r2=float(1 - np.sum(resid ** 2) / np.sum((rssi - rssi.mean()) ** 2)),
               rssi_inversion_median_rel_err=float(np.median(rel)), rssi_inversion_max_rel_err=float(rel.max()))

    fig, (a1, a2) = plt.subplots(2, 1, figsize=(COL_W, 3.15), gridspec_kw=dict(hspace=0.6))
    a1.errorbar(t, d, yerr=np.nan_to_num(s) / 100, fmt="o", ms=3, color=BLUE, ecolor="#8fb4e6",
                elinewidth=0.8, capsize=1.5)
    a1.set(xlabel="Time since ranging started (s)", ylabel="CS distance (m)", ylim=(0, 7.5), xlim=(0, 78))
    a1.set_title("(a) Raw Channel Sounding distance, ± spread", fontsize=8, loc="left")
    xs = np.linspace(1.2, 7.0, 100)
    a2.plot(d, rssi, "o", ms=3, color=BLUE, label="Measured")
    a2.plot(xs, p0 - 10 * n * np.log10(xs), color=ORANGE, lw=1.5, label=f"Log-distance fit, n = {n:.2f}")
    a2.set(xscale="log", xlabel="CS distance (m, log scale)", ylabel="RSSI (dBm)")
    a2.set_xticks([1.5, 2, 3, 4, 5, 6, 7], labels=["1.5", "2", "3", "4", "5", "6", "7"])
    a2.set_title("(b) RSSI against CS distance", fontsize=8, loc="left")
    a2.legend(loc="upper right", fontsize=7)
    fig.savefig(OUT / "fig_field.png")
    plt.close(fig)
    return res


# ---------------------------------------------------------------- explanatory figures
def pbr_figure():
    c = 299_792_458.0
    f = np.arange(2402, 2481, 1) * 1e6
    f = f[(f < 2425e6) | (f > 2427e6)]          # skip the guard channels around advertising channel 38
    fig, ax = plt.subplots(figsize=(COL_W, 1.8))
    for d, col, ls in [(1, BLUE, "-"), (3, ORANGE, "--"), (6, AQUA, ":")]:
        phase = 4 * np.pi * (f - f[0]) * d / c
        ax.plot((f - f[0]) / 1e6, phase, color=col, lw=1.6, ls=ls, label=f"d = {d} m")
    ax.set(xlabel="Frequency offset from 2402 MHz (MHz)", ylabel="Round-trip phase\nchange (rad)", xlim=(0, 78))
    ax.legend(loc="upper left", fontsize=7)
    fig.savefig(OUT / "fig_pbr.png")
    plt.close(fig)


def box(ax, x, y, w, h, title, lines, fc):
    ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0.01,rounding_size=0.03",
                                fc=fc, ec=INK2, lw=0.8))
    ax.text(x + w / 2, y + h - 0.055, title, ha="center", va="top", fontsize=8, weight="bold", color=INK)
    ax.text(x + w / 2, y + h - 0.13, "\n".join(lines), ha="center", va="top", fontsize=7, color=INK, linespacing=1.35)


def arrow(ax, y0, y1, label, style):
    ax.add_patch(FancyArrowPatch((0.2, y0), (0.2, y1), arrowstyle=style, mutation_scale=8, lw=1, color=INK2))
    ax.text(0.24, (y0 + y1) / 2, label, ha="left", va="center", fontsize=7, color=INK2, linespacing=1.3)


def arch_figure():
    fig, ax = plt.subplots(figsize=(COL_W, 3.3))
    ax.set(xlim=(0, 1), ylim=(-0.03, 1.63))
    ax.axis("off")
    box(ax, 0.06, 1.18, 0.88, 0.42, "Cloud layer (AWS)",
        ["Amazon API Gateway (REST, HTTPS)", "→ Kinesis Data Streams (PutRecord, key = accessoryId)",
         "→ downstream consumers"], "#eaf2fc")
    box(ax, 0.06, 0.58, 0.88, 0.42, "Gateway / edge layer (iPhone, initiator)",
        ["AccessorySetupKit pairing, Core Bluetooth CS session",
         "Median → RSSI jump gate → Kalman filter, calibration",
         "Core Location GPS fix, JSON report every 5 s"], "#fdeee7")
    box(ax, 0.06, 0.0, 0.88, 0.40, "Device layer (nRF54L15 DK, reflector)",
        ["Arm Cortex-M33, Zephyr RTOS / nRF Connect SDK",
         "CS reflector role, modes 0/1/2, up to 72 channels",
         "Ranging Service (RAS) responder, +8 dBm"], "#e8f6f0")
    arrow(ax, 0.405, 0.575, "BLE 6.0 Channel Sounding, encrypted link\nGATT Ranging Service (0x185B)", "<|-|>")
    arrow(ax, 1.005, 1.175, "HTTPS POST (JSON), every 5 s\nwhile ranging", "-|>")
    fig.savefig(OUT / "fig_arch.png")
    plt.close(fig)


if __name__ == "__main__":
    # Self-check of the port. A jump with flat RSSI is held until 6 medians agree;
    # the same jump with a 6 dB RSSI change is taken at once.
    f = RangeFilter()
    for i in range(20):
        f.update(2.0, -65.0, i * 0.1)
    flags = [f.update(5.0, -65.0, 2.0 + i * 0.1)[1] for i in range(8)]
    assert flags == [False] * 3 + [True] * 5, flags   # median moves on the 4th reading
    assert abs(f.estimate - 2.0) < 0.05
    assert f.update(5.0, -65.0, 2.8)[0] == 5.0         # 6th agreeing median is accepted
    g = RangeFilter()
    for i in range(20):
        g.update(2.0, -65.0, i * 0.1)
    outs = [g.update(5.0, -71.0, 2.0 + i * 0.1) for i in range(4)]
    assert outs[-1] == (5.0, False), outs

    results = {"isolated": monte_carlo(False), "bursty": monte_carlo(True), "field": field_analysis()}
    sim_figure(); pbr_figure(); arch_figure()
    (OUT / "results.json").write_text(json.dumps(results, indent=2))
    print(json.dumps(results, indent=2))
