#!/usr/bin/env bash
set -euo pipefail

BIN_DIR="${XDG_BIN_HOME:-$HOME/.local/bin}"
CFG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/shear"

DO_WINDOW_PULL=0
DO_FUZZEL=0
DO_BACKDROP=0
DO_GENTOO_PATCH=0
DRY_RUN=0

usage() {
    cat <<EOF
Usage: $(basename "$0") [OPTIONS]

Uninstall shear components and optionally restore stock Gentoo niri-26.04.

Options:
  --all             Uninstall all components enabled below
  --window-pull     Remove niri-pull-window, niri-launch-or-focus, and shear-managed wrappers
  --fuzzel          Remove niri-launch-or-focus launch-prefix from ~/.config/fuzzel/fuzzel.ini
  --backdrop        Remove shear-overview-backdrop.kdl include and file
  --gentoo-patch    Remove Portage patch and restore stock =gui-wm/niri-26.04 from quickpkg
  --dry-run         Print planned operations without modifying files or running sudo
  -h, --help        Show this help message
EOF
}

if [[ $# -eq 0 ]]; then
    usage
    exit 0
fi

while [[ $# -gt 0 ]]; do
    case "$1" in
        --all)
            DO_WINDOW_PULL=1
            DO_FUZZEL=1
            DO_BACKDROP=1
            DO_GENTOO_PATCH=1
            ;;
        --window-pull) DO_WINDOW_PULL=1 ;;
        --fuzzel) DO_FUZZEL=1 ;;
        --backdrop) DO_BACKDROP=1 ;;
        --gentoo-patch) DO_GENTOO_PATCH=1 ;;
        --dry-run) DRY_RUN=1 ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
    shift
done

run_cmd() {
    if [[ $DRY_RUN -eq 1 ]]; then
        printf '[dry-run]'
        printf ' %q' "$@"
        printf '\n'
    else
        "$@"
    fi
}

uninstall_window_pull() {
    echo ">>> Removing niri-pull-window and shear-managed wrappers from $BIN_DIR ..."
    local manifest="$STATE_DIR/installed-wrappers.txt"
    if [[ -f "$manifest" ]]; then
        while IFS= read -r name; do
            [[ -n "$name" ]] || continue
            local target="$BIN_DIR/$name"
            if [[ -L "$target" ]]; then
                run_cmd rm -f "$target"
            elif [[ -f "$target" ]] && grep -qE 'niri-pull-window' "$target" 2>/dev/null; then
                run_cmd rm -f "$target"
            fi
        done < "$manifest"
        run_cmd rm -f "$manifest"
    fi
    run_cmd rm -f "$BIN_DIR/niri-launch-or-focus" "$BIN_DIR/niri-pull-window"
}

uninstall_fuzzel() {
    local fuzzel_ini="$CFG_DIR/fuzzel/fuzzel.ini"
    [[ -f "$fuzzel_ini" ]] || return 0
    echo ">>> Removing shear launch-prefix from $fuzzel_ini ..."
    if [[ $DRY_RUN -eq 1 ]]; then
        echo "[dry-run] strip launch-prefix referencing niri-launch-or-focus from $fuzzel_ini"
        return 0
    fi
    python3 - "$fuzzel_ini" <<'PY'
import pathlib, sys
p = pathlib.Path(sys.argv[1])
lines = p.read_text(encoding="utf-8").splitlines(keepends=True)
out = [ln for ln in lines if not (ln.strip().startswith("launch-prefix=") and "niri-launch-or-focus" in ln)]
p.write_text("".join(out), encoding="utf-8")
PY
}

uninstall_backdrop() {
    local niri_dir="$CFG_DIR/niri"
    local cfg_kdl="$niri_dir/config.kdl"
    local backdrop_dst="$niri_dir/shear-overview-backdrop.kdl"
    echo ">>> Removing shear-overview-backdrop.kdl ..."
    if [[ -f "$cfg_kdl" ]]; then
        if [[ $DRY_RUN -eq 1 ]]; then
            echo "[dry-run] remove 'include \"shear-overview-backdrop.kdl\"' from $cfg_kdl"
        else
            python3 - "$cfg_kdl" <<'PY'
import pathlib, sys
p = pathlib.Path(sys.argv[1])
lines = p.read_text(encoding="utf-8").splitlines(keepends=True)
out = [ln for ln in lines if ln.strip() != 'include "shear-overview-backdrop.kdl"']
p.write_text("".join(out), encoding="utf-8")
PY
        fi
    fi
    run_cmd rm -f "$backdrop_dst"
    if [[ $DRY_RUN -eq 0 && -f "$cfg_kdl" ]] && command -v niri >/dev/null 2>&1; then
        niri validate -c "$cfg_kdl"
    fi
}

uninstall_gentoo_patch() {
    echo ">>> Removing Portage patch and restoring stock =gui-wm/niri-26.04 ..."
    local stock_sha="$STATE_DIR/backup-stock-26.04/niri.sha256"
    local patch_dst_dir="/etc/portage/patches/gui-wm/niri-26.04"
    local patch_dst="$patch_dst_dir/niri-26.04-overview-2d-pan.patch"

    if [[ $DRY_RUN -eq 1 ]]; then
        echo "[dry-run] sudo rm -f $patch_dst"
        echo "[dry-run] restore stock =gui-wm/niri-26.04 via quickpkg or source emerge"
        return 0
    fi

    sudo -v
    sudo rm -f "$patch_dst"
    sudo rmdir --ignore-fail-on-non-empty "$patch_dst_dir" /etc/portage/patches/gui-wm /etc/portage/patches 2>/dev/null || true

    if sudo bash -c 'compgen -G "/var/cache/binpkgs/gui-wm/niri/niri-26.04*.gpkg.tar" >/dev/null || compgen -G "/var/cache/binpkgs/gui-wm/niri/niri-26.04*.tbz2" >/dev/null || compgen -G "/var/cache/binpkgs/gui-wm/niri-26.04*.gpkg.tar" >/dev/null'; then
        sudo env FEATURES="-getbinpkg -binpkg-request-signature" emerge -1 --usepkgonly --nodeps =gui-wm/niri-26.04
        if [[ -f "$stock_sha" ]]; then
            sha256sum -c "$stock_sha"
        fi
    else
        echo "No quickpkg snapshot found; rebuilding unpatched =gui-wm/niri-26.04 from source..."
        sudo emerge -1 --getbinpkg=n =gui-wm/niri-26.04
    fi
    echo "Done. Log out and back in to return to stock niri."
}

[[ $DO_WINDOW_PULL -eq 1 ]] && uninstall_window_pull
[[ $DO_FUZZEL -eq 1 ]] && uninstall_fuzzel
[[ $DO_BACKDROP -eq 1 ]] && uninstall_backdrop
[[ $DO_GENTOO_PATCH -eq 1 ]] && uninstall_gentoo_patch

echo ">>> shear uninstall completed."
