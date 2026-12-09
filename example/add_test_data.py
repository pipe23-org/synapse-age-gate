"""Create test accounts and a gated room on the compose stack's homeserver.

    docker compose exec -T homeserver python - < add_test_data.py

Creates room-owner, testuser1 and testuser2 with the password "password", and the room
"Age Gated Room" (#age-gated), gated with age_over_18, with the bouncer in it.
"""

import hashlib
import hmac
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import yaml

HOMESERVER = "http://localhost:8008"
CLIENT = "/_matrix/client/v3"
PASSWORD = "password"
ACCOUNTS = ["room-owner", "testuser1", "testuser2"]


def read_yaml(path):
    """Return the parsed YAML file at path."""
    with open(path) as file:
        return yaml.safe_load(file)


SERVER_NAME = read_yaml("/data/homeserver.yaml")["server_name"]
REGISTRATION_SECRET = read_yaml("/config/shared.yaml")["registration_shared_secret"]
BOUNCER = read_yaml("/config/gate.yaml")["modules"][0]["config"]["bouncer_user_id"]


def call(method, path, token=None, body=None):
    """Return the status and JSON body of a request to the homeserver."""
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(HOMESERVER + path, method=method, data=data)
    request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(request) as reply:
            return reply.status, json.loads(reply.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def register(name):
    """Register an account with the registration shared secret and return its access token."""
    nonce = call("GET", "/_synapse/admin/v1/register")[1]["nonce"]
    fields = [nonce.encode(), name.encode(), PASSWORD.encode(), b"notadmin"]
    mac = hmac.new(REGISTRATION_SECRET.encode(), b"\x00".join(fields), hashlib.sha1)
    body = {"nonce": nonce, "username": name, "password": PASSWORD, "admin": False}
    code, reply = call("POST", "/_synapse/admin/v1/register", body=body | {"mac": mac.hexdigest()})
    if code != 200:
        sys.exit(f"registering {name} failed: {code} {reply}")
    print(f"{reply['user_id']}  password: {PASSWORD}")
    return reply["access_token"]


def wait_for(description, done):
    """Exit unless done() returns true within 30 seconds."""
    for _ in range(30):
        if done():
            return
        time.sleep(1)
    sys.exit(f"timed out after 30 seconds waiting for: {description}")


def create_gated_room(token):
    """Create the room, invite the bouncer, and gate the room with age_over_18."""
    profile = f"{CLIENT}/profile/{urllib.parse.quote(BOUNCER)}"
    wait_for(f"{BOUNCER} registered", lambda: call("GET", profile, token)[0] == 200)
    body = {"preset": "private_chat", "name": "Age Gated Room", "room_alias_name": "age-gated"}
    room = call("POST", f"{CLIENT}/createRoom", token, body)[1]["room_id"]
    path = f"{CLIENT}/rooms/{urllib.parse.quote(room)}"
    steps = [call("POST", f"{path}/invite", token, {"user_id": BOUNCER})[0]]
    member = f"{path}/state/m.room.member/{urllib.parse.quote(BOUNCER)}"
    wait_for(
        f"{BOUNCER} joined {room}",
        lambda: call("GET", member, token)[1].get("membership") == "join",
    )
    levels = call("GET", f"{path}/state/m.room.power_levels/", token)[1]
    levels["invite"] = 50
    levels.setdefault("users", {})[BOUNCER] = 50
    steps.append(call("PUT", f"{path}/state/m.room.power_levels/", token, levels)[0])
    rule = {"join_rule": "knock"}
    steps.append(call("PUT", f"{path}/state/m.room.join_rules/", token, rule)[0])
    gate = {"checks": ["age_over_18"]}
    steps.append(call("PUT", f"{path}/state/org.pipe23.age_gate/", token, gate)[0])
    if steps != [200, 200, 200, 200]:
        sys.exit(f"gating {room} failed: {steps}")
    print(f"#age-gated:{SERVER_NAME}  gated with age_over_18, created by {ACCOUNTS[0]}")


tokens = [register(name) for name in ACCOUNTS]
create_gated_room(tokens[0])
