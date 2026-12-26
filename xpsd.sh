#!/usr/bin/env bash
# ==============================================================================
# xpsd.sh — XPSD Linux Launcher for XPSD Studio GUI & Stream Deck CLI Bridge
#
# Purpose:
#   Resolves the project directory, activates an optional local virtualenv
#   (python/, .venv/, or venv/), and launches:
#     - XPSD Studio GUI (`xpsd_gui.py`) by default (or when `--gui` is passed)
#     - Stream Deck CLI runtime bridge (`xpsd.py`) when `--cli` / `--bridge`
#       (or bridge flags `--debug` / `--recover`) is passed
#     - X-Plane 12 Web API dataref sync (`xpsd.py --sync-datarefs`)
#
# Usage:
#   ./xpsd.sh [profile.json]
#   ./xpsd.sh --cli [profile.json] [--debug] [--recover]
#   ./xpsd.sh --sync-datarefs [--api-url http://127.0.0.1:8086]
#   ./xpsd.sh --help
# ==============================================================================

set -euo pipefail

# Print CLI usage instructions and exit.
show_usage() {
    cat <<'EOF'
Usage:
  ./xpsd.sh [profile.json]                                 (launches Studio GUI by default)
  ./xpsd.sh --cli [profile.json] [--debug] [--recover]     (launches CLI hardware bridge)
  ./xpsd.sh --sync-datarefs [--api-url URL]
  ./xpsd.sh --help

Options:
  --gui              Launch the dark Tkinter XPSD Studio configurator (default).
  --cli, --bridge    Launch the Stream Deck CLI runtime bridge (xpsd.py).
  --debug            Enable diagnostic trace logging in xpsd.py (implies --cli).
  --recover          Auto-restore the newest valid backup if corrupted (implies --cli).
  --sync-datarefs    Pull datarefs and commands from X-Plane 12 Web API into datarefs_cache.json.
  --api-url URL      Base URL for X-Plane 12 Web API (default: http://127.0.0.1:8086).
  -h, --help         Show this help message.
EOF
}

# 1. Locate project root directory reliably regardless of current working directory
projectDir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "${projectDir}" || exit 1

# 2. Activate local Python virtual environment if available, otherwise use system python3
pyBin="python3"
for venvCandidate in "${projectDir}/python" "${projectDir}/.venv" "${projectDir}/venv"; do
    if [ -f "${venvCandidate}/bin/activate" ]; then
        # shellcheck disable=SC1091
        source "${venvCandidate}/bin/activate"
        pyBin="python"
        break
    fi
done

# 3. Parse CLI arguments cleanly (Studio GUI is the default mode)
guiMode=true
explicitGui=false
syncMode=false
debugFlag=""
recoverFlag=""
apiUrl=""
profilePath=""

while [ $# -gt 0 ]; do
    case "$1" in
        -h|--help)
            show_usage
            exit 0
            ;;
        --gui)
            guiMode=true
            explicitGui=true
            ;;
        --cli|--bridge)
            guiMode=false
            ;;
        --debug)
            debugFlag="--debug"
            if [ "${explicitGui}" = false ]; then
                guiMode=false
            fi
            ;;
        --recover)
            recoverFlag="--recover"
            if [ "${explicitGui}" = false ]; then
                guiMode=false
            fi
            ;;
        --sync-datarefs)
            syncMode=true
            ;;
        --api-url)
            if [ $# -lt 2 ]; then
                echo "[xpsd] Error: --api-url requires a value." >&2
                exit 1
            fi
            shift
            apiUrl="$1"
            ;;
        --config)
            if [ $# -lt 2 ]; then
                echo "[xpsd] Error: --config requires a file path." >&2
                exit 1
            fi
            shift
            profilePath="$1"
            ;;
        -*)
            echo "[xpsd] Unknown option: $1" >&2
            show_usage >&2
            exit 1
            ;;
        *)
            if [ -z "${profilePath}" ]; then
                profilePath="$1"
            fi
            ;;
    esac
    shift
done

# 4. Handle --sync-datarefs mode without disturbing running processes
if [ "${syncMode}" = true ]; then
    syncArgs=("--sync-datarefs")
    if [ -n "${apiUrl}" ]; then
        syncArgs+=("--api-url" "${apiUrl}")
    fi
    echo "[xpsd] Syncing X-Plane 12 datarefs & commands..."
    exec "${pyBin}" xpsd.py "${syncArgs[@]}"
fi

# 5. Launch dark Tkinter configurator by default (or when --gui is passed)
if [ "${guiMode}" = true ]; then
    echo "[xpsd] Starting XPSD Studio GUI..."
    if [ -n "${profilePath}" ]; then
        exec "${pyBin}" xpsd_gui.py --config "${profilePath}"
    else
        exec "${pyBin}" xpsd_gui.py
    fi
fi

# 6. Default profile configuration for CLI bridge
if [ -z "${profilePath}" ]; then
    profilePath="profiles/c172.json"
fi

if [ ! -f "${profilePath}" ]; then
    echo "[xpsd] Error: Profile file not found: ${profilePath}" >&2
    exit 1
fi

# 7. Clean up any previously running xpsd.py bridge processes
echo "[xpsd] Cleaning up old bridge processes..."
pkill -f "python.*xpsd\.py" 2>/dev/null || true

# 8. Launch the Stream Deck Controller Bridge
bridgeArgs=("--config" "${profilePath}")
if [ -n "${debugFlag}" ]; then
    bridgeArgs+=("${debugFlag}")
fi
if [ -n "${recoverFlag}" ]; then
    bridgeArgs+=("${recoverFlag}")
fi

echo "[xpsd] Starting XPSD with profile: ${profilePath}..."
exec "${pyBin}" xpsd.py "${bridgeArgs[@]}"
