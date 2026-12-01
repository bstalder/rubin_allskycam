#!/bin/bash
# Deep (Hipparcos V<7.5) products after finalize_rerun.sh: they need the night's catalogs/ + maps/ (allsky_reduce.py) and
# frames_regated/ + cloud_all_frames (finalize_rerun.sh).
#   1. deep-match the listed nights (--force: their catalogs changed)
#   2. rebuild the deep completeness model (uses every night)
#   3. recompute the deep cloud index for EVERY night (the model changed), into deep_cloud.new/ + deep_cloud_pix.new/, then swap
#   4. rebuild index/deep_cloud_all_frames.parquet and index/deep_nightly.parquet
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
    local n_new n_old
    n_new=$(find "$OUT/$1.new" -name "*.$2" | wc -l)
    n_old=$(find "$OUT/$1" -name "*.$2" 2>/dev/null | wc -l)
    [ "$n_new" -ge "$n_old" ] || { echo "$1.new has $n_new files < $n_old live: not swapped" >&2; exit 1; }
}
swap_in() {  # swap_in <dir>: replace $OUT/<dir> by $OUT/<dir>.new
    rm -rf "$OUT/$1.old"
    [ -d "$OUT/$1" ] && mv "$OUT/$1" "$OUT/$1.old"
    mv "$OUT/$1.new" "$OUT/$1"
    rm -rf "$OUT/$1.old"
}
$PYTHON -E deep_match.py $(cat "$LIST") --force --workers 48 2>&1 | grep -vi warn | tail -1
ok ${PIPESTATUS[0]} deep_match.py
$PYTHON -E build_completeness_deep.py 2>&1 | grep -vi warn | tail -14
ok ${PIPESTATUS[0]} build_completeness_deep.py
rm -rf "$OUT/deep_cloud.new" "$OUT/deep_cloud_pix.new"
ALLSKY_STAGE=.new $PYTHON -E cloud_metric_deep.py 2>&1 | grep -vi warn | tail -1
st=${PIPESTATUS[0]}
stage_check deep_cloud parquet $st
stage_check deep_cloud_pix npz $st
swap_in deep_cloud
swap_in deep_cloud_pix
$PYTHON -E build_deep_tables.py 2>&1 | grep -vi warn | tail -1
ok ${PIPESTATUS[0]} build_deep_tables.py
