"""Synapse module that sends age-proof links for age-gated rooms and admits on a signed token."""

import base64
import hashlib
import hmac
import html
import io
import json
import logging
import secrets
import string
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlsplit

import segno
from synapse.module_api import (
    NOT_SPAM,
    DirectServeJsonResource,
    EventBase,
    JsonDict,
    ModuleApi,
    SynapseRequest,
    parse_json_object_from_request,
)
from synapse.module_api.errors import Codes, ConfigError, SynapseError
from synapse.types import StateMap, UserID

logger = logging.getLogger(__name__)

DEFAULT_STATE_EVENT_TYPE = "org.pipe23.age_gate"
DEFAULT_LINK_LIFETIME = 900
DEFAULT_BOUNCER_CHAT_NAME = "{room_name}: Age Check"
DEFAULT_VERIFICATION_LINK_TITLE = "Prove your age"
DEFAULT_BOUNCER_CHAT_LIFETIME = 86400
CHATS_ACCOUNT_DATA_TYPE = "org.pipe23.age_gate.chats"
QR_CODE_NAME = "age-check-qr.png"
QR_CODE_SCALE = 8
QR_CODE_BORDER = 4
_NAME_KEYS = [("m.room.name", ""), ("m.room.canonical_alias", "")]
MIN_SECRET_LENGTH = 32
MAX_TOKEN_LENGTH = 2048
SUPPORTED_CHECK = "age_over_18"
CALLBACK_PATH = "/_synapse/client/age_gate/callback"
CONFIG_KEYS = frozenset(
    {
        "service_url",
        "shared_secret",
        "shared_secret_path",
        "bouncer_user_id",
        "bouncer_display_name",
        "bouncer_chat_name",
        "bouncer_text",
        "bouncer_admitted_text",
        "verification_link_title",
        "bouncer_chat_lifetime",
        "link_lifetime",
        "state_event_type",
    }
)

_TEXTS = Path(__file__).parent / "texts"
BOUNCER_TEXT = (_TEXTS / "bouncer_text.txt").read_text().strip()
BOUNCER_ADMITTED_TEXT = (_TEXTS / "bouncer_admitted_text.txt").read_text().strip()
REFUSAL = (_TEXTS / "refusal.txt").read_text().strip()


@dataclass(frozen=True)
class AgeGateConfig:
    """The module's ``config`` block from the homeserver configuration."""

    service_url: str
    shared_secret: str = field(repr=False)
    bouncer_user_id: str
    state_event_type: str = DEFAULT_STATE_EVENT_TYPE
    link_lifetime: int = DEFAULT_LINK_LIFETIME
    bouncer_display_name: str | None = None
    bouncer_chat_name: str = DEFAULT_BOUNCER_CHAT_NAME
    bouncer_text: str = BOUNCER_TEXT
    bouncer_admitted_text: str = BOUNCER_ADMITTED_TEXT
    verification_link_title: str = DEFAULT_VERIFICATION_LINK_TITLE
    bouncer_chat_lifetime: int = DEFAULT_BOUNCER_CHAT_LIFETIME


@dataclass(frozen=True)
class PendingLink:
    """An account and room a link was sent for, its expiry, and its QR code's media ID."""

    user: str
    room: str
    expiry: float
    media_id: str | None = None


class TokenRefused(Exception):
    """A token that does not admit anyone, with the reason it was refused."""


def _unb64(text: str) -> bytes:
    """Return the bytes of unpadded base64url text."""
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _read_secret(config: dict[str, Any]) -> str:
    """Return the shared secret, given inline or in the file ``shared_secret_path`` names."""
    secret, path = config.get("shared_secret"), config.get("shared_secret_path")
    if (secret is None) == (path is None):
        raise ConfigError("exactly one of shared_secret and shared_secret_path is required")
    if path is not None:
        if not isinstance(path, str):
            raise ConfigError("shared_secret_path must be a string", ("shared_secret_path",))
        try:
            secret = Path(path).read_text().strip()
        except OSError as exc:
            raise ConfigError(
                f"shared_secret_path could not be read: {exc}", ("shared_secret_path",)
            ) from exc
    if not isinstance(secret, str) or len(secret) < MIN_SECRET_LENGTH:
        raise ConfigError(
            f"the shared secret must be a string of at least {MIN_SECRET_LENGTH} characters"
        )
    return secret


def _positive_int(config: dict[str, Any], key: str, default: int) -> int:
    """Return the key's value, a positive integer."""
    value = config.get(key, default)
    if type(value) is not int or value <= 0:
        raise ConfigError(f"{key} must be a positive integer", (key,))
    return value


def _text(
    config: dict[str, Any], key: str, default: str, allowed: set[str], required: set[str]
) -> str:
    """Return the key's value, a non-empty string whose placeholders are among ``allowed``."""
    value = config.get(key, default)
    if not value or not isinstance(value, str):
        raise ConfigError(f"{key} must be a non-empty string", (key,))
    try:
        fields = list(string.Formatter().parse(value))
    except ValueError as exc:
        raise ConfigError(f"{key} has malformed braces: {exc}", (key,)) from exc
    names = set()
    for _, name, spec, conversion in fields:
        if name is None:
            continue
        if name not in allowed or spec or conversion:
            raise ConfigError(f"{key} has a placeholder that is not allowed: {{{name}}}", (key,))
        names.add(name)
    for name in required - names:
        raise ConfigError(f"{key} must contain {{{name}}}", (key,))
    return value


def _room_name(state: StateMap[EventBase], room: str) -> str:
    """Return the room's name, else its canonical alias, else its ID."""
    for key, name_field in zip(_NAME_KEYS, ("name", "alias"), strict=True):
        event = state.get(key)
        value = event.content.get(name_field) if event is not None else None
        if value and isinstance(value, str):
            return value
    return room


def _qr_code(url: str) -> tuple[bytes, int, int]:
    """Return a PNG QR code of the URL, with its width and height in pixels."""
    code = segno.make_qr(url, error="m")
    image = io.BytesIO()
    code.save(image, kind="png", scale=QR_CODE_SCALE, border=QR_CODE_BORDER, light="#fff")
    width, height = code.symbol_size(scale=QR_CODE_SCALE, border=QR_CODE_BORDER)
    return image.getvalue(), int(width), int(height)


def _content(text: str, plain: dict[str, str], markup: dict[str, str]) -> JsonDict:
    """Return a message's content, in text and HTML."""
    return {
        "msgtype": "m.text",
        "body": text.format(**plain),
        "format": "org.matrix.custom.html",
        "formatted_body": html.escape(text).replace("\n", "<br>").format(**markup),
    }


class AgeGate:
    """Join and invite checks, link delivery, token admission, bouncer upkeep."""

    def __init__(self, config: AgeGateConfig, api: ModuleApi) -> None:
        """Register the callbacks, and on the main process the callback resource."""
        if not api.is_mine(config.bouncer_user_id):
            raise ConfigError(
                "bouncer_user_id must be a user of this homeserver", ("bouncer_user_id",)
            )
        self._config = config
        self._api = api
        self._audience = "{0.scheme}://{0.netloc}".format(urlsplit(api.public_baseurl))
        self._pending: dict[str, PendingLink] = {}
        api.register_spam_checker_callbacks(
            user_may_join_room=self.user_may_join_room,
            user_may_invite=self.user_may_invite,
        )
        if api.worker_name is None:
            api.register_third_party_rules_callbacks(on_new_event=self.on_new_event)
            api.register_web_resource(CALLBACK_PATH, CallbackResource(self))
            api.run_as_background_process(
                "age_gate_bouncer", self._create_bouncer, bg_start_span=False
            )

    @staticmethod
    def parse_config(config: dict[str, Any]) -> AgeGateConfig:
        """Return the module configuration, rejecting a missing, malformed or unknown key."""
        for key in ("service_url", "bouncer_user_id"):
            if not config.get(key) or not isinstance(config[key], str):
                raise ConfigError(f"{key} is required", (key,))
        for key in sorted(set(config) - CONFIG_KEYS):
            raise ConfigError(f"{key} is an unknown key", (key,))
        state_event_type = config.get("state_event_type", DEFAULT_STATE_EVENT_TYPE)
        if not state_event_type or not isinstance(state_event_type, str):
            raise ConfigError("state_event_type must be a string", ("state_event_type",))
        display_name = config.get("bouncer_display_name")
        if display_name is not None:
            if not isinstance(display_name, str) or not display_name.strip():
                raise ConfigError(
                    "bouncer_display_name must be a non-empty string", ("bouncer_display_name",)
                )
            display_name = display_name.strip()
        title = config.get("verification_link_title", DEFAULT_VERIFICATION_LINK_TITLE)
        if not title or not isinstance(title, str):
            raise ConfigError(
                "verification_link_title must be a non-empty string", ("verification_link_title",)
            )
        return AgeGateConfig(
            service_url=config["service_url"].rstrip("/"),
            shared_secret=_read_secret(config),
            bouncer_user_id=config["bouncer_user_id"],
            state_event_type=state_event_type,
            link_lifetime=_positive_int(config, "link_lifetime", DEFAULT_LINK_LIFETIME),
            bouncer_display_name=display_name,
            bouncer_chat_name=_text(
                config, "bouncer_chat_name", DEFAULT_BOUNCER_CHAT_NAME, {"room_name"}, set()
            ),
            bouncer_text=_text(
                config,
                "bouncer_text",
                BOUNCER_TEXT,
                {"room_name", "verification_link"},
                {"verification_link"},
            ),
            bouncer_admitted_text=_text(
                config, "bouncer_admitted_text", BOUNCER_ADMITTED_TEXT, {"room_name"}, set()
            ),
            verification_link_title=title,
            bouncer_chat_lifetime=_positive_int(
                config, "bouncer_chat_lifetime", DEFAULT_BOUNCER_CHAT_LIFETIME
            ),
        )

    async def _create_bouncer(self) -> None:
        """Register the bouncer if it does not exist and set its display name, logging a failure."""
        # Modules are loaded before the homeserver has finished starting.
        await self._api.sleep(5.0)
        bouncer = self._config.bouncer_user_id
        localpart = UserID.from_string(bouncer).localpart
        name = self._config.bouncer_display_name
        try:
            if await self._api.check_user_exists(bouncer) is None:
                await self._api.register_user(localpart)
                logger.info("age gate bouncer %s registered", bouncer)
            # Setting a display name rewrites the bouncer's membership in every room it is in.
            if (
                name is not None
                and (await self._api.get_profile_for_user(localpart)).display_name != name
            ):
                await self._api.set_displayname(UserID.from_string(bouncer), name)
        except Exception:
            logger.exception("age gate bouncer could not be set up")

    def _checks(self, state: StateMap[EventBase]) -> list[str] | None:
        """Return the gate event's checks from a room state, or None when the room is not gated."""
        event = state.get((self._config.state_event_type, ""))
        checks = event.content.get("checks") if event is not None else None
        return checks or None

    async def _room_checks(self, room: str) -> list[str] | None:
        """Return the room's gate checks, or None when the room is not gated."""
        key = (self._config.state_event_type, "")
        return self._checks(await self._api.get_room_state(room, [key]))

    async def on_new_event(self, event: EventBase, state: StateMap[EventBase]) -> None:
        """Join the bouncer to a room it is invited to, and open a link on a gated knock."""
        if event.type != "m.room.member":
            return
        membership = event.content.get("membership")
        if membership == "invite" and event.state_key == self._config.bouncer_user_id:
            self._api.run_as_background_process("age_gate_join", self._join, event.room_id)
        elif membership == "knock":
            checks = self._checks(state)
            if checks:
                self._api.run_as_background_process(
                    "age_gate_link",
                    self._open_link,
                    event.state_key,
                    event.room_id,
                    _room_name(state, event.room_id),
                    checks,
                )

    async def _join(self, room: str) -> None:
        """Join the bouncer to the room, logging a failure."""
        bouncer = self._config.bouncer_user_id
        try:
            await self._api.update_room_membership(bouncer, bouncer, room, "join")
        except Exception:
            logger.exception("age gate bouncer could not join a room it was invited to")

    async def _leave(self, chat: str) -> None:
        """Have the bouncer leave the chat, logging a failure."""
        bouncer = self._config.bouncer_user_id
        try:
            await self._api.update_room_membership(bouncer, bouncer, chat, "leave")
        except Exception:
            logger.exception("age gate bouncer could not leave a chat")

    async def _chats(self) -> dict[str, dict[str, Any]]:
        """Return the bouncer's chats by ``"<user_id> <room_id>"``, as mutable copies."""
        data = await self._api.account_data_manager.get_global(
            self._config.bouncer_user_id, CHATS_ACCOUNT_DATA_TYPE
        )
        chats = data.get("chats", {}) if data is not None else {}
        return {key: dict(record) for key, record in chats.items()}

    async def _save_chats(self, chats: dict[str, dict[str, Any]]) -> None:
        """Write the bouncer's chats to its account data, logging a failure."""
        try:
            await self._api.account_data_manager.put_global(
                self._config.bouncer_user_id, CHATS_ACCOUNT_DATA_TYPE, {"chats": chats}
            )
        except Exception:
            logger.exception("age gate chats could not be saved")

    async def _in_chat(self, user: str, chat: str) -> bool:
        """Return whether the account is invited to or joined in the chat."""
        key = ("m.room.member", user)
        event = (await self._api.get_room_state(chat, [key])).get(key)
        return event is not None and event.content.get("membership") in ("invite", "join")

    def _room_anchor(self, room: str, room_name: str) -> str:
        """Return an HTML link to the room on matrix.to whose text is the escaped room name."""
        url = f"https://matrix.to/#/{quote(room, safe='')}?via={quote(self._api.server_name)}"
        return f'<a href="{html.escape(url)}">{html.escape(room_name)}</a>'

    async def _upload_png(self, data: bytes) -> tuple[str, str]:
        """Return the ``mxc://`` URI and media ID of the PNG stored as the bouncer."""
        # ModuleApi has no upload or delete call. Read against Synapse 1.166.0.
        media = self._api._hs.get_media_repository()
        uri = await media.create_or_update_content(
            "image/png",
            QR_CODE_NAME,
            io.BytesIO(data),
            len(data),
            UserID.from_string(self._config.bouncer_user_id),
        )
        return str(uri), uri.media_id

    async def _delete_pngs(self, media_ids: list[str]) -> None:
        """Delete the PNGs with the media IDs from the media repository, logging a failure."""
        try:
            await self._api._hs.get_media_repository().delete_local_media_ids(media_ids)
        except Exception as exc:
            logger.warning("age gate QR code could not be deleted: %s", type(exc).__name__)

    def _start_png_deletion(self, media_ids: list[str | None]) -> None:
        """Start deleting the PNGs named by those of the media IDs that are not None."""
        uploaded = [media_id for media_id in media_ids if media_id is not None]
        if uploaded:
            self._api.run_as_background_process("age_gate_delete", self._delete_pngs, uploaded)

    async def _send_qr_code(self, chat: str, url: str) -> str | None:
        """Send a QR code of the URL into the chat, returning its media ID if it was uploaded."""
        media_id = None
        try:
            data, width, height = _qr_code(url)
            uri, media_id = await self._upload_png(data)
            await self._api.create_and_send_event_into_room(
                {
                    "type": "m.room.message",
                    "room_id": chat,
                    "sender": self._config.bouncer_user_id,
                    "content": {
                        "msgtype": "m.image",
                        "body": QR_CODE_NAME,
                        "url": uri,
                        "info": {
                            "mimetype": "image/png",
                            "size": len(data),
                            "w": width,
                            "h": height,
                        },
                    },
                }
            )
        except Exception as exc:
            logger.warning("age gate QR code could not be sent: %s", type(exc).__name__)
        return media_id

    async def _open_link(self, user: str, room: str, room_name: str, checks: list[str]) -> None:
        """Send the account a link for the room unless one is pending or the checks are unknown."""
        if not isinstance(checks, list) or any(check != SUPPORTED_CHECK for check in checks):
            logger.warning("age gate room %s has checks other than %s", room, SUPPORTED_CHECK)
            return
        now = time.time()
        expired = [
            self._pending.pop(nonce).media_id
            for nonce, link in list(self._pending.items())
            if link.expiry <= now
        ]
        self._start_png_deletion(expired)
        if any(link.user == user and link.room == room for link in self._pending.values()):
            return
        nonce = secrets.token_urlsafe(32)
        self._pending[nonce] = PendingLink(user, room, now + self._config.link_lifetime)
        url = f"{self._config.service_url}/start?nonce={nonce}"
        title = self._config.verification_link_title
        anchor = f'<a href="{html.escape(url)}">{html.escape(title)}</a>'
        bouncer = self._config.bouncer_user_id
        key = f"{user} {room}"
        chats = None
        try:
            chats = await self._chats()
            for other, swept in list(chats.items()):
                if swept["expires"] <= now:
                    await self._leave(swept["chat"])
                    del chats[other]
            record = chats.pop(key, None)
            if record is not None and await self._in_chat(user, record["chat"]):
                chat = record["chat"]
            else:
                chat, _ = await self._api.create_room(
                    bouncer,
                    {
                        "preset": "trusted_private_chat",
                        "is_direct": True,
                        "invite": [user],
                        "name": self._config.bouncer_chat_name.format(room_name=room_name),
                    },
                    ratelimit=False,
                )
            await self._api.create_and_send_event_into_room(
                {
                    "type": "m.room.message",
                    "room_id": chat,
                    "sender": bouncer,
                    "content": _content(
                        self._config.bouncer_text,
                        {"room_name": room_name, "verification_link": f"{title}: {url}"},
                        {
                            "room_name": self._room_anchor(room, room_name),
                            "verification_link": anchor,
                        },
                    ),
                }
            )
            chats[key] = {"chat": chat, "expires": int(now) + self._config.bouncer_chat_lifetime}
            media_id = await self._send_qr_code(chat, url)
            if media_id is not None:
                pending = self._pending.get(nonce)
                if pending is None:
                    self._start_png_deletion([media_id])
                else:
                    self._pending[nonce] = replace(pending, media_id=media_id)
        except Exception:
            logger.exception("age gate link could not be sent")
            self._pending.pop(nonce, None)
        if chats is not None:
            await self._save_chats(chats)

    async def _close_chat(self, user: str, room: str) -> None:
        """Send the admitted text into the account's chat for the room, then leave and forget it."""
        try:
            chats = await self._chats()
        except Exception:
            logger.exception("age gate chats could not be read")
            return
        record = chats.pop(f"{user} {room}", None)
        if record is None:
            return
        bouncer = self._config.bouncer_user_id
        try:
            room_name = _room_name(await self._api.get_room_state(room, _NAME_KEYS), room)
            await self._api.create_and_send_event_into_room(
                {
                    "type": "m.room.message",
                    "room_id": record["chat"],
                    "sender": bouncer,
                    "content": _content(
                        self._config.bouncer_admitted_text,
                        {"room_name": room_name},
                        {"room_name": self._room_anchor(room, room_name)},
                    ),
                }
            )
        except Exception:
            logger.exception("age gate admission message could not be sent")
        await self._leave(record["chat"])
        await self._save_chats(chats)

    def _redeem(self, token: str) -> PendingLink:
        """Return and forget the pending link a valid token names, or raise ``TokenRefused``."""
        if token.count(".") != 1 or len(token) > MAX_TOKEN_LENGTH:
            raise TokenRefused("malformed")
        body, signature = token.split(".")
        try:
            given = _unb64(signature)
            payload = json.loads(_unb64(body))
        except ValueError as exc:
            raise TokenRefused("malformed") from exc
        if not isinstance(payload, dict):
            raise TokenRefused("malformed")
        secret = self._config.shared_secret.encode()
        expected = hmac.new(secret, body.encode("ascii"), hashlib.sha256).digest()
        if not hmac.compare_digest(given, expected):
            raise TokenRefused("bad signature")
        if payload.get("v") != 1 or payload.get("over18") is not True:
            raise TokenRefused("not an over-18 token")
        now = time.time()
        exp = payload.get("exp")
        if not isinstance(exp, int) or exp < now:
            raise TokenRefused("expired")
        if payload.get("aud") != self._audience:
            raise TokenRefused("for another audience")
        nonce = payload.get("nonce")
        if not isinstance(nonce, str):
            raise TokenRefused("nonce not pending")
        link = self._pending.get(nonce)
        if link is None or link.expiry <= now:
            raise TokenRefused("nonce not pending")
        del self._pending[nonce]
        return link

    async def admit(self, token: object) -> None:
        """Invite the account a valid token names to its gated room as the bouncer."""
        if not isinstance(token, str):
            raise SynapseError(400, "token must be a string", Codes.BAD_JSON)
        try:
            link = self._redeem(token)
        except TokenRefused as refusal:
            logger.info("age gate token refused: %s", refusal)
            raise SynapseError(403, "the link is not valid", Codes.FORBIDDEN) from None
        self._start_png_deletion([link.media_id])
        if await self._room_checks(link.room) is None:
            logger.info("age gate token refused: room %s is no longer gated", link.room)
            raise SynapseError(403, "the link is not valid", Codes.FORBIDDEN)
        bouncer = self._config.bouncer_user_id
        try:
            await self._api.update_room_membership(bouncer, link.user, link.room, "invite")
        except Exception as exc:
            logger.exception("age gate invite failed")
            raise SynapseError(502, "the invite failed", Codes.UNKNOWN) from exc
        await self._close_chat(link.user, link.room)

    async def user_may_join_room(
        self, user: str, room: str, is_invited: bool
    ) -> Literal["NOT_SPAM"] | tuple[Codes, JsonDict]:
        """Refuse a join to a gated room by an account without a pending invite."""
        if is_invited or await self._room_checks(room) is None:
            return NOT_SPAM
        return Codes.FORBIDDEN, {"error": REFUSAL.format(bouncer=self._config.bouncer_user_id)}

    async def user_may_invite(
        self, inviter: str, invitee: str, room: str
    ) -> Literal["NOT_SPAM"] | Codes:
        """Refuse an invite to a gated room sent by a local account other than the bouncer."""
        if inviter == self._config.bouncer_user_id or not self._api.is_mine(inviter):
            return NOT_SPAM
        if await self._room_checks(room) is None:
            return NOT_SPAM
        return Codes.FORBIDDEN


class CallbackResource(DirectServeJsonResource):
    """The verification service's tokens, posted as JSON."""

    def __init__(self, gate: AgeGate) -> None:
        """Admit through ``gate``."""
        super().__init__()
        self._gate = gate

    async def _async_render_POST(self, request: SynapseRequest) -> tuple[int, JsonDict]:
        """Admit on the body's ``token`` and reply with an empty object."""
        body = parse_json_object_from_request(request)
        await self._gate.admit(body.get("token"))
        return 200, {}
