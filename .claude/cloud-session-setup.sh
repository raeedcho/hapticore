#!/bin/bash
# SessionStart hook for Claude Code cloud sessions, wired up in .claude/settings.json.
#
# Every cloud session starts from a fresh clone, so this builds the project
# environment from the caches that the cloud environment's setup script warmed.
# Local sessions exit immediately, because your own environment is already set
# up. Each step is a quick no-op when already done, so a resumed session pays
# almost nothing.
[ "${CLAUDE_CODE_REMOTE:-}" = "true" ] || exit 0
set -euo pipefail
cd "$CLAUDE_PROJECT_DIR"
export CPM_SOURCE_CACHE="${CPM_SOURCE_CACHE:-/opt/cpm-cache}"
export UV_NATIVE_TLS="${UV_NATIVE_TLS:-1}"

pixi install --locked
pixi run install-psychopy
pixi run mock-cpp-build      # integration tests skip, not fail, without it

# allowAllUnixSockets (set by the environment's setup script) lets sandboxed
# commands reach any Unix socket on the VM, and Docker's is root-equivalent.
# hapticore doesn't use Docker, so stop the daemon if the image started one.
# A hook can't stop a session from starting, so if Docker survives, fail the
# hook loudly; Claude and you both see this output.
if pgrep -x dockerd > /dev/null 2>&1; then
  service docker stop > /dev/null 2>&1 || pkill -x dockerd || true
  sleep 2
  if pgrep -x dockerd > /dev/null 2>&1; then
    echo "WARNING: dockerd is still running, so its socket is reachable from sandboxed commands. Don't use Docker in this session."
    exit 1
  fi
fi

echo "hapticore cloud setup complete."
