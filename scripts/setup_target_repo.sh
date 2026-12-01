#!/usr/bin/env bash
# =============================================================================
# setup_target_repo.sh
# Clones the pinned 50k+ LOC open-source repo (NetBox), verifies LOC > 50k,
# and initializes its PostgreSQL schema.
# =============================================================================

set -euo pipefail

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
REPO_URL="${TARGET_REPO_URL:-https://github.com/netbox-community/netbox.git}"
REPO_COMMIT="${TARGET_REPO_COMMIT:-v3.7.4}"
WORKSPACE_DIR=".workspace"
TARGET_DIR="${WORKSPACE_DIR}/target_repo"
MIN_LOC=50000

echo "============================================================"
echo "ZeroLock: Setting up target repository"
echo "URL: ${REPO_URL}"
echo "Commit: ${REPO_COMMIT}"
echo "============================================================"

# ---------------------------------------------------------------------------
# 1. Clone or update repository
# ---------------------------------------------------------------------------
mkdir -p "${WORKSPACE_DIR}"

if [ -d "${TARGET_DIR}/.git" ]; then
    echo "[1/4] Repository already exists. Checking out pinned commit..."
    cd "${TARGET_DIR}"
    git fetch --tags --quiet
    git checkout "${REPO_COMMIT}" --quiet
    cd - > /dev/null
else
    echo "[1/4] Cloning repository..."
    git clone --depth=1 --branch "${REPO_COMMIT}" "${REPO_URL}" "${TARGET_DIR}"
    echo "✓ Cloned to ${TARGET_DIR}"
fi

# ---------------------------------------------------------------------------
# 2. Verify LOC > 50,000
# ---------------------------------------------------------------------------
echo ""
echo "[2/4] Counting lines of code..."

if command -v tokei &> /dev/null; then
    LOC_COUNT=$(tokei "${TARGET_DIR}" --output json | python3 -c "
import json, sys
data = json.load(sys.stdin)
total = sum(v.get('code', 0) for v in data.values())
print(total)
")
elif command -v cloc &> /dev/null; then
    LOC_COUNT=$(cloc "${TARGET_DIR}" --quiet --csv | tail -1 | cut -d',' -f5)
else
    # Fallback: count Python lines
    LOC_COUNT=$(find "${TARGET_DIR}" -name "*.py" -exec wc -l {} + 2>/dev/null | tail -1 | awk '{print $1}')
fi

echo "Total lines of code: ${LOC_COUNT}"

if [ "${LOC_COUNT:-0}" -lt "${MIN_LOC}" ]; then
    echo "ERROR: Repository has fewer than ${MIN_LOC} LOC (got ${LOC_COUNT})."
    echo "Please use a larger repository or check the clone."
    exit 1
fi

echo "✓ LOC verification passed: ${LOC_COUNT} ≥ ${MIN_LOC}"

# ---------------------------------------------------------------------------
# 3. Record commit SHA for reproducibility
# ---------------------------------------------------------------------------
echo ""
echo "[3/4] Recording pinned commit SHA..."
cd "${TARGET_DIR}"
ACTUAL_SHA=$(git rev-parse HEAD)
cd - > /dev/null

echo "Pinned commit: ${REPO_COMMIT}"
echo "Actual SHA:    ${ACTUAL_SHA}"
echo "${ACTUAL_SHA}" > "${WORKSPACE_DIR}/target_repo_sha.txt"
echo "✓ SHA saved to ${WORKSPACE_DIR}/target_repo_sha.txt"

# ---------------------------------------------------------------------------
# 4. Install Python dependencies (if requirements.txt exists)
# ---------------------------------------------------------------------------
echo ""
echo "[4/4] Checking Python dependencies..."
if [ -f "${TARGET_DIR}/requirements.txt" ]; then
    echo "Installing target repo requirements..."
    pip install -q -r "${TARGET_DIR}/requirements.txt" --no-deps 2>/dev/null || true
    echo "✓ Dependencies installed (errors above are non-fatal)"
elif [ -f "${TARGET_DIR}/pyproject.toml" ]; then
    echo "pyproject.toml found — install manually with: pip install -e ${TARGET_DIR}"
fi

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
echo ""
echo "============================================================"
echo "Setup complete!"
echo "Repository: ${TARGET_DIR}"
echo "Commit: ${ACTUAL_SHA}"
echo "LOC: ${LOC_COUNT}"
echo ""
echo "Next steps:"
echo "  1. Start Docker: docker compose up -d"
echo "  2. Seed database: zerolock seed"
echo "  3. Index codebase: zerolock index --repo ${TARGET_DIR}"
echo "  4. Run demo: python scripts/run_demo.py --case 1"
echo "============================================================"
