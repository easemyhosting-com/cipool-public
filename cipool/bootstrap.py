"""Worker bootstrap: a script the owner runs on a new worker to create its dedicated login.

The controller's SSH key comes from CIPOOL_SSH_IDENTITY (the container image sets it). Only the public half
is read, and its comment is dropped so no host or user names travel into the script.
"""

import ipaddress
import os
import re
import subprocess
from importlib import resources

SYSTEMS = ("linux", "macos")
TAILNET_RANGES = "100.64.0.0/10,fd7a:115c:a1e0::/48"  # hygiene: allow (Tailscale's published address ranges)
PUBKEY_RE = re.compile(
    r"(ssh-ed25519|ecdsa-sha2-nistp(?:256|384|521)|ssh-rsa) [A-Za-z0-9+/]+={0,3}"
)


def controller_key_path(env=os.environ):
    return env.get("CIPOOL_SSH_IDENTITY") or None


def controller_public_key(env=os.environ, run=subprocess.run):
    """Return 'TYPE BASE64' for the controller key, or None if it is unset or unreadable."""
    path = controller_key_path(env)
    if not path:
        return None
    text = None
    try:
        with open(path + ".pub", encoding="ascii") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError):
        try:
            r = run(
                ["ssh-keygen", "-y", "-f", path],
                capture_output=True,
                text=True,
                timeout=10,
            )
            text = r.stdout if r.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            text = None
    m = PUBKEY_RE.match((text or "").strip())
    return m.group(0) if m else None


def allow_from(value):
    """Normalize a comma-separated CIDR list for authorized_keys from=. '' or 'any' means unrestricted."""
    value = (value or "").strip()
    if value.casefold() in ("", "any"):
        return ""
    nets = []
    for part in value.split(","):
        try:
            nets.append(str(ipaddress.ip_network(part.strip(), strict=False)))
        except ValueError:
            raise ValueError(f"not an IP network: {part.strip()!r}") from None
    return ",".join(nets)


def render(system, public_key, source=""):
    if system not in SYSTEMS:
        raise ValueError(f"system must be one of {', '.join(SYSTEMS)}")
    if not public_key or not PUBKEY_RE.fullmatch(public_key):
        raise ValueError(
            "no controller SSH key: set CIPOOL_SSH_IDENTITY to the controller's private key path"
        )
    template = (
        resources.files("cipool") / "worker_bootstrap" / f"{system}.sh"
    ).read_text("utf-8")
    return template.replace("__CIPOOL_PUBKEY__", public_key).replace(
        "__CIPOOL_ALLOW_FROM__", allow_from(source)
    )


def default_source(on_tailnet):
    """Limit the key to tailnet addresses when the controller reaches workers over Tailscale."""
    return TAILNET_RANGES if on_tailnet else ""
