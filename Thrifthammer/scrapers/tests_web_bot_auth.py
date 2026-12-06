"""
Tests for Web Bot Auth signing (scrapers/web_bot_auth.py) and our public key page.

The Ed25519 code is checked against the RFC 8032 test vectors, and the key
handling against the RFC 9421 test key, whose public key and keyid are the
ones Cloudflare's Web Bot Auth guide publishes.
"""

import base64
import json
import re

from django.test import SimpleTestCase, TestCase, override_settings

from scrapers import web_bot_auth as wba
from scrapers.retailers import gundam_feed

_TEST_STORAGES = {
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
}

# RFC 8032 section 7.1, TEST 1 and TEST 2: (seed, public key, message, signature).
RFC8032_VECTORS = (
    ('9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60',
     'd75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a', '',
     'e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b'),
    ('4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb',
     '3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c', '72',
     '92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00'),
)
# RFC 9421 appendix B.1.4 test-key-ed25519 (a public test key, never ours).
TEST_SEED_TEXT = 'n4Ni-HpISpVObnQMW0wOhCKROaIKqKtW_2ZYb2p9KcU'
TEST_X = 'JrQLj5P_89iXES9-vFgrIy29clF9CC_oPPsw3c5D0bs'
TEST_KEYID = 'poqkLGiymh_W0uP6PZFw-dvez3QJT5SolqXBCW38r0U'


def signed_base(headers, lines):
    """Rebuild the signed text from Signature-Input and return (base bytes, signature bytes)."""
    params = headers['Signature-Input'].split('=', 1)[1]
    signature = base64.b64decode(re.fullmatch(r'sig1=:(.+):', headers['Signature']).group(1))
    return wba.signature_base(lines, params).encode('ascii'), signature


class Ed25519Tests(SimpleTestCase):
    """The plain-Python Ed25519 matches RFC 8032 exactly."""

    def test_rfc8032_vectors(self):
        """Same public keys and signatures as the RFC; a changed message fails."""
        for seed, public, message, signature in RFC8032_VECTORS:
            seed, message = bytes.fromhex(seed), bytes.fromhex(message)
            self.assertEqual(wba.public_key(seed).hex(), public)
            self.assertEqual(wba.sign(seed, message).hex(), signature)
            self.assertTrue(wba.verify(bytes.fromhex(public), message, bytes.fromhex(signature)))
            self.assertFalse(wba.verify(bytes.fromhex(public), message + b'x', bytes.fromhex(signature)))

    def test_rfc9421_test_key_gives_the_published_key_and_keyid(self):
        """The JWK x and RFC 7638 thumbprint match Cloudflare's published example."""
        jwk = wba.public_jwk(wba.seed_from_text(TEST_SEED_TEXT))
        self.assertEqual(jwk, {'kty': 'OKP', 'crv': 'Ed25519', 'x': TEST_X})
        self.assertEqual(wba.jwk_thumbprint(jwk), TEST_KEYID)

    def test_a_bad_key_is_refused(self):
        """Anything but 32 base64url bytes raises ValueError."""
        for text in ('', 'abc', base64.urlsafe_b64encode(b'x' * 31).decode(), '!!!not base64!!!'):
            with self.assertRaises(ValueError):
                wba.seed_from_text(text)


class SignerTests(SimpleTestCase):
    """Request and key page headers follow the Web Bot Auth drafts and verify."""

    def setUp(self):
        """A signer with the public RFC test key."""
        self.signer = wba.Signer(wba.seed_from_text(TEST_SEED_TEXT))
        self.public = wba.public_key(self.signer.seed)

    def test_request_headers(self):
        """Signature-Agent is a quoted https origin, covered by the signature with @authority."""
        headers = self.signer.request_headers('https://galactictoys.com/collections/x/products.json?page=1', now=1000)
        self.assertEqual(headers['Signature-Agent'], '"https://thrifthammer.com"')
        params = headers['Signature-Input']
        self.assertTrue(params.startswith('sig1=("@authority" "signature-agent");created=1000;'))
        for part in (f'keyid="{TEST_KEYID}"', 'alg="ed25519"', 'expires=1060', 'tag="web-bot-auth"'):
            self.assertIn(part, params)
        base, signature = signed_base(headers, [('"@authority"', 'galactictoys.com'),
                                                ('"signature-agent"', '"https://thrifthammer.com"')])
        self.assertTrue(wba.verify(self.public, base, signature))

    def test_each_request_gets_a_fresh_nonce(self):
        """Two signatures for the same address differ (new nonce each time)."""
        first = self.signer.request_headers('https://galactictoys.com/robots.txt', now=1000)
        second = self.signer.request_headers('https://galactictoys.com/robots.txt', now=1000)
        self.assertNotEqual(first['Signature'], second['Signature'])

    def test_authority(self):
        """Lower-case host; the port only when it is not the default one."""
        self.assertEqual(wba.authority('https://GalacticToys.com/a?b=1'), 'galactictoys.com')
        self.assertEqual(wba.authority('https://example.test:443/'), 'example.test')
        self.assertEqual(wba.authority('http://localhost:8000/'), 'localhost:8000')


@override_settings(STORAGES=_TEST_STORAGES)
class BotInfoPageTests(TestCase):
    """/bot/ tells store owners what our price bot is and how to stop it."""

    def test_the_page_matches_what_the_bot_sends_and_obeys(self):
        """The User-Agent and robots.txt name on the page are the ones the scraper really uses."""
        response = self.client.get('/bot/')
        self.assertContains(response, gundam_feed.USER_AGENT)
        self.assertContains(response, f'User-agent: {gundam_feed.ROBOTS_AGENT}')
        self.assertContains(response, 'Thrifthammer.com@gmail.com')
        text = ' '.join(response.content.decode().split())  # line breaks in the page do not matter
        self.assertIn(f'at least {int(gundam_feed.DELAY_RANGE[0])} seconds', text)

    def test_the_page_stays_out_of_search(self):
        """It is public but noindex, and is not listed in the sitemap."""
        self.assertContains(self.client.get('/bot/'), '<meta name="robots" content="noindex, nofollow">')
        self.assertNotContains(self.client.get('/sitemap.xml'), '/bot/')


@override_settings(STORAGES=_TEST_STORAGES)
class KeyDirectoryViewTests(TestCase):
    """/.well-known/http-message-signatures-directory publishes our public key only."""

    url = '/.well-known/http-message-signatures-directory'

    @override_settings(WEB_BOT_AUTH_KEY='')
    def test_no_key_means_no_page(self):
        """Without WEB_BOT_AUTH_KEY the page does not exist."""
        self.assertEqual(self.client.get(self.url).status_code, 404)

    @override_settings(WEB_BOT_AUTH_KEY=TEST_SEED_TEXT)
    def test_signed_public_key_set(self):
        """The JWKS holds the public key only, and the answer is signed for this host."""
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], wba.DIRECTORY_CONTENT_TYPE)
        self.assertEqual(json.loads(response.content), {'keys': [{'kty': 'OKP', 'crv': 'Ed25519', 'x': TEST_X}]})
        self.assertNotIn(TEST_SEED_TEXT, response.content.decode())
        self.assertIn('tag="http-message-signatures-directory"', response['Signature-Input'])
        self.assertTrue(response['Signature-Input'].startswith('sig1=("@authority";req);'))
        base, signature = signed_base(response, [('"@authority";req', 'testserver')])
        self.assertTrue(wba.verify(wba.public_key(wba.seed_from_text(TEST_SEED_TEXT)), base, signature))

    @override_settings(WEB_BOT_AUTH_KEY='not-a-valid-key')
    def test_a_malformed_key_is_a_404_not_an_error(self):
        """A mistyped key hides the page (and is logged) instead of failing with a server error."""
        with self.assertLogs('scrapers.views', level='ERROR'):
            self.assertEqual(self.client.get(self.url).status_code, 404)

    @override_settings(WEB_BOT_AUTH_KEY=TEST_SEED_TEXT)
    def test_get_and_head_only(self):
        """HEAD works like GET; POST is refused."""
        self.assertEqual(self.client.head(self.url).status_code, 200)
        self.assertEqual(self.client.post(self.url).status_code, 405)
