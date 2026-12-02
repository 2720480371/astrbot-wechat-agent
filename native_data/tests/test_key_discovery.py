import os
import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from key_discovery import unmask_keyspec


class KeyspecTests(unittest.TestCase):
    def test_recovers_only_well_formed_keyspec_with_current_salt(self):
        salt, key, pad = os.urandom(16), os.urandom(32), os.urandom(32)
        plain = b"x'" + key.hex().encode() + salt.hex().encode() + b"'"
        masked = bytes(value ^ pad[index % 32] for index, value in enumerate(plain))
        self.assertEqual(unmask_keyspec(masked, salt), key)
        with self.assertRaises(ValueError):
            unmask_keyspec(masked, os.urandom(16))
        damaged = bytearray(masked)
        damaged[0] ^= 1
        with self.assertRaises(ValueError):
            unmask_keyspec(damaged, salt)
