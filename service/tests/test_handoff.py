import time

import pytest

from synapse_age_gate_service.handoff import TOKEN_SECONDS, issue
from tests.helpers import signed_payload, unb64

SECRET = "a-secret-of-at-least-32-characters-long"
NONCE = "n0nce-of-sixteen-chars"
AUDIENCE = "https://hs1.example"


def test_token_payload() -> None:
    token = issue(SECRET, NONCE, AUDIENCE, now=1_700_000_000.9)
    assert signed_payload(token, SECRET) == {
        "aud": AUDIENCE,
        "exp": 1_700_000_000 + 120,
        "nonce": NONCE,
        "over18": True,
        "v": 1,
    }


def test_token_lifetime() -> None:
    assert TOKEN_SECONDS == 120


def test_token_payload_is_compact_json_with_sorted_keys() -> None:
    body = issue(SECRET, NONCE, AUDIENCE, now=1_700_000_000).split(".")[0]
    assert unb64(body) == (
        b'{"aud":"https://hs1.example","exp":1700000120,'
        b'"nonce":"n0nce-of-sixteen-chars","over18":true,"v":1}'
    )


def test_token_has_no_padding() -> None:
    token = issue(SECRET, NONCE, AUDIENCE, now=1_700_000_000)
    assert "=" not in token


def test_token_signature_depends_on_the_secret() -> None:
    token = issue("another-secret-of-at-least-32-characters", NONCE, AUDIENCE)
    with pytest.raises(AssertionError):
        signed_payload(token, SECRET)


def test_token_expires_token_seconds_after_now(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "time", lambda: 1_700_000_000.5)
    token = issue(SECRET, NONCE, AUDIENCE)
    assert signed_payload(token, SECRET)["exp"] == 1_700_000_120
