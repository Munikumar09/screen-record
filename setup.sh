#!/usr/bin/env bash
# Install distro packages only; safe to rerun after cloning or updating the repo.
set -Eeuo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

usage() {
    cat <<'EOF'
Usage: bash setup.sh [--check] [--audio-only] [--desktop auto|gnome|kde]

Install the recorder's dependencies on Ubuntu 22.04 or newer.
Run as your normal desktop user; sudo is used only for package installation.

  --check          Check installed dependencies without installing anything
  --audio-only     Install/check only the original audio recorder's dependencies
  --desktop NAME   Select a screen-sharing backend (default: detect the desktop)
  -h, --help       Show this help

Screen mode supports Ubuntu GNOME and KDE Plasma (Wayland).
Other desktops can use --audio-only or supply their own ScreenCast portal.
EOF
}

fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

load_os_release() {
    [[ -r /etc/os-release ]] || fail 'Cannot identify this OS: /etc/os-release is missing.'
    # This file is supplied by the operating system, not the repository.
    source /etc/os-release
}

is_installed() {
    local status
    status=$(dpkg-query -W -f='${Architecture} ${Status}\n' "$1" 2>/dev/null) || return 1
    # A package name may return both amd64 and i386 entries on gaming desktops.
    # Require the native architecture (or an architecture-independent package).
    awk -v native="$NATIVE_ARCH" '
        ($1 == native || $1 == "all") && $2 == "install" && $3 == "ok" && $4 == "installed" { found=1 }
        END { exit !found }
    ' <<<"$status"
}

has_candidate() {
    apt-cache policy "$1" | awk '/Candidate:/ && $2 != "(none)" { found=1 } END { exit !found }'
}

verify_dependencies() {
    local cmd
    for cmd in ffmpeg ffprobe pactl; do
        command -v "$cmd" >/dev/null 2>&1 || fail "Missing $cmd. Run: bash setup.sh"
    done
    if ! $AUDIO_ONLY; then
        /usr/bin/python3 "$SCRIPT_DIR/screen_recorder.py" --check ||
            fail 'Screen-capture libraries failed validation. See the error above.'
    fi
    echo 'Dependency checks passed.'
}

session_notes() {
    # Package checks also work over SSH/as root. Never capture anything or
    # restart the user's audio/portal services as part of installation.
    if ((EUID == 0)) || [[ -z ${DISPLAY:-}${WAYLAND_DISPLAY:-} ]]; then
        echo 'Run the recorder as your normal user from a graphical desktop session.'
        return
    fi
    if ! pactl info >/dev/null 2>&1; then
        echo 'Audio is not available in this session. Log out and back in before recording.'
    fi
    if ! $AUDIO_ONLY && [[ "$DESKTOP" == kde && ${XDG_SESSION_TYPE:-} != wayland ]]; then
        echo 'For KDE screen recording, select Plasma (Wayland) at the login screen.'
    fi
}

main() {
    local CHECK_ONLY=false DESKTOP=auto AUDIO_ONLY=false
    local ID="" VERSION_ID="" PRETTY_NAME="" NATIVE_ARCH
    local desktop_env package
    local -a PACKAGES MISSING=() ROOT=()
    while (($#)); do
        case "$1" in
            --check) CHECK_ONLY=true ;;
            --audio-only) AUDIO_ONLY=true ;;
            --desktop)
                (($# >= 2)) || fail '--desktop requires auto, gnome, or kde.'
                DESKTOP=$2
                shift ;;
            -h|--help) usage; return 0 ;;
            *) fail "Unknown option: $1 (see --help)" ;;
        esac
        shift
    done
    case "$DESKTOP" in auto|gnome|kde) ;; *) fail '--desktop must be auto, gnome, or kde.' ;; esac
    # Stable apt-cache output, including on non-English Ubuntu installations.
    export LC_ALL=C
    load_os_release
    [[ "$ID" == ubuntu ]] || fail 'This installer supports Ubuntu and official Ubuntu flavors only.'
    [[ "$VERSION_ID" =~ ^[0-9]+\.[0-9]+$ ]] || fail 'Cannot determine the Ubuntu release.'
    dpkg --compare-versions "$VERSION_ID" ge 22.04 || fail 'Ubuntu 22.04 or newer is required.'
    NATIVE_ARCH=$(dpkg --print-architecture)
    command -v apt-get >/dev/null 2>&1 || fail 'apt-get is not available.'

    PACKAGES=(ffmpeg pulseaudio-utils)
    if ! $AUDIO_ONLY; then
        if [[ "$DESKTOP" == auto ]]; then
            desktop_env=":${XDG_CURRENT_DESKTOP:-}:${XDG_SESSION_DESKTOP:-}:${DESKTOP_SESSION:-}:"
            case "${desktop_env,,}" in
                *gnome*|*:ubuntu:*) DESKTOP=gnome ;;
                *kde*|*plasma*) DESKTOP=kde ;;
                *) fail 'Cannot select a ScreenCast backend for this desktop. Run from Ubuntu GNOME or Plasma, use --desktop gnome/kde explicitly, or use --audio-only.' ;;
            esac
        fi
        PACKAGES+=(python3 python3-gi gir1.2-gstreamer-1.0
            gstreamer1.0-pipewire gstreamer1.0-plugins-base gstreamer1.0-plugins-good
            pipewire dbus-user-session xdg-desktop-portal "xdg-desktop-portal-$DESKTOP")
    fi
    printf 'Ubuntu recorder setup — %s\n' "${PRETTY_NAME:-Ubuntu $VERSION_ID}"
    if $AUDIO_ONLY; then echo 'Mode: audio only'; else printf 'Screen-sharing backend: %s\n' "$DESKTOP"; fi

    for package in "${PACKAGES[@]}"; do
        if ! is_installed "$package"; then MISSING+=("$package"); fi
    done
    if ((${#MISSING[@]})); then
        printf '\nMissing packages:\n'
        printf '  %s\n' "${MISSING[@]}"
        if $CHECK_ONLY; then
            fail 'Dependencies are missing. Rerun without --check to install them.'
        fi
        if ((EUID != 0)); then
            command -v sudo >/dev/null 2>&1 || fail 'sudo is required to install packages.'
            ROOT=(sudo)
            sudo -v || fail 'Administrator permission is required to install Ubuntu packages.'
        fi
        "${ROOT[@]}" apt-get update || fail 'Could not update APT. Check your network and configured repositories, then rerun setup.'
        # FFmpeg and pulseaudio-utils live in Universe on some releases.
        # Enable the official component only if a needed package is unavailable.
        for package in "${MISSING[@]}"; do
            if ! has_candidate "$package"; then
                echo 'Enabling the Ubuntu Universe repository for required packages…'
                "${ROOT[@]}" apt-get install -y --no-install-recommends software-properties-common ||
                    fail 'Could not install the Ubuntu repository management tool.'
                "${ROOT[@]}" add-apt-repository -y -n universe || fail 'Could not enable Ubuntu Universe.'
                "${ROOT[@]}" apt-get update || fail 'Could not update APT after enabling Universe.'
                break
            fi
        done
        for package in "${MISSING[@]}"; do
            has_candidate "$package" || fail "No install candidate for $package. Check that your Ubuntu release has working package repositories."
        done
        "${ROOT[@]}" apt-get install -y --no-install-recommends "${MISSING[@]}" ||
            fail 'Package installation failed. Fix the APT error above and rerun this script.'
        for package in "${PACKAGES[@]}"; do
            is_installed "$package" || fail "Package $package was not installed successfully."
        done
        if ! $AUDIO_ONLY; then
            echo 'New capture components were installed. Log out and back in before your first recording.'
        fi
    else
        echo 'All required packages are already installed.'
    fi

    verify_dependencies
    session_notes
    if ! $CHECK_ONLY; then
        chmod u+x "$SCRIPT_DIR/record.sh" "$SCRIPT_DIR/setup.sh"
        printf '\nSetup complete. Start recording as your normal user:\n  '
        printf '%q' "$SCRIPT_DIR/record.sh"
        if $AUDIO_ONLY; then printf ' --audio-only'; fi
        printf '\n'
    fi
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
