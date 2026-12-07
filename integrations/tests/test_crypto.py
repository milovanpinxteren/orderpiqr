"""Credential encryption, and the one failure it must not keep quiet.

The key is derived from SECRET_KEY, so rotating that key leaves every stored
platform credential unreadable. decrypt() deliberately returns '' rather than
raising — one unreadable credential should not take the worker down — but ''
is indistinguishable from "no credential set" at every call site, so the
rotation would otherwise be completely silent: Shopify re-authenticates by
itself at the next embedded-app load, while WooCommerce connections simply
stop working.
"""
from django.test import TestCase, override_settings

from integrations.crypto import decrypt, encrypt


class CredentialEncryptionTests(TestCase):
    def test_a_value_survives_a_round_trip(self):
        self.assertEqual(decrypt(encrypt('ck_live_secret')), 'ck_live_secret')

    def test_empty_values_pass_through(self):
        self.assertEqual(encrypt(''), '')
        self.assertEqual(decrypt(''), '')

    def test_rotating_the_secret_key_makes_a_credential_unreadable(self):
        stored = encrypt('ck_live_secret')

        with override_settings(SECRET_KEY='a-completely-different-key'):
            self.assertEqual(decrypt(stored), '')

    def test_an_unreadable_credential_is_logged_not_swallowed(self):
        """The only signal anybody gets that a rotation broke every
        WooCommerce connection."""
        stored = encrypt('ck_live_secret')

        with override_settings(SECRET_KEY='a-completely-different-key'):
            with self.assertLogs('integrations.crypto', level='WARNING') as logs:
                decrypt(stored)

        self.assertIn('SECRET_KEY', logs.output[0])
        # Whatever we say about it, the ciphertext itself stays out of the log.
        self.assertNotIn(stored, logs.output[0])
