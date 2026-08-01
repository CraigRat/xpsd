#!/usr/bin/env bash

# --- XPSD Linux Launch Script ---

# 1. Dynamically find current project directory
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# 2. Virtual environment located in 'python' subfolder
VENV_PATH="${PROJECT_DIR}/python" 

# 3. Default Profile Configuration
PROFILE="${1:-profiles/c172.json}"
DEBUG_FLAG=""

# Check if debug mode was requested
if [[ "$*" == *"--debug"* ]]; then
    DEBUG_FLAG="--debug"
fi

cd "${PROJECT_DIR}" || exit 1

# 4. Clean up old background processes
echo "[xpsd] Cleaning up old processes..."
pkill -f "xpsd.py" 2>/dev/null

# 5. Activate Virtual Environment
if [ -d "${VENV_PATH}" ]; then
    source "${VENV_PATH}/bin/activate"
else
    echo "[xpsd] ERROR: Virtual environment not found at ${VENV_PATH}!"
    exit 1
fi

# 6. Launch the Stream Deck Controller Bridge
echo "[xpsd] Starting XPSD with profile: ${PROFILE}..."
python xpsd.py --config "${PROFILE}" ${DEBUG_FLAG}
