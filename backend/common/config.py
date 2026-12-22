import json
from os import environ as os_environ, path as os_path

mock_enabled = os_environ.get("MOCK", "false").lower() == "true"

# Second, deliberate opt-in for the *insecure* mock authentication scheme
# (issue #162).
#
# The mock scheme authenticates development identities without talking to
# Entra, so it is an authentication bypass by design. `MOCK=true` alone must
# therefore never be enough to install it: the dev deployment is reachable
# from the public internet, and one stray `MOCK=true` application setting
# would otherwise turn that host into an open API.
#
# `ALLOW_INSECURE_MOCK_AUTH=true` means "I know this accepts mock
# identities". It is only ever set for a backend running on a developer's
# own machine - and even then the mock scheme only serves loopback clients.
allow_insecure_mock_auth = (
    os_environ.get("ALLOW_INSECURE_MOCK_AUTH", "false").lower() == "true"
)

# The mock mode as a whole - the fake Entra config, the in-memory database,
# the mock telemetry exporter and the mock auth scheme - is a local
# development convenience. It only switches on when the developer opted in
# explicitly with `ALLOW_INSECURE_MOCK_AUTH=true`.
#
# That makes `MOCK=true` on its own a no-op on a reachable deployment: the
# app keeps its real config, its real database and - above all - the real
# Entra authentication, instead of half-switching into a mode whose auth
# scheme trusts anything (issue #162).
mock_mode_active = mock_enabled and allow_insecure_mock_auth

if mock_enabled and not allow_insecure_mock_auth:
    print(
        "MOCK=true but ALLOW_INSECURE_MOCK_AUTH is not set - the mock mode stays OFF "
        "(the app keeps its real configuration, database and authentication)"
    )

# Choose the appropriate config file based on mock setting
config_path = "mock/terraform.mock.config.json" if mock_mode_active else "terraform.config.json"
print(f"Loading configuration from: {config_path}")
tfconfig = None
try:
    with open(config_path, "r") as config_file:
        tfconfig = json.load(config_file)
except FileNotFoundError:
    # Fallback to checking if file exists relative to the script location
    script_dir = os_path.dirname(os_path.abspath(__file__))
    alt_config_path = os_path.join(script_dir, "..", config_path)
    with open(alt_config_path, "r") as config_file:
        tfconfig = json.load(config_file)

origins = ["http://localhost:5173", "http://localhost:5173/__cypress/", "http://localhost:8000"] if tfconfig["env"]["value"] == "dev" else []