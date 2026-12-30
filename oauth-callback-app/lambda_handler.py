"""
OAuth Callback Lambda Handler for MCP Servers

AWS Lambda handler for OAuth callbacks from AWS Bedrock AgentCore Identity
for MCP server authentication with user verification.

Deploy this with callback_logic.py beside it as a Lambda function with
Function URL enabled.
"""

import logging
import os

import boto3
from callback_logic import NOT_VERIFIED, VERIFIED, SignIn, read_request

AGENTCORE_REGION = os.environ.get("AGENTCORE_REGION", "us-west-2")

logger = logging.getLogger(__name__)


def lambda_handler(event, context):
    """
    AWS Lambda handler for OAuth callback.

    Handles both GET (display form) and POST (verify code) requests.
    """
    request = read_request(event)
    if not isinstance(request, SignIn):
        return request
    try:
        client = boto3.client("bedrock-agentcore", region_name=AGENTCORE_REGION)
        client.complete_resource_token_auth(
            sessionUri=request.session_id,
            userIdentifier={"userId": request.user_id},
        )
    except Exception:
        logger.exception("CompleteResourceTokenAuth failed")
        return NOT_VERIFIED
    return VERIFIED
