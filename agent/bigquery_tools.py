"""
BigQuery Conversational Analytics tool wrapper with per-user authentication.

Uses Gemini Enterprise Identity Propagation to ensure each user calls the
BigQuery Data Agent with their own GCP credentials.
"""
import logging
import os
import uuid
from typing import Any, Dict, List, Optional

from google.adk.tools import FunctionTool, ToolContext
from google.cloud import geminidataanalytics
from google.oauth2.credentials import Credentials

logger = logging.getLogger(__name__)

# Gemini Enterprise OAuth configuration
AUTH_ID = os.getenv("AUTH_ID", "bigquery-oauth")

# BigQuery Data Agent configuration
PROJECT_ID = os.getenv("GCP_PROJECT_ID", "Igbokwe")
LOCATION = os.getenv("GCP_LOCATION", "global")
DATA_AGENT_ID = os.getenv(
    "DATA_AGENT_ID", "agent_edf2178e-d3c9-45bd-a405-9073aff2358a"
)

# Local dev/testing only
DEV_TOKEN = os.getenv("DEV_TOKEN")


def get_agent_path() -> str:
    return f"projects/{PROJECT_ID}/locations/{LOCATION}/dataAgents/{DATA_AGENT_ID}"


def get_user_token(tool_context: ToolContext) -> Optional[str]:
    """
    Retrieve the user's delegated OAuth token from ADK session state.

    Production: Gemini Enterprise injects the token at key temp:{AUTH_ID}
    Development: Falls back to dev:token in session state or DEV_TOKEN env var
    """
    logger.debug(f"Extracting token for AUTH_ID: {AUTH_ID}")

    state_dict = getattr(tool_context.state, "_value", {})

    # Production: Gemini Enterprise injects token here
    session_key = f"temp:{AUTH_ID}"
    token = state_dict.get(session_key)
    if token:
        safe = f"{token[:15]}...{token[-5:]}" if len(token) > 20 else "***"
        logger.debug(f"Using production token from session state (key: {session_key}). Preview: {safe}")
        return token

    # Local testing: session state token
    token = state_dict.get("dev:token")
    if token:
        logger.info("Using dev token from session state (local testing mode)")
        return token

    # Local testing: env var fallback
    if DEV_TOKEN:
        logger.info("Using DEV_TOKEN from environment (local testing mode)")
        return DEV_TOKEN

    logger.warning(f"No user token found. Expected key: {session_key}")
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
        # Build per-user GCP credentials from the delegated OAuth token.
        # This ensures all BigQuery operations run under the user's own identity,
        # respecting their IAM roles and any row-level security policies.
        credentials = Credentials(token=user_token)
        client = geminidataanalytics.DataChatServiceClient(credentials=credentials)

        agent_path = get_agent_path()
        parent = f"projects/{PROJECT_ID}/locations/{LOCATION}"
        conversation_id = _get_or_create_conversation_id(tool_context)

        # Create the conversation (idempotent — safe to call even if it exists)
        try:
            conversation = geminidataanalytics.Conversation(agents=[agent_path])
            create_req = geminidataanalytics.CreateConversationRequest(
                parent=parent,
                conversation_id=conversation_id,
                conversation=conversation,
            )
            conv_response = client.create_conversation(request=create_req)
            conversation_name = conv_response.name
        except Exception as e:
            # Conversation likely already exists; derive name directly
            conversation_name = f"{parent}/conversations/{conversation_id}"
            logger.debug(f"Conversation create skipped (may already exist): {e}")

        # Build and send the chat request
        message = geminidataanalytics.Message(
            user_message=geminidataanalytics.UserMessage(text=question)
        )
        chat_request = geminidataanalytics.ChatRequest(
            parent=conversation_name,
            messages=[message],
            conversation_reference=geminidataanalytics.ConversationReference(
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

        stream = client.chat(request=chat_request)
        for response in stream:
            if response.query_result and response.query_result.query_result_table:
                result["sql"] = response.query_result.generated_sql
                for row in response.query_result.query_result_table.rows:
                    result["rows"].append(list(row.values))
            if response.natural_language_answer and response.natural_language_answer.text:
                result["answer"] = response.natural_language_answer.text

        return result

    except Exception as e:
        logger.error(f"Error calling BigQuery Data Agent: {e}")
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
