#!/usr/bin/env bash

# --- XPSD Linux Launch Script ---

# 1. Set Project & Venv Directory Paths
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_PATH="${PROJECT_DIR}/python"  # Adjust if your venv folder is named differently

# 2. Default Profile Configuration
PROFILE="${1:-profiles/c172.json}"
DEBUG_FLAG=""

# Check if debug mode was requested
if [[ "$*" == *"--debug"* ]]; then
    DEBUG_FLAG="--debug"
fi

cd "${PROJECT_DIR}" || exit 1

# 3. Clean up any leftover background Python processes or stuck sockets
echo "[xpsd] Cleaning up old processes..."
pkill -f "xpsd.py" 2>/dev/null

# 4. Activate Python Virtual Environment
if [ -d "${VENV_PATH}" ]; then
    source "${VENV_PATH}/bin/activate"
else
    echo "[xpsd] ERROR: Virtual environment not found at ${VENV_PATH}"
    exit 1
fi

# 5. Launch the Stream Deck Controller Bridge
echo "[xpsd] Starting XPSD with profile: ${PROFILE}..."
python xpsd.py --config "${PROFILE}" ${DEBUG_FLAG}
