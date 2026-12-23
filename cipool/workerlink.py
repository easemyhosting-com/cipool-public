"""The signed protocol between the controller and an outbound worker (docs/OUTBOUND_WORKERS.md).

Both sides import this file: the controller from the package, the worker from its image. It holds no state and does no
network I/O. Every request is signed by the worker and every reply by the controller, so there is no token to steal,
and a proxy that ends TLS can neither forge a message nor read a job's runner configuration.
"""
import base64, hashlib, hmac, json, re, secrets
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

PREFIX = "/worker/v1/"
MAX_BODY = 8192
CLOCK_SKEW_S = 60
POLL_S = 25
BUSY_POLL_S = 5
# A worker that has not reached the controller for this long ends its own job. The controller counts the job as over
# only after the longer time, so a job is never written off while it may still be running.
WORKER_GIVE_UP_S = 600
CONTROLLER_GIVE_UP_S = 900
# A job still running when its session ends gets this much longer. Both sides then end it.
FINISH_S = 3600
# No 0/O, 1/I/L, or vowels, so a code cannot be misread or spell a word.
CODE_ALPHABET = "23456789BCDFGHJKMNPQRSTVWXZ"
CODE_LENGTH = 8
WORDS = ("amber anchor apple arrow autumn badge basket beacon birch blanket bridge bronze butter cabin candle canyon "
         "carpet castle cedar cherry circle cobalt copper coral cotton cradle crystal dragon eagle ember falcon feather "
         "forest garden ginger granite hammer harbor hazel honey island ivory jacket jungle kettle ladder lantern lemon "
         "marble meadow mirror needle ocean orange pepper planet quartz ribbon saddle silver temple tunnel velvet walnut"
         ).split()
ID = re.compile(r"[A-Za-z0-9_-]{16,64}")


class Refused(Exception):
    """A message that did not verify. Carries no detail for the other side."""


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64(text, length=None):
    if not isinstance(text, str) or len(text) > 4 * MAX_BODY or not re.fullmatch(r"[A-Za-z0-9_-]*", text):
        raise Refused
    try:
        data = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except ValueError:
        raise Refused from None
    if (length is not None and len(data) != length) or b64(data) != text:
        raise Refused
    return data


def _raw(key):
    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


class SigningKey:
    def __init__(self, seed=None):
        self.seed = seed or secrets.token_bytes(32)
        self._key = Ed25519PrivateKey.from_private_bytes(self.seed)
        self.public = b64(_raw(self._key))

    def sign(self, *parts):
        return b64(self._key.sign(_message(parts)))


def _message(parts):
    # JSON of a list is unambiguous: no choice of field values makes two different messages the same bytes.
    return json.dumps(["cipool-worker-v1", *parts], separators=(",", ":")).encode()


def check(public, signature, *parts):
    try:
        Ed25519PublicKey.from_public_bytes(unb64(public, 32)).verify(unb64(signature, 64), _message(parts))
    except (InvalidSignature, ValueError):
        raise Refused from None


def digest(body):
    return hashlib.sha256(body).hexdigest()


def sign_request(key, op, body, now):
    """Headers for one request. `body` is the exact bytes sent."""
    stamp, nonce = str(int(now)), secrets.token_urlsafe(18)
    return {"Cipool-Time": stamp, "Cipool-Nonce": nonce,
            "Cipool-Signature": key.sign("request", op, stamp, nonce, digest(body))}


def check_request(public, op, headers, body):
    check(public, headers.get("Cipool-Signature"), "request", op, headers.get("Cipool-Time"),
          headers.get("Cipool-Nonce"), digest(body))


def sign_reply(key, op, nonce, body):
    return key.sign("reply", op, nonce, digest(body))


def check_reply(public, op, nonce, body, signature):
    """The nonce ties the reply to this request, so an old reply cannot be played back."""
    check(public, signature, "reply", op, nonce, digest(body))


# --- first setup ----------------------------------------------------------------------------------------------------
def invitation(url, invite, secret, controller_key):
    """The one-time link. Its secret part follows '#', which browsers and HTTP clients never send to a server."""
    return f"{url}/worker/connect#1.{invite}.{b64(secret)}.{controller_key}"


def read_invitation(link, url):
    """(invite, secret, controller key) of a link for exactly the controller at `url`."""
    base, _, fragment = (link or "").strip().partition("#")
    parts = fragment.split(".")
    if base != f"{url}/worker/connect" or len(parts) != 4 or parts[0] != "1" or not ID.fullmatch(parts[1]):
        raise Refused
    unb64(parts[3], 32)
    return parts[1], unb64(parts[2], 32), parts[3]


def join_proof(secret, *keys):
    """Shows that the worker holds the link's secret without sending it, and ties it to the worker's own keys."""
    return b64(hmac.digest(secret, _message(["join", *keys]), "sha256"))


def controller_url(value):
    """A controller address: an https origin with nothing after the host."""
    parsed = urlsplit(value if isinstance(value, str) else "")
    try:
        valid = (parsed.scheme == "https" and parsed.hostname and parsed.username is None and parsed.password is None
                 and (parsed.port or 443) and value == f"https://{parsed.netloc}")
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("the controller address must look like https://cipool.example.com")
    return value


def check_words(controller_key, worker_key, session_key, request):
    """Four words both sides work out from the keys they really see. They differ if anyone replaced a key."""
    data = hashlib.sha256(_message(["words", controller_key, worker_key, session_key, request])).digest()
    return " ".join(WORDS[byte % len(WORDS)] for byte in data[:4])


def new_code():
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def show_code(code):
    return f"{code[:4]}-{code[4:]}"


def read_code(text):
    code = re.sub(r"[\s-]", "", text if isinstance(text, str) else "").upper()
    if len(code) != CODE_LENGTH or set(code) - set(CODE_ALPHABET):
        raise Refused
    return code


# --- the runner configuration ---------------------------------------------------------------------------------------
class BoxKey:
    """A worker's key for one session. It lives in memory only, so an old recorded message stays unreadable."""

    def __init__(self):
        self._key = X25519PrivateKey.generate()
        self.public = b64(_raw(self._key))

    def open(self, sealed, *context):
        data = unb64(sealed)
        if len(data) < 48:
            raise Refused
        try:
            shared = self._key.exchange(X25519PublicKey.from_public_bytes(data[:32]))
            return ChaCha20Poly1305(_box(shared, data[:32], self.public, context)).decrypt(b"\0" * 12, data[32:], None)
        except (InvalidTag, ValueError):
            raise Refused from None


def _box(shared, sender, receiver, context):
    return HKDF(hashes.SHA256(), 32, None, _message(["box", b64(sender), receiver, *context])).derive(shared)


def seal(receiver, data, *context):
    """Encrypt `data` so only the holder of `receiver` reads it. The fixed nonce is safe: every call makes a new key."""
    key = X25519PrivateKey.generate()
    sender = _raw(key)
    try:
        shared = key.exchange(X25519PublicKey.from_public_bytes(unb64(receiver, 32)))
    except ValueError:  # a key chosen to make the shared secret predictable
        raise Refused from None
    return b64(sender + ChaCha20Poly1305(_box(shared, sender, receiver, context)).encrypt(b"\0" * 12, data, None))
