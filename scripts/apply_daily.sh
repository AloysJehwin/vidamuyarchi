#!/usr/bin/env bash
#
# apply_daily.sh — the apply agent's daily window (Razer, IST)
# =============================================================
# Refreshes the job boards, explores the careers sites in config/careers_sites.csv, then fills and submits
# applications (APPLY_AUTO_SUBMIT=true in src/apply/.env) until APPLY_DAILY_CAP or the window ends.
# Chrome runs headed inside xvfb (sign-up pages treat headless browsers as bots). A lock stops overlapping runs.
#
# INSTALL (cron, Razer, IST): between the LinkedIn runs at 09:03 and 15:40
#   0 11 * * * /bin/bash $HOME/vidamuyarchi/scripts/apply_daily.sh >> $HOME/apply_daily.log 2>&1
#
# Report: src/apply/data/reports/<date>.json · progress: tail -f src/apply/data/apply.log
set -uo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APPLY_DIR="$(cd "$SCRIPT_DIR/../src/apply" && pwd)"
HOURS="${APPLY_LIVE_HOURS:-3.75}"
cd "$APPLY_DIR" || exit 1
exec 9>"$APPLY_DIR/data/.live.lock" || exit 1
if ! flock -n 9; then echo "$(date '+%F %T') apply window already running; skipped"; exit 0; fi
echo "$(date '+%F %T') apply window start (${HOURS}h)"
APPLY_HEADED=1 timeout "$(awk "BEGIN{print int(($HOURS+0.25)*3600)}")" \
  /usr/bin/xvfb-run -a --server-args='-screen 0 1280x900x24' \
  /usr/bin/python3 apply.py live --hours "$HOURS" 2>>"$APPLY_DIR/data/live.err" | tail -1
echo "$(date '+%F %T') apply window end (exit ${PIPESTATUS[0]})"
