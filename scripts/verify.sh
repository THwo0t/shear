#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

echo ">>> 1/5 Python syntax check..."
python3 -m py_compile bin/niri-pull-window tests/test_niri_pull_window.py

echo ">>> 2/5 Shell syntax check..."
for f in wrappers/*; do
    [[ -L "$f" ]] && continue
    case "$(basename "$f")" in
        onlyoffice-desktopeditors) bash -n "$f" ;;
        *) sh -n "$f" ;;
    esac
done
for f in scripts/*.sh; do
    bash -n "$f"
done

echo ">>> 3/5 Portability / secret leak check..."
if grep -rnE '/home/[a-zA-Z0-9._-]+|127\.0\.0\.1:[0-9]+' bin wrappers scripts tests config patches README.md; then
    echo "ERROR: found hardcoded home directory path or local proxy!" >&2
    exit 1
fi

echo ">>> 4/5 Running mock niri IPC unit test suite..."
python3 -m unittest discover -s tests -v

echo ">>> 5/5 Optional niri config validation..."
if command -v niri >/dev/null 2>&1; then
    niri validate -c config/overview-backdrop.kdl
else
    echo "niri binary not in PATH; skipping 'niri validate'."
fi

echo ">>> All shear verification checks passed."
