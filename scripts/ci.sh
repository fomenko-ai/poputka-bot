#!/usr/bin/env bash
set -euo pipefail

project_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$project_root"

uv sync --locked --all-extras
before_hooks="$(git diff --binary | sha256sum)"
uv run --no-sync pre-commit run --all-files
after_hooks="$(git diff --binary | sha256sum)"
if [[ "$before_hooks" != "$after_hooks" ]]; then
    echo "Hooks changed unstaged files" >&2
    exit 1
fi
uv run --no-sync pytest --strict-markers
