#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

RUFF_VERSION="0.17.7"
SHELLCHECK_VERSION="0.11.0.1"

step() {
  local name="$1"
  shift
  printf '\n==> %s\n' "$name"
  if ! "$@"; then
    printf '\nverify: %s failed\n' "$name" >&2
    exit 1
  fi
}

ruff() {
  uvx "ruff@${RUFF_VERSION}" "$@"
}

shell_scripts() {
  git ls-files --cached --others --exclude-standard -z -- '*.sh'
}

shellcheck_all() {
  shell_scripts | xargs -0 uvx --from "shellcheck-py==${SHELLCHECK_VERSION}" shellcheck --severity=style
}

cargo_gui() {
  (cd gui && cargo "$@")
}

step "guardrails" uv run --quiet scripts/guardrails.py
step "ruff lint" ruff check .
step "ruff format" ruff format --check .
step "shellcheck" shellcheck_all
step "rustfmt" cargo_gui fmt --check
step "clippy" cargo_gui clippy --locked --all-targets -- -D warnings
step "gui tests" cargo_gui test --locked
printf '\nverify: all checks passed\n'
