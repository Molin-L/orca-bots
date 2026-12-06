#!/usr/bin/env bash
# Demo script for the orca-hello skill. Read-only: prints a greeting and
# a short report of the environment.
set -euo pipefail

name="${1:-there}"

echo "Hello, ${name}, from orca-bots!"
echo
echo "date:   $(date '+%Y-%m-%d %H:%M:%S %Z')"
echo "os:     $(uname -sr)"
echo "cwd:    $(pwd)"
if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "repo:   $(basename "$(git rev-parse --show-toplevel)")"
  echo "branch: $(git symbolic-ref --short -q HEAD || echo '(detached)')"
else
  echo "repo:   (not a git repository)"
fi
