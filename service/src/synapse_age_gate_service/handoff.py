"""Signed tokens that state a passed age check for one nonce."""

import base64
import hashlib
import hmac
import json
import time

TOKEN_SECONDS = 120


def _b64(data: bytes) -> str:
    """Return ``data`` as unpadded base64url text."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


# The token format is that of docs/SERVICE.md in Mirrorisor/age-gate:
# https://github.com/Mirrorisor/age-gate/blob/main/docs/SERVICE.md
def issue(secret: str, nonce: str, audience: str, now: float | None = None) -> str:
    """Return a token stating "over 18" for ``nonce`` and ``audience``, valid TOKEN_SECONDS."""
    now = time.time() if now is None else now
    payload = {
        "v": 1,
        "over18": True,
        "nonce": nonce,
        "aud": audience,
        "exp": int(now) + TOKEN_SECONDS,
    }
    body = _b64(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
    signature = hmac.new(secret.encode(), body.encode("ascii"), hashlib.sha256).digest()
    return f"{body}.{_b64(signature)}"
