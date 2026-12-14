#!/usr/bin/env python3
"""Per-night health line for the daily catch-up: appends to $ALLSKY_OUT/logs/daily_summary.tsv and prints flags.

Usage: daily_health.py DAY_OBS [DAY_OBS ...]   (nights already reduced and finalized)

Columns: unit, dark frames, astrometry solved fraction and median rms, night solution (plate scale f, optical-axis tilt,
centre), zenith star FWHM (focus_check.py, best 8 frames), median frame noise, allskycam body temperature (EXIF
MakerNote CameraTemperature, 6 frames), dark-time fraction with cloud_idx > 0.3 / 0.5, and median ext_deep on
standard-clear frames (cloud_idx < 0.05; on warm nights this carries the thermal-noise floor, ~0.05-0.2 mag at 27-30 C).

Flags (each compared with the previous night that has the value):
  UNIT       body/lens changed, or a swap inside the night (unit_nights.parquet)
  PLATE      plate scale changed by > 1 %                  (zoom creep or reset: check for a camera visit)
  CENTRE     optical centre moved by > 3 px                 (mount bumped or re-seated)
  FOCUS      zenith FWHM changed by > 0.25 px              (refocus or defocus: a new stint may need allsky_units.BREAKS)
  ASTROM     > 10 % of starry frames (n_det > 5000) failed astrometry (clear frames should always solve)
  NOFRAMES   fewer than 300 dark frames (camera or archive outage)
A refocus or zoom reset without a body/lens swap still needs a person: add the night to allsky_units.BREAKS and re-run
the finalize (README issue 3).
"""

import io, json, os, subprocess, sys, tempfile
import numpy as np, pandas as pd
from allsky_paths import ALLSKY_OUT, s3_client

OUT = ALLSKY_OUT
TSV = OUT / "logs" / "daily_summary.tsv"
HERE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable


def unit_of(day, un):
    r = un[un.day_obs == day]
    if r.empty:
        return "?", False
    r = r.iloc[0]
    first = f"{str(r.first_body)[-4:]}/{str(r.first_lens)[-4:]}"
    last = f"{str(r.last_body)[-4:]}/{str(r.last_lens)[-4:]}"
    return (last if first == last else f"{first}>{last}"), first != last


def fwhm_zenith(day):
    with tempfile.TemporaryDirectory() as td:
        out = os.path.join(td, "f.parquet")
        p = subprocess.run(
            [PY, "-E", os.path.join(HERE, "focus_check.py"), out, f"{day}:best8"],
            capture_output=True,
            text=True,
            cwd=HERE,
        )
        if p.returncode or not os.path.exists(out):
            return np.nan
        f = pd.read_parquet(out)
        f = f[f.alt > 60]
        return float(f.fwhm.median()) if len(f) > 20 else np.nan


def cam_temp(fr, n=6):
    from allsky_raw import read_tags

    s3 = None
    vals = []
    for uri in fr.uri.iloc[np.linspace(0, len(fr) - 1, min(n, len(fr))).astype(int)]:
        try:
            if str(uri).startswith("s3://"):
                s3 = s3 or s3_client()
                bucket, key = uri[5:].split("/", 1)
                b = s3.get_object(Bucket=bucket, Key=key, Range="bytes=0-262143")[
                    "Body"
                ].read()
            else:  # disk archive (2021-07 -> 2024-02): a local path
                with open(uri, "rb") as f:
                    b = f.read(262144)
            t = read_tags(b, details=True).get("MakerNote CameraTemperature")
            vals.append(float(str(t).split()[0]))
        except Exception:
            pass
    return float(np.median(vals)) if vals else np.nan


def night_row(day, un):
    row = {"day_obs": day}
    row["unit"], swapped = unit_of(day, un)
    fp = OUT / "frames" / f"{day}.parquet"
    if not fp.exists():
        return row | {"flags": "NOFRAMES"}, swapped
    fr = pd.read_parquet(fp)
    # a night of daylight / short-exposure skips or error rows only has none of the reduction columns
    if "ast_mode" not in fr.columns or not (fr.reduced == True).any():
        return row | {"n_dark": 0, "flags": "NOFRAMES"}, swapped
    dk = fr[(fr.reduced == True) & (fr.sun_alt < -18)]
    ok = dk.ast_mode != "failed"
    starry = dk.n_det > 5000
    row |= {
        "n_dark": len(dk),
        "solved": round(ok.mean(), 3) if len(dk) else np.nan,
        "rms_px": round(dk.ast_rms_px[ok].median(), 3) if ok.any() else np.nan,
        "starry_failed": round((~ok[starry]).mean(), 3) if starry.any() else np.nan,
        "noise_adu": round(dk.noise_adu.median(), 3) if len(dk) else np.nan,
    }
    js = OUT / "calib" / "astrometry" / f"{day}.json"
    if js.exists():
        j = json.load(open(js))
        from allsky_reduce import axis_tilt_deg

        rv = j.get("rot_vec")
        row |= {
            "f_px": round(j["f_px_per_rad"], 1),
            # from the stored rotation: until 2026-12-13 the file's optical_axis_tilt_deg was the bootstrap seed's
            # on every night
            "tilt_deg": round(axis_tilt_deg(rv), 2) if rv else np.nan,
            "cx": round(j["cx"], 1),
            "cy": round(j["cy"], 1),
        }
    cp, dp = OUT / "cloud" / f"{day}.parquet", OUT / "deep_cloud" / f"{day}.parquet"
    if cp.exists():
        c = pd.read_parquet(cp, columns=["seq", "cloud_idx", "sun_alt"])
        c = c[c.sun_alt < -18]
        row |= {
            "idx_gt03": round((c.cloud_idx > 0.3).mean(), 3),
            "idx_gt05": round((c.cloud_idx > 0.5).mean(), 3),
        }
        if dp.exists():
            d = c.merge(pd.read_parquet(dp, columns=["seq", "ext_deep"]), on="seq")
            clr = d[d.cloud_idx < 0.05]
            row["ext_deep_clear"] = (
                round(clr.ext_deep.median(), 3) if len(clr) > 20 else np.nan
            )
    row["fwhm_zen_px"] = (
        round(fwhm_zenith(day), 2) if (starry & ok).sum() >= 8 else np.nan
    )
    row["t_cam_c"] = cam_temp(dk) if len(dk) else np.nan
    return row, swapped


def last_value(records, key):
    """Most recent finite value of key in records (oldest first), else nan."""
    for r in reversed(records):
        v = r.get(key, np.nan)
        if isinstance(v, (int, float, np.floating)) and np.isfinite(v):
            return float(v)
    return np.nan


def main(days):
    un = pd.read_parquet(OUT / "index" / "unit_nights.parquet")
    hist = pd.read_csv(TSV, sep="\t") if TSV.exists() else pd.DataFrame()
    if not len(
        hist
    ):  # first run: a reference row for the night before the first requested night
        earlier = sorted(
            int(p.stem)
            for p in (OUT / "frames").glob("*.parquet")
            if int(p.stem) < min(days)
        )
        if earlier:
            first, _ = night_row(earlier[-1], un)
            first["flags"] = "reference"
            hist = pd.DataFrame([first])
    # rows by night: the stored ones, replaced by this run's as it goes. A night is compared only with earlier nights,
    # so re-checking one after late uploads never compares it with its own old row or with a later night.
    known = {int(r["day_obs"]): r for r in hist.to_dict("records")} if len(hist) else {}
    rows = []
    for day in sorted(days):
        before = [known[d] for d in sorted(known) if d < day]
        prev = before[-1] if before else {}
        row, swapped = night_row(day, un)
        flags = [] if not row.get("flags") else [row["flags"]]
        if swapped or (
            prev.get("unit") not in (None, "?") and row["unit"] != prev.get("unit")
        ):
            flags.append("UNIT")
        if row.get("n_dark", 0) < 300:
            flags.append("NOFRAMES")
        if np.isfinite(row.get("starry_failed", np.nan)) and row["starry_failed"] > 0.1:
            flags.append("ASTROM")
        ref = lambda k: last_value(before, k)
        if (
            np.isfinite(row.get("f_px", np.nan))
            and np.isfinite(ref("f_px"))
            and abs(row["f_px"] / ref("f_px") - 1) > 0.01
        ):
            flags.append("PLATE")
        if (
            all(
                np.isfinite(v)
                for v in (
                    row.get("cx", np.nan),
                    row.get("cy", np.nan),
                    ref("cx"),
                    ref("cy"),
                )
            )
            and np.hypot(row["cx"] - ref("cx"), row["cy"] - ref("cy")) > 3
        ):
            flags.append("CENTRE")
        if (
            np.isfinite(row.get("fwhm_zen_px", np.nan))
            and np.isfinite(ref("fwhm_zen_px"))
            and abs(row["fwhm_zen_px"] - ref("fwhm_zen_px")) > 0.25
        ):
            flags.append("FOCUS")
        row["flags"] = ",".join(dict.fromkeys(flags))
        rows.append(row)
        known[day] = row
    new = pd.DataFrame(rows)
    allrows = pd.concat([hist, new], ignore_index=True) if len(hist) else new
    allrows = allrows.drop_duplicates("day_obs", keep="last").sort_values("day_obs")
    TSV.parent.mkdir(parents=True, exist_ok=True)
    allrows.to_csv(TSV, sep="\t", index=False)
    pd.set_option("display.width", 250)
    print(new.to_string(index=False))
    flagged = new[new["flags"].fillna("").str.len() > 0]
    print(
        f"health: {len(new)} nights, {len(flagged)} flagged"
        + (
            ": " + "; ".join(f"{r.day_obs} {r.flags}" for r in flagged.itertuples())
            if len(flagged)
            else ""
        )
    )


if __name__ == "__main__":
    main([int(x) for x in sys.argv[1:]])
