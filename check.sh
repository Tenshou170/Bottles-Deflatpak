#!/usr/bin/env bash
# check.sh — run the project's quality checks from a local venv.
#
# Runs the exact hooks declared in .pre-commit-config.yaml (whitespace/EOF,
# YAML/XML/JSON, large files, ruff lint, ruff-format and mypy) through
# pre-commit installed in ./venv. Nothing is installed system-wide; hook
# environments are cached by pre-commit under ~/.cache/pre-commit.
#
# Usage:
#   ./check.sh              # run every hook, re-running once after autofixes
#   ./check.sh --fix        # accepted for compatibility (autofix is default)
#   ./check.sh --all        # accepted for compatibility (all files are default)
#
# Hook versions (ruff, mypy, their stubs) live in .pre-commit-config.yaml, so
# this script, CI and a local `pre-commit install` all run identical tools.
# Bump versions there, not here.

set -euo pipefail

for arg in "$@"; do
    case "$arg" in
        --fix) ;; # autofix pass is always enabled
        --all) ;; # all files are always checked
        -h | --help)
            sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *)
            echo "Unknown option: $arg (try --help)" >&2
            exit 2
            ;;
    esac
done

VENV_PATH="./venv"
PYTHON_BIN="$VENV_PATH/bin/python3"
PIP_BIN="$VENV_PATH/bin/pip"
PRE_COMMIT_VERSION="4.7.0"

# ---------------------------------------------------------------------------
# 1. Ensure the venv exists
# ---------------------------------------------------------------------------
if [ ! -f "$PYTHON_BIN" ]; then
    echo "==> Creating virtual environment at $VENV_PATH ..."
    python3 -m venv "$VENV_PATH"
fi

# ---------------------------------------------------------------------------
# 2. Ensure a pinned pre-commit is available in it
# ---------------------------------------------------------------------------
_installed_version() {
    "$PYTHON_BIN" -c "
import importlib.metadata
try:
    print(importlib.metadata.version('$1'))
except importlib.metadata.PackageNotFoundError:
    print('')
" 2>/dev/null
}

if [ "$(_installed_version pre-commit)" != "$PRE_COMMIT_VERSION" ]; then
    echo "==> Installing pre-commit==$PRE_COMMIT_VERSION ..."
    "$PIP_BIN" install --quiet "pre-commit==${PRE_COMMIT_VERSION}"
fi

# ---------------------------------------------------------------------------
# 3. Run the hooks
# ---------------------------------------------------------------------------
run_hooks() {
    echo ""
    echo "--- pre-commit (all files) ---"
    "$PYTHON_BIN" -m pre_commit run --all-files
}

STATUS=0
run_hooks || STATUS=$?

if [ "$STATUS" -ne 0 ]; then
    # Formatting hooks (ruff --fix, ruff-format, eof-fixer, ...) apply their
    # changes directly and then return non-zero because files changed. Run
    # once more so the exit status reflects the settled tree.
    echo ""
    echo "==> Hooks may have applied formatting fixes; re-running hooks ..."
    STATUS=0
    run_hooks || STATUS=$?
fi

echo ""
if [ "$STATUS" -eq 0 ]; then
    echo "============================================="
    echo "  All checks passed."
    echo "============================================="
else
    echo "============================================="
    echo "  One or more checks FAILED. See output above."
    echo "============================================="
fi

exit "$STATUS"
