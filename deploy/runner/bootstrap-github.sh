#!/bin/bash
# GitHub worker: one ephemeral actions/runner job from a just-in-time config.
# Experimental, not tested live. The image is a manual step: docs/github.md.
# bootstrap.sh is the Forgejo worker and stays independent of this file.
set -euo pipefail
umask 077
exec > >(tee -a /dev/ttyS0) 2>&1 || true

# The image installs actions/runner here, owned by the runner account.
RUNNER_DIR=/var/lib/actions-runner
# Root-only flags: a job claimed by the runner, and a Spot notice.
CLAIMED=/run/runner-claimed
SPOT_NOTICE=/run/runner-spot-notice
# The config holds the runner's own credential. A job can read these files.
remove_registration() {
  rm -f "$RUNNER_DIR/.runner" "$RUNNER_DIR/.credentials" "$RUNNER_DIR/.credentials_rsaparams" \
    || echo "WARNING: runner registration file not removed"
}
uptime_seconds() {
  cut -d. -f1 /proc/uptime
}
SPOT_WATCH_PID=""
on_exit() {
  rc=$?
  if [ -n "${SPOT_WATCH_PID}" ]; then
    kill "$SPOT_WATCH_PID" 2>/dev/null || true
    # After a notice the watcher first reports the outcome, which takes about a second.
    wait "$SPOT_WATCH_PID" 2>/dev/null || true
  fi
  echo "bootstrap exiting rc=$rc"
  remove_registration
  sync
  shutdown -h now
}
trap on_exit EXIT
# Set this to aws.max_lifetime_seconds of the deployment, 3600..21600. The controller reaps at that age.
LIFETIME_SECONDS=3600
systemd-run --on-active="$LIFETIME_SECONDS" --unit=runner-lifetime /sbin/shutdown -h now
# A job ends at this uptime, 120 seconds before the shutdown above can come.
JOB_END_UPTIME_SECONDS=$((LIFETIME_SECONDS - 120))
# A runner that reports no job inside this window is ended.
CLAIM_WINDOW_SECONDS=300
# The controller stores the config after it knows the instance id, so the first
# reads can find nothing.
CONFIG_READS=24
# Bounds of the runner output that is copied to the console.
CONSOLE_LINES=200
CONSOLE_LINE_BYTES=500

mount -o remount,noatime / || echo "WARNING: noatime remount refused"
echo "STEP mount-options up=$(uptime_seconds)s"

# A baked image must never carry a previous registration.
remove_registration
rm -f "$CLAIMED" "$SPOT_NOTICE"

IMDS_TOKEN=$(curl -fsS --max-time 5 --retry 3 -X PUT \
  -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' \
  http://169.254.169.254/latest/api/token)
imds() {
  curl -fsS --max-time 5 --retry 3 -H "X-aws-ec2-metadata-token: $IMDS_TOKEN" \
    "http://169.254.169.254/latest/meta-data/$1"
}
REGION=$(imds placement/region)
INSTANCE_ID=$(imds instance-id)
[[ "$INSTANCE_ID" =~ ^i-[0-9a-f]{8,32}$ ]] || { echo "bootstrap: unexpected instance id"; exit 1; }

# One parameter for each worker: a config is good for one runner only.
PARAM=/ci-burst/runner/jitconfig/$INSTANCE_ID
JIT_CONFIG=""
for ((read_number = 1; read_number <= CONFIG_READS; read_number++)); do
  if JIT_CONFIG=$(aws ssm get-parameter --region "$REGION" --name "$PARAM" \
    --with-decryption --query Parameter.Value --output text 2>/dev/null); then
    break
  fi
  JIT_CONFIG=""
  sleep 5
done
# Never print the value.
if [[ ! "$JIT_CONFIG" =~ ^[A-Za-z0-9+/]+={0,2}$ ]]; then
  echo "bootstrap: no usable runner config"
  exit 1
fi
# The controller registered the runner when it created the config.
echo "STEP register up=$(uptime_seconds)s"

# Only root may read the metadata service: a job step may reach another account.
# Without kernel IPv6 there is no IPv6 path to block.
for address in 169.254.169.254 169.254.170.2; do
  iptables -I OUTPUT -d "$address" -m owner ! --uid-owner 0 -j REJECT
done
if [ -e /proc/net/if_inet6 ]; then
  ip6tables -I OUTPUT -d fd00:ec2::254 -m owner ! --uid-owner 0 -j REJECT
fi

# Limit ptrace to descendants, so a job step cannot attach to the runner above it.
# No decision here reads runner output after a job is claimed, so a refusal only warns.
PTRACE_SCOPE=$(cat /proc/sys/kernel/yama/ptrace_scope 2>/dev/null) || PTRACE_SCOPE=""
if [ "$PTRACE_SCOPE" = 0 ]; then
  sysctl -q -w kernel.yama.ptrace_scope=1 || echo "WARNING: ptrace limit refused"
  PTRACE_SCOPE=$(cat /proc/sys/kernel/yama/ptrace_scope 2>/dev/null) || PTRACE_SCOPE=""
fi
case "$PTRACE_SCOPE" in
  1|2|3) ;;
  *) echo "WARNING: ptrace not limited" ;;
esac

job_account_uid() {
  local uid
  uid=$(id -u runner) && [ "$uid" -gt 0 ] && printf '%s' "$uid"
}
# All four uids must match, so a process with the rights of another account is
# never signalled.
end_job_account() {
  local status pid uid
  uid=$(job_account_uid) || return 0
  for status in /proc/[0-9]*/status; do
    pid=${status#/proc/}
    pid=${pid%/status}
    [ "$pid" != 1 ] || continue
    if grep -qsE "^Uid:([[:space:]]$uid){4}\$" "$status"; then
      kill -KILL "$pid" 2>/dev/null || true
    fi
  done
}
# TERM lets the runner cancel its job and report it. INT is not used: a shell
# starts background commands with INT ignored.
signal_listener() {
  local cmdline pid program uid signalled=1
  uid=$(job_account_uid) || return 1
  for cmdline in /proc/[0-9]*/cmdline; do
    [ -r "$cmdline" ] || continue
    pid=${cmdline#/proc/}
    pid=${pid%/cmdline}
    grep -qsE "^Uid:([[:space:]]$uid){4}\$" "/proc/$pid/status" || continue
    program=""
    IFS= read -r -d '' program 2>/dev/null < "$cmdline" || true
    case "$program" in */bin/Runner.Listener) ;; *) continue ;; esac
    if kill -TERM "$pid" 2>/dev/null; then
      LISTENER_PID=$pid
      signalled=0
    fi
  done
  return "$signalled"
}
# AWS sends a two-minute notice before it reclaims a Spot instance. The job account
# cannot reach the metadata service, so root reads the notice here. The controller
# reads the marker. GitHub runners have no id in this file, so it says unknown.
spot_watch() {
  local token body action host
  host=$(hostname)
  while :; do
    token=$(curl -fsS --max-time 2 -X PUT \
      -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' \
      http://169.254.169.254/latest/api/token) || token=""
    if [ -n "$token" ]; then
      # Without a notice this path is a 404, so curl must not print the error.
      if body=$(curl -fs --max-time 2 -H "X-aws-ec2-metadata-token: $token" \
        http://169.254.169.254/latest/meta-data/spot/instance-action); then
        action=$(printf '%s' "$body" | jq -r '.action // empty' 2>/dev/null) || action=""
        case "$action" in
          terminate|stop|hibernate) ;;
          *) action=unknown ;;
        esac
        echo "bootstrap spot-interruption action=$action host=$host runner=unknown"
        # The exit trap ends this watcher, which must finish its report first.
        SECONDS=0 SPOT_STOP=no
        trap 'SPOT_STOP=yes' TERM
        # After the marker: the main loop ends a runner without a job at this flag.
        touch "$SPOT_NOTICE" || true
        for _ in $(seq 1 120); do
          if [ -e "$CLAIMED" ] && signal_listener; then
            report_runner_end
            return 0
          fi
          if [ "$SPOT_STOP" = yes ] || [ "$SECONDS" -ge 120 ]; then
            return 1
          fi
          sleep 1
        done
        return 1
      fi
    fi
    sleep 5
  done
}
# The marker names the state of the runner process, never the job result.
report_runner_end() {
  local outcome stop
  while :; do
    # Read before the check: the exit trap sends its signal after the runner ended.
    stop=$SPOT_STOP outcome=ended
    [ -e "/proc/$LISTENER_PID" ] || break
    outcome=running
    if [ "$stop" = yes ] || [ "$SECONDS" -ge 110 ]; then
      break
    fi
    sleep 1
  done
  echo "bootstrap spot-runner outcome=$outcome"
}

start_runner() {
  timeout --signal=TERM --kill-after=60 "$((JOB_END_UPTIME_SECONDS - $(uptime_seconds)))" \
    runuser -u runner -- env \
      HOME="$RUNNER_DIR" \
      XDG_CACHE_HOME="$RUNNER_DIR/cache" \
      UV_CACHE_DIR="$RUNNER_DIR/cache/uv" \
      NPM_CONFIG_CACHE="$RUNNER_DIR/cache/npm" \
      npm_config_cache="$RUNNER_DIR/cache/npm" \
      PIP_CACHE_DIR="$RUNNER_DIR/cache/pip" \
      CI_PROFILE_CACHE_ROOT="$RUNNER_DIR/cache/validation" \
      ./run.sh --jitconfig "$JIT_CONFIG"
}
# Copies runner output to the console and notes the claim. Before the claim no
# job code has run, so the line is the runner's own. The frame "runner| " keeps
# a job name from reading as a marker. All input is read, also past the bound.
relay_output() {
  local line lines=0 LC_ALL=C
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
      ????-??-??" "??:??:??"Z: Running job: "*) touch "$CLAIMED" ;;
    esac
    [ "$lines" -lt "$CONSOLE_LINES" ] || continue
    lines=$((lines + 1))
    line=${line//[![:print:]]/}
    printf 'runner| %s\n' "${line:0:$CONSOLE_LINE_BYTES}"
  done
}
# An unreadable clock or uptime counts as passed. The window also closes when
# under a minute is left for a job.
claim_deadline_passed() {
  ! { [ "$(date +%s)" -lt "$CLAIM_DEADLINE" ] \
    && [ "$(uptime_seconds)" -lt "$((JOB_END_UPTIME_SECONDS - 60))" ]; }
}
claim_timeout() {
  echo "STEP claim-timeout up=$(uptime_seconds)s"
  exit 0
}

spot_watch &
SPOT_WATCH_PID=$!

cd "$RUNNER_DIR"
umask 0022
CLAIM_DEADLINE=$(( $(date +%s) + CLAIM_WINDOW_SECONDS ))
claim_deadline_passed && claim_timeout
[ ! -e "$SPOT_NOTICE" ] || exit 0
{ start_runner 2>&1 | relay_output; } &
RUNNER_JOB=$!
END_REASON=""
while kill -0 "$RUNNER_JOB" 2>/dev/null; do
  if [ -z "$END_REASON" ] && [ ! -e "$CLAIMED" ]; then
    if [ -e "$SPOT_NOTICE" ]; then
      END_REASON=spot
    elif claim_deadline_passed; then
      END_REASON=claim
    fi
  fi
  # Repeated: the runner may not yet run as its account at the first pass.
  [ -z "$END_REASON" ] || end_job_account
  sleep 1
done
JOB_RC=0
wait "$RUNNER_JOB" || JOB_RC=$?

# actions/runner can exit 0 whatever the job did: these lines describe the
# runner process only. A claim that raced the window counts as a job.
if [ -e "$CLAIMED" ]; then
  echo "STEP job up=$(uptime_seconds)s"
else
  [ "$END_REASON" != claim ] || claim_timeout
  # The interruption marker reports this ending.
  [ "$END_REASON" != spot ] || exit 0
  # A runner that ends without a job did not do its work.
  [ "$JOB_RC" != 0 ] || JOB_RC=1
fi
case "$JOB_RC" in
  0) echo "bootstrap one-job completed rc=0" ;;
  124|137) echo "bootstrap one-job timeout rc=$JOB_RC" ;;
  *) echo "bootstrap one-job failed rc=$JOB_RC" ;;
esac
exit "$JOB_RC"
