from __future__ import annotations

import json
import os
from typing import Any


def resolve_api_key(secret_id: str | None, secrets_client: Any = None) -> str | None:
    """Return the Anthropic API key, or None to let the SDK read ANTHROPIC_API_KEY itself.

    In AWS, store the key in Secrets Manager and set ANTHROPIC_API_KEY_SECRET_ID. The
    secret may be the raw key or JSON such as {"ANTHROPIC_API_KEY": "..."}.
    """
    if os.environ.get("ANTHROPIC_API_KEY") or not secret_id:
        return None
    if secrets_client is None:
        import boto3  # provided by the Lambda Python runtime

        secrets_client = boto3.client("secretsmanager")
    secret = secrets_client.get_secret_value(SecretId=secret_id)["SecretString"].strip()
    if secret.startswith("{"):
        data = json.loads(secret)
        for field in ("ANTHROPIC_API_KEY", "api_key", "apiKey"):
            if data.get(field):
                return str(data[field])
        raise ValueError(f"Secret {secret_id} has no ANTHROPIC_API_KEY field.")
    return secret
