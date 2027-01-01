#!/usr/bin/env bash
# The overflow worker on a disposable Linux runner: `prepare`, then `register`, then `run`.
# Only `register` sees a secret of the mirror: the key to a one-job credential (CIB_CREDENTIAL), or else the
# registration token. The job runs in `run`.
set -euo pipefail

RUNNER_VERSION=13.3.0
SHA256_AMD64=29c95bf65db9444abdd08851c46c26fd81fc6849033d2b055cadcedb1014c5de
SHA256_ARM64=ab81eb1bf3e473b7c18be44810e1ff4d73467f93d181754dcab20bd495152a6d
# TEST-NET-1: stands for the forge when it is reached at another address.
FORGE_STAND_IN=192.0.2.10

WORK=${CIB_WORK:-${RUNNER_TEMP:?RUNNER_TEMP or CIB_WORK must be set}/ci-burst}
BIN=${CIB_RUNNER_BIN:-$WORK/forgejo-runner}
SUDO=${CIB_SUDO-sudo}

fail() {
  echo "::error::ci-burst: $*" >&2
  exit 1
}

require() {
  [[ "${CIB_KEY:-}" =~ ^[A-Za-z0-9]{1,40}$ ]] || fail "unexpected key"
  [[ "${CIB_HANDLE:-}" =~ ^[A-Za-z0-9-]{1,64}$ ]] || fail "unexpected handle"
  [[ "${CIB_LABELS:-}" =~ ^[A-Za-z0-9._:/@,-]{1,2000}$ ]] || fail "unexpected labels"
  [[ "${CIB_JOB_TIMEOUT_MINUTES:-}" =~ ^[1-9][0-9]{0,2}$ ]] || fail "unexpected timeout"
  [[ "${CIB_FORGE_URL:-}" =~ ^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._-]+)*/?$ ]] \
    || fail "set the repository variable CI_BURST_FORGE_URL to the forge's base URL"
}

forge_host() {
  local rest=${CIB_FORGE_URL#*://}
  rest=${rest%%/*}
  echo "${rest%%:*}"
}

forge_port() {
  local rest=${CIB_FORGE_URL#*://}
  rest=${rest%%/*}
  if [[ "$rest" == *:* ]]; then
    echo "${rest##*:}"
  elif [[ "$CIB_FORGE_URL" == https://* ]]; then
    echo 443
  else
    echo 80
  fi
}

# CI_BURST_FORGE_CONNECT=ip:port reaches a forge that public DNS does not name, through a TCP relay.
# The URL, and so the TLS certificate check, stays the same. Job containers follow the same rule.
reach_forge() {
  [ -n "${CIB_FORGE_CONNECT:-}" ] || return 0
  [[ "$CIB_FORGE_CONNECT" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}:[0-9]{1,5}$ ]] || fail "CI_BURST_FORGE_CONNECT must be ip:port"
  local host port chain
  host=$(forge_host)
  port=$(forge_port)
  echo "$FORGE_STAND_IN $host" | $SUDO tee -a /etc/hosts >/dev/null
  # OUTPUT serves this machine, PREROUTING serves job containers.
  for chain in OUTPUT PREROUTING; do
    $SUDO iptables -t nat -A "$chain" -d "$FORGE_STAND_IN" -p tcp --dport "$port" \
      -j DNAT --to-destination "$CIB_FORGE_CONNECT"
  done
}

prepare() {
  require
  mkdir -p "$WORK"
  if [ ! -x "$BIN" ]; then
    local arch sha
    case "$(uname -m)" in
      x86_64) arch=amd64 sha=$SHA256_AMD64 ;;
      aarch64 | arm64) arch=arm64 sha=$SHA256_ARM64 ;;
      *) fail "unsupported architecture $(uname -m)" ;;
    esac
    curl -fsSL --retry 3 --max-time 300 -o "$BIN.download" \
      "https://code.forgejo.org/forgejo/runner/releases/download/v$RUNNER_VERSION/forgejo-runner-$RUNNER_VERSION-linux-$arch"
    echo "$sha  $BIN.download" | sha256sum -c - >/dev/null || fail "runner checksum mismatch"
    chmod 0755 "$BIN.download"
    mv "$BIN.download" "$BIN"
  fi
  reach_forge
  curl -fsS --retry 3 --max-time 20 -o /dev/null "${CIB_FORGE_URL%/}/api/healthz" \
    || fail "the forge does not answer from this runner"
}

# A job container gets no Docker socket and no privilege.
write_config() {
  local options="" envs="{}"
  if [ -n "${CIB_JOB_ENV:-}" ]; then
    # JSON is valid YAML, so the checked object goes into the file as it is.
    envs=$(jq -ce 'if type == "object" and all(.[]; type == "string") then . else false end' <<<"$CIB_JOB_ENV") \
      || fail "the job environment must be a JSON object of strings"
  fi
  if [ -n "${CIB_FORGE_CONNECT:-}" ]; then
    options="--add-host=$(forge_host):$FORGE_STAND_IN"
  fi
  cat >"$WORK/config.yml" <<CONFIG
runner:
  file: $WORK/.runner
  capacity: 1
  timeout: ${CIB_JOB_TIMEOUT_MINUTES}m
  shutdown_timeout: 30s
  envs: $envs
cache:
  enabled: false
container:
  privileged: false
  docker_host: "-"
  options: "$options"
host:
  workdir_parent: $WORK/jobs
CONFIG
}

# The controller registered this one-job runner itself, so no registration token is on this machine.
open_credential() {
  [ -n "${CIB_HANDOVER_KEY:-}" ] || fail "set the repository secret CI_BURST_HANDOVER_KEY"
  local plain
  plain=$(printf %s "$CIB_CREDENTIAL" | openssl enc -d -aes-256-cbc -pbkdf2 -iter 100000 -md sha256 -a -A \
    -pass env:CIB_HANDOVER_KEY 2>/dev/null) || fail "the credential does not open with CI_BURST_HANDOVER_KEY"
  [[ "$plain" =~ ^([0-9a-f-]{36})\ ([A-Za-z0-9_-]{16,128})$ ]] || fail "unexpected credential"
  printf %s "${BASH_REMATCH[1]}" >"$WORK/uuid"
  printf %s "${BASH_REMATCH[2]}" >"$WORK/token"
}

register() {
  require
  umask 077
  write_config
  if [ -n "${CIB_CREDENTIAL:-}" ]; then
    open_credential
    return
  fi
  [ -n "${CIB_REGISTRATION_TOKEN:-}" ] || fail "set the repository secret CI_BURST_REGISTRATION_TOKEN"
  (cd "$WORK" && "$BIN" -c "$WORK/config.yml" register --no-interactive \
    --instance "${CIB_FORGE_URL%/}" --token "$CIB_REGISTRATION_TOKEN" \
    --name "ovf-$CIB_KEY" --labels "$CIB_LABELS" --ephemeral)
}

run_job() {
  require
  local rc=0 log="$WORK/one-job.log"
  local connect=() label
  if [ -f "$WORK/uuid" ]; then
    connect=(--url "${CIB_FORGE_URL%/}" --uuid "$(cat "$WORK/uuid")" --token-url "file://$WORK/token")
    local IFS=,
    for label in $CIB_LABELS; do connect+=(--label "$label"); done
    unset IFS
  fi
  (cd "$WORK" && "$BIN" -c "$WORK/config.yml" one-job --handle "$CIB_HANDLE" ${connect[@]+"${connect[@]}"}) 2>&1 \
    | tee "$log" || rc=$?
  rm -f "$WORK/.runner" "$WORK/uuid" "$WORK/token"
  # Another runner took the job first: nothing is wrong, and nothing was run here.
  if [ "$rc" = 2 ] && grep -q '^Error: no task received' "$log"; then
    echo "ci-burst: the job was no longer waiting"
    return 0
  fi
  return "$rc"
}

case "${1:-}" in
  prepare) prepare ;;
  register) register ;;
  run) run_job ;;
  *) fail "usage: worker.sh prepare|register|run" ;;
esac
