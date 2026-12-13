#!/bin/bash
# After a --force re-run of a night list: refresh ALL derived products.
#   1. re-gate the re-run nights from their new catalogs
#   2. rebuild the per-unit x month clear-sky completeness model (uses every night)
#   3. recompute the completeness-weighted cloud metric for EVERY night (the model changed), into cloud.new/ + cloud_pix.new/,
#      then swap them in
#   4. rebuild the all-nights summary tables used by the analysis notebook
#   5. rebuild the per-pixel / streak nightly tables (build_index_tables.py) and the per-night join (build_nightly.py)
#   6. DREAM: re-run `build_dream_dense.py --force` afterwards (its allskycam join reads cloud/ + cloud_pix/)
set -e
PYTHON="${PYTHON:-python3}"
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
export ALLSKY_OUT="${ALLSKY_OUT:-$SCRIPT_DIR/data/allsky}"  # as allsky_paths.py
OUT="$ALLSKY_OUT"
LIST=${1:?night list}
cd "$SCRIPT_DIR"
# The full cloud-index recompute is built into <dir>.new/ and swapped in only when complete, so readers of <dir>/
# never see it half-empty (until 2026-11 it was deleted first, leaving a ~30 min window of partial products).
ok() {  # ok <status> <step>: stop on a failed python step (the | grep | tail pipelines hide its status from set -e)
    [ "$1" -eq 0 ] || { echo "$2 failed (status $1)" >&2; exit 1; }
}
stage_check() {  # stage_check <dir> <ext> <exit status of the python step>
    [ "$3" -eq 0 ] || { echo "$1: python step failed (status $3); live $1/ left unchanged" >&2; exit 1; }
    # every live file needs a staged successor: a file-count check let a missing night hide behind a new one, and
    # the swap then deleted that night's live products
    local missing
    missing=$(comm -23 <(find "$OUT/$1" -name "*.$2" -printf "%P\n" 2>/dev/null | sort) \
                       <(find "$OUT/$1.new" -name "*.$2" -printf "%P\n" 2>/dev/null | sort))
    [ -z "$missing" ] || { echo "$1.new lacks $(echo "$missing" | wc -l) live file(s) ($(echo $missing | cut -c1-120)): not swapped" >&2; exit 1; }
}
swap_in() {  # swap_in <dir>: replace $OUT/<dir> by $OUT/<dir>.new; if the second move fails, put the live one back
    rm -rf "$OUT/$1.old"
    if [ -d "$OUT/$1" ]; then
        mv "$OUT/$1" "$OUT/$1.old" || { echo "$1: could not move the live dir aside; not swapped" >&2; exit 1; }
    fi
    if ! mv "$OUT/$1.new" "$OUT/$1"; then
        [ -d "$OUT/$1.old" ] && mv "$OUT/$1.old" "$OUT/$1"
        echo "$1: could not install $1.new; live $1/ restored" >&2; exit 1
    fi
    rm -rf "$OUT/$1.old"
}
for d in $(cat "$LIST"); do rm -f $OUT/frames_regated/$d.parquet; done
$PYTHON -E regate_frames.py $(cat "$LIST") 2>&1 | grep -vi warn | tail -1
ok ${PIPESTATUS[0]} regate_frames.py
$PYTHON -E build_completeness.py 2>&1 | grep -vi warn | tail -12
ok ${PIPESTATUS[0]} build_completeness.py
rm -rf "$OUT/cloud.new" "$OUT/cloud_pix.new"
ALLSKY_STAGE=.new $PYTHON -E cloud_metric.py 2>&1 | grep -vi warn | tail -1
st=${PIPESTATUS[0]}
stage_check cloud parquet $st
stage_check cloud_pix npz $st
swap_in cloud
swap_in cloud_pix
$PYTHON -E - <<'PY' 2>&1 | grep -vi warn
import os, pandas as pd, glob
OUT = os.environ["ALLSKY_OUT"]
fr = pd.concat(pd.read_parquet(f) for f in sorted(glob.glob(f"{OUT}/frames_regated/*.parquet"))); fr = fr[fr.reduced == True]
fr.to_parquet(f"{OUT}/index/frames_all_regated.parquet")
ok = (fr.ast_mode != "failed") | fr.ast_ok.fillna(False).astype(bool)
pv = fr.groupby("day_obs").pipe_version.first() if "pipe_version" in fr else pd.Series(dtype=float)
print(f"{len(fr)} reduced frames, {fr.day_obs.nunique()} nights; usable geometry {ok.mean():.3f}; nights by pipe_version: {pv.fillna(1).astype(int).value_counts().to_dict()}")
cl = pd.concat(pd.read_parquet(f).assign(day_obs=int(f.split('/')[-1][:8])) for f in sorted(glob.glob(f"{OUT}/cloud/*.parquet"))); cl.to_parquet(f"{OUT}/index/cloud_all_frames.parquet"); print("cloud frames:", len(cl), "nights:", cl.day_obs.nunique())
PY
ok ${PIPESTATUS[0]} "summary tables (frames_all_regated, cloud_all_frames)"
$PYTHON -E build_index_tables.py 2>&1 | grep -vi warn | tail -1
ok ${PIPESTATUS[0]} build_index_tables.py
$PYTHON -E build_nightly.py 2>&1 | grep -vi warn | tail -3
ok ${PIPESTATUS[0]} build_nightly.py
