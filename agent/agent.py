# Load environment variables (MUST BE FIRST)
from dotenv import load_dotenv
load_dotenv()

import logging
import os
from google.adk.a2a.utils.agent_to_a2a import to_a2a
from google.adk.agents import LlmAgent
from .bigquery_tools import BIGQUERY_TOOLS

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

SYSTEM_INSTRUCTION = """
You are a BigQuery data assistant. Your goal is to help users explore and
understand their data by asking questions in plain English.

You have access to a BigQuery Data Agent (powered by Gemini Data Analytics)
that can:
- Answer natural language questions about the data
- Automatically generate and run SQL queries against BigQuery
- Return both structured query results and a plain-English summary

Guidelines:
- Use ask_bigquery_agent for any data question the user poses
- Conversations are stateful — follow-up questions retain prior context
  within the same session, so you can refer back to previous results
- Use reset_conversation if the user wants to start a fresh context
- Use check_auth_status to diagnose authentication problems

Each user's queries run under their own GCP identity, so IAM permissions
and any row-level security policies in BigQuery are automatically enforced.
"""

logger.info("--- Initializing BigQuery Agent... ---")

root_agent = LlmAgent(
    model="gemini-2.5-flash",
    name="bq_dataagent_adk",
    description="A data assistant that answers natural language questions about BigQuery data using per-user GCP credentials.",
    instruction=SYSTEM_INSTRUCTION,
    tools=BIGQUERY_TOOLS,
)

# Convert to A2A app for Agent Engine deployment
a2a_app = to_a2a(root_agent, port=int(os.getenv("PORT", 10000)))

if __name__ == "__main__":
    logger.info("BigQuery Agent initialized.")
