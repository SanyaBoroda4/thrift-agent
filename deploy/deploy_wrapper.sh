#!/bin/bash
# The deploy run ON the Mac, detached from the SSH session (nohup … < /dev/null &): the poster stopped while idle ->
# the pull + mac_deploy.sh (setup, the tests, the worker restarted; a failure rolls back) -> the poster started again.
#     bash ~/thrift/deploy_wrapper.sh [<last tested commit>]      (the rollback target; default: HEAD before the pull)
# mac_setup.sh installs this file as ~/thrift/deploy_wrapper.sh (an atomic rename: a running copy is never rewritten).
#
# WO70 (live 2026-11-26: WO69's deploy at 12:12 PM failed one test and rolled back; START_ON_FAIL=0 then left the
# poster STOPPED until 3:44 PM — every price she tapped meanwhile waited, and nobody was told): after any deploy the
# poster is started on whatever is checked out now — the new commit when its tests passed, the last tested one when
# they didn't (mac_deploy.sh rolls back first) — so the agent is never left stopped. A failure is recorded for the
# heartbeat (~/thrift/var/last_deploy.json → thrift-api's "⚠️ Today's update didn't go in") and said ONCE privately.
# Nothing here publishes anything. macOS bash 3.2.
cd ~/thrift-agent || exit 1
VAR="$HOME/thrift/var"
say() { echo "== $(date '+%H:%M:%S') $*"; }
poster_up() { bash deploy/services.sh status 2>/dev/null | grep -q '^poster: running'; }

say "stop poster (it finishes the item in hand)"
bash deploy/services.sh stop poster
for i in $(seq 1 40); do                       # the service off AND its process gone (ExitTimeOut 300 s)
  if bash deploy/services.sh status | grep -q '^poster: not loaded (off)' && ! pgrep -f 'thrift poster' >/dev/null; then break; fi
  sleep 10
done
bash deploy/services.sh status | grep '^poster'
pgrep -fl 'thrift poster' || say "poster process gone"

say "pull"
before="${1:-$(git rev-parse --short HEAD)}"
wanted="?"
[ -f .private.bundle ] && say "private bundle here" || say "NO private bundle: the private pull will fail and roll back"
if git pull --ff-only; then
  wanted="$(git rev-parse --short HEAD)"
  say "mac_deploy $wanted, rollback to $before"
  bash deploy/mac_deploy.sh "$before"; rc=$?
  say "mac_deploy rc=$rc now at $(git log --oneline -1)"
else
  say "git pull failed: nothing deployed"; rc=2
fi
now="$(git rev-parse --short HEAD)"

# the LF line endings of the scripts launchd runs (WO69: a CR in quiet.sh breaks the 8:30 stop and the 2:00 PM start)
crs="$(grep -c $'\r' deploy/quiet.sh 2>/dev/null || true)"
if bash -n deploy/quiet.sh && [ "${crs:-0}" = "0" ]; then say "quiet.sh: bash -n ok, no CR"; else say "quiet.sh: NOT clean (bash -n / ${crs} CR)"; fi

say "start poster on $now (rc=$rc: $([ "$rc" -eq 0 ] && echo 'the new version' || echo 'the version that was running before'))"
bash deploy/services.sh start poster
for i in 1 2 3 4 5 6; do poster_up && break; sleep 10; done
if ! poster_up; then say "the poster isn't running after its start — starting it once more"; bash deploy/services.sh start poster; sleep 20; fi
poster_up && say "poster running" || say "POSTER NOT RUNNING"

mkdir -p "$VAR"
printf '{"commit": "%s", "wanted": "%s", "rc": %s, "at": "%s", "rolled_back_to": %s, "poster": %s}\n' \
  "$now" "$wanted" "$rc" "$(date -u '+%Y-%m-%dT%H:%M:%S+00:00')" \
  "$([ "$rc" -ne 0 ] && echo "\"$now\"" || echo null)" "$(poster_up && echo true || echo false)" > "$VAR/last_deploy.json"
cat "$VAR/last_deploy.json"
if [ "$rc" -ne 0 ]; then                       # ONE private line, never the group (the heartbeat carries it to Azure)
  .venv/bin/python -I - "$wanted" "$now" <<'PY' 2>&1 | tail -1
import sys
from dotenv import load_dotenv
from thrift_agent import config, notify
load_dotenv(config.ENV_FILE)
notify.ops(f"⚠️ Today's update ({sys.argv[1]}) didn't go in — its tests failed on the Mac, so the previous version "
           f"({sys.argv[2]}) is running again. Nothing for you to do.")
PY
fi
bash deploy/services.sh status
tail -n 6 ~/thrift/logs/poster.log 2>/dev/null
say "done rc=$rc"
