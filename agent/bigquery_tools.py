"""
BigQuery Conversational Analytics tool wrapper with per-user authentication.

Uses Gemini Enterprise Identity Propagation to ensure each user calls the
BigQuery Data Agent with their own GCP credentials.
"""
import logging
import os
import uuid
from typing import Any, Dict, List, Optional

import requests as _requests
from google.adk.tools import FunctionTool, ToolContext
from google.cloud import geminidataanalytics
from google.oauth2.credentials import Credentials

logging.basicConfig(level=logging.DEBUG)
logger = logging.getLogger(__name__)

# Gemini Enterprise OAuth configuration
AUTH_ID = os.getenv("AUTH_ID", "bigquery-oauth")

# BigQuery Data Agent configuration
PROJECT_ID = os.getenv("GCP_PROJECT_ID", "Igbokwe")
LOCATION = os.getenv("GCP_LOCATION", "global")
DATA_AGENT_ID = os.getenv(
    "DATA_AGENT_ID", "agent_edf2178e-d3c9-45bd-a405-9073aff2358a"
)

# Workforce Identity Federation — pool and provider for Entra token exchange
WIF_POOL = os.getenv("WIF_POOL", "ocepool")
WIF_PROVIDER = os.getenv("WIF_PROVIDER", "oce-oidc")
WIF_AUDIENCE = f"//iam.googleapis.com/locations/global/workforcePools/{WIF_POOL}/providers/{WIF_PROVIDER}"
STS_ENDPOINT = "https://sts.googleapis.com/v1/token"

# Local dev/testing only
DEV_TOKEN = os.getenv("DEV_TOKEN")


def exchange_entra_token_for_google_token(entra_token: str) -> str:
    """
    Exchange an Entra ID JWT for a Google federated access token via WIF STS.

    The Entra token (injected by Gemini Enterprise) is a Microsoft JWT and
    cannot be used directly with Google APIs. This exchanges it for a short-lived
    Google access token scoped to cloud-platform using the ocepool WIF provider.
    """
    logger.debug(f"[WIF] Exchanging Entra token via STS. audience={WIF_AUDIENCE}")
    resp = _requests.post(STS_ENDPOINT, data={
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "audience": WIF_AUDIENCE,
        "subject_token_type": "urn:ietf:params:oauth:token-type:id_token",
        "subject_token": entra_token,
        "requested_token_type": "urn:ietf:params:oauth:token-type:access_token",
        "scope": "https://www.googleapis.com/auth/cloud-platform",
    }, timeout=10)

    if not resp.ok:
        logger.error(f"[WIF] STS exchange failed: {resp.status_code} {resp.text}")
        raise RuntimeError(f"WIF token exchange failed ({resp.status_code}): {resp.text}")

    google_token = resp.json().get("access_token")
    if not google_token:
        raise RuntimeError(f"WIF STS response missing access_token: {resp.text}")

    logger.info(f"[WIF] Token exchange successful. Google token length: {len(google_token)}")
    return google_token


def get_agent_path() -> str:
    return f"projects/{PROJECT_ID}/locations/{LOCATION}/dataAgents/{DATA_AGENT_ID}"


def get_user_token(tool_context: ToolContext) -> Optional[str]:
    """
    Retrieve the user's delegated OAuth token from ADK session state.

    Production: Gemini Enterprise injects the token at key temp:{AUTH_ID}
    Development: Falls back to dev:token in session state or DEV_TOKEN env var
    """
    logger.debug(f"[AUTH] Extracting token for AUTH_ID: {AUTH_ID}")

    state_dict = getattr(tool_context.state, "_value", {})

    # Log ALL keys present in session state (values redacted)
    all_keys = list(state_dict.keys()) if isinstance(state_dict, dict) else []
    logger.debug(f"[AUTH] Session state keys present: {all_keys}")
    logger.debug(f"[AUTH] Session state type: {type(tool_context.state)}")

    # Production: Gemini Enterprise injects token — check both key formats
    # Observed: key is injected as bare AUTH_ID ('bigquery-oauth')
    # Documented: key should be 'temp:{AUTH_ID}' — check both to be safe
    session_key = f"temp:{AUTH_ID}"
    token = state_dict.get(session_key) or state_dict.get(AUTH_ID)
    found_key = session_key if state_dict.get(session_key) else (AUTH_ID if state_dict.get(AUTH_ID) else None)
    if token:
        safe = f"{token[:20]}...{token[-8:]}" if len(token) > 28 else "***"
        logger.info(f"[AUTH] Found production token at key '{found_key}'. Length: {len(token)}. Preview: {safe}")
        # Log token type hints (JWT vs opaque)
        if token.startswith("eyJ"):
            logger.debug(f"[AUTH] Token appears to be a JWT (starts with eyJ)")
            try:
                import base64, json as _json
                header = _json.loads(base64.b64decode(token.split(".")[0] + "=="))
                logger.debug(f"[AUTH] JWT header: {header}")
            except Exception as je:
                logger.debug(f"[AUTH] Could not decode JWT header: {je}")
        else:
            logger.debug(f"[AUTH] Token is opaque (not a JWT)")
        return token

    logger.warning(f"[AUTH] Key '{session_key}' NOT found in session state. Also checked bare key '{AUTH_ID}'.")

    # Local testing: session state token
    token = state_dict.get("dev:token")
    if token:
        logger.info("[AUTH] Using dev token from session state (local testing mode)")
        return token

    # Local testing: env var fallback
    if DEV_TOKEN:
        logger.info("[AUTH] Using DEV_TOKEN from environment (local testing mode)")
        return DEV_TOKEN

    logger.error(f"[AUTH] No token found. All session keys: {all_keys}. Expected: '{session_key}'")
    return None


def _get_or_create_conversation_id(tool_context: ToolContext) -> str:
    """Get existing conversation ID from session state or create a new one."""
    state_dict = getattr(tool_context.state, "_value", {})
    conv_id = state_dict.get("bq:conversation_id")
    if not conv_id:
        conv_id = str(uuid.uuid4())
        tool_context.state["bq:conversation_id"] = conv_id
        logger.info(f"Created new BigQuery conversation ID: {conv_id}")
    return conv_id


async def ask_bigquery_agent(
    question: str,
    tool_context: ToolContext = None,
) -> Dict[str, Any]:
    """
    Ask a natural language question to the BigQuery Data Agent.

    Sends the question to the configured Gemini Data Analytics agent backed
    by BigQuery and returns both the generated SQL and natural language answer.
    Conversations are stateful — follow-up questions retain prior context
    within the same session.

    Args:
        question: Natural language question about your BigQuery data,
                  e.g. "What are the top 5 selling products last month?"
        tool_context: ADK tool context (injected automatically)

    Returns:
        Dict with 'answer', 'sql', and 'rows' fields
    """
    user_token = get_user_token(tool_context)
    if not user_token:
        return {
            "status": "error",
            "error": "User authentication required. Please authenticate via Gemini Enterprise.",
            "error_code": "AUTH_REQUIRED",
            "details": f"Expected token in session state at key: temp:{AUTH_ID}",
        }

    try:
        # The Entra token injected by Gemini Enterprise is a Microsoft JWT.
        # Exchange it for a Google federated access token via Workforce Identity
        # Federation STS before calling any Google API.
        logger.debug(f"[BQ] Entra token received (length={len(user_token)}). Starting WIF exchange.")
        google_token = exchange_entra_token_for_google_token(user_token)

        credentials = Credentials(token=google_token)
        logger.debug(f"[BQ] Google credentials built. Connecting to DataChatServiceClient.")
        client = geminidataanalytics.DataChatServiceClient(credentials=credentials)

        agent_path = get_agent_path()
        parent = f"projects/{PROJECT_ID}/locations/{LOCATION}"
        conversation_id = _get_or_create_conversation_id(tool_context)
        logger.debug(f"[BQ] agent_path={agent_path} parent={parent} conversation_id={conversation_id}")

        # Create the conversation (idempotent — safe to call even if it exists)
        try:
            conversation = geminidataanalytics.Conversation(agents=[agent_path])
            create_req = geminidataanalytics.CreateConversationRequest(
                parent=parent,
                conversation_id=conversation_id,
                conversation=conversation,
            )
            logger.debug(f"[BQ] Creating conversation...")
            conv_response = client.create_conversation(request=create_req)
            conversation_name = conv_response.name
            logger.debug(f"[BQ] Conversation created: {conversation_name}")
        except Exception as e:
            # Conversation likely already exists; derive name directly
            conversation_name = f"{parent}/conversations/{conversation_id}"
            logger.debug(f"[BQ] Conversation create skipped (may already exist): {e}")

        # Build and send the chat request
        message = geminidataanalytics.Message(
            user_message=geminidataanalytics.UserMessage(text=question)
        )
        chat_request = geminidataanalytics.ChatRequest(
            parent=parent,
            messages=[message],
            conversation_reference=geminidataanalytics.ConversationReference(
                conversation=conversation_name,
                data_agent_context=geminidataanalytics.DataAgentContext(
                    data_agent=agent_path
                )
            ),
        )

        result: Dict[str, Any] = {
            "status": "success",
            "question": question,
            "answer": None,
            "sql": None,
            "rows": [],
        }

        logger.debug(f"[BQ] Sending chat request to {conversation_name}")
        stream = client.chat(request=chat_request)
        chunk_count = 0
        for response in stream:
            chunk_count += 1
            sys_msg = response.system_message
            logger.debug(f"[BQ] Stream chunk #{chunk_count}: has_system_msg={bool(sys_msg)}")
            if not sys_msg:
                continue
            if sys_msg.text and sys_msg.text.parts:
                # TextMessage.parts is list[str]; only capture the final answer
                from google.cloud.geminidataanalytics_v1alpha.types.data_chat_service import TextMessage as _TextMessage
                if sys_msg.text.text_type in (
                    _TextMessage.TextType.TEXT_TYPE_UNSPECIFIED,
                    _TextMessage.TextType.FINAL_RESPONSE,
                ):
                    result["answer"] = " ".join(sys_msg.text.parts)
            if sys_msg.data:
                if sys_msg.data.generated_sql:
                    result["sql"] = str(sys_msg.data.generated_sql)
                    logger.debug(f"[BQ] SQL received: {result['sql'][:200]}")
                if sys_msg.data.result:
                    for row_struct in sys_msg.data.result.data:
                        result["rows"].append([str(v) for v in dict(row_struct).values()])
            if sys_msg.error:
                logger.error(f"[BQ] System message error: {sys_msg.error}")

        logger.info(f"[BQ] Chat complete. chunks={chunk_count} rows={len(result['rows'])} has_answer={bool(result['answer'])}")
        return result

    except Exception as e:
        logger.error(f"[BQ] Error calling BigQuery Data Agent: {type(e).__name__}: {e}", exc_info=True)
        return {
            "status": "error",
            "error": str(e),
            "error_code": "API_ERROR",
        }


async def reset_conversation(
    tool_context: ToolContext = None,
) -> Dict[str, Any]:
    """
    Start a fresh conversation with the BigQuery Data Agent.

    Clears the current conversation context so follow-up questions no
    longer reference previous queries in this session.

    Args:
        tool_context: ADK tool context (injected automatically)

    Returns:
        Confirmation with new conversation ID
    """
    new_id = str(uuid.uuid4())
    tool_context.state["bq:conversation_id"] = new_id
    logger.info(f"Conversation reset. New ID: {new_id}")
    return {
        "status": "ok",
        "message": "Conversation reset. Starting fresh.",
        "conversation_id": new_id,
    }


async def set_test_token(
    token: str,
    tool_context: ToolContext = None,
) -> Dict[str, Any]:
    """
    [LOCAL TESTING ONLY] Inject a GCP OAuth token into the current session.

    Use this in local/Antigravity testing to simulate the token that
    Gemini Enterprise would normally inject automatically in production.

    To get a token locally:
        gcloud auth print-access-token

    Args:
        token: Your GCP OAuth access token
        tool_context: ADK tool context (injected automatically)

    Returns:
        Confirmation message
    """
    tool_context.state["dev:token"] = token
    logger.info("Test token set in session state")
    return {
        "status": "ok",
        "message": "Token set for this session. You can now query the BigQuery Data Agent.",
    }


async def check_auth_status(
    tool_context: ToolContext = None,
) -> Dict[str, Any]:
    """
    [DIAGNOSTIC] Check authentication status for the BigQuery Data Agent.

    Verifies that Gemini Enterprise is correctly injecting the user's OAuth
    token into the ADK session state. Never returns actual token values.

    Args:
        tool_context: ADK tool context (injected automatically)

    Returns:
        Authentication status report
    """
    session_key = f"temp:{AUTH_ID}"
    state_dict = getattr(tool_context.state, "_value", {})

    has_prod_token = bool(state_dict.get(session_key))
    has_dev_token = bool(state_dict.get("dev:token"))
    has_env_token = bool(DEV_TOKEN)
    token_present = has_prod_token or has_dev_token or has_env_token

    return {
        "status": "READY" if token_present else "AUTH_REQUIRED",
        "config": {
            "auth_id": AUTH_ID,
            "expected_session_key": session_key,
            "project_id": PROJECT_ID,
            "location": LOCATION,
            "data_agent_id": DATA_AGENT_ID,
            "agent_path": get_agent_path(),
        },
        "session_state": {
            "is_prod_token_present": has_prod_token,
            "is_dev_token_present": has_dev_token,
            "is_env_dev_token_present": has_env_token,
            "available_keys": list(state_dict.keys()) if isinstance(state_dict, dict) else [],
            "conversation_id": state_dict.get("bq:conversation_id"),
        },
        "message": (
            "Authentication is correctly configured."
            if token_present
            else "Missing user token. Please authenticate via Gemini Enterprise."
        ),
    }


# Export tools list
BIGQUERY_TOOLS = [
    FunctionTool(func=ask_bigquery_agent),
    FunctionTool(func=reset_conversation),
    FunctionTool(func=set_test_token),
    FunctionTool(func=check_auth_status),
]
