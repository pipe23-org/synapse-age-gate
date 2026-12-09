# example

This compose stack runs Traefik, a Synapse homeserver with the synapse-age-gate module, the
verification service, zk-age-verifier 0.6.0 and Element Web with "Ask to join" switched on. The
profile `federation` adds a second homeserver. Traefik serves each hostname from `.env` on port
443. The stack trusts the European Commission's test issuer only, where anyone can enrol. It
cannot be used to verify anyone's age.

## Requirements

- Four hostnames that resolve to the machine running the stack, and one certificate valid for
  all four. The phone has to reach them.
- An Android phone with Chrome. The stack was run on 2026-12-09 with a Pixel 10a, Android 17 and
  Chrome 158.
- The European Commission's Age Verification reference app, holding an age credential. The
  stack was run with
  [`app-demo-release.apk` of release 2026.07-1](https://github.com/eu-digital-identity-wallet/av-app-android-wallet-ui/releases/download/2026.07-1/app-demo-release.apk).

## Usage

The commands run from `example/`.

```
cp .env.example .env
docker compose up -d --build
docker compose --profile federation up -d --build
docker compose exec -T homeserver python - < add_test_data.py
docker compose exec second-homeserver register_new_matrix_user -u testuser1 -p password --no-admin -c /config/shared.yaml http://localhost:8008
```

`add_test_data.py` creates the accounts `room-owner`, `testuser1` and `testuser2` with the
password `password`, and the gated room `#age-gated`, named `Age Gated Room`. The last command
registers an account on the second homeserver. The module's bouncer is the account
`@age-check:$HOMESERVER_DOMAIN`, display name `Age Check`.

Admission in Element Web:

1. Sign in as `testuser1` and ask to join `#age-gated`.
2. Accept the chat invitation from `Age Check`. The chat holds a link and a QR code of it.
3. Open the link on the phone with the wallet, or scan the QR code with that phone, and present
   the credential.
4. Accept the invitation to the room, which arrives after the page shows `Verified`.

## Room setup

A room is gated when its state holds an event of type `org.pipe23.age_gate` with state key `""`
and the content `{"checks": ["age_over_18"]}`. A room whose gate event lists another check gets
no link and stays shut. The setup is four client API calls, in this order:

1. Invite the bouncer. The bouncer joins by itself.
2. Set the `invite` power level above that of ordinary members, and give the bouncer that level.
3. Set the join rule to `knock`.
4. Set the gate event.

In a gated room, an invite by an account of the homeserver other than the bouncer is refused.
`add_test_data.py` makes these four calls.

## Configuration

The stack reads these variables from `.env`.

| Variable | Effect |
| --- | --- |
| `CERT_DIR` | Directory holding `cert.pem` and `key.pem`, a certificate valid for the four hostnames |
| `ELEMENT_DOMAIN` | Hostname of Element Web |
| `GATE_SHARED_SECRET` | Secret shared by the module and the service, 32 characters or more |
| `HOMESERVER_DOMAIN` | Hostname and server name of the homeserver with the module |
| `REGISTRATION_SHARED_SECRET` | Registration shared secret of both homeservers |
| `SECOND_HOMESERVER_DOMAIN` | Hostname and server name of the second homeserver, in the profile `federation` |
| `VERIFICATION_DOMAIN` | Hostname of the verification service |

## Documentation

See the [synapse-age-gate README](../README.md) for the module, the service and their
configuration.

## Status

You should not rely on this code.

- The verifier sits on an internal network. zk-age-verifier authenticates no caller.
- The callback is reachable on the homeserver's public hostname.
