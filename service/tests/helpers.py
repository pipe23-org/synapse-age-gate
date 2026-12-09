import base64
import hashlib
import hmac
import json
from typing import Any


def unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def signed_payload(token: str, secret: str) -> dict[str, Any]:
    """The token's payload, after asserting its signature is HMAC-SHA256 of its first part."""
    body, signature = token.split(".")
    expected = hmac.new(secret.encode(), body.encode("ascii"), hashlib.sha256).digest()
    assert hmac.compare_digest(unb64(signature), expected)
    payload: dict[str, Any] = json.loads(unb64(body))
    return payload
