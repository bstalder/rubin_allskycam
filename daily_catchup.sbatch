#!/bin/bash
#SBATCH --job-name=allsky-daily
#SBATCH --account=rubin:commissioning
#SBATCH --partition=milano
#SBATCH --qos=normal
#SBATCH --nodes=1 --ntasks=1 --cpus-per-task=64 --mem=320G
#SBATCH --time=06:00:00
#SBATCH --mail-type=FAIL
# Daily allskycam catch-up as a self-resubmitting Slurm job. USDF user accounts have neither cron ("not allowed")
# nor scrontab ("disabled on this cluster"), so each run first queues the next one for DAILY_AT UTC (default 13:30),
# then:
#   1. frame index + camera unit history
#   2. reduce every completed night that is in the archive but not yet reduced, and re-reduce (--force) nights of the
#      last 7 days whose archived frame count grew since they were reduced (late uploads)
#   3. finalize_rerun.sh + finalize_deep.sh on every reduced night not yet finalized (index/nights_finalized.txt),
#      with a background page-cache prefetch of their inputs (cold weka reads made the serial completeness build
#      ~10 s/night, 2026-11-17)
#   4. daily_health.py: one line per new night in logs/daily_summary.tsv, flagging swaps, plate-scale/centre jumps,
#      focus steps and astrometry failures
# The night in progress (day_obs = UTC date 12 h ago) is never touched. Analysis-side steps (rerun_notebooks.sh,
# build_dream_dense.py) are not run.
#
# Start, from the repository root (ALLSKY_OUT must be set; logs/daily/ is created if missing):
#   export ALLSKY_OUT=/sdf/data/rubin/user/stalder/allsky SYSTEM_PERFORMANCE_DATA_DIR=/sdf/data/rubin/user/stalder/system_performance_data
#   mkdir -p $ALLSKY_OUT/logs/daily && sbatch --output=$ALLSKY_OUT/logs/daily/%j.log daily_catchup.sbatch
# Stop:  touch $ALLSKY_OUT/STOP_DAILY   (the next run exits without queueing another), or  scancel -n allsky-daily
# Status: squeue -u $USER -n allsky-daily ; tail $ALLSKY_OUT/logs/daily_summary.tsv
# Dry run (no Slurm; refreshes the frame index, then prints the nights it would process): DAILY_DRYRUN=1 ./daily_catchup.sbatch
set -u
: "${ALLSKY_OUT:?set ALLSKY_OUT}"
export ALLSKY_OUT
export PYTHON="${PYTHON:-/sdf/group/rubin/sw/conda/envs/lsst-scipipe-13.0.0/bin/python3}"
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1
# a night that cannot be read fails the step instead of being skipped (weka 'Remote I/O error' on 2026-11-30 made the
# completeness build crash and cloud_metric.py skip 1,370 of 1,732 nights)
export ALLSKY_STRICT=1
RETRY_WAIT=${RETRY_WAIT:-900}  # s before the single retry of a failed finalize step
DAILY_AT="${DAILY_AT:-13:30}"
# sbatch runs a spooled copy of this script, so take the repository from ALLSKY_DIR or the submit directory
SCRIPT_DIR="${ALLSKY_DIR:-${SLURM_SUBMIT_DIR:-$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)}}"
[ -f "$SCRIPT_DIR/allsky_reduce.py" ] || { echo "submit from the repository root or set ALLSKY_DIR" >&2; exit 1; }
cd "$SCRIPT_DIR"
OUT="$ALLSKY_OUT"
mkdir -p "$OUT/logs/daily"
log() { echo "== $(date -u +%FT%T) $*"; }

next_begin() {  # next DAILY_AT (UTC) at least 1 h from now, printed in local time (sbatch --begin is local time)
    local t
    t=$(date -u -d "today $DAILY_AT" +%s)
    [ "$t" -lt $(( $(date -u +%s) + 3600 )) ] && t=$(date -u -d "tomorrow $DAILY_AT" +%s)
    date -d "@$t" +%Y-%m-%dT%H:%M:%S
}

# ---- 0. keep the chain going (before any work, so a failed run still queues tomorrow's) ----
if [ -z "${DAILY_DRYRUN:-}" ] && [ -n "${SLURM_JOB_ID:-}" ]; then
    if [ -e "$OUT/STOP_DAILY" ]; then
        log "STOP_DAILY present: not queueing another run; exiting"; exit 0
    fi
    if squeue -h -u "$USER" -n allsky-daily -t PENDING -o %i | grep -q .; then
        log "next run already queued: $(squeue -h -u "$USER" -n allsky-daily -t PENDING -o '%i %S')"
    else
        nb=$(next_begin)
        jid=$(sbatch --parsable --begin="$nb" --output="$OUT/logs/daily/%j.log" \
              --export=ALL,ALLSKY_DIR="$SCRIPT_DIR" "$SCRIPT_DIR/daily_catchup.sbatch") \
            && log "queued next run $jid for $nb local ($DAILY_AT UTC)" \
            || log "WARNING: could not queue the next run"
    fi
fi

# one catch-up at a time (also against a manual run holding the same lock)
exec 9>"$OUT/.daily.lock"
flock -n 9 || { log "another catch-up holds $OUT/.daily.lock; exiting"; exit 0; }
RUN=$(date -u +%Y%m%dT%H%M)
L_RED="$OUT/index/nights_daily_${RUN}_reduce.txt"
L_FORCE="$OUT/index/nights_daily_${RUN}_force.txt"
L_FIN="$OUT/index/nights_daily_${RUN}_finalize.txt"
FINALIZED="$OUT/index/nights_finalized.txt"
fail() { log "FAILED: $*"; [ -n "${PREFETCH:-}" ] && kill "$PREFETCH" 2>/dev/null; exit 1; }
retry() {  # retry <cmd...>: run, and once more after RETRY_WAIT s if it fails (transient storage errors)
    "$@" && return 0
    log "$1 failed; retrying in ${RETRY_WAIT} s"; sleep "$RETRY_WAIT"
    "$@"
}
prefetch() {  # read the finalize inputs into the page cache, in the order the serial build_completeness.py reads them
    ( cd "$OUT"
      for f in $(ls matches); do d=${f%.parquet}; echo "matches/$f"; echo "maps/$d.h5"; done
      ls -d frames_regated/* frames/* streaks/* deep_matches/*
    ) | xargs -P 16 -n 10 sh -c 'cd "$0" && cat "$@" > /dev/null 2>&1' "$OUT" &
    PREFETCH=$!
}

# ---- 1. index ----
log "frame index"
$PYTHON -E build_frame_index.py 2>&1 | grep -vi warn | tail -1
[ "${PIPESTATUS[0]}" -eq 0 ] || fail "build_frame_index.py"

# ---- 2. which nights ----
pending() {  # print the completed nights reduced but not finalized (a night in progress may have frames from follow_night.sh)
    $PYTHON -E - "$FINALIZED" <<'PY'
import datetime as dt, glob, os, sys
out = os.environ["ALLSKY_OUT"]
cur = int((dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=12)).strftime("%Y%m%d"))  # day_obs in progress
done = {int(x) for x in open(sys.argv[1]).read().split()} if os.path.exists(sys.argv[1]) else set()
red = {int(os.path.basename(f)[:8]) for f in glob.glob(f"{out}/frames/*.parquet")}
print(" ".join(str(d) for d in sorted(red - done) if d < cur))
PY
}
$PYTHON -E - "$L_RED" "$L_FORCE" "$FINALIZED" <<'PY' || fail "night selection"
import datetime as dt, glob, os, sys
import pandas as pd
out = os.environ["ALLSKY_OUT"]
l_red, l_force, finalized = sys.argv[1:4]
ni = pd.read_parquet(f"{out}/index/night_index.parquet")
ni.index = ni.index.astype(int)
cur = int((dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=12)).strftime("%Y%m%d"))  # day_obs in progress
reduced = {int(os.path.basename(f)[:8]) for f in glob.glob(f"{out}/frames/*.parquet")}
if not os.path.exists(finalized):  # first run: everything up to the newest finalized night counts as finalized
    dn = pd.read_parquet(f"{out}/index/deep_nightly.parquet")
    last = int(dn.index.max() if "day_obs" not in dn.columns else dn.day_obs.max())
    open(finalized, "w").write("\n".join(str(d) for d in sorted(d for d in reduced if d <= last)) + "\n")
    print(f"initialised {finalized}: {sum(d <= last for d in reduced)} nights up to {last}")
done_ = sorted(d for d in ni.index if d < cur and ni.loc[d, "n_cr2"] > 0)
new = [d for d in done_ if d not in reduced]
week = int((dt.datetime.strptime(str(cur), "%Y%m%d") - dt.timedelta(days=7)).strftime("%Y%m%d"))
force = []
for d in done_:
    if d in reduced and d >= week:
        # frames whose fetch or decode failed are 'error: ...' rows: count them as missing so the night is retried
        # (daylight and short-exposure skips are intentional and count as done)
        fr = pd.read_parquet(f"{out}/frames/{d}.parquet")
        n_err = int(fr.skip_reason.astype(str).str.startswith("error").sum()) if "skip_reason" in fr else 0
        if ni.loc[d, "n_cr2"] > len(fr) - n_err:
            force.append(d)
open(l_red, "w").write("".join(f"{d}\n" for d in new))
open(l_force, "w").write("".join(f"{d}\n" for d in force))
print(f"night in progress {cur}; to reduce: {new or 'none'}; to re-reduce (frames grew or failed): {force or 'none'}")
PY
NEW=$(cat "$L_RED"); FORCE=$(cat "$L_FORCE")
if [ -n "${DAILY_DRYRUN:-}" ]; then
    echo "dry run: would reduce [${NEW//$'\n'/ }], re-reduce [${FORCE//$'\n'/ }], then finalize those plus already-reduced unfinalized [$(pending)]"
    rm -f "$L_RED" "$L_FORCE"; exit 0
fi

# ---- 3. reduce ----
if [ -n "$NEW$FORCE" ]; then
    prefetch  # in the background while the reduction runs
    log "unit history"
    $PYTHON -E build_unit_history.py 32 2>&1 | grep -vi warn | tail -1
    [ "${PIPESTATUS[0]}" -eq 0 ] || fail "build_unit_history.py"
    if [ -n "$NEW" ]; then
        log "reduce $(echo $NEW)"
        $PYTHON -E allsky_reduce.py $NEW --workers 48 2>&1 | grep -v -i "warn\|datetime\|obsgeo"
        [ "${PIPESTATUS[0]}" -eq 0 ] || fail "allsky_reduce.py"
    fi
    if [ -n "$FORCE" ]; then
        # unmark them first: if the re-reduction succeeds but the finalize fails, pending() then retries them next run
        # (their frame count no longer grows, so they would not be forced again)
        { grep -vxF -f "$L_FORCE" "$FINALIZED" || true; } > "$FINALIZED.tmp" && mv "$FINALIZED.tmp" "$FINALIZED"
        log "re-reduce (frame count grew or frames failed) $(echo $FORCE)"
        $PYTHON -E allsky_reduce.py $FORCE --workers 48 --force 2>&1 | grep -v -i "warn\|datetime\|obsgeo"
        [ "${PIPESTATUS[0]}" -eq 0 ] || fail "allsky_reduce.py --force"
    fi
fi

# ---- 4. finalize ----
{ pending | tr ' ' '\n'; echo "$FORCE"; } | grep . | sort -u > "$L_FIN"
if [ ! -s "$L_FIN" ]; then
    log "nothing new to finalize; done"; rm -f "$L_RED" "$L_FORCE" "$L_FIN"; exit 0
fi
[ -n "${PREFETCH:-}" ] || prefetch  # not waited for: the finalize reads behind it (it runs ahead in the same order)
log "finalize_rerun $(echo $(cat "$L_FIN"))"
retry ./finalize_rerun.sh "$L_FIN" || fail "finalize_rerun.sh (twice)"
log "finalize_deep"
retry ./finalize_deep.sh "$L_FIN" || fail "finalize_deep.sh (twice)"
cat "$FINALIZED" "$L_FIN" | grep . | sort -u > "$FINALIZED.tmp" && mv "$FINALIZED.tmp" "$FINALIZED"
kill "$PREFETCH" 2>/dev/null

# ---- 5. health ----
log "health"
$PYTHON -E daily_health.py $(cat "$L_FIN") 2>&1 | grep -vi warn
[ "${PIPESTATUS[0]}" -eq 0 ] || log "WARNING: daily_health.py failed (products are finalized)"
log "done"
