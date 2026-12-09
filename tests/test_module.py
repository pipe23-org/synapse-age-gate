import base64
import hashlib
import hmac
import io
import json
import logging
import re
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import segno
from synapse.module_api import NOT_SPAM, ModuleApi
from synapse.module_api.errors import Codes, ConfigError, SynapseError

from synapse_age_gate.module import (
    CALLBACK_PATH,
    AgeGate,
    AgeGateConfig,
    CallbackResource,
)

ALICE = "@alice:hs1.example"
CAROL = "@carol:hs2.example"
BOUNCER = "@age-gate:hs1.example"
ROOM = "!room:hs1.example"
CHAT = "!chat:hs1.example"
CHATS = "org.pipe23.age_gate.chats"
SECRET = "s" * 32
AUDIENCE = "https://hs1.example"
ROOM_LINK = "https://matrix.to/#/%21room%3Ahs1.example?via=hs1.example"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
REFUSAL_TEXT = (
    "This room admits accounts that have proved they are over 18. "
    "Ask to join, and @age-gate:hs1.example sends you a link for the proof."
)
GATED: dict[tuple[str, str], Any] = {
    ("org.pipe23.age_gate", ""): SimpleNamespace(content={"checks": ["age_over_18"]})
}


class FakeAccountDataManager:
    """Global account data held in a dict, with a record of the writes."""

    def __init__(self, read_error: Any = None, write_error: Any = None) -> None:
        self.data: dict[tuple[str, str], Any] = {}
        self.writes: list[tuple[str, str, Any]] = []
        self.read_error = read_error
        self.write_error = write_error

    async def get_global(self, user_id: str, data_type: str) -> Any:
        if self.read_error is not None:
            raise self.read_error
        data = self.data.get((user_id, data_type))
        return json.loads(json.dumps(data)) if data is not None else None

    async def put_global(self, user_id: str, data_type: str, new_data: Any) -> None:
        self.writes.append((user_id, data_type, new_data))
        if self.write_error is not None:
            raise self.write_error
        self.data[(user_id, data_type)] = json.loads(json.dumps(new_data))


class FakeMXCUri:
    """An ``mxc://`` URI of local media."""

    def __init__(self, media_id: str) -> None:
        self.media_id = media_id

    def __str__(self) -> str:
        return f"mxc://hs1.example/{self.media_id}"


class FakeMediaRepository:
    """A media repository that records uploads and deletions and names each upload by position."""

    def __init__(self, error: Any = None) -> None:
        self.uploads: list[tuple[str, str | None, bytes, int, str]] = []
        self.deleted: list[list[str]] = []
        self.error = error
        self.delete_error: Any = None
        self.during_upload: Callable[[], Awaitable[None]] | None = None

    async def create_or_update_content(
        self,
        media_type: str,
        upload_name: str | None,
        content: Any,
        content_length: int,
        auth_user: Any,
    ) -> FakeMXCUri:
        if self.error is not None:
            raise self.error
        self.uploads.append(
            (media_type, upload_name, content.read(), content_length, auth_user.to_string())
        )
        if self.during_upload is not None:
            await self.during_upload()
        return FakeMXCUri(f"qr{len(self.uploads)}")

    async def delete_local_media_ids(self, media_ids: list[str]) -> tuple[list[str], int]:
        self.deleted.append(media_ids)
        if self.delete_error is not None:
            raise self.delete_error
        return media_ids, len(media_ids)


class FakeModuleApi:
    """The parts of ModuleApi the module uses, with fixed room states and local server name."""

    def __init__(
        self,
        state: dict[tuple[str, str], Any],
        worker_name: str | None = None,
        existing_user: str | None = BOUNCER,
        account_error: Any = None,
        membership_error: Any = None,
        create_error: Any = None,
        send_error: Any = None,
        display_name: str | None = "age-gate",
    ) -> None:
        self.state = state
        self.chat_states: dict[str, dict[tuple[str, str], Any]] = {}
        self.worker_name = worker_name
        self.public_baseurl = "https://hs1.example/"
        self.server_name = "hs1.example"
        self.media = FakeMediaRepository()
        self._hs = SimpleNamespace(get_media_repository=lambda: self.media)
        self.existing_user = existing_user
        self.account_error = account_error
        self.account_data_manager = FakeAccountDataManager()
        self.display_name = display_name
        self.display_names: list[tuple[str, str]] = []
        self.callbacks: dict[str, Any] = {}
        self.resources: dict[str, Any] = {}
        self.filters: list[Any] = []
        self.background: list[tuple[str, Callable[..., Awaitable[None]], tuple[Any, ...]]] = []
        self.sleeps: list[float] = []
        self.registered: list[str] = []
        self.memberships: list[tuple[str, str, str, str]] = []
        self.created: list[tuple[str, Any, bool]] = []
        self.sent: list[Any] = []
        self.calls: list[tuple[str, str]] = []
        self.membership_error = membership_error
        self.create_error = create_error
        self.send_error = send_error

    def register_spam_checker_callbacks(self, **callbacks: Any) -> None:
        self.callbacks.update(callbacks)

    def register_third_party_rules_callbacks(self, **callbacks: Any) -> None:
        self.callbacks.update(callbacks)

    def register_web_resource(self, path: str, resource: Any) -> None:
        self.resources[path] = resource

    async def get_room_state(self, room_id: str, event_filter: Any) -> dict[tuple[str, str], Any]:
        self.filters.append(event_filter)
        state = self.chat_states.get(room_id, self.state)
        return {key: event for key, event in state.items() if key in event_filter}

    def run_as_background_process(
        self,
        desc: str,
        func: Callable[..., Awaitable[None]],
        *args: Any,
        bg_start_span: bool = True,
    ) -> None:
        self.background.append((desc, func, args))

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    async def check_user_exists(self, user_id: str) -> str | None:
        if self.account_error is not None:
            raise self.account_error
        return self.existing_user if user_id == self.existing_user else None

    async def register_user(self, localpart: str) -> str:
        self.registered.append(localpart)
        return f"@{localpart}:hs1.example"

    async def get_profile_for_user(self, localpart: str) -> Any:
        return SimpleNamespace(display_name=self.display_name, avatar_url=None)

    async def set_displayname(self, user_id: Any, new_displayname: str) -> None:
        self.display_names.append((user_id.to_string(), new_displayname))

    async def update_room_membership(
        self, sender: str, target: str, room_id: str, new_membership: str
    ) -> None:
        self.memberships.append((sender, target, room_id, new_membership))
        self.calls.append((new_membership, room_id))
        if self.membership_error is not None:
            raise self.membership_error

    async def create_room(
        self, user_id: str, config: Any, ratelimit: bool = True
    ) -> tuple[str, str | None]:
        self.created.append((user_id, config, ratelimit))
        if self.create_error is not None:
            raise self.create_error
        return (CHAT if len(self.created) == 1 else f"!chat{len(self.created)}:hs1.example"), None

    async def create_and_send_event_into_room(self, event_dict: Any) -> None:
        self.sent.append(event_dict)
        self.calls.append(("send", event_dict["room_id"]))
        if self.send_error is not None:
            raise self.send_error

    def is_mine(self, user_id: str) -> bool:
        return user_id.endswith(":hs1.example")

    async def run_background(self) -> None:
        while self.background:
            _, func, args = self.background.pop(0)
            await func(*args)


def gate(api: FakeModuleApi, **config: Any) -> AgeGate:
    parsed = AgeGate.parse_config(
        {
            "service_url": "https://verify.example",
            "shared_secret": SECRET,
            "bouncer_user_id": BOUNCER,
        }
        | config
    )
    return AgeGate(parsed, cast(ModuleApi, api))


def member(sender: str, state_key: str, membership: str) -> Any:
    return SimpleNamespace(
        type="m.room.member",
        sender=sender,
        state_key=state_key,
        room_id=ROOM,
        content={"membership": membership},
    )


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def sign(body: str, secret: str = SECRET) -> str:
    return body + "." + b64(hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest())


def token(nonce: str, secret: str = SECRET, **overrides: Any) -> str:
    payload = {
        "v": 1,
        "over18": True,
        "nonce": nonce,
        "aud": AUDIENCE,
        "exp": int(time.time()) + 120,
    } | overrides
    return sign(b64(json.dumps(payload).encode()), secret)


def nonce_sent(api: FakeModuleApi, index: int = 0) -> str:
    body = api.sent[index]["content"]["body"]
    match = re.search(r"https://verify\.example/start\?nonce=([A-Za-z0-9_-]+)", body)
    assert match is not None
    return match.group(1)


def post(body: bytes) -> Any:
    return SimpleNamespace(content=io.BytesIO(body), method=b"POST", uri=CALLBACK_PATH.encode())


def test_parse_config_reads_keys() -> None:
    config = AgeGate.parse_config(
        {
            "service_url": "https://verify.example/",
            "shared_secret": SECRET,
            "bouncer_user_id": BOUNCER,
            "state_event_type": "x.gate",
            "link_lifetime": 60,
            "bouncer_display_name": "  Door  ",
            "bouncer_chat_name": "Check for {room_name}",
            "bouncer_text": "{room_name} {{x}}: {verification_link}",
            "bouncer_admitted_text": "Opens {room_name}",
            "verification_link_title": "Go",
            "bouncer_chat_lifetime": 600,
        }
    )
    assert config == AgeGateConfig(
        service_url="https://verify.example",
        shared_secret=SECRET,
        bouncer_user_id=BOUNCER,
        state_event_type="x.gate",
        link_lifetime=60,
        bouncer_display_name="Door",
        bouncer_chat_name="Check for {room_name}",
        bouncer_text="{room_name} {{x}}: {verification_link}",
        bouncer_admitted_text="Opens {room_name}",
        verification_link_title="Go",
        bouncer_chat_lifetime=600,
    )


def test_parse_config_defaults() -> None:
    config = AgeGate.parse_config(
        {
            "service_url": "https://verify.example",
            "shared_secret": SECRET,
            "bouncer_user_id": BOUNCER,
        }
    )
    assert config.state_event_type == "org.pipe23.age_gate"
    assert config.link_lifetime == 900
    assert config.bouncer_display_name is None
    assert config.bouncer_chat_name == "{room_name}: Age Check"
    assert config.bouncer_text == (
        "{room_name} only admits accounts that have proved they are over 18.\n\n"
        "{verification_link}, or scan the code below with the phone that has your wallet."
    )
    assert config.bouncer_admitted_text == (
        "Verified. The invitation to {room_name} is in your invites."
    )
    assert config.verification_link_title == "Prove your age"
    assert config.bouncer_chat_lifetime == 86400


def test_config_repr_leaves_out_secret() -> None:
    config = AgeGate.parse_config(
        {
            "service_url": "https://verify.example",
            "shared_secret": SECRET,
            "bouncer_user_id": BOUNCER,
        }
    )
    assert SECRET not in repr(config)


def test_parse_config_reads_secret_file(tmp_path: Path) -> None:
    path = tmp_path / "secret"
    path.write_text(f"\n  {SECRET}  \n")
    config = AgeGate.parse_config(
        {
            "service_url": "https://verify.example",
            "shared_secret_path": str(path),
            "bouncer_user_id": BOUNCER,
        }
    )
    assert config.shared_secret == SECRET


def test_parse_config_rejects_unknown_key() -> None:
    with pytest.raises(ConfigError, match="bouncer_txt is an unknown key"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": SECRET,
                "bouncer_user_id": BOUNCER,
                "bouncer_txt": "{verification_link}",
            }
        )


def test_parse_config_rejects_missing_service_url() -> None:
    with pytest.raises(ConfigError, match="service_url"):
        AgeGate.parse_config({"shared_secret": SECRET, "bouncer_user_id": BOUNCER})


def test_parse_config_rejects_missing_bouncer_user_id() -> None:
    with pytest.raises(ConfigError, match="bouncer_user_id"):
        AgeGate.parse_config({"service_url": "https://verify.example", "shared_secret": SECRET})


def test_parse_config_rejects_bouncer_user_id_that_is_not_a_string() -> None:
    with pytest.raises(ConfigError, match="bouncer_user_id"):
        AgeGate.parse_config(
            {"service_url": "https://verify.example", "shared_secret": SECRET, "bouncer_user_id": 1}
        )


def test_parse_config_rejects_missing_secret() -> None:
    with pytest.raises(ConfigError, match="exactly one of shared_secret and shared_secret_path"):
        AgeGate.parse_config({"service_url": "https://verify.example", "bouncer_user_id": BOUNCER})


def test_parse_config_rejects_secret_and_secret_path() -> None:
    with pytest.raises(ConfigError, match="exactly one of shared_secret and shared_secret_path"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": SECRET,
                "shared_secret_path": "/run/secrets/age_gate",
                "bouncer_user_id": BOUNCER,
            }
        )


def test_parse_config_rejects_short_secret() -> None:
    with pytest.raises(ConfigError, match="at least 32 characters"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": "s" * 31,
                "bouncer_user_id": BOUNCER,
            }
        )


def test_parse_config_rejects_secret_that_is_not_a_string() -> None:
    with pytest.raises(ConfigError, match="at least 32 characters"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": 1,
                "bouncer_user_id": BOUNCER,
            }
        )


def test_parse_config_rejects_short_secret_file(tmp_path: Path) -> None:
    path = tmp_path / "secret"
    path.write_text("  short  \n")
    with pytest.raises(ConfigError, match="at least 32 characters"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret_path": str(path),
                "bouncer_user_id": BOUNCER,
            }
        )


def test_parse_config_rejects_unreadable_secret_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="shared_secret_path could not be read"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret_path": str(tmp_path / "missing"),
                "bouncer_user_id": BOUNCER,
            }
        )


def test_parse_config_rejects_secret_path_that_is_not_a_string() -> None:
    with pytest.raises(ConfigError, match="shared_secret_path must be a string"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret_path": 1,
                "bouncer_user_id": BOUNCER,
            }
        )


def test_parse_config_rejects_empty_state_event_type() -> None:
    with pytest.raises(ConfigError, match="state_event_type"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": SECRET,
                "bouncer_user_id": BOUNCER,
                "state_event_type": "",
            }
        )


def test_parse_config_rejects_zero_link_lifetime() -> None:
    with pytest.raises(ConfigError, match="link_lifetime"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": SECRET,
                "bouncer_user_id": BOUNCER,
                "link_lifetime": 0,
            }
        )


def test_parse_config_rejects_link_lifetime_that_is_not_an_int() -> None:
    with pytest.raises(ConfigError, match="link_lifetime"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": SECRET,
                "bouncer_user_id": BOUNCER,
                "link_lifetime": "900",
            }
        )


def test_parse_config_rejects_link_lifetime_that_is_a_bool() -> None:
    with pytest.raises(ConfigError, match="link_lifetime"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": SECRET,
                "bouncer_user_id": BOUNCER,
                "link_lifetime": True,
            }
        )


def test_rejects_bouncer_of_another_server() -> None:
    with pytest.raises(ConfigError, match="bouncer_user_id"):
        gate(FakeModuleApi({}), bouncer_user_id="@age-gate:hs2.example")


def test_main_process_registers_callbacks_resource_and_account_task() -> None:
    api = FakeModuleApi({})
    module = gate(api)
    assert api.callbacks == {
        "on_new_event": module.on_new_event,
        "user_may_join_room": module.user_may_join_room,
        "user_may_invite": module.user_may_invite,
    }
    assert list(api.resources) == ["/_synapse/client/age_gate/callback"]
    assert isinstance(api.resources[CALLBACK_PATH], CallbackResource)
    assert [desc for desc, _, _ in api.background] == ["age_gate_bouncer"]


def test_other_worker_registers_only_join_and_invite_checks() -> None:
    api = FakeModuleApi({}, worker_name="client-worker")
    module = gate(api)
    assert api.callbacks == {
        "user_may_join_room": module.user_may_join_room,
        "user_may_invite": module.user_may_invite,
    }
    assert api.resources == {}
    assert api.background == []


async def test_existing_bouncer_is_left_alone() -> None:
    api = FakeModuleApi({}, existing_user=BOUNCER)
    gate(api)
    await api.run_background()
    assert api.sleeps == [5.0]
    assert api.registered == []


async def test_missing_bouncer_is_registered() -> None:
    api = FakeModuleApi({}, existing_user=None)
    gate(api)
    await api.run_background()
    assert api.registered == ["age-gate"]


async def test_failed_bouncer_check_is_contained(caplog: pytest.LogCaptureFixture) -> None:
    api = FakeModuleApi({}, account_error=RuntimeError("database"))
    gate(api)
    await api.run_background()
    assert api.registered == []
    assert "age gate bouncer could not be set up" in caplog.text


async def test_knock_on_gated_room_sends_link_to_local_account() -> None:
    api = FakeModuleApi({})
    await gate(api).on_new_event(member(ALICE, ALICE, "knock"), GATED)
    assert [desc for desc, _, _ in api.background] == ["age_gate_bouncer", "age_gate_link"]
    await api.run_background()
    assert api.created == [
        (
            BOUNCER,
            {
                "preset": "trusted_private_chat",
                "is_direct": True,
                "invite": [ALICE],
                "name": "!room:hs1.example: Age Check",
            },
            False,
        )
    ]
    url = f"https://verify.example/start?nonce={nonce_sent(api)}"
    assert api.sent[0] == {
        "type": "m.room.message",
        "room_id": CHAT,
        "sender": BOUNCER,
        "content": {
            "msgtype": "m.text",
            "body": (
                "!room:hs1.example only admits accounts that have proved they are over 18.\n\n"
                f"Prove your age: {url}, "
                "or scan the code below with the phone that has your wallet."
            ),
            "format": "org.matrix.custom.html",
            "formatted_body": (
                f'<a href="{ROOM_LINK}">!room:hs1.example</a> only admits accounts '
                "that have proved they are over 18."
                f'<br><br><a href="{url}">Prove your age</a>, '
                "or scan the code below with the phone that has your wallet."
            ),
        },
    }


async def test_knock_on_gated_room_sends_link_to_remote_account() -> None:
    api = FakeModuleApi({})
    await gate(api).on_new_event(member(CAROL, CAROL, "knock"), GATED)
    await api.run_background()
    assert [config["invite"] for _, config, _ in api.created] == [[CAROL]]
    assert [event["room_id"] for event in api.sent] == [CHAT, CHAT]


async def test_links_carry_distinct_nonces() -> None:
    api = FakeModuleApi({})
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await module.on_new_event(member(CAROL, CAROL, "knock"), GATED)
    await api.run_background()
    assert len(api.sent) == 4
    assert nonce_sent(api, 0) != nonce_sent(api, 2)
    assert len(nonce_sent(api, 0)) == 43


async def test_refused_join_sends_no_link() -> None:
    api = FakeModuleApi(GATED)
    await gate(api).user_may_join_room(ALICE, ROOM, False)
    await api.run_background()
    assert api.created == []
    assert api.sent == []


async def test_second_knock_with_pending_link_sends_nothing() -> None:
    api = FakeModuleApi({})
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    assert len(api.created) == 1
    assert len(api.sent) == 2


async def test_knock_after_link_expiry_sends_new_link(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("synapse_age_gate.module.time", SimpleNamespace(time=lambda: 1000.0))
    api = FakeModuleApi({})
    module = gate(api, link_lifetime=60)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    monkeypatch.setattr("synapse_age_gate.module.time", SimpleNamespace(time=lambda: 1060.0))
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    assert len(api.sent) == 4
    assert nonce_sent(api, 0) != nonce_sent(api, 2)


async def test_expired_link_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("synapse_age_gate.module.time", SimpleNamespace(time=lambda: 1000.0))
    api = FakeModuleApi(GATED)
    module = gate(api, link_lifetime=60)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    monkeypatch.setattr("synapse_age_gate.module.time", SimpleNamespace(time=lambda: 1060.0))
    with pytest.raises(SynapseError) as raised:
        await module.admit(token(nonce_sent(api), exp=1100))
    assert raised.value.code == 403
    assert api.memberships == []


async def test_knock_on_room_with_unsupported_check_sends_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    api = FakeModuleApi({})
    state: dict[tuple[str, str], Any] = {
        ("org.pipe23.age_gate", ""): SimpleNamespace(content={"checks": ["age_over_18", "eu"]})
    }
    await gate(api).on_new_event(member(ALICE, ALICE, "knock"), state)
    await api.run_background()
    assert api.created == []
    assert "has checks other than age_over_18" in caplog.text


async def test_knock_on_room_with_checks_that_are_not_a_list_sends_nothing() -> None:
    api = FakeModuleApi({})
    state: dict[tuple[str, str], Any] = {
        ("org.pipe23.age_gate", ""): SimpleNamespace(content={"checks": "age_over_18"})
    }
    await gate(api).on_new_event(member(ALICE, ALICE, "knock"), state)
    await api.run_background()
    assert api.created == []


async def test_join_to_room_with_unsupported_check_is_refused() -> None:
    state = {("org.pipe23.age_gate", ""): SimpleNamespace(content={"checks": ["eu"]})}
    api = FakeModuleApi(state)
    result = await gate(api).user_may_join_room(ALICE, ROOM, False)
    await api.run_background()
    assert result == (Codes.FORBIDDEN, {"error": REFUSAL_TEXT})
    assert api.created == []


async def test_failed_direct_chat_forgets_link(caplog: pytest.LogCaptureFixture) -> None:
    api = FakeModuleApi({}, create_error=RuntimeError("no"))
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    assert api.sent == []
    assert "age gate link could not be sent" in caplog.text
    api.create_error = None
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    assert len(api.sent) == 2


async def test_failed_message_forgets_link() -> None:
    api = FakeModuleApi(GATED, send_error=RuntimeError("no"))
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    with pytest.raises(SynapseError) as raised:
        await module.admit(token(nonce_sent(api)))
    assert raised.value.code == 403
    assert api.memberships == []
    api.send_error = None
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    assert len(api.sent) == 3


async def test_knock_on_room_without_event_is_ignored() -> None:
    api = FakeModuleApi({})
    await gate(api).on_new_event(member(ALICE, ALICE, "knock"), {})
    assert [desc for desc, _, _ in api.background] == ["age_gate_bouncer"]


async def test_knock_on_room_with_empty_checks_is_ignored() -> None:
    api = FakeModuleApi({})
    state: dict[tuple[str, str], Any] = {
        ("org.pipe23.age_gate", ""): SimpleNamespace(content={"checks": []})
    }
    await gate(api).on_new_event(member(ALICE, ALICE, "knock"), state)
    assert [desc for desc, _, _ in api.background] == ["age_gate_bouncer"]


async def test_knock_reads_custom_state_event_type() -> None:
    api = FakeModuleApi({})
    state: dict[tuple[str, str], Any] = {
        ("x.gate", ""): SimpleNamespace(content={"checks": ["age_over_18"]})
    }
    await gate(api, state_event_type="x.gate").on_new_event(member(ALICE, ALICE, "knock"), state)
    assert [desc for desc, _, _ in api.background] == ["age_gate_bouncer", "age_gate_link"]


async def test_invite_of_bouncer_joins_it() -> None:
    api = FakeModuleApi({})
    await gate(api).on_new_event(member(ALICE, BOUNCER, "invite"), {})
    assert [desc for desc, _, _ in api.background] == ["age_gate_bouncer", "age_gate_join"]
    await api.run_background()
    assert api.memberships == [(BOUNCER, BOUNCER, ROOM, "join")]


async def test_failed_join_of_bouncer_is_contained() -> None:
    api = FakeModuleApi({}, membership_error=RuntimeError("refused"))
    await gate(api).on_new_event(member(ALICE, BOUNCER, "invite"), {})
    await api.run_background()
    assert api.memberships == [(BOUNCER, BOUNCER, ROOM, "join")]


async def test_invite_of_another_account_is_ignored() -> None:
    api = FakeModuleApi({})
    await gate(api).on_new_event(member(BOUNCER, ALICE, "invite"), GATED)
    assert [desc for desc, _, _ in api.background] == ["age_gate_bouncer"]


async def test_join_event_is_ignored() -> None:
    api = FakeModuleApi({})
    await gate(api).on_new_event(member(ALICE, ALICE, "join"), GATED)
    assert [desc for desc, _, _ in api.background] == ["age_gate_bouncer"]


async def test_other_event_types_are_ignored() -> None:
    api = FakeModuleApi({})
    event: Any = SimpleNamespace(type="m.room.message", content={"membership": "knock"})
    await gate(api).on_new_event(event, GATED)
    assert [desc for desc, _, _ in api.background] == ["age_gate_bouncer"]


async def test_join_to_room_without_event_is_allowed() -> None:
    api = FakeModuleApi({})
    assert await gate(api).user_may_join_room(ALICE, ROOM, False) == NOT_SPAM
    assert [desc for desc, _, _ in api.background] == ["age_gate_bouncer"]
    assert api.filters == [[("org.pipe23.age_gate", "")]]


async def test_join_to_room_with_missing_checks_is_allowed() -> None:
    api = FakeModuleApi({("org.pipe23.age_gate", ""): SimpleNamespace(content={})})
    assert await gate(api).user_may_join_room(ALICE, ROOM, False) == NOT_SPAM


async def test_uninvited_join_to_gated_room_is_refused() -> None:
    api = FakeModuleApi(GATED)
    result = await gate(api).user_may_join_room(ALICE, ROOM, False)
    assert result == (Codes.FORBIDDEN, {"error": REFUSAL_TEXT})
    assert [desc for desc, _, _ in api.background] == ["age_gate_bouncer"]


async def test_uninvited_join_on_other_worker_is_refused() -> None:
    api = FakeModuleApi(GATED, worker_name="client-worker")
    result = await gate(api).user_may_join_room(ALICE, ROOM, False)
    assert result == (Codes.FORBIDDEN, {"error": REFUSAL_TEXT})
    assert api.background == []


async def test_invited_join_to_gated_room_is_allowed() -> None:
    api = FakeModuleApi(GATED)
    assert await gate(api).user_may_join_room(ALICE, ROOM, True) == NOT_SPAM
    assert api.filters == []


async def test_join_reads_custom_state_event_type() -> None:
    state = {("x.gate", ""): SimpleNamespace(content={"checks": ["age_over_18"]})}
    api = FakeModuleApi(state)
    module = gate(api, state_event_type="x.gate")
    assert await module.user_may_join_room(ALICE, ROOM, False) == (
        Codes.FORBIDDEN,
        {"error": REFUSAL_TEXT},
    )
    assert api.filters == [[("x.gate", "")]]


async def test_invite_to_gated_room_by_local_member_is_refused() -> None:
    api = FakeModuleApi(GATED)
    assert await gate(api).user_may_invite(ALICE, "@bob:hs1.example", ROOM) == Codes.FORBIDDEN


async def test_invite_to_gated_room_by_bouncer_is_allowed() -> None:
    api = FakeModuleApi(GATED)
    assert await gate(api).user_may_invite(BOUNCER, ALICE, ROOM) == NOT_SPAM
    assert api.filters == []


async def test_invite_to_gated_room_by_remote_account_is_left_to_its_server() -> None:
    api = FakeModuleApi(GATED)
    assert await gate(api).user_may_invite(CAROL, ALICE, ROOM) == NOT_SPAM
    assert api.filters == []


async def test_invite_to_room_without_event_is_allowed() -> None:
    api = FakeModuleApi({})
    assert await gate(api).user_may_invite(ALICE, "@bob:hs1.example", ROOM) == NOT_SPAM


async def test_valid_token_invites_local_account() -> None:
    api = FakeModuleApi(GATED)
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    await module.admit(token(nonce_sent(api)))
    assert api.memberships == [(BOUNCER, ALICE, ROOM, "invite"), (BOUNCER, BOUNCER, CHAT, "leave")]


async def test_valid_token_invites_remote_account() -> None:
    api = FakeModuleApi(GATED)
    module = gate(api)
    await module.on_new_event(member(CAROL, CAROL, "knock"), GATED)
    await api.run_background()
    await module.admit(token(nonce_sent(api)))
    assert api.memberships == [(BOUNCER, CAROL, ROOM, "invite"), (BOUNCER, BOUNCER, CHAT, "leave")]


async def test_token_audience_keeps_port_and_drops_path() -> None:
    api = FakeModuleApi(GATED)
    api.public_baseurl = "https://hs1.example:8448/matrix/"
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    await module.admit(token(nonce_sent(api), aud="https://hs1.example:8448"))
    assert api.memberships == [(BOUNCER, ALICE, ROOM, "invite"), (BOUNCER, BOUNCER, CHAT, "leave")]


async def test_token_that_is_not_a_string_is_a_bad_request() -> None:
    api = FakeModuleApi(GATED)
    with pytest.raises(SynapseError) as raised:
        await gate(api).admit(1)
    assert raised.value.code == 400
    assert raised.value.errcode == Codes.BAD_JSON


async def test_token_with_two_dots_is_refused() -> None:
    api = FakeModuleApi(GATED)
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    with pytest.raises(SynapseError) as raised:
        await module.admit(token(nonce_sent(api)) + ".x")
    assert raised.value.code == 403
    assert raised.value.errcode == Codes.FORBIDDEN
    assert api.memberships == []


async def test_token_over_2048_characters_is_refused() -> None:
    api = FakeModuleApi(GATED)
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    with pytest.raises(SynapseError) as raised:
        await module.admit(token(nonce_sent(api), padding="x" * 2048))
    assert raised.value.code == 403
    assert api.memberships == []


async def test_token_with_undecodable_signature_is_refused() -> None:
    api = FakeModuleApi(GATED)
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    body = token(nonce_sent(api)).split(".")[0]
    with pytest.raises(SynapseError) as raised:
        await module.admit(body + ".a")
    assert raised.value.code == 403
    assert api.memberships == []


async def test_token_with_payload_that_is_not_json_is_refused() -> None:
    api = FakeModuleApi(GATED)
    with pytest.raises(SynapseError) as raised:
        await gate(api).admit(sign(b64(b"not json")))
    assert raised.value.code == 403


async def test_token_with_payload_that_is_not_an_object_is_refused() -> None:
    api = FakeModuleApi(GATED)
    with pytest.raises(SynapseError) as raised:
        await gate(api).admit(sign(b64(b'["over18"]')))
    assert raised.value.code == 403


async def test_token_with_wrong_signature_is_refused(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    api = FakeModuleApi(GATED)
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    forged = token(nonce_sent(api), secret="t" * 32)
    with pytest.raises(SynapseError) as raised:
        await module.admit(forged)
    assert raised.value.code == 403
    assert raised.value.msg == "the link is not valid"
    assert api.memberships == []
    assert "age gate token refused: bad signature" in caplog.text
    assert forged not in caplog.text


async def test_token_with_other_version_is_refused() -> None:
    api = FakeModuleApi(GATED)
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    with pytest.raises(SynapseError) as raised:
        await module.admit(token(nonce_sent(api), v=2))
    assert raised.value.code == 403
    assert api.memberships == []


async def test_token_without_over18_true_is_refused() -> None:
    api = FakeModuleApi(GATED)
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    with pytest.raises(SynapseError) as raised:
        await module.admit(token(nonce_sent(api), over18=1))
    assert raised.value.code == 403
    assert api.memberships == []


async def test_token_with_exp_that_is_not_an_int_is_refused() -> None:
    api = FakeModuleApi(GATED)
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    with pytest.raises(SynapseError) as raised:
        await module.admit(token(nonce_sent(api), exp=str(int(time.time()) + 120)))
    assert raised.value.code == 403
    assert api.memberships == []


async def test_expired_token_is_refused() -> None:
    api = FakeModuleApi(GATED)
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    with pytest.raises(SynapseError) as raised:
        await module.admit(token(nonce_sent(api), exp=int(time.time()) - 1))
    assert raised.value.code == 403
    assert api.memberships == []


async def test_token_for_other_audience_is_refused() -> None:
    api = FakeModuleApi(GATED)
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    with pytest.raises(SynapseError) as raised:
        await module.admit(token(nonce_sent(api), aud="https://hs1.example/"))
    assert raised.value.code == 403
    assert api.memberships == []


async def test_token_for_unknown_nonce_is_refused() -> None:
    api = FakeModuleApi(GATED)
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    with pytest.raises(SynapseError) as raised:
        await module.admit(token("A" * 43))
    assert raised.value.code == 403
    assert api.memberships == []


async def test_token_with_nonce_that_is_not_a_string_is_refused() -> None:
    api = FakeModuleApi(GATED)
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    with pytest.raises(SynapseError) as raised:
        await module.admit(token([nonce_sent(api)]))  # type: ignore[arg-type]
    assert raised.value.code == 403
    assert api.memberships == []


async def test_used_token_is_refused() -> None:
    api = FakeModuleApi(GATED)
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    used = token(nonce_sent(api))
    await module.admit(used)
    with pytest.raises(SynapseError) as raised:
        await module.admit(used)
    assert raised.value.code == 403
    assert api.memberships == [(BOUNCER, ALICE, ROOM, "invite"), (BOUNCER, BOUNCER, CHAT, "leave")]


async def test_token_for_room_no_longer_gated_is_refused_and_used() -> None:
    api = FakeModuleApi(GATED)
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    api.state = {}
    used = token(nonce_sent(api))
    with pytest.raises(SynapseError) as raised:
        await module.admit(used)
    assert raised.value.code == 403
    assert raised.value.msg == "the link is not valid"
    api.state = GATED
    with pytest.raises(SynapseError):
        await module.admit(used)
    assert api.memberships == []


async def test_failed_invite_is_reported_and_uses_token() -> None:
    api = FakeModuleApi(GATED, membership_error=RuntimeError("refused"))
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    used = token(nonce_sent(api))
    with pytest.raises(SynapseError) as raised:
        await module.admit(used)
    assert raised.value.code == 502
    assert raised.value.errcode == Codes.UNKNOWN
    api.membership_error = None
    with pytest.raises(SynapseError) as again:
        await module.admit(used)
    assert again.value.code == 403
    assert api.memberships == [(BOUNCER, ALICE, ROOM, "invite")]


async def test_post_with_valid_token_replies_empty_object() -> None:
    api = FakeModuleApi(GATED)
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    body = json.dumps({"token": token(nonce_sent(api))}).encode()
    assert await api.resources[CALLBACK_PATH]._async_render_POST(post(body)) == (200, {})
    assert api.memberships == [(BOUNCER, ALICE, ROOM, "invite"), (BOUNCER, BOUNCER, CHAT, "leave")]


async def test_post_without_token_is_a_bad_request() -> None:
    api = FakeModuleApi(GATED)
    gate(api)
    with pytest.raises(SynapseError) as raised:
        await api.resources[CALLBACK_PATH]._async_render_POST(post(b"{}"))
    assert raised.value.code == 400
    assert raised.value.errcode == Codes.BAD_JSON


async def test_post_with_body_that_is_not_json_is_a_bad_request() -> None:
    api = FakeModuleApi(GATED)
    gate(api)
    with pytest.raises(SynapseError) as raised:
        await api.resources[CALLBACK_PATH]._async_render_POST(post(b"not json"))
    assert raised.value.code == 400


async def test_post_with_refused_token_is_forbidden() -> None:
    api = FakeModuleApi(GATED)
    gate(api)
    body = json.dumps({"token": token("A" * 43)}).encode()
    with pytest.raises(SynapseError) as raised:
        await api.resources[CALLBACK_PATH]._async_render_POST(post(body))
    assert raised.value.code == 403
    assert raised.value.errcode == Codes.FORBIDDEN


async def test_post_with_failed_invite_is_a_bad_gateway() -> None:
    api = FakeModuleApi(GATED, membership_error=RuntimeError("refused"))
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    body = json.dumps({"token": token(nonce_sent(api))}).encode()
    with pytest.raises(SynapseError) as raised:
        await api.resources[CALLBACK_PATH]._async_render_POST(post(body))
    assert raised.value.code == 502


def test_module_imports_without_service_dependencies() -> None:
    blocked = ["fastapi", "pydantic_settings", "structlog", "httpx"]
    block = f"import sys; sys.modules.update(dict.fromkeys({blocked!r}))"
    subprocess.run([sys.executable, "-c", f"{block}; import synapse_age_gate.module"], check=True)


def test_parse_config_rejects_display_name_that_is_not_a_string() -> None:
    with pytest.raises(ConfigError, match="bouncer_display_name"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": SECRET,
                "bouncer_user_id": BOUNCER,
                "bouncer_display_name": 1,
            }
        )


def test_parse_config_rejects_blank_display_name() -> None:
    with pytest.raises(ConfigError, match="bouncer_display_name"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": SECRET,
                "bouncer_user_id": BOUNCER,
                "bouncer_display_name": "  ",
            }
        )


def test_parse_config_rejects_empty_chat_name() -> None:
    with pytest.raises(ConfigError, match="bouncer_chat_name must be a non-empty string"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": SECRET,
                "bouncer_user_id": BOUNCER,
                "bouncer_chat_name": "",
            }
        )


def test_parse_config_rejects_chat_name_with_link_placeholder() -> None:
    with pytest.raises(
        ConfigError, match="bouncer_chat_name has a placeholder that is not allowed"
    ):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": SECRET,
                "bouncer_user_id": BOUNCER,
                "bouncer_chat_name": "{verification_link}",
            }
        )


def test_parse_config_rejects_chat_name_with_malformed_braces() -> None:
    with pytest.raises(ConfigError, match="bouncer_chat_name has malformed braces"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": SECRET,
                "bouncer_user_id": BOUNCER,
                "bouncer_chat_name": "{room_name",
            }
        )


def test_parse_config_rejects_text_that_is_not_a_string() -> None:
    with pytest.raises(ConfigError, match="bouncer_text must be a non-empty string"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": SECRET,
                "bouncer_user_id": BOUNCER,
                "bouncer_text": ["{verification_link}"],
            }
        )


def test_parse_config_rejects_text_without_link_placeholder() -> None:
    with pytest.raises(ConfigError, match="bouncer_text must contain {verification_link}"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": SECRET,
                "bouncer_user_id": BOUNCER,
                "bouncer_text": "Ask {room_name}",
            }
        )


def test_parse_config_rejects_text_with_unknown_placeholder() -> None:
    with pytest.raises(ConfigError, match="bouncer_text has a placeholder that is not allowed"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": SECRET,
                "bouncer_user_id": BOUNCER,
                "bouncer_text": "{user} {verification_link}",
            }
        )


def test_parse_config_rejects_text_with_attribute_access() -> None:
    with pytest.raises(ConfigError, match="bouncer_text has a placeholder that is not allowed"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": SECRET,
                "bouncer_user_id": BOUNCER,
                "bouncer_text": "{room_name.upper} {verification_link}",
            }
        )


def test_parse_config_rejects_text_with_index_access() -> None:
    with pytest.raises(ConfigError, match="bouncer_text has a placeholder that is not allowed"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": SECRET,
                "bouncer_user_id": BOUNCER,
                "bouncer_text": "{room_name[0]} {verification_link}",
            }
        )


def test_parse_config_rejects_text_with_format_spec() -> None:
    with pytest.raises(ConfigError, match="bouncer_text has a placeholder that is not allowed"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": SECRET,
                "bouncer_user_id": BOUNCER,
                "bouncer_text": "{room_name:>40} {verification_link}",
            }
        )


def test_parse_config_rejects_text_with_conversion() -> None:
    with pytest.raises(ConfigError, match="bouncer_text has a placeholder that is not allowed"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": SECRET,
                "bouncer_user_id": BOUNCER,
                "bouncer_text": "{room_name!r} {verification_link}",
            }
        )


def test_parse_config_rejects_text_with_positional_placeholder() -> None:
    with pytest.raises(ConfigError, match="bouncer_text has a placeholder that is not allowed"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": SECRET,
                "bouncer_user_id": BOUNCER,
                "bouncer_text": "{} {verification_link}",
            }
        )


def test_parse_config_rejects_text_with_malformed_braces() -> None:
    with pytest.raises(ConfigError, match="bouncer_text has malformed braces"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": SECRET,
                "bouncer_user_id": BOUNCER,
                "bouncer_text": "{verification_link} }",
            }
        )


def test_parse_config_rejects_admitted_text_with_link_placeholder() -> None:
    with pytest.raises(
        ConfigError, match="bouncer_admitted_text has a placeholder that is not allowed"
    ):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": SECRET,
                "bouncer_user_id": BOUNCER,
                "bouncer_admitted_text": "In: {verification_link}",
            }
        )


def test_parse_config_rejects_admitted_text_with_malformed_braces() -> None:
    with pytest.raises(ConfigError, match="bouncer_admitted_text has malformed braces"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": SECRET,
                "bouncer_user_id": BOUNCER,
                "bouncer_admitted_text": "Welcome to {room_name",
            }
        )


def test_parse_config_rejects_empty_link_title() -> None:
    with pytest.raises(ConfigError, match="verification_link_title"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": SECRET,
                "bouncer_user_id": BOUNCER,
                "verification_link_title": "",
            }
        )


def test_parse_config_rejects_zero_chat_lifetime() -> None:
    with pytest.raises(ConfigError, match="bouncer_chat_lifetime"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": SECRET,
                "bouncer_user_id": BOUNCER,
                "bouncer_chat_lifetime": 0,
            }
        )


def test_parse_config_rejects_chat_lifetime_that_is_not_an_int() -> None:
    with pytest.raises(ConfigError, match="bouncer_chat_lifetime"):
        AgeGate.parse_config(
            {
                "service_url": "https://verify.example",
                "shared_secret": SECRET,
                "bouncer_user_id": BOUNCER,
                "bouncer_chat_lifetime": "86400",
            }
        )


async def test_bouncer_display_name_is_left_alone_when_not_configured() -> None:
    api = FakeModuleApi({})
    gate(api)
    await api.run_background()
    assert api.display_names == []


async def test_bouncer_display_name_is_set_when_it_differs() -> None:
    api = FakeModuleApi({}, display_name="age-gate")
    gate(api, bouncer_display_name="Door")
    await api.run_background()
    assert api.display_names == [(BOUNCER, "Door")]


async def test_bouncer_display_name_is_left_alone_when_it_matches() -> None:
    api = FakeModuleApi({}, display_name="Door")
    gate(api, bouncer_display_name="Door")
    await api.run_background()
    assert api.display_names == []


async def test_missing_bouncer_is_registered_and_named() -> None:
    api = FakeModuleApi({}, existing_user=None)
    gate(api, bouncer_display_name="Door")
    await api.run_background()
    assert api.registered == ["age-gate"]
    assert api.display_names == [(BOUNCER, "Door")]


async def test_chat_and_text_name_the_room_by_its_name() -> None:
    api = FakeModuleApi({})
    state = GATED | {
        ("m.room.name", ""): SimpleNamespace(content={"name": "Adults"}),
        ("m.room.canonical_alias", ""): SimpleNamespace(content={"alias": "#adults:hs1.example"}),
    }
    await gate(api).on_new_event(member(ALICE, ALICE, "knock"), state)
    await api.run_background()
    assert api.created[0][1]["name"] == "Adults: Age Check"
    assert api.sent[0]["content"]["body"].startswith("Adults only admits")


async def test_chat_and_text_name_the_room_by_its_alias() -> None:
    api = FakeModuleApi({})
    state = GATED | {
        ("m.room.name", ""): SimpleNamespace(content={"name": ""}),
        ("m.room.canonical_alias", ""): SimpleNamespace(content={"alias": "#adults:hs1.example"}),
    }
    await gate(api).on_new_event(member(ALICE, ALICE, "knock"), state)
    await api.run_background()
    assert api.created[0][1]["name"] == "#adults:hs1.example: Age Check"
    assert api.sent[0]["content"]["body"].startswith("#adults:hs1.example only admits")


async def test_chat_and_text_name_the_room_by_its_id() -> None:
    api = FakeModuleApi({})
    await gate(api).on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    assert api.created[0][1]["name"] == "!room:hs1.example: Age Check"
    assert api.sent[0]["content"]["body"].startswith("!room:hs1.example only admits")


async def test_configured_chat_name_text_and_title_are_used() -> None:
    api = FakeModuleApi({})
    state = GATED | {("m.room.name", ""): SimpleNamespace(content={"name": "Adults"})}
    module = gate(
        api,
        bouncer_chat_name="Door of {room_name}",
        bouncer_text="{verification_link} for {room_name} {{ok}}",
        verification_link_title="Go",
    )
    await module.on_new_event(member(ALICE, ALICE, "knock"), state)
    await api.run_background()
    url = f"https://verify.example/start?nonce={nonce_sent(api)}"
    assert api.created[0][1]["name"] == "Door of Adults"
    assert api.sent[0]["content"] == {
        "msgtype": "m.text",
        "body": f"Go: {url} for Adults {{ok}}",
        "format": "org.matrix.custom.html",
        "formatted_body": f'<a href="{url}">Go</a> for <a href="{ROOM_LINK}">Adults</a> {{ok}}',
    }


async def test_message_escapes_room_name_and_title_in_html() -> None:
    api = FakeModuleApi({})
    state = GATED | {("m.room.name", ""): SimpleNamespace(content={"name": "<b>R&D</b>"})}
    module = gate(
        api,
        bouncer_text="Room {room_name} & more\n{verification_link}",
        verification_link_title="Prove <age> & go",
    )
    await module.on_new_event(member(ALICE, ALICE, "knock"), state)
    await api.run_background()
    url = f"https://verify.example/start?nonce={nonce_sent(api)}"
    assert api.sent[0]["content"]["body"] == (f"Room <b>R&D</b> & more\nProve <age> & go: {url}")
    assert api.sent[0]["content"]["formatted_body"] == (
        f'Room <a href="{ROOM_LINK}">&lt;b&gt;R&amp;D&lt;/b&gt;</a> &amp; more<br>'
        f'<a href="{url}">Prove &lt;age&gt; &amp; go</a>'
    )


async def test_first_link_records_its_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("synapse_age_gate.module.time", SimpleNamespace(time=lambda: 1000.5))
    api = FakeModuleApi({})
    await gate(api).on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    assert api.account_data_manager.writes == [
        (BOUNCER, CHATS, {"chats": {f"{ALICE} {ROOM}": {"chat": CHAT, "expires": 87400}}})
    ]


async def test_configured_chat_lifetime_sets_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("synapse_age_gate.module.time", SimpleNamespace(time=lambda: 1000.0))
    api = FakeModuleApi({})
    await gate(api, bouncer_chat_lifetime=60).on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    assert api.account_data_manager.data[(BOUNCER, CHATS)] == {
        "chats": {f"{ALICE} {ROOM}": {"chat": CHAT, "expires": 1060}}
    }


async def test_chat_the_account_is_invited_to_is_reused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("synapse_age_gate.module.time", SimpleNamespace(time=lambda: 1000.0))
    api = FakeModuleApi({})
    api.account_data_manager.data[(BOUNCER, CHATS)] = {
        "chats": {f"{ALICE} {ROOM}": {"chat": "!old:hs1.example", "expires": 2000}}
    }
    api.chat_states["!old:hs1.example"] = {
        ("m.room.member", ALICE): SimpleNamespace(content={"membership": "invite"})
    }
    await gate(api).on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    assert api.created == []
    assert [event["room_id"] for event in api.sent] == ["!old:hs1.example", "!old:hs1.example"]
    assert api.account_data_manager.writes == [
        (
            BOUNCER,
            CHATS,
            {"chats": {f"{ALICE} {ROOM}": {"chat": "!old:hs1.example", "expires": 87400}}},
        )
    ]


async def test_chat_the_account_joined_is_reused() -> None:
    api = FakeModuleApi({})
    api.account_data_manager.data[(BOUNCER, CHATS)] = {
        "chats": {f"{ALICE} {ROOM}": {"chat": "!old:hs1.example", "expires": 2**40}}
    }
    api.chat_states["!old:hs1.example"] = {
        ("m.room.member", ALICE): SimpleNamespace(content={"membership": "join"})
    }
    await gate(api).on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    assert api.created == []
    assert [event["room_id"] for event in api.sent] == ["!old:hs1.example", "!old:hs1.example"]


async def test_chat_the_account_left_is_replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("synapse_age_gate.module.time", SimpleNamespace(time=lambda: 1000.0))
    api = FakeModuleApi({})
    api.account_data_manager.data[(BOUNCER, CHATS)] = {
        "chats": {f"{ALICE} {ROOM}": {"chat": "!old:hs1.example", "expires": 2000}}
    }
    api.chat_states["!old:hs1.example"] = {
        ("m.room.member", ALICE): SimpleNamespace(content={"membership": "leave"})
    }
    await gate(api).on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    assert len(api.created) == 1
    assert [event["room_id"] for event in api.sent] == [CHAT, CHAT]
    assert api.account_data_manager.data[(BOUNCER, CHATS)] == {
        "chats": {f"{ALICE} {ROOM}": {"chat": CHAT, "expires": 87400}}
    }


async def test_chat_for_another_room_is_not_reused() -> None:
    api = FakeModuleApi({})
    api.account_data_manager.data[(BOUNCER, CHATS)] = {
        "chats": {f"{ALICE} !other:hs1.example": {"chat": "!old:hs1.example", "expires": 2**40}}
    }
    api.chat_states["!old:hs1.example"] = {
        ("m.room.member", ALICE): SimpleNamespace(content={"membership": "join"})
    }
    await gate(api).on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    assert len(api.created) == 1
    assert set(api.account_data_manager.data[(BOUNCER, CHATS)]["chats"]) == {
        f"{ALICE} !other:hs1.example",
        f"{ALICE} {ROOM}",
    }


async def test_expired_chats_are_left_and_dropped_when_leave_fails(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("synapse_age_gate.module.time", SimpleNamespace(time=lambda: 1000.0))
    api = FakeModuleApi({}, membership_error=RuntimeError("not in room"))
    api.account_data_manager.data[(BOUNCER, CHATS)] = {
        "chats": {
            f"{CAROL} !other:hs1.example": {"chat": "!expired:hs1.example", "expires": 1000},
            f"{CAROL} !third:hs1.example": {"chat": "!current:hs1.example", "expires": 1001},
        }
    }
    await gate(api).on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    assert api.memberships == [(BOUNCER, BOUNCER, "!expired:hs1.example", "leave")]
    assert "age gate bouncer could not leave a chat" in caplog.text
    assert api.account_data_manager.data[(BOUNCER, CHATS)] == {
        "chats": {
            f"{CAROL} !third:hs1.example": {"chat": "!current:hs1.example", "expires": 1001},
            f"{ALICE} {ROOM}": {"chat": CHAT, "expires": 87400},
        }
    }


async def test_expired_chat_of_the_same_account_and_room_is_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("synapse_age_gate.module.time", SimpleNamespace(time=lambda: 1000.0))
    api = FakeModuleApi({})
    api.account_data_manager.data[(BOUNCER, CHATS)] = {
        "chats": {f"{ALICE} {ROOM}": {"chat": "!old:hs1.example", "expires": 900}}
    }
    api.chat_states["!old:hs1.example"] = {
        ("m.room.member", ALICE): SimpleNamespace(content={"membership": "join"})
    }
    await gate(api).on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    assert api.memberships == [(BOUNCER, BOUNCER, "!old:hs1.example", "leave")]
    assert [event["room_id"] for event in api.sent] == [CHAT, CHAT]


async def test_failed_chat_creation_drops_the_record() -> None:
    api = FakeModuleApi({}, create_error=RuntimeError("no"))
    api.account_data_manager.data[(BOUNCER, CHATS)] = {
        "chats": {f"{ALICE} {ROOM}": {"chat": "!old:hs1.example", "expires": 2**40}}
    }
    await gate(api).on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    assert api.account_data_manager.writes == [(BOUNCER, CHATS, {"chats": {}})]


async def test_failed_message_into_reused_chat_drops_the_record() -> None:
    api = FakeModuleApi({}, send_error=RuntimeError("no"))
    api.account_data_manager.data[(BOUNCER, CHATS)] = {
        "chats": {f"{ALICE} {ROOM}": {"chat": "!old:hs1.example", "expires": 2**40}}
    }
    api.chat_states["!old:hs1.example"] = {
        ("m.room.member", ALICE): SimpleNamespace(content={"membership": "join"})
    }
    await gate(api).on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    assert api.created == []
    assert api.account_data_manager.writes == [(BOUNCER, CHATS, {"chats": {}})]


async def test_unreadable_chats_send_no_link(caplog: pytest.LogCaptureFixture) -> None:
    api = FakeModuleApi(GATED)
    api.account_data_manager.read_error = RuntimeError("database")
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    assert api.created == []
    assert api.sent == []
    assert api.account_data_manager.writes == []
    assert "age gate link could not be sent" in caplog.text
    api.account_data_manager.read_error = None
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    assert len(api.sent) == 2


async def test_unsaved_chats_keep_the_link_valid(caplog: pytest.LogCaptureFixture) -> None:
    api = FakeModuleApi(GATED)
    api.account_data_manager.write_error = RuntimeError("database")
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    assert "age gate chats could not be saved" in caplog.text
    await module.admit(token(nonce_sent(api)))
    assert api.memberships == [(BOUNCER, ALICE, ROOM, "invite")]


async def test_admission_sends_admitted_text_then_leaves_and_forgets_chat() -> None:
    state = GATED | {("m.room.name", ""): SimpleNamespace(content={"name": "Adults"})}
    api = FakeModuleApi(state)
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), state)
    await module.on_new_event(member(CAROL, CAROL, "knock"), state)
    await api.run_background()
    await module.admit(token(nonce_sent(api)))
    assert api.calls[-3:] == [("invite", ROOM), ("send", CHAT), ("leave", CHAT)]
    assert api.sent[-1] == {
        "type": "m.room.message",
        "room_id": CHAT,
        "sender": BOUNCER,
        "content": {
            "msgtype": "m.text",
            "body": "Verified. The invitation to Adults is in your invites.",
            "format": "org.matrix.custom.html",
            "formatted_body": (
                f'Verified. The invitation to <a href="{ROOM_LINK}">Adults</a> is in your invites.'
            ),
        },
    }
    assert set(api.account_data_manager.data[(BOUNCER, CHATS)]["chats"]) == {f"{CAROL} {ROOM}"}


async def test_admitted_text_escapes_room_name_in_html() -> None:
    state = GATED | {("m.room.name", ""): SimpleNamespace(content={"name": "<b>R&D</b>"})}
    api = FakeModuleApi(state)
    module = gate(api, bouncer_admitted_text="In <{room_name}>\nbye")
    await module.on_new_event(member(ALICE, ALICE, "knock"), state)
    await api.run_background()
    await module.admit(token(nonce_sent(api)))
    assert api.sent[-1]["content"]["body"] == "In <<b>R&D</b>>\nbye"
    assert api.sent[-1]["content"]["formatted_body"] == (
        f'In &lt;<a href="{ROOM_LINK}">&lt;b&gt;R&amp;D&lt;/b&gt;</a>&gt;<br>bye'
    )


async def test_failed_admitted_text_still_leaves_and_forgets_chat(
    caplog: pytest.LogCaptureFixture,
) -> None:
    api = FakeModuleApi(GATED)
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    api.send_error = RuntimeError("no")
    await module.admit(token(nonce_sent(api)))
    assert api.calls[-3:] == [("invite", ROOM), ("send", CHAT), ("leave", CHAT)]
    assert "age gate admission message could not be sent" in caplog.text
    assert api.account_data_manager.data[(BOUNCER, CHATS)] == {"chats": {}}


async def test_admission_without_chat_record_sends_nothing() -> None:
    api = FakeModuleApi(GATED)
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    api.account_data_manager.data.clear()
    writes = len(api.account_data_manager.writes)
    await module.admit(token(nonce_sent(api)))
    assert api.calls[-1] == ("invite", ROOM)
    assert len(api.sent) == 2
    assert len(api.account_data_manager.writes) == writes


async def test_admission_with_unreadable_chats_still_admits(
    caplog: pytest.LogCaptureFixture,
) -> None:
    api = FakeModuleApi(GATED)
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    api.account_data_manager.read_error = RuntimeError("database")
    await module.admit(token(nonce_sent(api)))
    assert api.memberships == [(BOUNCER, ALICE, ROOM, "invite")]
    assert "age gate chats could not be read" in caplog.text


async def test_link_message_is_followed_by_qr_code_image() -> None:
    api = FakeModuleApi({})
    await gate(api).on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    ((media_type, upload_name, data, length, uploader),) = api.media.uploads
    assert (media_type, upload_name, length, uploader) == (
        "image/png",
        "age-check-qr.png",
        len(data),
        BOUNCER,
    )
    assert data.startswith(PNG_SIGNATURE)
    assert api.sent[1] == {
        "type": "m.room.message",
        "room_id": CHAT,
        "sender": BOUNCER,
        "content": {
            "msgtype": "m.image",
            "body": "age-check-qr.png",
            "url": "mxc://hs1.example/qr1",
            "info": {
                "mimetype": "image/png",
                "size": len(data),
                "w": int.from_bytes(data[16:20]),
                "h": int.from_bytes(data[20:24]),
            },
        },
    }


async def test_qr_code_encodes_the_link_url(monkeypatch: pytest.MonkeyPatch) -> None:
    given: list[str] = []
    make_qr = segno.make_qr

    def spy(content: str, **options: Any) -> Any:
        given.append(content)
        return make_qr(content, **options)

    monkeypatch.setattr(segno, "make_qr", spy)
    api = FakeModuleApi({})
    await gate(api).on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    assert given == [f"https://verify.example/start?nonce={nonce_sent(api)}"]


async def test_failed_upload_sends_no_image_and_keeps_link_pending(
    caplog: pytest.LogCaptureFixture,
) -> None:
    api = FakeModuleApi(GATED)
    api.media.error = RuntimeError("media store")
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    assert [event["content"]["msgtype"] for event in api.sent] == ["m.text"]
    assert "age gate QR code could not be sent: RuntimeError" in caplog.text
    assert nonce_sent(api) not in caplog.text
    await module.admit(token(nonce_sent(api)))
    assert api.memberships == [(BOUNCER, ALICE, ROOM, "invite"), (BOUNCER, BOUNCER, CHAT, "leave")]


async def test_reused_chat_gets_qr_code_of_the_new_link(monkeypatch: pytest.MonkeyPatch) -> None:
    given: list[str] = []
    make_qr = segno.make_qr

    def spy(content: str, **options: Any) -> Any:
        given.append(content)
        return make_qr(content, **options)

    monkeypatch.setattr(segno, "make_qr", spy)
    api = FakeModuleApi({})
    api.account_data_manager.data[(BOUNCER, CHATS)] = {
        "chats": {f"{ALICE} {ROOM}": {"chat": "!old:hs1.example", "expires": 2**40}}
    }
    api.chat_states["!old:hs1.example"] = {
        ("m.room.member", ALICE): SimpleNamespace(content={"membership": "join"})
    }
    await gate(api).on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    assert [(event["room_id"], event["content"]["msgtype"]) for event in api.sent] == [
        ("!old:hs1.example", "m.text"),
        ("!old:hs1.example", "m.image"),
    ]
    assert given == [f"https://verify.example/start?nonce={nonce_sent(api)}"]


async def test_html_body_links_the_room_and_plain_body_does_not() -> None:
    api = FakeModuleApi({})
    state = GATED | {("m.room.name", ""): SimpleNamespace(content={"name": "Adults"})}
    module = gate(api, bouncer_text="{room_name} {verification_link}")
    await module.on_new_event(member(ALICE, ALICE, "knock"), state)
    await api.run_background()
    url = f"https://verify.example/start?nonce={nonce_sent(api)}"
    assert api.sent[0]["content"]["body"] == f"Adults Prove your age: {url}"
    assert api.sent[0]["content"]["formatted_body"] == (
        f'<a href="{ROOM_LINK}">Adults</a> <a href="{url}">Prove your age</a>'
    )


async def test_chat_name_keeps_the_bare_room_name() -> None:
    api = FakeModuleApi({})
    state = GATED | {("m.room.name", ""): SimpleNamespace(content={"name": "Adults"})}
    await gate(api).on_new_event(member(ALICE, ALICE, "knock"), state)
    await api.run_background()
    assert api.created[0][1]["name"] == "Adults: Age Check"


async def test_room_link_names_a_server_with_a_port_percent_encoded() -> None:
    api = FakeModuleApi({})
    api.server_name = "hs1.example:8448"
    await gate(api, bouncer_text="{room_name} {verification_link}").on_new_event(
        member(ALICE, ALICE, "knock"), GATED
    )
    await api.run_background()
    assert api.sent[0]["content"]["formatted_body"].startswith(
        '<a href="https://matrix.to/#/%21room%3Ahs1.example?via=hs1.example%3A8448">'
    )


async def test_used_token_deletes_qr_code() -> None:
    api = FakeModuleApi(GATED)
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    await module.admit(token(nonce_sent(api)))
    await api.run_background()
    assert api.media.deleted == [["qr1"]]


async def test_token_for_room_no_longer_gated_deletes_qr_code() -> None:
    api = FakeModuleApi(GATED)
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    api.state = {}
    with pytest.raises(SynapseError):
        await module.admit(token(nonce_sent(api)))
    await api.run_background()
    assert api.media.deleted == [["qr1"]]


async def test_expired_link_qr_code_is_deleted_when_the_next_link_is_opened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("synapse_age_gate.module.time", SimpleNamespace(time=lambda: 1000.0))
    api = FakeModuleApi({})
    module = gate(api, link_lifetime=60)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    monkeypatch.setattr("synapse_age_gate.module.time", SimpleNamespace(time=lambda: 1060.0))
    await module.on_new_event(member(CAROL, CAROL, "knock"), GATED)
    await api.run_background()
    assert api.media.deleted == [["qr1"]]


async def test_expired_link_refused_token_keeps_qr_code_until_the_next_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("synapse_age_gate.module.time", SimpleNamespace(time=lambda: 1000.0))
    api = FakeModuleApi(GATED)
    module = gate(api, link_lifetime=60)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    monkeypatch.setattr("synapse_age_gate.module.time", SimpleNamespace(time=lambda: 1060.0))
    with pytest.raises(SynapseError):
        await module.admit(token(nonce_sent(api), exp=1100))
    await api.run_background()
    assert api.media.deleted == []
    await module.on_new_event(member(CAROL, CAROL, "knock"), GATED)
    await api.run_background()
    assert api.media.deleted == [["qr1"]]


async def test_failed_upload_deletes_nothing() -> None:
    api = FakeModuleApi(GATED)
    api.media.error = RuntimeError("media store")
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    await module.admit(token(nonce_sent(api)))
    await api.run_background()
    assert api.media.deleted == []


async def test_failed_qr_code_message_still_deletes_the_image_on_a_used_token() -> None:
    api = FakeModuleApi(GATED)
    module = gate(api)
    sends = api.create_and_send_event_into_room

    async def fail_image(event_dict: Any) -> None:
        await sends(event_dict)
        if event_dict["content"].get("msgtype") == "m.image":
            raise RuntimeError("no")

    api.create_and_send_event_into_room = fail_image  # type: ignore[method-assign]
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    await module.admit(token(nonce_sent(api)))
    await api.run_background()
    assert api.media.deleted == [["qr1"]]


async def test_token_used_during_upload_deletes_qr_code() -> None:
    api = FakeModuleApi(GATED)
    module = gate(api)

    async def use_token() -> None:
        await module.admit(token(nonce_sent(api)))

    api.media.during_upload = use_token
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    assert api.media.deleted == [["qr1"]]
    with pytest.raises(SynapseError):
        await module.admit(token(nonce_sent(api)))


async def test_failed_deletion_still_admits(caplog: pytest.LogCaptureFixture) -> None:
    api = FakeModuleApi(GATED)
    api.media.delete_error = RuntimeError("media store")
    module = gate(api)
    await module.on_new_event(member(ALICE, ALICE, "knock"), GATED)
    await api.run_background()
    nonce = nonce_sent(api)
    await module.admit(token(nonce))
    await api.run_background()
    assert api.memberships == [(BOUNCER, ALICE, ROOM, "invite"), (BOUNCER, BOUNCER, CHAT, "leave")]
    assert "age gate QR code could not be deleted: RuntimeError" in caplog.text
    assert nonce not in caplog.text
    assert "qr1" not in caplog.text
