# FROZEN
"""Encryption-at-rest unit tests (spec docs/specs/encryption.md, council E026).

Covers the full matrix from the spec's rigor item 1:
  * envelope round-trip + format-bytes layout
  * TAMPER detection at several byte positions (including the tag region)
  * wrong key / unknown key_id -> error
  * key rotation (k1 -> add k2 current -> old still decrypts -> new uses k2 ->
    vault.rotate() moves all to k2)
  * vault put/get/require/has/delete/list (list never leaks values) + STRICT
    durable reopen
  * appconfig secret is a crypto envelope at rest while get() returns plaintext
  * legacy plaintext secret migration
  * HARD-FAIL when encryption configured but crypto unavailable
  * ZERO-DEP default (no encryption -> behavior unchanged)
  * Known-Answer Test pinning key+nonce+plaintext -> ciphertext
"""
from __future__ import annotations

import pytest

import pyInfra
from pyInfra import Infra
from pyInfra import crypto
from pyInfra.crypto import (
    MAGIC,
    NONCE_LEN,
    EncryptionConfig,
    EnvKeyProvider,
    StaticKeyProvider,
    crypto_available,
    decrypt,
    encrypt,
    is_encrypted,
)
from pyInfra.errors import (
    CryptoUnavailableError,
    DecryptionError,
    InfraError,
    PyInfraError,
)

K1 = bytes(range(32))
K2 = bytes((b ^ 0xFF) for b in range(32))


def static(*, current="k1"):
    return StaticKeyProvider({"k1": K1, "k2": K2}, current)


# ---------------------------------------------------------------------------
# Error hierarchy
# ---------------------------------------------------------------------------
def test_errors_are_pyinfra_subclasses():
    assert issubclass(CryptoUnavailableError, PyInfraError)
    assert issubclass(DecryptionError, PyInfraError)


# ---------------------------------------------------------------------------
# Round-trip + format
# ---------------------------------------------------------------------------
def test_roundtrip_bytes():
    prov = static()
    for pt in (b"", b"x", b"hello world", b"\x00\xff" * 100):
        blob = encrypt(pt, prov)
        assert decrypt(blob, prov) == pt


def test_envelope_format_layout():
    prov = static()
    blob = encrypt(b"payload", prov)
    assert blob[:4] == MAGIC == b"PIE1"
    key_id_len = blob[4]
    assert key_id_len == 2  # "k1"
    key_id = blob[5:5 + key_id_len].decode("ascii")
    assert key_id == "k1"
    nonce = blob[5 + key_id_len:5 + key_id_len + NONCE_LEN]
    assert len(nonce) == NONCE_LEN == 12
    # remainder is ciphertext+tag (GCM tag is 16 bytes, plus 7-byte plaintext)
    ct = blob[5 + key_id_len + NONCE_LEN:]
    assert len(ct) == len(b"payload") + 16


def test_is_encrypted():
    prov = static()
    assert is_encrypted(encrypt(b"x", prov)) is True
    assert is_encrypted(b"plaintext") is False
    assert is_encrypted(b"") is False
    assert is_encrypted(b"PIE0xxx") is False


def test_randomized_same_plaintext_different_ciphertext():
    prov = static()
    a = encrypt(b"same", prov)
    b = encrypt(b"same", prov)
    assert a != b  # fresh random nonce each time
    assert decrypt(a, prov) == decrypt(b, prov) == b"same"


# ---------------------------------------------------------------------------
# Tamper detection
# ---------------------------------------------------------------------------
def test_tamper_every_position_raises():
    prov = static()
    blob = encrypt(b"sensitive-data", prov)
    for i in range(len(blob)):
        mutated = bytearray(blob)
        mutated[i] ^= 0x01
        if bytes(mutated[:4]) != MAGIC:
            # corrupting the magic should also fail (bad format)
            with pytest.raises(DecryptionError):
                decrypt(bytes(mutated), prov)
            continue
        with pytest.raises(DecryptionError):
            decrypt(bytes(mutated), prov)


def test_tamper_tag_region_raises():
    prov = static()
    blob = encrypt(b"hello", prov)
    mutated = bytearray(blob)
    mutated[-1] ^= 0x80  # last byte is inside the GCM tag
    with pytest.raises(DecryptionError):
        decrypt(bytes(mutated), prov)


def test_truncated_blob_raises():
    prov = static()
    blob = encrypt(b"hello", prov)
    with pytest.raises(DecryptionError):
        decrypt(blob[:6], prov)
    with pytest.raises(DecryptionError):
        decrypt(b"PIE1", prov)


# ---------------------------------------------------------------------------
# Wrong key / unknown key_id
# ---------------------------------------------------------------------------
def test_wrong_key_raises():
    enc = StaticKeyProvider({"k1": K1}, "k1")
    blob = encrypt(b"secret", enc)
    other = StaticKeyProvider({"k1": K2}, "k1")  # same id, different key bytes
    with pytest.raises(DecryptionError):
        decrypt(blob, other)


def test_unknown_key_id_raises():
    enc = StaticKeyProvider({"k1": K1}, "k1")
    blob = encrypt(b"secret", enc)
    dec = StaticKeyProvider({"k2": K2}, "k2")  # does not have k1
    with pytest.raises(DecryptionError):
        decrypt(blob, dec)


# ---------------------------------------------------------------------------
# Key providers
# ---------------------------------------------------------------------------
def test_static_provider_validates_length():
    with pytest.raises(ValueError):
        StaticKeyProvider({"bad": b"short"}, "bad")
    with pytest.raises(ValueError):
        StaticKeyProvider({"k1": K1}, "missing")


def test_env_provider_single_key(monkeypatch):
    import base64
    monkeypatch.setenv("PYINFRA_ENC_KEY", base64.b64encode(K1).decode())
    prov = EnvKeyProvider()
    assert prov.current_key_id == "env"
    blob = encrypt(b"x", prov)
    assert decrypt(blob, prov) == b"x"


def test_env_provider_hex_key(monkeypatch):
    monkeypatch.setenv("PYINFRA_ENC_KEY", K1.hex())
    prov = EnvKeyProvider()
    assert prov.current_key_id == "env"
    assert decrypt(encrypt(b"y", prov), prov) == b"y"


def test_env_provider_multikey(monkeypatch):
    import base64
    val = f"k1:{base64.b64encode(K1).decode()},k2:{base64.b64encode(K2).decode()}"
    monkeypatch.setenv("PYINFRA_ENC_KEY", val)
    prov = EnvKeyProvider()
    assert prov.current_key_id == "k2"  # last declared
    # a blob made under k1 decrypts; new writes use k2
    enc_k1 = StaticKeyProvider({"k1": K1}, "k1")
    old = encrypt(b"old", enc_k1)
    assert decrypt(old, prov) == b"old"
    new = encrypt(b"new", prov)
    assert new[5:7] == b"k2"


def test_env_provider_bad_key_raises(monkeypatch):
    monkeypatch.setenv("PYINFRA_ENC_KEY", "notbase64!!short")
    with pytest.raises(ValueError):
        EnvKeyProvider()


def test_env_provider_unset_raises(monkeypatch):
    monkeypatch.delenv("PYINFRA_ENC_KEY", raising=False)
    with pytest.raises(ValueError):
        EnvKeyProvider()


# ---------------------------------------------------------------------------
# Rotation (primitive level)
# ---------------------------------------------------------------------------
def test_rotation_primitive():
    # encrypt under k1
    enc1 = StaticKeyProvider({"k1": K1}, "k1")
    old_blob = encrypt(b"data", enc1)
    assert old_blob[5:7] == b"k1"

    # add k2 as current, keep k1 for decrypt
    multi = StaticKeyProvider({"k1": K1, "k2": K2}, "k2")
    # old blob still decrypts (selected by embedded key_id k1)
    assert decrypt(old_blob, multi) == b"data"
    # new writes use k2
    new_blob = encrypt(b"data", multi)
    assert new_blob[5:7] == b"k2"
    assert decrypt(new_blob, multi) == b"data"


# ---------------------------------------------------------------------------
# Known-Answer Test (guards against algorithm/format drift)
# ---------------------------------------------------------------------------
def test_known_answer():
    """Pin key + nonce + plaintext -> exact ciphertext + envelope bytes.

    Expected values were computed once with `cryptography`'s AESGCM directly
    (see also independent recomputation below).
    """
    key = bytes(range(32))
    nonce = bytes(range(12))
    plaintext = b"pyInfra-KAT"
    expected_ct_hex = "377b9f75a397a336c600c3af7dae76a99fdf00939f7d6f286e92c4"
    expected_blob_hex = (
        "50494531026b31"  # "PIE1" | 0x02 | "k1"
        "000102030405060708090a0b"  # nonce
        "377b9f75a397a336c600c3af7dae76a99fdf00939f7d6f286e92c4"  # ct+tag
    )

    # Independent recomputation with cryptography directly.
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    direct = AESGCM(key).encrypt(nonce, plaintext, None)
    assert direct.hex() == expected_ct_hex

    prov = StaticKeyProvider({"k1": key}, "k1")
    blob = encrypt(plaintext, prov, _nonce=nonce)
    assert blob.hex() == expected_blob_hex
    assert decrypt(blob, prov) == plaintext


# ---------------------------------------------------------------------------
# Vault
# ---------------------------------------------------------------------------
def test_vault_put_get_require_has_delete_list(tmp_path):
    cfg = EncryptionConfig(key=K1, key_id="k1")
    with Infra(str(tmp_path / "v.db"), encryption=cfg) as infra:
        infra.vault.put("token", {"access": "abc", "n": 1})
        assert infra.vault.get("token") == {"access": "abc", "n": 1}
        assert infra.vault.require("token") == {"access": "abc", "n": 1}
        assert infra.vault.has("token") is True
        assert infra.vault.has("nope") is False
        assert infra.vault.get("nope") is None
        assert infra.vault.get("nope", "fallback") == "fallback"
        with pytest.raises(KeyError):
            infra.vault.require("nope")

        infra.vault.put("second", "value")
        names = infra.vault.list()
        assert sorted(names) == ["second", "token"]
        # list returns NAMES only — no values/ciphertext leak
        for n in names:
            assert isinstance(n, str)
        assert "value" not in names
        assert "abc" not in names

        assert infra.vault.delete("token") is True
        assert infra.vault.delete("token") is False
        assert infra.vault.has("token") is False


def test_vault_ciphertext_at_rest(tmp_path):
    cfg = EncryptionConfig(key=K1, key_id="k1")
    with Infra(str(tmp_path / "v.db"), encryption=cfg) as infra:
        infra.vault.put("api", "super-secret-value")
        row = infra._store.execute(
            "SELECT ciphertext, key_id FROM vault_entries WHERE name=?", ("api",)
        ).fetchone()
        blob = bytes(row["ciphertext"])
        assert blob[:4] == b"PIE1"
        assert b"super-secret-value" not in blob
        assert row["key_id"] == "k1"


def test_vault_strict_durable_reopen(tmp_path):
    db = str(tmp_path / "v.db")
    cfg = EncryptionConfig(key=K1, key_id="k1")
    with Infra(db, encryption=cfg) as infra:
        infra.vault.put("k", {"v": [1, 2, 3]})
    # reopen — STRICT write-through means it survives without explicit flush
    with Infra(db, encryption=cfg) as infra:
        assert infra.vault.get("k") == {"v": [1, 2, 3]}
        assert infra.vault.list() == ["k"]


def test_vault_requires_encryption(tmp_path):
    with Infra(str(tmp_path / "v.db")) as infra:
        for call in (
            lambda: infra.vault.put("x", 1),
            lambda: infra.vault.get("x"),
            lambda: infra.vault.require("x"),
            lambda: infra.vault.has("x"),
            lambda: infra.vault.delete("x"),
            lambda: infra.vault.list(),
            lambda: infra.vault.rotate(),
        ):
            with pytest.raises(InfraError):
                call()


def test_vault_rotate(tmp_path):
    db = str(tmp_path / "v.db")
    # write under k1
    cfg1 = EncryptionConfig(provider=StaticKeyProvider({"k1": K1}, "k1"))
    with Infra(db, encryption=cfg1) as infra:
        infra.vault.put("a", "alpha")
        infra.vault.put("b", "beta")
        row = infra._store.execute(
            "SELECT key_id FROM vault_entries WHERE name='a'"
        ).fetchone()
        assert row["key_id"] == "k1"

    # reopen with k2 current (k1 retained for decrypt)
    cfg2 = EncryptionConfig(provider=StaticKeyProvider({"k1": K1, "k2": K2}, "k2"))
    with Infra(db, encryption=cfg2) as infra:
        # old values still decrypt under k1
        assert infra.vault.get("a") == "alpha"
        # a NEW write uses k2
        infra.vault.put("c", "gamma")
        row_c = infra._store.execute(
            "SELECT key_id FROM vault_entries WHERE name='c'"
        ).fetchone()
        assert row_c["key_id"] == "k2"

        moved = infra.vault.rotate()
        assert moved == 2  # a and b moved; c already k2
        rows = infra._store.execute(
            "SELECT name, key_id FROM vault_entries"
        ).fetchall()
        for r in rows:
            assert r["key_id"] == "k2"
        # values intact after rotation
        assert infra.vault.get("a") == "alpha"
        assert infra.vault.get("b") == "beta"
        assert infra.vault.get("c") == "gamma"

        # idempotent — nothing left to move
        assert infra.vault.rotate() == 0


# ---------------------------------------------------------------------------
# appconfig secret integration
# ---------------------------------------------------------------------------
def test_appconfig_secret_encrypted_at_rest(tmp_path):
    cfg = EncryptionConfig(key=K1, key_id="k1")
    with Infra(str(tmp_path / "a.db"), encryption=cfg) as infra:
        infra.appconfig.set("db_password", "hunter2", secret=True)
        # get() returns plaintext
        assert infra.appconfig.get("db_password") == "hunter2"
        # RAW sqlite read is a crypto envelope, NOT the plaintext
        row = infra._store.execute(
            "SELECT value FROM app_config WHERE key=?", ("db_password",)
        ).fetchone()
        raw = bytes(row["value"]) if isinstance(row["value"], (bytes, bytearray)) else row["value"]
        assert isinstance(raw, bytes)
        assert raw[:4] == b"PIE1"
        assert b"hunter2" not in raw


def test_appconfig_secret_durable_reopen(tmp_path):
    db = str(tmp_path / "a.db")
    cfg = EncryptionConfig(key=K1, key_id="k1")
    with Infra(db, encryption=cfg) as infra:
        infra.appconfig.set("token", {"k": "v"}, secret=True)
    with Infra(db, encryption=cfg) as infra:
        assert infra.appconfig.get("token") == {"k": "v"}
        # still masked in list()
        listed = {item["key"]: item["value"] for item in infra.appconfig.list()}
        assert listed["token"] == "***"


def test_appconfig_nonsecret_unchanged_when_encryption_on(tmp_path):
    cfg = EncryptionConfig(key=K1, key_id="k1")
    with Infra(str(tmp_path / "a.db"), encryption=cfg) as infra:
        infra.appconfig.set("theme", "dark")  # not secret
        row = infra._store.execute(
            "SELECT value FROM app_config WHERE key=?", ("theme",)
        ).fetchone()
        # non-secret stays plaintext JSON
        assert row["value"] == '"dark"'
        assert infra.appconfig.get("theme") == "dark"


def test_appconfig_legacy_plaintext_migration(tmp_path):
    db = str(tmp_path / "a.db")
    # 1) write a secret with encryption OFF (legacy plaintext at rest)
    with Infra(db) as infra:
        infra.appconfig.set("api_key", "legacy-secret", secret=True)
        row = infra._store.execute(
            "SELECT value FROM app_config WHERE key=?", ("api_key",)
        ).fetchone()
        assert row["value"] == '"legacy-secret"'  # plaintext json

    # 2) reopen WITH encryption — legacy plaintext still readable (returned as-is)
    cfg = EncryptionConfig(key=K1, key_id="k1")
    with Infra(db, encryption=cfg) as infra:
        assert infra.appconfig.get("api_key") == "legacy-secret"
        # not yet encrypted at rest
        row = infra._store.execute(
            "SELECT value FROM app_config WHERE key=?", ("api_key",)
        ).fetchone()
        assert not (isinstance(row["value"], (bytes, bytearray)) and bytes(row["value"])[:4] == b"PIE1")

        # 3) re-encrypted on next write
        infra.appconfig.set("api_key", "legacy-secret", secret=True)
        row = infra._store.execute(
            "SELECT value FROM app_config WHERE key=?", ("api_key",)
        ).fetchone()
        raw = bytes(row["value"])
        assert raw[:4] == b"PIE1"
        assert b"legacy-secret" not in raw
        assert infra.appconfig.get("api_key") == "legacy-secret"


# ---------------------------------------------------------------------------
# HARD-FAIL when crypto unavailable
# ---------------------------------------------------------------------------
def test_hard_fail_when_crypto_unavailable(tmp_path, monkeypatch):
    # Simulate cryptography being absent.
    monkeypatch.setattr(crypto, "crypto_available", lambda: False)
    import pyInfra.infra as infra_mod
    monkeypatch.setattr(infra_mod, "crypto_available", lambda: False)
    cfg = EncryptionConfig(key=K1, key_id="k1")
    with pytest.raises(CryptoUnavailableError):
        Infra(str(tmp_path / "x.db"), encryption=cfg)


def test_aead_funcs_raise_when_crypto_unavailable(monkeypatch):
    # Force the lazy import to fail.
    import builtins
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name.startswith("cryptography"):
            raise ImportError("simulated missing cryptography")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    assert crypto.crypto_available() is False
    prov = StaticKeyProvider({"k1": K1}, "k1")
    with pytest.raises(CryptoUnavailableError):
        encrypt(b"x", prov)


# ---------------------------------------------------------------------------
# ZERO-DEP default
# ---------------------------------------------------------------------------
def test_zero_dep_default_appconfig_unchanged(tmp_path):
    db = str(tmp_path / "z.db")
    with Infra(db) as infra:
        infra.appconfig.set("secret_key", "value", secret=True)
        assert infra.appconfig.get("secret_key") == "value"
        row = infra._store.execute(
            "SELECT value FROM app_config WHERE key=?", ("secret_key",)
        ).fetchone()
        assert row["value"] == '"value"'  # plaintext, unchanged behavior
        # masked in list
        listed = {i["key"]: i["value"] for i in infra.appconfig.list()}
        assert listed["secret_key"] == "***"


def test_core_import_does_not_pull_cryptography():
    import os
    import pathlib
    import subprocess
    import sys

    code = (
        "import sys, pyInfra; "
        "assert 'cryptography' not in sys.modules, 'core import pulled cryptography'; "
        "print('ok')"
    )
    # Ensure the fresh interpreter can import pyInfra from src/.
    src_dir = str(pathlib.Path(pyInfra.__file__).resolve().parent.parent)
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = src_dir + (os.pathsep + existing if existing else "")
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True, env=env,
    )
    assert result.returncode == 0, result.stderr
    assert "ok" in result.stdout


def test_crypto_available_is_true_in_this_env():
    # cryptography is installed in CI/dev for these tests.
    assert crypto_available() is True
