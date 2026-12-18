#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN_DIR="${XDG_BIN_HOME:-$HOME/.local/bin}"
CFG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/shear"
BACKUP_DIR="$STATE_DIR/backups/$(date +%Y%m%d-%H%M%S)"

DO_WINDOW_PULL=0
DO_ALL_WRAPPERS=0
DO_FUZZEL=0
DO_BACKDROP=0
DO_GENTOO_PATCH=0
FORCE=0
DRY_RUN=0

usage() {
    cat <<EOF
Usage: $(basename "$0") [OPTIONS]

Install modular shear UX enhancements for niri.

Options:
  --all             Enable --window-pull, --fuzzel, --backdrop, and --gentoo-patch
  --window-pull     Install niri-pull-window, niri-launch-or-focus, and matching wrappers
  --all-wrappers    With --window-pull, install all wrappers even if /usr/bin/<app> is absent
  --fuzzel          Configure launch-prefix in ~/.config/fuzzel/fuzzel.ini
  --backdrop        Install shear-overview-backdrop.kdl and include it in niri config.kdl
  --gentoo-patch    Snapshot stock niri-26.04 with quickpkg, install Portage patch, and rebuild
  --force           Overwrite existing non-shear files in \$BIN_DIR (backups saved first)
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
        --all-wrappers) DO_ALL_WRAPPERS=1 ;;
        --fuzzel) DO_FUZZEL=1 ;;
        --backdrop) DO_BACKDROP=1 ;;
        --gentoo-patch) DO_GENTOO_PATCH=1 ;;
        --force) FORCE=1 ;;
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

backup_file() {
    local src="$1"
    [[ -e "$src" || -L "$src" ]] || return 0
    local rel="${src#"$HOME"/}"
    if [[ "$rel" == "$src" ]]; then
        rel="${src#/}"
    fi
    local dst="$BACKUP_DIR/$rel"
    run_cmd mkdir -p "$(dirname "$dst")"
    run_cmd cp -a "$src" "$dst"
}

is_shear_managed_file() {
    local f="$1"
    [[ -f "$f" ]] || return 1
    grep -qE 'niri-pull-window|shear' "$f" 2>/dev/null
}

wrapper_app_present() {
    local name="$1"
    case "$name" in
        firefox-bin|firefox)
            [[ -x /usr/bin/firefox-bin || -x /usr/bin/firefox ]]
            ;;
        zedit)
            [[ -x /usr/bin/zedit || -x /usr/bin/zeditor || -x /usr/bin/zed ]]
            ;;
        desktopeditors|onlyoffice-desktopeditors)
            [[ -x /usr/bin/onlyoffice-desktopeditors ]]
            ;;
        *)
            [[ -x "/usr/bin/$name" ]]
            ;;
    esac
}

install_window_pull() {
    echo ">>> Installing niri-pull-window and wrappers into $BIN_DIR ..."
    run_cmd mkdir -p "$BIN_DIR" "$STATE_DIR"

    local pull_dst="$BIN_DIR/niri-pull-window"
    if [[ -e "$pull_dst" && ! -L "$pull_dst" ]] && ! cmp -s "$REPO_ROOT/bin/niri-pull-window" "$pull_dst"; then
        backup_file "$pull_dst"
    fi
    run_cmd install -m 755 "$REPO_ROOT/bin/niri-pull-window" "$pull_dst"
    run_cmd ln -sfn niri-pull-window "$BIN_DIR/niri-launch-or-focus"

    local manifest="$STATE_DIR/installed-wrappers.txt"
    local installed_list=()

    for entry in "$REPO_ROOT/wrappers/"*; do
        local name
        name="$(basename "$entry")"
        if [[ $DO_ALL_WRAPPERS -eq 0 ]] && ! wrapper_app_present "$name"; then
            continue
        fi

        local dst="$BIN_DIR/$name"
        if [[ -L "$entry" ]]; then
            local link_target
            link_target="$(readlink "$entry")"
            if [[ -e "$dst" || -L "$dst" ]]; then
                if [[ -L "$dst" && "$(readlink "$dst")" == "$link_target" ]]; then
                    installed_list+=("$name")
                    continue
                fi
                if [[ $FORCE -eq 0 ]]; then
                    echo "  [skip] $dst already exists (use --force to overwrite)"
                    continue
                fi
                backup_file "$dst"
            fi
            run_cmd ln -sfn "$link_target" "$dst"
            installed_list+=("$name")
        else
            if [[ -e "$dst" || -L "$dst" ]]; then
                if cmp -s "$entry" "$dst"; then
                    installed_list+=("$name")
                    continue
                fi
                if ! is_shear_managed_file "$dst" && [[ $FORCE -eq 0 ]]; then
                    echo "  [skip] $dst already exists and is not managed by shear (use --force to overwrite)"
                    continue
                fi
                backup_file "$dst"
            fi
            run_cmd install -m 755 "$entry" "$dst"
            installed_list+=("$name")
        fi
    done

    if [[ $DRY_RUN -eq 0 ]]; then
        printf '%s\n' "${installed_list[@]}" > "$manifest"
    else
        echo "[dry-run] write wrapper manifest $manifest (${#installed_list[@]} entries)"
    fi

    case ":$PATH:" in
        *":$BIN_DIR:"*) ;;
        *) echo "Note: $BIN_DIR is not in your current PATH." ;;
    esac
}

install_fuzzel() {
    local fuzzel_dir="$CFG_DIR/fuzzel"
    local fuzzel_ini="$fuzzel_dir/fuzzel.ini"
    local prefix="$BIN_DIR/niri-launch-or-focus"
    echo ">>> Configuring fuzzel launch-prefix in $fuzzel_ini ..."
    run_cmd mkdir -p "$fuzzel_dir"

    if [[ ! -f "$fuzzel_ini" ]]; then
        if [[ $DRY_RUN -eq 1 ]]; then
            echo "[dry-run] create $fuzzel_ini with launch-prefix=$prefix"
        else
            printf '[main]\nlaunch-prefix=%s\n' "$prefix" > "$fuzzel_ini"
        fi
        return 0
    fi

    backup_file "$fuzzel_ini"
    if [[ $DRY_RUN -eq 1 ]]; then
        echo "[dry-run] update launch-prefix=$prefix in $fuzzel_ini"
        return 0
    fi

    python3 - "$fuzzel_ini" "$prefix" <<'PY'
import pathlib, sys
ini_path = pathlib.Path(sys.argv[1])
prefix = sys.argv[2]
lines = ini_path.read_text(encoding="utf-8").splitlines(keepends=True)
out = []
in_main = False
saw_main = False
updated = False
for line in lines:
    stripped = line.strip()
    if stripped.startswith("[") and stripped.endswith("]"):
        if in_main and not updated:
            out.append(f"launch-prefix={prefix}\n")
            updated = True
        in_main = (stripped.lower() == "[main]")
        saw_main = saw_main or in_main
        out.append(line)
        continue
    if in_main and stripped.startswith("launch-prefix="):
        if not updated:
            out.append(f"launch-prefix={prefix}\n")
            updated = True
        continue
    out.append(line)

if in_main and not updated:
    out.append(f"launch-prefix={prefix}\n")
    updated = True
elif not saw_main:
    if out and not out[-1].endswith("\n"):
        out[-1] += "\n"
    out.extend(["\n[main]\n", f"launch-prefix={prefix}\n"])

ini_path.write_text("".join(out), encoding="utf-8")
PY
}

install_backdrop() {
    local niri_dir="$CFG_DIR/niri"
    local backdrop_dst="$niri_dir/shear-overview-backdrop.kdl"
    local cfg_kdl="$niri_dir/config.kdl"
    echo ">>> Installing unified overview wallpaper backdrop into $niri_dir ..."
    run_cmd mkdir -p "$niri_dir"

    if [[ -f "$backdrop_dst" ]] && ! cmp -s "$REPO_ROOT/config/overview-backdrop.kdl" "$backdrop_dst"; then
        backup_file "$backdrop_dst"
    fi
    run_cmd install -m 644 "$REPO_ROOT/config/overview-backdrop.kdl" "$backdrop_dst"

    if [[ -f "$cfg_kdl" ]]; then
        if ! grep -qF 'include "shear-overview-backdrop.kdl"' "$cfg_kdl"; then
            backup_file "$cfg_kdl"
            if [[ $DRY_RUN -eq 1 ]]; then
                echo "[dry-run] append 'include \"shear-overview-backdrop.kdl\"' to $cfg_kdl"
            else
                printf '\ninclude "shear-overview-backdrop.kdl"\n' >> "$cfg_kdl"
            fi
        fi
        if [[ $DRY_RUN -eq 0 ]] && command -v niri >/dev/null 2>&1; then
            niri validate -c "$cfg_kdl"
        fi
    else
        echo "Note: $cfg_kdl not found; include \"shear-overview-backdrop.kdl\" manually when ready."
    fi
}

install_gentoo_patch() {
    echo ">>> Installing niri-26.04 2D overview patch via Gentoo Portage ..."
    if ! command -v emerge >/dev/null 2>&1 || ! command -v quickpkg >/dev/null 2>&1; then
        echo "Error: --gentoo-patch requires Gentoo Portage (emerge and quickpkg)." >&2
        exit 1
    fi
    if [[ ! -x /usr/bin/niri ]]; then
        echo "Error: /usr/bin/niri not found." >&2
        exit 1
    fi

    local stock_dir="$STATE_DIR/backup-stock-26.04"
    local stock_sha="$stock_dir/niri.sha256"
    local patch_src="$REPO_ROOT/patches/niri-26.04-overview-2d-pan.patch"
    local patch_dst_dir="/etc/portage/patches/gui-wm/niri-26.04"
    local patch_dst="$patch_dst_dir/niri-26.04-overview-2d-pan.patch"

    if [[ $DRY_RUN -eq 0 ]]; then
        sudo -v
    else
        echo "[dry-run] sudo -v"
    fi

    run_cmd mkdir -p "$stock_dir"
    if [[ ! -f "$stock_sha" ]]; then
        if [[ $DRY_RUN -eq 1 ]]; then
            echo "[dry-run] save stock /usr/bin/niri backup and sha256 to $stock_dir"
            echo "[dry-run] sudo env FEATURES=\"-getbinpkg -binpkg-request-signature\" quickpkg =gui-wm/niri-26.04"
        else
            cp -a /usr/bin/niri "$stock_dir/niri"
            sha256sum /usr/bin/niri > "$stock_sha"
            sudo env FEATURES="-getbinpkg -binpkg-request-signature" quickpkg =gui-wm/niri-26.04
        fi
    elif sha256sum -c --status "$stock_sha"; then
        run_cmd sudo env FEATURES="-getbinpkg -binpkg-request-signature" quickpkg =gui-wm/niri-26.04
    else
        echo "Current /usr/bin/niri differs from saved stock checksum; preserving existing stock quickpkg snapshot."
    fi

    run_cmd sudo mkdir -p "$patch_dst_dir"
    run_cmd sudo install -m 644 "$patch_src" "$patch_dst"
    run_cmd sudo emerge -1 --getbinpkg=n =gui-wm/niri-26.04
    echo "Done. Log out and back in to start the newly built niri binary."
}

[[ $DO_WINDOW_PULL -eq 1 ]] && install_window_pull
[[ $DO_FUZZEL -eq 1 ]] && install_fuzzel
[[ $DO_BACKDROP -eq 1 ]] && install_backdrop
[[ $DO_GENTOO_PATCH -eq 1 ]] && install_gentoo_patch

echo ">>> shear install completed."
