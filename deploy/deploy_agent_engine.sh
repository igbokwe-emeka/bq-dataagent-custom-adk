#!/bin/bash
set -euo pipefail

# =============================================================================
# BigQuery Agent — Full Deployment Pipeline
# =============================================================================
# 1. Deploys the agent package to Vertex AI Agent Engine
# 2. Extracts the Reasoning Engine ID from the deploy output
# 3. Calls register_agent.sh with the exact ID, skipping the API lookup
#
# Prerequisites:
#   - gcloud CLI authenticated (gcloud auth login)
#   - ADK CLI installed (pip install google-adk)
#   - All variables set in environment (copy .env.example → .env, fill in values)
#
# Usage:
#   set -a; source .env; set +a
#   bash deploy/deploy_agent_engine.sh
# =============================================================================

# ── Configuration ─────────────────────────────────────────────────────────────
# Load all required values from environment — never hardcode secrets or IDs here.
: "${GCP_PROJECT_ID:?GCP_PROJECT_ID must be set in the environment}"
: "${REGION:=us-central1}"
AGENT_DIR="./agent"
# ──────────────────────────────────────────────────────────────────────────────

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# ── Windows compatibility fixes ───────────────────────────────────────────────
# 1. Force UTF-8 so the ADK CLI can output emoji (✅) without codec errors
export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8
# 2. Point gcloud to the real Python interpreter (avoids Windows App Store alias
#    which has restricted execute permissions)
if [[ -z "${CLOUDSDK_PYTHON:-}" ]]; then
  REAL_PYTHON=$(python3 -c "import sys; print(sys.executable)" 2>/dev/null || python -c "import sys; print(sys.executable)" 2>/dev/null)
  if [[ -n "${REAL_PYTHON}" ]]; then
    export CLOUDSDK_PYTHON="${REAL_PYTHON}"
  fi
fi
# ──────────────────────────────────────────────────────────────────────────────

echo "=== Step 1: Deploying agent to Vertex AI Agent Engine ==="
DEPLOY_LOG=$(mktemp)
adk deploy agent_engine \
  --project="${GCP_PROJECT_ID}" \
  --region="${REGION}" \
  --display_name="bq-dataagent-adk" \
  "${AGENT_DIR}" 2>&1 | tee "${DEPLOY_LOG}"

# Extract the Reasoning Engine ID directly from deploy output
REASONING_ENGINE_ID=$(grep -oE 'reasoningEngines/[0-9]+' "${DEPLOY_LOG}" | grep -oE '[0-9]+$' | tail -1)
rm -f "${DEPLOY_LOG}"

if [[ -z "${REASONING_ENGINE_ID}" ]]; then
  echo "ERROR: Could not extract Reasoning Engine ID from deploy output" >&2
  exit 1
fi

echo ""
echo "Deployed Reasoning Engine ID: ${REASONING_ENGINE_ID}"
export REASONING_ENGINE_ID

echo ""
echo "=== Step 2: Registering agent in Gemini Enterprise ==="
bash "${SCRIPT_DIR}/register_agent.sh"
