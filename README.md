# synapse-age-gate

synapse-age-gate is a Synapse module that invites a Matrix account to an age-gated room after a
proof of age, with a verification service in `service/`. Proofs are verified by
[zk-age-verifier](https://github.com/pipe23-org/zk-age-verifier), which accepts Longfellow
zero-knowledge proofs over mdoc through the W3C Digital Credentials API. It is experimental and
unstable.

> [!NOTE]
> synapse-age-gate explores privacy-preserving age verification in federated systems with
> Longfellow zero-knowledge proofs. It is not an endorsement of age-gating. The stack in
> `example/` trusts the European Commission's test issuer, where anyone can enrol. It is for
> testing and cannot be used to verify anyone's age.

[![CI](https://github.com/pipe23-org/synapse-age-gate/actions/workflows/ci.yml/badge.svg)](https://github.com/pipe23-org/synapse-age-gate/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/synapse-age-gate)](https://pypi.org/project/synapse-age-gate/)
[![Python](https://img.shields.io/pypi/pyversions/synapse-age-gate)](https://pypi.org/project/synapse-age-gate/)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)

## Installation

```
pip install synapse-age-gate
```

The module installs into the Python environment that runs Synapse. A `modules:` entry in the
homeserver configuration enables it. `bouncer_user_id` names the account the module acts as,
which it registers at startup:

```yaml
modules:
  - module: synapse_age_gate.module.AgeGate
    config:
      service_url: https://verify.example.org
      shared_secret: "<secret of 32 characters or more>"
      bouncer_user_id: "@age-check:hs1.example.org"
```

The verification service is the container image `ghcr.io/pipe23-org/synapse-age-gate-service:0.1.0`,
built from `service/`. It serves on port 8000 and posts to the module's callback,
`/_synapse/client/age_gate/callback` on the homeserver.

## Components

**Synapse module.** The module runs in the homeserver and refuses a join to a gated room without
an invite. A knock on a gated room opens a link. The bouncer, an account of the homeserver,
invites the knocking account to a chat and sends two messages: the link, and an image of a QR
code of the link. The module holds the nonce, the account and the room of a link in memory. When
the callback receives a signed token for a pending nonce, the bouncer invites the account to the
gated room.

**Verification service.** The service is a FastAPI application that serves the page behind each
link. The page asks the wallet for the credential through the Digital Credentials API. The
service relays the wallet response to zk-age-verifier. After a verified `age_over_18` proof, it
posts a token for the link's nonce, signed with the shared secret, to the module's callback. It
receives the nonce of each link. The account and the room of a link stay with the module. The
service holds no state between requests.

**zk-age-verifier.** zk-age-verifier is a verifier service that runs beside the verification
service. It receives the checks `["age_over_18"]` and the wallet response, and returns a verdict
with one boolean per requested check.

The stack in [`example/`](example/README.md) runs all three with Synapse and Element Web. Its
README lists the four calls that gate a room.

## Configuration

### Module keys

| Key | Default | Effect |
| --- | --- | --- |
| `bouncer_admitted_text` | text of `src/synapse_age_gate/texts/bouncer_admitted_text.txt` | Message sent into the chat on admission; placeholder `{room_name}` |
| `bouncer_chat_lifetime` | `86400` | Seconds without a link sent in a chat after which the bouncer leaves it when the next link is opened |
| `bouncer_chat_name` | `{room_name}: Age Check` | Name of the bouncer's chat; placeholder `{room_name}` |
| `bouncer_display_name` | none | Display name the bouncer is given at startup |
| `bouncer_text` | text of `src/synapse_age_gate/texts/bouncer_text.txt` | Message with the link; placeholders `{room_name}` and `{verification_link}`, which is required |
| `bouncer_user_id` | required | User ID of the bouncer, an account of this homeserver, registered at startup when missing |
| `link_lifetime` | `900` | Seconds a link stays pending |
| `service_url` | required | Base URL of the verification service; each link is `<service_url>/start?nonce=<nonce>` |
| `shared_secret` | this or `shared_secret_path` required | Secret that token signatures are checked with, 32 characters or more |
| `shared_secret_path` | this or `shared_secret` required | File holding the shared secret, read at startup |
| `state_event_type` | `org.pipe23.age_gate` | State event type that marks a room as gated |
| `verification_link_title` | `Prove your age` | Title of the link in `{verification_link}` |

`{room_name}` is the room's name, else its canonical alias, else its room ID. In the HTML body
of `bouncer_text` and `bouncer_admitted_text`, `{room_name}` is a matrix.to link to the room. An
unknown key, a text with an unknown placeholder or malformed braces, and a shared secret shorter
than 32 characters each stop the homeserver at startup.

The service keys and the token format are in [`service/README.md`](service/README.md).

## Development

The module is the project at the repository root and the service is the project in `service/`.
The same commands run in both directories.

```
uv sync
uv run pytest --cov
uv run ruff check && uv run ruff format --check && uv run mypy
uv run interrogate -v src
```

## Status

You should not rely on this code.

- No independent security review or audit has been done.
- It depends on zk-age-verifier and accepts only Longfellow zero-knowledge proofs over mdoc
  through the W3C Digital Credentials API.
- The module has been run on a single-process Synapse only.
- Nothing limits how often an account can knock.

## License

Apache-2.0.
