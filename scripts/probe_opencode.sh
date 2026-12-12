#!/usr/bin/env bash
# Reproducible isolated OpenCode bridge-load probe (no model call).
# Usage: scripts/probe_opencode.sh <workspace-with-bridge-installed>
# Expects: opencode on PATH. Uses an isolated HOME so user config is untouched.
set -euo pipefail
WS="${1:?usage: probe_opencode.sh <workspace>}"
export HOME="${PROBE_HOME:-/tmp/opencode/terse-live-home}"
export XDG_CONFIG_HOME="$HOME/.config"
export XDG_DATA_HOME="$HOME/.local/share"
mkdir -p "$HOME"
cd "$WS"
opencode --version
timeout 45 opencode --standalone --print-logs --log-level info debug agents 2>&1 \
  | grep -E "loading plugin|terse" || true
