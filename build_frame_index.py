#!/usr/bin/env python3
"""Index every all-sky camera frame (Canon 5D Mk IV, then R6 Mark III from 2026-12-12; 8-15 mm fisheye, Cerro Pachón)
across both archives.

Sources
  disk : $ALLSKY_DISK_ARCHIVE/utYYMMDD/ascYYMMDDNNNN.{cr2,jpg}                       2021-07-10 .. 2024-02-26
  lfa  : s3://$ALLSKY_LFA_BUCKET/$ALLSKY_LFA_PREFIX/YYYY/MM/DD/ascYYMMDDNNNN.{cr2,cr3,jpg}  2024-02-06 .. present
         (.cr3 from the R6 Mark III, 2026-12-12 seq 115 on)
         (defaults and S3 access in allsky_paths.py: USDF /sdf/data/rubin/offline/allsky/storage and
          s3://rubinobs-lfa-cp/AllSkyCamera/ via https://s3dfrgw.slac.stanford.edu/, profile "lfa")

The directory date is the *local* date at the start of the night's sequence (seq 0001 is taken at
12:00 UTC on that date); frames run to ~12:00 UTC the next day, so dir date == Rubin day_obs.
Output: $ALLSKY_OUT/index/frame_index.parquet with one row per frame (see allsky_paths.py):
  day_obs, seq, src, cr2_uri, jpg_uri, cr2_bytes.  EXIF times are added later by the reducer (needs the file).
  cr2_uri / cr2_bytes / has_cr2 mean the RAW frame, CR2 or CR3 (names kept so existing tables and readers still work).
The static disk archive is scanned once into index/frame_index_disk.parquet and reused (--rescan-disk to scan again);
the LFA is listed in full on every run.
"""

import os, re, sys, glob, pathlib, collections
import pandas as pd
from allsky_paths import (
    ALLSKY_OUT,
    ALLSKY_DISK_ARCHIVE,
    LFA_BUCKET,
    LFA_PREFIX,
    s3_client,
)

OUT = ALLSKY_OUT / "index"
OUT.mkdir(parents=True, exist_ok=True)
DISK = ALLSKY_DISK_ARCHIVE
PAT = re.compile(r"asc(\d{2})(\d{2})(\d{2})(\d{4})\.(cr2|cr3|jpg)$", re.I)

rows = collections.defaultdict(dict)


def add(day_obs, seq, ext, uri, size, src):
    k = (day_obs, seq)
    r = rows[k]
    r["day_obs"] = day_obs
    r["seq"] = seq
    r.setdefault("src", src)
    ext = "cr2" if ext == "cr3" else ext  # the raw-frame slot holds CR2 or CR3
    r[f"{ext}_uri"] = uri
    if ext == "cr2":
        r["cr2_bytes"] = size


# --- disk archive. It is static (it ends 2024-02-26), and walking ~1.1 M files took 4 to >10 min on a slow-metadata
# day, so the scan is cached in index/frame_index_disk.parquet; pass --rescan-disk to scan it again.
DISK_CACHE = OUT / "frame_index_disk.parquet"
DISK_COLS = ["day_obs", "seq", "src", "cr2_uri", "jpg_uri", "cr2_bytes"]
if DISK_CACHE.exists() and "--rescan-disk" not in sys.argv:
    for r in pd.read_parquet(DISK_CACHE).to_dict("records"):
        rows[(r["day_obs"], r["seq"])] = {k: v for k, v in r.items() if not pd.isna(v)}
    print("disk frames (cached; --rescan-disk to rescan):", len(rows))
else:
    for d in sorted(glob.glob(f"{DISK}/ut2*")):
        for f in os.scandir(d):
            m = PAT.match(f.name)
            if not m:
                continue
            yy, mm, dd, seq, ext = m.groups()
            add(
                int(f"20{yy}{mm}{dd}"),
                int(seq),
                ext.lower(),
                f.path,
                f.stat().st_size if ext.lower() == "cr2" else None,
                "disk",
            )
    pd.DataFrame(list(rows.values())).reindex(columns=DISK_COLS).to_parquet(DISK_CACHE)
    print("disk frames:", sum(1 for r in rows.values() if r["src"] == "disk"))

# --- LFA
c = s3_client()
n = 0
for page in c.get_paginator("list_objects_v2").paginate(
    Bucket=LFA_BUCKET, Prefix=LFA_PREFIX
):
    for o in page.get("Contents", []):
        m = PAT.search(o["Key"])
        if not m:
            continue
        yy, mm, dd, seq, ext = m.groups()
        day_obs = int(f"20{yy}{mm}{dd}")
        k = (day_obs, int(seq))
        if (
            k in rows and rows[k]["src"] == "disk"
        ):  # Feb 2024 overlap: prefer disk copy, record LFA too
            rows[k][f"lfa_{'cr2' if ext.lower() == 'cr3' else ext.lower()}_uri"] = (
                f"s3://{LFA_BUCKET}/" + o["Key"]
            )
            continue
        add(
            day_obs,
            int(seq),
            ext.lower(),
            f"s3://{LFA_BUCKET}/" + o["Key"],
            o["Size"] if ext.lower() in ("cr2", "cr3") else None,
            "lfa",
        )
        n += 1
print("lfa objects indexed:", n)

COLS = [
    "day_obs",
    "seq",
    "src",
    "cr2_uri",
    "cr2_bytes",
    "jpg_uri",
    "lfa_cr2_uri",
    "lfa_jpg_uri",
]
df = (
    pd.DataFrame(rows.values())
    .reindex(columns=COLS)
    .sort_values(["day_obs", "seq"])
    .reset_index(drop=True)
)
df["has_cr2"] = df.cr2_uri.notna()
df["has_jpg"] = df.jpg_uri.notna()
df.to_parquet(OUT / "frame_index.parquet")
nights = df.groupby("day_obs").agg(
    n=("seq", "size"),
    n_cr2=("has_cr2", "sum"),
    src=("src", "first"),
    gb=("cr2_bytes", lambda s: s.sum() / 1e9),
)
nights.to_parquet(OUT / "night_index.parquet")
print(
    df.shape,
    "frames;",
    len(nights),
    "nights;",
    df.day_obs.min(),
    "->",
    df.day_obs.max(),
    "; CR2 total TB",
    round(df.cr2_bytes.sum() / 1e12, 1),
)
print(
    nights.groupby(nights.index.astype(str).str[:4])
    .agg(nights=("n", "size"), frames=("n", "sum"))
    .to_string()
)
