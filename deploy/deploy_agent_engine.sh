#!/bin/bash
set -euo pipefail

# =============================================================================
# BigQuery Agent — Full Deployment Pipeline
# =============================================================================
# 1. Deploys the agent package to Vertex AI Agent Engine
# 2. Calls register_agent.sh, which looks up the latest Reasoning Engine
#    and registers it in Gemini Enterprise
#
# Prerequisites:
#   - gcloud CLI authenticated (gcloud auth login)
#   - ADK CLI installed (pip install google-adk)
#   - CLIENT_SECRET exported in the environment
#
# Usage:
#   export CLIENT_SECRET="<your-azure-ad-client-secret>"
#   bash deploy/deploy_agent_engine.sh
# =============================================================================

# ── Configuration ─────────────────────────────────────────────────────────────
PROJECT_ID="igbokwe"
REGION="us-central1"
STAGING_BUCKET="gs://igbokwe-agent-staging"
AGENT_DIR="./agent"
# ──────────────────────────────────────────────────────────────────────────────

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "=== Step 1: Deploying agent to Vertex AI Agent Engine ==="
adk deploy agent_engine \
  --project="${PROJECT_ID}" \
  --region="${REGION}" \
  --staging_bucket="${STAGING_BUCKET}" \
  "${AGENT_DIR}"

echo ""
echo "=== Step 2: Registering agent in Gemini Enterprise ==="
bash "${SCRIPT_DIR}/register_agent.sh"
