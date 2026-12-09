# service

service is the verification service of synapse-age-gate, a FastAPI application that serves the
age-proof page behind each link and hands a passed proof to the Synapse module. It relays the
wallet exchange to zk-age-verifier. After a verified `age_over_18` proof, it posts a token for the
link's nonce, signed with the shared secret, to the module's callback. It holds no state between
requests. It learns the nonce of a link and no account or room. It holds the shared secret and no
Matrix credential. The image built from `Dockerfile` serves on port 8000. It is experimental and
unstable.

## Routes

| Route | Effect |
| --- | --- |
| `GET /health` | Answers `{"status": "ok"}` |
| `GET /start?nonce=<nonce>` | Serves the verification page with `Referrer-Policy: no-referrer`, or answers `400` for a nonce that is missing or outside 16 to 128 characters of `A-Z a-z 0-9 _ -` |
| `GET /static/dc.js` | Script of the verification page that makes the Digital Credentials API call |
| `POST /start/session` | Opens a zk-age-verifier session for the checks `["age_over_18"]` and returns the verifier's reply |
| `POST /start/response?session=<id>&nonce=<nonce>` | Relays the request body to the verifier's `/sessions/<id>/presentation` and returns the verifier's reply, or answers `400` for a session that is missing or outside 1 to 128 characters of `A-Z a-z 0-9 _ -` |

On a verdict with `state` `verified` and `result.age_over_18` `true`, `POST /start/response`
posts `{"token": "<token>"}` to `callback_url`. It then returns the verdict with `admitted` set to
`true` when the callback answered `200`, and to `false` otherwise.

## Token

The service posts `{"token": "<token>"}` to the module's callback. The token is:

```
base64url(payload) "." base64url(HMAC-SHA256(secret, base64url(payload)))
```

The base64url text has no `=` padding. The payload is the JSON object
`{"v": 1, "over18": true, "nonce": ..., "aud": ..., "exp": ...}`. The service sets `exp` 120
seconds after it signs the token.

The module checks the signature with the shared secret. It then checks that `v` is `1` and
`over18` is `true`, that `exp` has not passed, that `aud` is the origin of the homeserver's
`public_baseurl`, and that the nonce is pending. The module then checks that the room is still gated, and the
bouncer invites the account.

## Configuration

The service reads a TOML file with one table, `[app]`. `--config` names the file on the command
line. The image reads the file named by `SYNAPSE_AGE_GATE_CONFIG`. An environment variable
`SYNAPSE_AGE_GATE_APP__<KEY>` overrides the key `<key>`.

| Key | Default | Effect |
| --- | --- | --- |
| `audience` | required | `aud` of each token, the origin of the homeserver's `public_baseurl` |
| `callback_url` | required | URL of the module's callback, `/_synapse/client/age_gate/callback` on the homeserver |
| `page_path` | built-in page | Path of an HTML file served at `GET /start`, read at startup |
| `shared_secret` | required | Secret that signs tokens, 32 characters or more, equal to the module's |
| `verifier_url` | required | Base URL of zk-age-verifier |

A `page_path` that cannot be read stops the service at startup with a `ConfigError`.

## Documentation

See the [synapse-age-gate README](../README.md) for the module, and
[`example/README.md`](../example/README.md) for the compose stack.

## Development

```
uv sync                   # create the env from the lockfile
uv run pytest --cov       # tests
uv run ruff check && uv run ruff format --check && uv run mypy   # lint + types
```

## Status

You should not rely on this code.

- The limitations in the Status section of the synapse-age-gate README apply.

## License

Apache-2.0.
