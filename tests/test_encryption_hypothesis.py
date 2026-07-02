# FROZEN
"""Property-based tests for the envelope AEAD primitive (council E026).

Z3 is the WRONG tool for AEAD (documented methodological choice in the spec):
property tests + KAT are the right instruments. These properties exercise:
  * round-trip over arbitrary st.binary()
  * round-trip over arbitrary JSON-able values (the vault/appconfig path)
  * randomization (same plaintext twice -> different ciphertext, both decrypt equal)
  * tamper at a random byte index always raises DecryptionError
"""
from __future__ import annotations

import json

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from pyInfra.crypto import (
    MAGIC,
    StaticKeyProvider,
    decrypt,
    encrypt,
    is_encrypted,
)
from pyInfra.errors import DecryptionError

K1 = bytes(range(32))
K2 = bytes((b ^ 0xAA) for b in range(32))
PROVIDER = StaticKeyProvider({"k1": K1, "k2": K2}, "k1")

# JSON-able values (the form vault/appconfig serialize before encrypting).
json_values = st.recursive(
    st.none()
    | st.booleans()
    | st.integers(min_value=-(10**12), max_value=10**12)
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(),
    lambda children: st.lists(children, max_size=5)
    | st.dictionaries(st.text(max_size=8), children, max_size=5),
    max_leaves=20,
)


@settings(max_examples=600)
@given(st.binary(max_size=2048))
def test_roundtrip_binary(pt):
    blob = encrypt(pt, PROVIDER)
    assert is_encrypted(blob)
    assert decrypt(blob, PROVIDER) == pt


@settings(max_examples=400)
@given(json_values)
def test_roundtrip_json_values(value):
    payload = json.dumps(value).encode("utf-8")
    blob = encrypt(payload, PROVIDER)
    restored = json.loads(decrypt(blob, PROVIDER).decode("utf-8"))
    assert restored == value


@settings(max_examples=400)
@given(st.binary(max_size=512))
def test_randomized_ciphertext_distinct_but_equal_plaintext(pt):
    a = encrypt(pt, PROVIDER)
    b = encrypt(pt, PROVIDER)
    # Fresh random nonce => different blobs (nonce differs => ciphertext differs).
    assert a != b
    assert decrypt(a, PROVIDER) == decrypt(b, PROVIDER) == pt


@settings(max_examples=600)
@given(st.binary(min_size=1, max_size=512), st.integers(min_value=0), st.integers(min_value=1, max_value=255))
def test_tamper_random_index_raises(pt, idx, flip):
    blob = bytearray(encrypt(pt, PROVIDER))
    i = idx % len(blob)
    blob[i] ^= flip
    # Any single-bit/byte change anywhere in the envelope must fail to decrypt,
    # whether it corrupts the header, nonce, ciphertext, or tag.
    with pytest.raises(DecryptionError):
        decrypt(bytes(blob), PROVIDER)


@settings(max_examples=200)
@given(st.binary(max_size=64))
def test_non_envelope_never_decrypts(data):
    # Anything not starting with the magic must be rejected as not-an-envelope.
    if data[:4] == MAGIC:
        return
    with pytest.raises(DecryptionError):
        decrypt(data, PROVIDER)
