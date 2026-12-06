#!/bin/bash
# Per-session setup for Claude Code cloud sessions.
#
# AGENTS.md tells Claude to run this once at the start of a cloud session. The
# SessionStart hook in .claude/settings.json can't do it under Pitt's policy,
# which sets allowManagedHooksOnly; the hook stays for setups without that
# policy. Running it twice is harmless.
#
# Every cloud session starts from a fresh clone, so this builds the project
# environment from the caches the cloud environment's setup script warmed. Each
# step is a quick no-op when already done. Outside a cloud session it exits
# immediately, because your own environment is already set up.
#
# Full output goes to /tmp/hapticore-session-setup.log. Only a one-line result is
# printed, so it doesn't fill Claude's context.
log=/tmp/hapticore-session-setup.log
echo "=== $(date -u +%Y-%m-%dT%H:%M:%SZ) started (CLAUDE_CODE_REMOTE=${CLAUDE_CODE_REMOTE:-unset})" >> "$log"

if [ "${CLAUDE_CODE_REMOTE:-}" != "true" ] && [ -z "${CLAUDE_CODE_REMOTE_SESSION_ID:-}" ]; then
  echo "not a cloud session; nothing to do" >> "$log"
  echo "Not a cloud session; nothing to do."
  exit 0
fi

# -E (errtrace) makes the ERR trap fire inside step(), where the commands run.
set -Eeuo pipefail
trap 'echo "hapticore cloud setup FAILED near line $LINENO; see $log"; exit 1' ERR
cd "${CLAUDE_PROJECT_DIR:-$(git rev-parse --show-toplevel)}"
export CPM_SOURCE_CACHE="${CPM_SOURCE_CACHE:-/opt/cpm-cache}"
export UV_NATIVE_TLS="${UV_NATIVE_TLS:-1}"

step() {
  echo "--- $*" >> "$log"
  if ! "$@" >> "$log" 2>&1; then
    echo "hapticore cloud setup FAILED at \`$*\`; see $log"
    exit 1
  fi
}

step pixi install --locked
step pixi run install-psychopy
step pixi run mock-cpp-build      # integration tests skip, not fail, without it

# The environment's setup script disables Docker, because allowAllUnixSockets
# would let sandboxed commands reach its root-equivalent socket. This script
# runs inside the sandbox and can't stop a daemon, so it only checks.
if curl --silent --max-time 5 --unix-socket /var/run/docker.sock http://localhost/_ping > /dev/null 2>&1; then
  echo "Docker answers on /var/run/docker.sock" >> "$log"
  echo "hapticore cloud setup complete, but Docker is reachable from sandboxed commands; don't use it. Check the environment's setup script."
  exit 0
fi

echo "=== setup complete" >> "$log"
echo "hapticore cloud setup complete (log: $log)."
