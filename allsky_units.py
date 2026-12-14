"""Camera-unit helpers shared by the all-sky scripts (unit labels come from build_unit_history.py / allsky_reduce.py)."""

import pandas as pd

from allsky_paths import ALLSKY_OUT

# Service visits that changed focus without a body/lens swap: a new stint starts on that night.
# 2026-10-16 (daytime, between 12:00 and 17:00 UTC): 8323/0552 refocused and zoom reset to the 8 mm end
# (star FWHM 2.6 -> 1.4 px, plate scale 848 -> 752 px/rad).
# 2026-12-13 02:36 UTC (night 20261212): the R6 Mark III 1728/0165 came up defocused (FWHM 4.4 px) and was refocused
# one step back from the infinity stop (1.39 px). The night is mixed, so the sharp stint starts the next night.
BREAKS = {"8323/0552": (20261016,), "1728/0165": (20261213,)}
# Clear-sky reference for a stint too young for its own table (cloud_metric.table_for): a stint with the same
# focus and plate scale. 9118/0165 in 2022-02..05: FWHM 1.4 px, f 750 px/rad, same lens (7520000165) at 8 mm, f/4.
# 1728/0165 (R6 Mark III + the same lens): 1.39 px, f 787 px/rad. 1728/0165@20261212 is the one mixed night, sharp
# from 02:37 UTC; without a proxy it would fall back to a 5D lens epoch by disk radius (1125 px -> 9mm-a, soft).
PROXY = {
    "8323/0552@20261016": "9118/0165@20220223",
    "1728/0165@20261212": "9118/0165@20220223",
    "1728/0165@20261213": "9118/0165@20220223",
}


# Lens calibration by body/lens: constants of the fisheye model that one frame cannot constrain, fitted once from clear
# frames and held fixed in every frame's fit (allsky_reduce.apply_lens_cal). k2: the theta^5 radial term. tilt: sensor
# tilt (t1, t2) in rad, x' = x / (1 + (t1 x + t2 y) / f). f, k1: start values for a seed fitted without the calibration.
# A unit that is not listed keeps k2 from its seed and no tilt, so its products do not change.
# 1728/0165 (R6 Mark III + lens 0165 on the mount adapter): joint fit of 8,070 V < 4 matches in 40 clear frames of
# 2026-12-14 01:10-02:20 UTC: 0.73 -> 0.20 px rms. The hazy night before gives k2 0.00287 and tilt (0.00014, -0.00187).
LENS_CAL = {
    "1728/0165": dict(k2=0.002720, tilt=(0.000352, -0.001717), f=782.75, k1=-0.04691),
}


# Constants measured for the 5D Mark IV stints on 2026-12-14 (fit_lens_cal.py; README, "Lens constants of the 5D
# stints"). NOT applied: LENS_CAL is what the reduction reads. They are recorded for the next full re-reduction, since
# applying them changes the 2021-2026 products. Key: stint (stint_keys); value: (k2, (t1, t2), nights fitted).
# The tilt changes at every re-mount of the same body + lens, so LENS_CAL will need this stint key as well before
# these are used, or before the R6 Mark III is next re-mounted.
LENS_CAL_5D_MEASURED = {
    "9118/0552@20210710": (
        0.00252,
        (-0.00234, 0.00013),
        4,
    ),  # from 2021-08-28; 2021-07-10 (8 mm) differs
    "9118/0165@20220223": (0.00274, (-0.00100, 0.00029), 5),
    "8323/0552@20220520": (0.00262, (-0.00110, 0.00014), 8),
    "9127/0545@20230214": (
        0.00273,
        (-0.00208, 0.00028),
        4,
    ),  # to 2023-09-12; 2023-11-16 differs
    "8323/0552@20231118": (0.00260, (-0.00139, -0.00002), 7),
    "9118/0165@20251204": (0.00294, (-0.00189, 0.00008), 8),
    "8323/0552@20261010": (0.00256, (-0.00052, 0.00029), 1),
    "8323/0552@20261016": (0.00221, (-0.00057, 0.00050), 3),
}


def optics(unit):
    """Body/lens part of a unit label ('8323/0552/8' -> '8323/0552'). EXIF FocalLength is the zoom reading rounded to
    1 mm and flips between 8 and 9 on the same mount (2026-10-12), so seeds and completeness tables ignore it.
    """
    return unit.rsplit("/", 1)[0] if unit and unit.count("/") == 2 else unit


def stint_keys():
    """{(day_obs, body/lens): '<body/lens>@<first day_obs>'} -- the contiguous service stint each night belongs to.

    The same body + lens came back after other units several times (8323/0552: 2022-05, 2023-11, 2026-10), each time
    re-mounted and refocused, so a stint is the unit of constant geometry and focus. A swap night is in two stints.
    BREAKS adds stints for refocus visits that kept the same body + lens.
    """
    path = ALLSKY_OUT / "index" / "unit_nights.parquet"
    if not path.exists():
        return {}
    out, cur, start = {}, None, None
    for r in pd.read_parquet(path).sort_values("day_obs").itertuples():
        seen = [
            f"{str(r.first_body)[-4:]}/{str(r.first_lens)[-4:]}",
            f"{str(r.last_body)[-4:]}/{str(r.last_lens)[-4:]}",
        ]
        for o in dict.fromkeys(seen):
            if o != cur or (
                int(r.day_obs) in BREAKS.get(o, ()) and start != int(r.day_obs)
            ):
                cur, start = o, int(r.day_obs)
            out[(int(r.day_obs), o)] = f"{o}@{start}"
    return out
