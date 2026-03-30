
#!/bin/bash
set -euo pipefail

# =============================================================================
# BigQuery Agent — Gemini Enterprise Registration
# =============================================================================
# 1. Recreates the OAuth authorization resource in Gemini Enterprise
# 2. Registers the agent pointing at the given Reasoning Engine
#
# Normally called by deploy_agent_engine.sh, which exports REASONING_ENGINE_ID
# automatically from the adk deploy output.
#
# Prerequisites:
#   - gcloud CLI authenticated (gcloud auth login)
#   - All variables set in environment (copy .env.example → .env, fill in values)
#
# Usage (standalone re-registration):
#   set -a; source .env; set +a
#   export REASONING_ENGINE_ID="<id>"
#   bash deploy/register_agent.sh
# =============================================================================

# ── Configuration ─────────────────────────────────────────────────────────────
# Load all required values from environment — never hardcode secrets or IDs here.
# Copy .env.example to .env, fill in your values, then: set -a; source .env; set +a
: "${PROJECT_NUMBER:?PROJECT_NUMBER must be set in the environment}"
: "${GCP_PROJECT_ID:?GCP_PROJECT_ID must be set in the environment}"
: "${LOCATION:=us}"
: "${AUTH_ID:=bigquery-oauth}"
: "${ENGINE_ID:?ENGINE_ID must be set in the environment}"

# Entra ID OAuth app
: "${ENTRA_TENANT_ID:?ENTRA_TENANT_ID must be set in the environment}"
: "${ENTRA_CLIENT_ID:?ENTRA_CLIENT_ID must be set in the environment}"
: "${ENTRA_CLIENT_SECRET:?ENTRA_CLIENT_SECRET must be set in the environment}"
# ──────────────────────────────────────────────────────────────────────────────

# ── Windows compatibility: use real Python, not the App Store alias ───────────
export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8
# Prefer CLOUDSDK_PYTHON (set by deploy_agent_engine.sh); fall back to detection
if [[ -n "${CLOUDSDK_PYTHON:-}" ]]; then
  PYTHON="${CLOUDSDK_PYTHON}"
else
  PYTHON=$(python3 -c "import sys; print(sys.executable)" 2>/dev/null \
        || python  -c "import sys; print(sys.executable)" 2>/dev/null \
        || echo "python3")
fi
# ──────────────────────────────────────────────────────────────────────────────

TOKEN=$(gcloud auth print-access-token)
DISCOVERY_BASE="https://${LOCATION}-discoveryengine.googleapis.com/v1alpha"
AUTH_RESOURCE="projects/${PROJECT_NUMBER}/locations/${LOCATION}/authorizations/${AUTH_ID}"

# ── Resolve Reasoning Engine ID ───────────────────────────────────────────────
AGENT_NAME="bq-dataagent-adk"

if [[ -z "${REASONING_ENGINE_ID:-}" ]]; then
  echo "=== Fetching latest '${AGENT_NAME}' Reasoning Engine from Agent Engine ==="
  ENGINES_RESPONSE=$(curl -s \
    "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/${PROJECT_NUMBER}/locations/us-central1/reasoningEngines?pageSize=50" \
    -H "Authorization: Bearer ${TOKEN}" \
    -H "x-goog-user-project: ${GCP_PROJECT_ID}")

  REASONING_ENGINE_ID=$(echo "$ENGINES_RESPONSE" | "${PYTHON}" -c "
import json, sys
data = json.load(sys.stdin)
engines = data.get('reasoningEngines', [])
matches = [e for e in engines if e.get('displayName') == '${AGENT_NAME}']
if not matches:
    print('ERROR: No reasoning engine named ${AGENT_NAME} found in project', file=sys.stderr)
    sys.exit(1)
latest = sorted(matches, key=lambda x: x.get('createTime', ''), reverse=True)[0]
print(latest['name'].split('/')[-1])
")

  if [[ -z "$REASONING_ENGINE_ID" ]]; then
    echo "ERROR: Could not determine REASONING_ENGINE_ID from Agent Engine" >&2
    exit 1
  fi
fi

echo "Using Reasoning Engine ID: ${REASONING_ENGINE_ID}"
echo ""

# ── Step 1: Delete existing OAuth authorization ───────────────────────────────
AGENT_COLLECTION="${DISCOVERY_BASE}/projects/${PROJECT_NUMBER}/locations/${LOCATION}/collections/default_collection/engines/${ENGINE_ID}/assistants/default_assistant/agents"

echo "=== Step 1: Deleting existing agent registrations (if present) ==="
EXISTING_AGENTS=$(curl -s -X GET "${AGENT_COLLECTION}" \
  -H "Authorization: Bearer ${TOKEN}" \
  -H "x-goog-user-project: ${GCP_PROJECT_ID}")
# Write agent names to a temp file to avoid subshell (pipe breaks variable scope)
AGENT_NAMES_FILE=$(mktemp)
"${PYTHON}" -c "
import json, sys
data = json.load(sys.stdin)
for a in data.get('agents', []):
    if a.get('displayName') == '${AGENT_NAME}':
        print(a.get('name',''))
" <<< "${EXISTING_AGENTS}" | tr -d '\r' > "${AGENT_NAMES_FILE}"

while IFS= read -r agent_name; do
  echo "  Deleting agent: ${agent_name}"
  curl -s -o /dev/null -w "  DELETE agent %{http_code}\n" -X DELETE \
    "${DISCOVERY_BASE}/${agent_name}" \
    -H "Authorization: Bearer ${TOKEN}" \
    -H "x-goog-user-project: ${GCP_PROJECT_ID}" || true
done < "${AGENT_NAMES_FILE}"
rm -f "${AGENT_NAMES_FILE}"

echo "=== Step 1b: Deleting existing OAuth authorization (if present) ==="
curl -s -o /dev/null -w "DELETE auth %{http_code}\n" -X DELETE \
  "${DISCOVERY_BASE}/${AUTH_RESOURCE}" \
  -H "Authorization: Bearer ${TOKEN}" \
  -H "x-goog-user-project: ${GCP_PROJECT_ID}" || true

# ── Step 2: Create OAuth authorization resource ───────────────────────────────
echo ""
echo "=== Step 2: Creating OAuth authorization resource ==="
cat > /tmp/auth_payload.json << EOF
{
  "name": "${AUTH_RESOURCE}",
  "displayName": "BigQuery OAuth",
  "serverSideOauth2": {
    "clientId": "${ENTRA_CLIENT_ID}",
    "clientSecret": "${ENTRA_CLIENT_SECRET}",
    "tokenUri": "https://login.microsoftonline.com/${ENTRA_TENANT_ID}/oauth2/v2.0/token",
    "authorizationUri": "https://login.microsoftonline.com/${ENTRA_TENANT_ID}/oauth2/v2.0/authorize?response_type=code&redirect_uri=https%3A%2F%2Fvertexaisearch.cloud.google.com%2Foauth-redirect",
    "scopes": [
      "api://${ENTRA_CLIENT_ID}/access_as_user",
      "openid",
      "offline_access"
    ]
  }
}
EOF

RESPONSE2=$(curl -s -w "\n%{http_code}" -X POST \
  "${DISCOVERY_BASE}/projects/${PROJECT_NUMBER}/locations/${LOCATION}/authorizations?authorizationId=${AUTH_ID}" \
  -H "Authorization: Bearer ${TOKEN}" \
  -H "x-goog-user-project: ${GCP_PROJECT_ID}" \
  -H "Content-Type: application/json" \
  --data @/tmp/auth_payload.json)
HTTP2=$(echo "$RESPONSE2" | tail -1)
echo "$RESPONSE2" | head -n -1 | "${PYTHON}" -m json.tool
if [[ "$HTTP2" -lt 200 || "$HTTP2" -ge 300 ]]; then
  echo "ERROR: Step 2 failed with HTTP $HTTP2" >&2
  rm -f /tmp/auth_payload.json /tmp/agent_payload.json
  exit 1
fi

# ── Step 3: Register agent in Gemini Enterprise ───────────────────────────────
echo ""
echo "=== Step 3: Registering agent in Gemini Enterprise ==="
cat > /tmp/agent_payload.json << EOF
{
  "displayName": "bq-dataagent-adk",
  "description": "Agent responsible for querying BigQuery data securely using Entra ID OAuth.",
  "adkAgentDefinition": {
    "provisionedReasoningEngine": {
      "reasoningEngine": "projects/${PROJECT_NUMBER}/locations/us-central1/reasoningEngines/${REASONING_ENGINE_ID}"
    }
  },
  "authorizationConfig": {
    "toolAuthorizations": [
      "${AUTH_RESOURCE}"
    ]
  }
}
EOF

RESPONSE3=$(curl -s -w "\n%{http_code}" -X POST \
  "${AGENT_COLLECTION}" \
  -H "Authorization: Bearer ${TOKEN}" \
  -H "x-goog-user-project: ${GCP_PROJECT_ID}" \
  -H "Content-Type: application/json" \
  --data @/tmp/agent_payload.json)
HTTP3=$(echo "$RESPONSE3" | tail -1)
echo "$RESPONSE3" | head -n -1 | "${PYTHON}" -m json.tool
if [[ "$HTTP3" -lt 200 || "$HTTP3" -ge 300 ]]; then
  echo "ERROR: Step 3 failed with HTTP $HTTP3" >&2
  rm -f /tmp/auth_payload.json /tmp/agent_payload.json
  exit 1
fi

# ── Step 4: Grant allUsers Agent User role on the registered agent ────────────
echo ""
echo "=== Step 4: Granting allUsers roles/discoveryengine.agentUser on agent ==="
AGENT_NAME_FULL=$(echo "$RESPONSE3" | head -n -1 | "${PYTHON}" -c "import json,sys; print(json.load(sys.stdin).get('name',''))")

# GET current etag (getIamPolicy uses GET, not POST)
CURRENT_ETAG=$(curl -s \
  "${DISCOVERY_BASE}/${AGENT_NAME_FULL}:getIamPolicy" \
  -H "Authorization: Bearer ${TOKEN}" \
  -H "x-goog-user-project: ${GCP_PROJECT_ID}" | "${PYTHON}" -c "import json,sys; print(json.load(sys.stdin).get('etag',''))")

RESPONSE4=$(curl -s -w "\n%{http_code}" -X POST \
  "${DISCOVERY_BASE}/${AGENT_NAME_FULL}:setIamPolicy" \
  -H "Authorization: Bearer ${TOKEN}" \
  -H "x-goog-user-project: ${GCP_PROJECT_ID}" \
  -H "Content-Type: application/json" \
  -d "{\"policy\":{\"etag\":\"${CURRENT_ETAG}\",\"bindings\":[{\"role\":\"roles/discoveryengine.agentUser\",\"members\":[\"allUsers\"]}]}}")
HTTP4=$(echo "$RESPONSE4" | tail -1)
echo "$RESPONSE4" | head -n -1 | "${PYTHON}" -m json.tool
if [[ "$HTTP4" -lt 200 || "$HTTP4" -ge 300 ]]; then
  echo "ERROR: Step 4 failed with HTTP $HTTP4" >&2
  rm -f /tmp/auth_payload.json /tmp/agent_payload.json
  exit 1
fi

echo ""
echo "=== Registration complete ==="
echo "Agent registered with Reasoning Engine: ${REASONING_ENGINE_ID}"
rm -f /tmp/auth_payload.json /tmp/agent_payload.json
