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

# allowAllUnixSockets (set by the environment's setup script) lets sandboxed
# commands reach any Unix socket on the VM, and Docker's is root-equivalent.
# hapticore doesn't use Docker, so stop the daemon if the image started one.
# A hook can't stop a session from starting, so if Docker survives, fail the
# hook loudly; Claude and you both see this output.
docker_answers() {
  curl --silent --max-time 5 --unix-socket /var/run/docker.sock http://localhost/_ping > /dev/null 2>&1
}
if [ -S /var/run/docker.sock ] || pgrep -x dockerd > /dev/null 2>&1; then
  # Stop socket activation too, or the next connection restarts the daemon.
  systemctl stop docker.socket docker.service > /dev/null 2>&1 \
    || service docker stop > /dev/null 2>&1 || pkill -x dockerd || true
  sleep 2
  if docker_answers; then
    echo "WARNING: Docker still answers on /var/run/docker.sock, so it is reachable from sandboxed commands. Don't use Docker in this session."
    exit 1
  fi
fi

pixi install --locked
pixi run install-psychopy
pixi run mock-cpp-build      # integration tests skip, not fail, without it

echo "hapticore cloud setup complete."
