from odoo.tests import BaseCase, tagged

from odoo.addons.cron_wake.tools import signing

SECRET = 'test-secret'
BODY = b'{"db": "test"}'
NOW = 1_800_000_000
WAKE = signing.WAKE


@tagged('post_install', '-at_install')
class TestSigning(BaseCase):

    def test_round_trip(self):
        sig = signing.sign(SECRET, WAKE, NOW, BODY)
        self.assertRegex(sig, r'^[0-9a-f]{64}$')
        self.assertTrue(signing.verify(SECRET, WAKE, str(NOW), BODY, sig, 300, now=NOW))
        headers = signing.headers(SECRET, WAKE, BODY, ts=NOW)
        self.assertTrue(signing.verify(
            SECRET, WAKE, headers[signing.TIMESTAMP_HEADER], BODY,
            headers[signing.SIGNATURE_HEADER], 300, now=NOW,
        ))

    def test_known_vector(self):
        # pins the message format "<purpose>.<ts>.<body>" shared with the
        # scheduler: HMAC-SHA256(key=b'k', msg=b'wake.1.x')
        expected = '4869f002fbad334e2783e7178faf5adfb7bf8bf2bddfc895f373de3ce04d3f38'
        self.assertEqual(signing.sign('k', 'wake', 1, b'x'), expected)
        self.assertEqual(signing.sign('k', 'wake', '1', b'x'), expected)

    def test_purpose(self):
        """ A message signed for one purpose is not valid for another. """
        for purpose, other in ((signing.PUSH, signing.WAKE), (signing.ANSWER, signing.WAKE), (signing.WAKE, signing.ANSWER)):
            with self.subTest(purpose=purpose, other=other):
                sig = signing.sign(SECRET, purpose, NOW, BODY)
                self.assertTrue(signing.verify(SECRET, purpose, NOW, BODY, sig, 300, now=NOW))
                self.assertFalse(signing.verify(SECRET, other, NOW, BODY, sig, 300, now=NOW))

    def test_tampered(self):
        sig = signing.sign(SECRET, WAKE, NOW, BODY)
        self.assertFalse(signing.verify(SECRET, WAKE, NOW, BODY + b' ', sig, 300, now=NOW))
        self.assertFalse(signing.verify('other-secret', WAKE, NOW, BODY, sig, 300, now=NOW))
        self.assertFalse(signing.verify(SECRET, WAKE, NOW + 1, BODY, sig, 300, now=NOW))
        self.assertFalse(signing.verify(SECRET, WAKE, NOW, BODY, sig.upper(), 300, now=NOW))

    def test_timestamp_window(self):
        def check(ts):
            return signing.verify(SECRET, WAKE, ts, BODY, signing.sign(SECRET, WAKE, ts, BODY), 300, now=NOW)

        self.assertFalse(check(NOW - 301), "stale")
        self.assertFalse(check(NOW + 301), "from the future")
        self.assertTrue(check(NOW - 300))
        self.assertTrue(check(NOW + 300))

    def test_bad_timestamp(self):
        for ts in ('', None, 'abc', '1.5', '-5', ' 1800000000', '1e9', '١٢٣'):
            with self.subTest(ts=ts):
                sig = signing.sign(SECRET, WAKE, ts, BODY)
                self.assertFalse(signing.verify(SECRET, WAKE, ts, BODY, sig, 300, now=NOW))

    def test_missing_secret_or_signature(self):
        sig = signing.sign(SECRET, WAKE, NOW, BODY)
        self.assertFalse(signing.verify('', WAKE, NOW, BODY, sig, 300, now=NOW))
        self.assertFalse(signing.verify(SECRET, WAKE, NOW, BODY, '', 300, now=NOW))
        self.assertFalse(signing.verify(SECRET, WAKE, NOW, BODY, 'é' * 64, 300, now=NOW))
