#!/usr/bin/env python3
"""Fit the lens-calibration constants of a camera stint (allsky_units.LENS_CAL) from clear frames of reduced nights.

The per-frame astrometry (allsky_reduce.refine_astrometry) fits seven numbers: centre, rotation vector, plate scale
and k1. The theta^5 radial term (k2) and the sensor tilt (t1, t2) are static properties of a lens on a body that one
frame cannot constrain, so they are fitted here from many frames at once and entered in LENS_CAL by hand, under
the stint's key: the tilt changes when the same body + lens is re-mounted.

For each night: FRAMES clear dark frames, evenly spaced (sun < -18 deg, solved, frac_det_alt30_V5 > FRAC, moon down
unless --moon). Stars are those of the per-frame astrometry (V < 4, alt > 12 deg, away from the moon), each paired
with the nearest detection within 3 px of the position the night's own per-frame solution predicts. One solution
shared by all the frames is then fitted three times: the seven numbers ("k1"), with k2 free ("k2"), and with k2 and
the tilt free ("k2+tilt"). With --const K2,T1,T2 those three are held at the given values and only the seven are
fitted: how well one set of constants describes this night.

A shared solution needs a camera that does not move during the night. On a night when the zoom creeps or the
allskycam is handled (often the first night of a stint) the shared fit is poor whatever the model. --per-frame fits
the seven numbers of each frame separately, as the pipeline does, without the constants ("rms_frame_k1") and with
--const ("rms_frame_const"), and prints the median over the frames.

Usage: fit_lens_cal.py [--frames 30] [--frac 0.97] [--moon] [--const K2,T1,T2] [--per-frame] [--out FILE.csv]
                       [--workers 8] DAY_OBS[:HH:MM-HH:MM] ...
Prints one line per night; the rms values are 2-D, in green-plane px, over all matches.
Nothing is written to ALLSKY_OUT.
"""

import argparse
import json
from concurrent.futures import ProcessPoolExecutor

import numpy as np
import pandas as pd
from scipy.optimize import least_squares
from scipy.spatial import cKDTree

import allsky_reduce as R

OUT = R.OUT
V_MAX, ALT_MIN, TOL = (
    4.0,
    12.0,
    3.0,
)  # as refine_astrometry's bright sample and final match radius
X_SCALE = np.array([1, 1, 1e-3, 1e-3, 1e-3, 1, 1e-2, 1e-3, 1e-3, 1e-3])
MODELS = {"k1": list(range(7)), "k2": list(range(8)), "k2+tilt": list(range(10))}


def load(day, window, n_frames, frac, moon):
    """Matched bright stars of the night's clear frames: alt, az, detected x, y; plus the night solution."""
    fr = pd.read_parquet(OUT / "frames" / f"{day}.parquet")
    fr = fr[(fr.reduced == True) & (fr.sun_alt < -18) & (fr.ast_mode != "failed")]
    fr = fr[fr.frac_det_alt30_V5 > frac]
    if not moon:
        fr = fr[fr.moon_alt < -5]
    if window:
        hm = pd.to_datetime(fr.t_mid).dt.strftime("%H:%M")
        a, b = window.split("-")
        fr = fr[(hm >= a) & (hm < b)] if a < b else fr[(hm >= a) | (hm < b)]
    if len(fr) < 5:
        return None
    fr = fr.iloc[np.linspace(0, len(fr) - 1, min(n_frames, len(fr))).astype(int)]
    seqs = [int(s) for s in fr.seq]
    m = pd.read_parquet(
        OUT / "matches" / f"{day}.parquet", filters=[("seq", "in", seqs)]
    )
    m = m[(m.Vmag < V_MAX) & (m.alt > ALT_MIN)]
    if "moon_sep" in m:
        m = m[m.moon_sep > R.MOON_EXCL_DEG]
    c = pd.read_parquet(
        OUT / "catalogs" / f"{day}.parquet",
        filters=[("seq", "in", seqs)],
        columns=["seq", "x", "y"],
    )
    rows = []
    for s in seqs:
        mm, cc = m[m.seq == s], c[c.seq == s]
        if not len(mm) or not len(cc):
            continue
        d, i = cKDTree(cc[["x", "y"]].values).query(
            mm[["x", "y"]].values, distance_upper_bound=TOL
        )
        ok = np.isfinite(d)
        rows.append(
            np.c_[
                mm.alt.values[ok],
                mm.az.values[ok],
                cc.x.values[i[ok]],
                cc.y.values[i[ok]],
            ]
        )
    sol = json.load(open(OUT / "calib" / "astrometry" / f"{day}.json"))
    return rows, sol, str(fr.unit.iloc[0])


def fit(p0, free, alt, az, X, Y, flip):
    """Least squares over the free indices of the 10-number solution vector; returns (p, rms)."""

    def res(q):
        p = p0.copy()
        p[free] = q
        x, y = R.project(p, alt, az, flip)
        return np.r_[x - X, y - Y]

    r = least_squares(res, p0[free], loss="soft_l1", f_scale=2.0, x_scale=X_SCALE[free])
    p = p0.copy()
    p[free] = r.x
    d = res(r.x)
    return p, float(np.sqrt(2 * np.mean(d**2)))


def night(args):
    spec, n_frames, frac, moon, const, per_frame = args
    day, _, window = spec.partition(":")
    day = int(day)
    try:
        got = load(day, window, n_frames, frac, moon)
    except FileNotFoundError as e:
        return dict(day_obs=day, error=f"missing {e.filename}")
    if got is None:
        return dict(day_obs=day, error="fewer than 5 clear frames")
    frames, sol, unit = got
    alt, az, X, Y = np.vstack(frames).T
    nf = len(frames)
    flip = sol["flip"]
    p0 = R.p_from_sol(
        {k: v for k, v in sol.items() if k != "sensor_tilt"}
    )  # the night's own seven numbers and k2, no tilt
    row = dict(day_obs=day, unit=unit, frames=nf, matches=len(X))
    if per_frame:
        for name, c in (("k1", np.zeros(3)), ("const", const)):
            if c is None:
                continue
            q = p0.copy()
            q[7:] = c
            rms = [fit(q, MODELS["k1"], *f.T, flip)[1] for f in frames if len(f) >= 30]
            row[f"rms_frame_{name}"] = float(np.median(rms)) if rms else np.nan
        return row
    if const is not None:
        p0[7:] = const
        p, row["rms_const"] = fit(p0, MODELS["k1"], alt, az, X, Y, flip)
    else:
        p0[7:] = 0.0
        for name, free in MODELS.items():
            p, row[f"rms_{name}"] = fit(p0, free, alt, az, X, Y, flip)
            if name == "k2":
                row["k2_alone"] = p[7]
    row.update(
        f=p[5],
        k1=p[6],
        k2=p[7],
        t1=p[8],
        t2=p[9],
        tilt_deg=float(np.degrees(np.hypot(p[8], p[9]))),
        tilt_dir=float(np.degrees(np.arctan2(p[9], p[8]))),
    )
    return row


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("nights", nargs="+", help="DAY_OBS or DAY_OBS:HH:MM-HH:MM (UTC)")
    ap.add_argument("--frames", type=int, default=30)
    ap.add_argument("--frac", type=float, default=0.97)
    ap.add_argument(
        "--moon", action="store_true", help="also use frames with the moon up"
    )
    ap.add_argument(
        "--const", help="K2,T1,T2 held fixed (only the seven numbers are fitted)"
    )
    ap.add_argument(
        "--per-frame",
        action="store_true",
        help="fit each frame's seven numbers separately (for nights when the camera moved)",
    )
    ap.add_argument("--out", help="also write the table to this csv")
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args()
    const = np.array([float(v) for v in a.const.split(",")]) if a.const else None
    jobs = [(s, a.frames, a.frac, a.moon, const, a.per_frame) for s in a.nights]
    with ProcessPoolExecutor(min(a.workers, len(jobs))) as ex:
        rows = list(ex.map(night, jobs))
    t = pd.DataFrame(rows)
    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", 30)
    num = t.select_dtypes("number").columns
    fmt = {c: (lambda v: f"{v:.5f}") for c in ("k1", "k2", "k2_alone", "t1", "t2")}
    fmt |= {c: (lambda v: f"{v:.3f}") for c in num if c.startswith("rms")}
    fmt |= {"f": lambda v: f"{v:.2f}", "tilt_deg": lambda v: f"{v:.3f}"}
    fmt |= {"tilt_dir": lambda v: f"{v:.0f}"}
    print(t.to_string(index=False, formatters={k: v for k, v in fmt.items() if k in t}))
    if a.out:
        t.to_csv(a.out, index=False)
