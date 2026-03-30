# BigQuery Data Agent (ADK)

An ADK agent that lets users query BigQuery in plain English via Gemini Enterprise. Each user's queries run under their own GCP identity — IAM permissions and row-level security are enforced automatically.

## Architecture

```
User
 └─► Gemini Enterprise
      └─► Agent Engine (ADK LlmAgent)        ← this repo
           └─► DataChatServiceClient
                └─► BigQuery Data Agent       ← Google-managed
                     └─► BigQuery
```

Authentication uses **Gemini Enterprise Identity Propagation**. When a user authenticates via Entra ID, Gemini Enterprise injects their OAuth token into the ADK session state. The agent wraps it as `google.oauth2.credentials.Credentials` and passes it directly to the `DataChatServiceClient` — no shared service account.

```
Entra ID
 └─► Gemini Enterprise OAuth flow
      └─► token injected at session key: temp:{AUTH_ID}
           └─► agent/bigquery_tools.py retrieves it
                └─► DataChatServiceClient(credentials=Credentials(token=...))
```

## Project Structure

```
BigQueryAgent/
├── agent/
│   ├── agent.py                    # LlmAgent definition + A2A app
│   ├── bigquery_tools.py           # FunctionTools wrapping DataChatServiceClient
│   ├── .agent_engine_config.json   # Cloud env vars for Agent Engine
│   ├── requirements.txt
│   └── __init__.py
├── deploy/
│   ├── deploy_agent_engine.sh      # Deploys to Vertex AI + registers in Gemini Enterprise
│   └── register_agent.sh           # Registers OAuth resource + agent in Gemini Enterprise
└── .env.example
```

## Tools

| Tool | Description |
|---|---|
| `ask_bigquery_agent` | Ask a natural language question; returns SQL, rows, and a plain-English answer |
| `reset_conversation` | Clear conversation state to start a fresh context |
| `set_test_token` | **Local testing only** — inject a GCP OAuth token into the session |
| `check_auth_status` | Diagnostic — verifies token presence without exposing values |

Conversations are stateful within a session. Follow-up questions retain prior context via a `conversation_id` stored in ADK session state.

## Prerequisites

- Python 3.11+
- `gcloud` CLI authenticated (`gcloud auth login`)
- Access to the GCP project `igbokwe`
- Gemini Enterprise with an ADK-compatible engine

## Local Setup

```bash
cp .env.example .env
pip install -r agent/requirements.txt
adk web
```

### Option A — GCP admin token (quickest)

```bash
# Uncomment DEV_TOKEN in .env and paste your token
gcloud auth print-access-token
```

Then in the agent chat: `"Set my test token to ya29.xxx"`

### Option B — Authenticate as a WIF/Entra user (tests the real flow)

```bash
# Generate the login config once (already committed as workforce_login.json)
gcloud iam workforce-pools create-login-config \
  locations/global/workforcePools/ocepool/providers/oce-oidc \
  --output-file=workforce_login.json

# Log in as your Entra user — opens a browser to Microsoft login
gcloud auth login --login-config=workforce_login.json

# Print the resulting federated token and paste it as DEV_TOKEN in .env
gcloud auth print-access-token
```

This gives you a Google federated access token scoped to the `ocepool` WIF pool, identical to what will be issued in production.

## Configuration

### `.env` (local)

| Variable | Description |
|---|---|
| `AUTH_ID` | OAuth resource ID from Gemini Enterprise (`bigquery-oauth`) |
| `GCP_PROJECT_ID` | GCP project hosting the BigQuery Data Agent (`igbokwe`) |
| `GCP_LOCATION` | Conversational Analytics location (always `global`) |
| `DATA_AGENT_ID` | BigQuery Data Agent ID |
| `GOOGLE_API_KEY` | Google Gemini API key |
| `ENTRA_TENANT_ID` | Entra ID tenant used for OAuth registration |
| `ENTRA_CLIENT_ID` | Entra ID app client ID |
| `ENTRA_CLIENT_SECRET` | Client secret — **never commit, pass via environment** |
| `DEV_TOKEN` | Local testing only — GCP access token |

### `.agent_engine_config.json` (cloud)

Mirrors `.env` for the Agent Engine runtime. Edit before deploying if any values change.

## Deployment

```bash
export CLIENT_SECRET="<your-azure-ad-client-secret>"
bash deploy/deploy_agent_engine.sh
```

This runs two steps:

1. **Deploy** — packages `./agent` and pushes it to Vertex AI Agent Engine via `adk deploy agent_engine`
2. **Register** — recreates the Entra ID OAuth authorization resource in Gemini Enterprise and registers the agent pointing at the newly deployed Reasoning Engine

To redeploy the agent without re-registering:
```bash
adk deploy agent_engine \
  --project=igbokwe \
  --region=us-central1 \
  --staging_bucket=gs://igbokwe-agent-staging \
  ./agent
```

To re-register only (e.g. after rotating the client secret):
```bash
export CLIENT_SECRET="<new-secret>"
bash deploy/register_agent.sh
```

To pin a specific Reasoning Engine ID instead of auto-detecting the latest:
```bash
export REASONING_ENGINE_ID="<id>"
export CLIENT_SECRET="<secret>"
bash deploy/register_agent.sh
```

## Workforce Identity Pool Setup (ocepool)

End users authenticate via Entra ID. Their token is exchanged for a Google federated credential through the `ocepool` workforce identity pool. The pool principal must be granted the following IAM permissions.

### 1. Create the pool and OIDC provider

```bash
# Create the workforce identity pool
gcloud iam workforce-pools create ocepool \
  --location=global \
  --display-name="OCE Pool" \
  --description="Entra ID federation for BigQuery Data Agent users"

# Create the OIDC provider pointing at your Entra tenant
gcloud iam workforce-pools providers create-oidc oce-oidc \
  --workforce-pool=ocepool \
  --location=global \
  --display-name="OCE OIDC" \
  --issuer-uri="https://login.microsoftonline.com/${ENTRA_TENANT_ID}/v2.0" \
  --allowed-audiences="api://${ENTRA_CLIENT_ID}" \
  --attribute-mapping="google.subject=assertion.oid,attribute.email=assertion.email,google.groups=assertion.groups"
```

> Pool `ocepool` and provider `oce-oidc` already exist — skip this step if re-configuring.

### 2. Required IAM permissions

All grants use principal `principalSet://iam.googleapis.com/locations/global/workforcePools/ocepool/*` (all authenticated pool members).

| Resource | Role | Why |
|---|---|---|
| Project (`igbokwe`) | `roles/bigquery.jobUser` | Submit BigQuery jobs under the user's identity |
| Project (`igbokwe`) | `roles/bigquery.user` | Read dataset metadata and run conversational queries |
| Project (`igbokwe`) | `roles/geminidataanalytics.dataAgentUser` | Get and list the Data Agent resource |
| Project (`igbokwe`) | `roles/geminidataanalytics.dataAgentStatelessUser` | Execute the Data Agent (`useDataEngineeringAgent`) |
| Per BigQuery dataset | `roles/bigquery.dataViewer` | Read table data — row-level security enforced here |
| Gemini Enterprise agent | `roles/discoveryengine.agentUser` | Use the registered agent — applied automatically by `register_agent.sh` |

### 3. Apply project-level grants

```bash
WIF_PRINCIPAL="principalSet://iam.googleapis.com/locations/global/workforcePools/ocepool/*"

for role in roles/bigquery.jobUser roles/bigquery.user \
            roles/geminidataanalytics.dataAgentUser \
            roles/geminidataanalytics.dataAgentStatelessUser; do
  gcloud projects add-iam-policy-binding igbokwe \
    --member="${WIF_PRINCIPAL}" \
    --role="${role}"
done
```

### 4. Apply dataset-level grants (repeat per dataset)

```bash
WIF_PRINCIPAL="principalSet://iam.googleapis.com/locations/global/workforcePools/ocepool/*"
TOKEN=$(gcloud auth print-access-token)

# Get current ACL, append the WIF READER entry, and PATCH
curl -X PATCH \
  "https://bigquery.googleapis.com/bigquery/v2/projects/igbokwe/datasets/lumina_wear_demo" \
  -H "Authorization: Bearer ${TOKEN}" \
  -H "Content-Type: application/json" \
  -d "{\"access\": [
    {\"role\": \"WRITER\", \"specialGroup\": \"projectWriters\"},
    {\"role\": \"OWNER\",  \"specialGroup\": \"projectOwners\"},
    {\"role\": \"OWNER\",  \"userByEmail\": \"admin@igbokwe.altostrat.com\"},
    {\"role\": \"READER\", \"specialGroup\": \"projectReaders\"},
    {\"role\": \"READER\", \"iamMember\": \"${WIF_PRINCIPAL}\"}
  ]}"
```

> This grant is already applied to `igbokwe.lumina_wear_demo`. Repeat with the correct dataset ID for additional datasets.

---

## Authentication Troubleshooting

Ask the agent: **"Check my auth status"** — it runs `check_auth_status` and returns a diagnostic report.

| Symptom | Likely cause |
|---|---|
| `AUTH_REQUIRED` in production | `AUTH_ID` in config doesn't match the Gemini Enterprise OAuth resource ID |
| `AUTH_REQUIRED` locally | `DEV_TOKEN` not set or token has expired — run `gcloud auth print-access-token` |
| `403` from DataChatServiceClient | User's GCP account lacks BigQuery Data Viewer or the Data Agent IAM role |
| Token present but queries fail | Token scope missing `bigquery` or `cloud-platform` |
