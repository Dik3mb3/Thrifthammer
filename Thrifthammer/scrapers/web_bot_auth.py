"""
Web Bot Auth: sign our scraper requests so a store can tell who is asking.

Shopify stores answer anonymous scripts with 403 or tight rate limits, but give
signed requests higher limits with no sign-up ("Identifying bots with Web Bot
Auth" in Shopify's Storefront API docs; Cloudflare's Web Bot Auth guide is the
reference it points to). Signing follows the IETF drafts that guide uses:

* draft-meunier-web-bot-auth-architecture: every request carries
  ``Signature-Agent`` (where our public key lives), ``Signature-Input`` and
  ``Signature`` (RFC 9421 HTTP Message Signatures over ``@authority`` and
  ``signature-agent``, tag ``web-bot-auth``).
* draft-meunier-http-message-signatures-directory: our public key is published
  at https://thrifthammer.com/.well-known/http-message-signatures-directory as
  a JSON Web Key Set, and that answer is itself signed (tag
  ``http-message-signatures-directory``) so nobody can pass our key off as theirs.

The key is an Ed25519 key. Its private part (a 32-byte seed, base64url) lives
only in the WEB_BOT_AUTH_KEY environment variable; without it nothing is signed
and the key page answers 404. The Ed25519 maths below is the RFC 8032 reference
algorithm in plain Python (the standard library has no Ed25519), checked against
the RFC 8032 test vectors in the tests. It is only used to sign a few requests a
run, so speed and timing side channels do not matter here.
"""

import base64
import hashlib
import json
import secrets
import time
from urllib.parse import urlsplit

from django.conf import settings

SIGNATURE_AGENT = 'https://thrifthammer.com'
DIRECTORY_PATH = '/.well-known/http-message-signatures-directory'
DIRECTORY_CONTENT_TYPE = 'application/http-message-signatures-directory+json'
REQUEST_TAG = 'web-bot-auth'
DIRECTORY_TAG = 'http-message-signatures-directory'
REQUEST_LIFETIME = 60     # seconds a request signature stays valid (Cloudflare: "a minute is often sufficient")
DIRECTORY_LIFETIME = 300  # seconds the key page's own signature stays valid
LABEL = 'sig1'

# ---------------------------------------------------------------------------
# Ed25519 (RFC 8032, section 5.1 and the reference code in section 6)
# ---------------------------------------------------------------------------

_P = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)


def _add(p1, p2):
    """Add two points in extended coordinates (X, Y, Z, T)."""
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = (y1 - x1) * (y2 - x2) % _P
    b = (y1 + x1) * (y2 + x2) % _P
    c = 2 * t1 * t2 * _D % _P
    d = 2 * z1 * z2 % _P
    e, f, g, h = b - a, d - c, d + c, b + a
    return e * f % _P, g * h % _P, f * g % _P, e * h % _P


def _multiply(scalar, point):
    """Scalar multiplication by double-and-add."""
    result = (0, 1, 1, 0)
    while scalar > 0:
        if scalar & 1:
            result = _add(result, point)
        point = _add(point, point)
        scalar >>= 1
    return result


def _recover_x(y, sign):
    """The x coordinate for y with the given low bit (None when there is none)."""
    if y >= _P:
        return None
    x2 = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P)
    if x2 % _P == 0:
        return None if sign else 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P:
        x = x * _SQRT_M1 % _P
    if (x * x - x2) % _P:
        return None
    return _P - x if (x & 1) != sign else x


_GY = 4 * pow(5, _P - 2, _P) % _P
_GX = _recover_x(_GY, 0)
_G = (_GX, _GY, 1, _GX * _GY % _P)


def _compress(point):
    """Encode a point as 32 bytes (y, with the low bit of x in the top bit)."""
    x, y, z, _ = point
    z_inv = pow(z, _P - 2, _P)
    x, y = x * z_inv % _P, y * z_inv % _P
    return (y | ((x & 1) << 255)).to_bytes(32, 'little')


def _decompress(data):
    """Decode 32 bytes into a point (ValueError when they are not one)."""
    if len(data) != 32:
        raise ValueError('an Ed25519 point is 32 bytes')
    y = int.from_bytes(data, 'little')
    sign, y = y >> 255, y & ((1 << 255) - 1)
    x = _recover_x(y, sign)
    if x is None:
        raise ValueError('not a point on the curve')
    return x, y, 1, x * y % _P


def _expand(seed):
    """The secret scalar and the nonce prefix derived from a 32-byte seed."""
    digest = hashlib.sha512(seed).digest()
    scalar = int.from_bytes(digest[:32], 'little')
    scalar &= (1 << 254) - 8
    scalar |= 1 << 254
    return scalar, digest[32:]


def public_key(seed):
    """The 32-byte public key for a 32-byte private seed."""
    scalar, _ = _expand(seed)
    return _compress(_multiply(scalar, _G))


def sign(seed, message):
    """The 64-byte Ed25519 signature of message (bytes)."""
    scalar, prefix = _expand(seed)
    public = _compress(_multiply(scalar, _G))
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), 'little') % _L
    r_bytes = _compress(_multiply(r, _G))
    k = int.from_bytes(hashlib.sha512(r_bytes + public + message).digest(), 'little') % _L
    return r_bytes + ((r + k * scalar) % _L).to_bytes(32, 'little')


def verify(public, message, signature):
    """True when signature is a valid Ed25519 signature of message by public."""
    if len(signature) != 64:
        return False
    try:
        a_point, r_point = _decompress(public), _decompress(signature[:32])
    except ValueError:
        return False
    s = int.from_bytes(signature[32:], 'little')
    if s >= _L:
        return False
    k = int.from_bytes(hashlib.sha512(signature[:32] + public + message).digest(), 'little') % _L
    left, right = _multiply(s, _G), _add(r_point, _multiply(k, a_point))
    return all((left[i] * right[2] - right[i] * left[2]) % _P == 0 for i in (0, 1))


# ---------------------------------------------------------------------------
# Keys: environment variable, JSON Web Key, thumbprint
# ---------------------------------------------------------------------------

def b64url(data):
    """base64url without padding (the JWK encoding)."""
    return base64.urlsafe_b64encode(data).decode('ascii').rstrip('=')


def seed_from_text(text):
    """Read a base64url 32-byte seed; ValueError when it is anything else."""
    text = (text or '').strip()
    try:
        seed = base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))
    except (ValueError, TypeError):
        raise ValueError('WEB_BOT_AUTH_KEY is not base64url') from None
    if len(seed) != 32:
        raise ValueError('WEB_BOT_AUTH_KEY must hold exactly 32 bytes')
    return seed


def public_jwk(seed):
    """Our public key as a JSON Web Key (no private part)."""
    return {'kty': 'OKP', 'crv': 'Ed25519', 'x': b64url(public_key(seed))}


def jwk_thumbprint(jwk):
    """RFC 7638 thumbprint (SHA-256, base64url) of an Ed25519 JWK: the keyid."""
    canonical = json.dumps({'crv': jwk['crv'], 'kty': jwk['kty'], 'x': jwk['x']},
                           separators=(',', ':'), sort_keys=True)
    return b64url(hashlib.sha256(canonical.encode('ascii')).digest())


# ---------------------------------------------------------------------------
# HTTP Message Signatures (RFC 9421)
# ---------------------------------------------------------------------------

def authority(url):
    """The @authority of a URL: lower-case host, with the port only when not the default."""
    parts = urlsplit(url)
    host = (parts.hostname or '').lower()
    default = {'https': 443, 'http': 80}.get(parts.scheme)
    return f'{host}:{parts.port}' if parts.port and parts.port != default else host


def signature_base(lines, params):
    """The text that gets signed: one '"name": value' line per component, then the params line."""
    return '\n'.join([f'{name}: {value}' for name, value in lines] + [f'"@signature-params": {params}'])


class Signer:
    """Signs requests (and the key page) with one Ed25519 key."""

    def __init__(self, seed, agent=SIGNATURE_AGENT):
        """Keep the seed and work out the public key, its JWK and keyid once."""
        self.seed = seed
        self.agent = agent
        self.jwk = public_jwk(seed)
        self.keyid = jwk_thumbprint(self.jwk)

    @classmethod
    def from_settings(cls):
        """A Signer for settings.WEB_BOT_AUTH_KEY, or None when it is not set."""
        text = getattr(settings, 'WEB_BOT_AUTH_KEY', '')
        return cls(seed_from_text(text)) if text else None

    def _params(self, components, tag, lifetime, now):
        """The signature parameters: created, keyid, alg, expires, nonce, tag."""
        created = int(now if now is not None else time.time())
        nonce = base64.b64encode(secrets.token_bytes(64)).decode('ascii')
        return (f'({" ".join(components)});created={created};keyid="{self.keyid}";alg="ed25519"'
                f';expires={created + lifetime};nonce="{nonce}";tag="{tag}"')

    def _headers(self, lines, components, tag, lifetime, now):
        """Signature-Input and Signature for the given component lines."""
        params = self._params(components, tag, lifetime, now)
        signature = sign(self.seed, signature_base(lines, params).encode('ascii'))
        return {'Signature-Input': f'{LABEL}={params}',
                'Signature': f'{LABEL}=:{base64.b64encode(signature).decode("ascii")}:'}

    def request_headers(self, url, now=None):
        """The three Web Bot Auth headers for one request to url."""
        agent = f'"{self.agent}"'
        lines = [('"@authority"', authority(url)), ('"signature-agent"', agent)]
        headers = self._headers(lines, ['"@authority"', '"signature-agent"'], REQUEST_TAG, REQUEST_LIFETIME, now)
        headers['Signature-Agent'] = agent
        return headers

    def directory_headers(self, host, now=None):
        """Signature headers for our key page, bound to the host it was requested on."""
        lines = [('"@authority";req', host.lower())]
        return self._headers(lines, ['"@authority";req'], DIRECTORY_TAG, DIRECTORY_LIFETIME, now)

    def directory_body(self):
        """The key page: a JSON Web Key Set with our public key only."""
        return json.dumps({'keys': [self.jwk]})
