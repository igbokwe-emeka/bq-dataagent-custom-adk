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

Authentication uses **Gemini Enterprise Identity Propagation**. When a user authenticates via Entra ID (Azure AD), Gemini Enterprise injects their OAuth token into the ADK session state. The agent wraps it as `google.oauth2.credentials.Credentials` and passes it directly to the `DataChatServiceClient` — no shared service account.

```
Entra ID (Azure AD)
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
# Edit .env:
#   Set AUTH_ID to match your Gemini Enterprise OAuth resource
#   Uncomment DEV_TOKEN and paste: gcloud auth print-access-token

pip install -r agent/requirements.txt
adk web
```

Once the local server is running, use the `set_test_token` tool to inject your GCP token before querying:

> "Set my test token to ya29.xxx"
> "What datasets are available?"

## Configuration

### `.env` (local)

| Variable | Description |
|---|---|
| `AUTH_ID` | OAuth resource ID from Gemini Enterprise (`bigquery-oauth`) |
| `GCP_PROJECT_ID` | GCP project hosting the BigQuery Data Agent (`igbokwe`) |
| `GCP_LOCATION` | Conversational Analytics location (always `global`) |
| `DATA_AGENT_ID` | BigQuery Data Agent ID |
| `GOOGLE_API_KEY` | Google Gemini API key |
| `AZURE_TENANT_ID` | Entra ID tenant used for OAuth registration |
| `AZURE_CLIENT_ID` | Entra ID app client ID |
| `AZURE_CLIENT_SECRET` | Client secret — **never commit, pass via environment** |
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

## Authentication Troubleshooting

Ask the agent: **"Check my auth status"** — it runs `check_auth_status` and returns a diagnostic report.

| Symptom | Likely cause |
|---|---|
| `AUTH_REQUIRED` in production | `AUTH_ID` in config doesn't match the Gemini Enterprise OAuth resource ID |
| `AUTH_REQUIRED` locally | `DEV_TOKEN` not set or token has expired — run `gcloud auth print-access-token` |
| `403` from DataChatServiceClient | User's GCP account lacks BigQuery Data Viewer or the Data Agent IAM role |
| Token present but queries fail | Token scope missing `bigquery` or `cloud-platform` |
