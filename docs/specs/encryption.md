# Spec: Encryption-at-rest (`infra.vault` + envelope primitive + appconfig secrets)

**Status:** FROZEN (council E026). Protects the `.db` file and backups AT REST. Does NOT protect
a live process, host memory, or against master-key loss/mismanagement. Hard-fails — never
silently stores plaintext when encryption is configured.

## Navigational map
- **Provides:** `pyInfra.crypto` (envelope AEAD primitive + key providers); `infra.vault`
  (encrypt/decrypt named values); encrypted appconfig secrets.
- **Depends-on:** OPTIONAL `cryptography` (AES-GCM) via the `[crypto]` extra; sqlite_store
  (vault table); orchestrator; serializer.
- **Consumed-by:** apps storing secrets/tokens; appconfig.

## Dependency (council E1) — preserve zero core deps
- `cryptography` is an OPTIONAL extra: `pip install pyinfra-rt[crypto]` (add to pyproject
  `[project.optional-dependencies] crypto = ["cryptography>=42"]`).
- `pyInfra.crypto` imports `cryptography` lazily; if absent it raises
  `CryptoUnavailableError` (subclass of `PyInfraError`) with an actionable message.
- HARD-FAIL rule: if `Infra(encryption=...)` is configured but `cryptography` is missing,
  raise at init. NEVER fall back to plaintext when encryption was requested.

## Envelope format (`pyInfra/crypto.py`) — AES-256-GCM, randomized
Self-describing ciphertext blob (bytes):
```
magic(4) = b"PIE1"  |  key_id_len(1)  |  key_id(key_id_len)  |  nonce(12)  |  ciphertext+tag
```
- AES-256-GCM, fresh random 12-byte nonce per `encrypt` (randomized — council E4; same
  plaintext → different ciphertext; not queryable by value, by design).
- `key_id` (ASCII, ≤255 bytes) selects the key for decryption (rotation; council E3).
- API:
  - `encrypt(plaintext: bytes, provider: KeyProvider) -> bytes` (uses provider.current).
  - `decrypt(blob: bytes, provider: KeyProvider) -> bytes` (parse → select key by id → GCM
    open; raises `DecryptionError` on tamper / wrong key / bad format).
  - `is_encrypted(blob: bytes) -> bool` (starts with magic) — used for plaintext-legacy migration.

## Key management (council E3)
```python
class KeyProvider(Protocol):
    current_key_id: str
    def key(self, key_id: str) -> bytes: ...   # 32 bytes (AES-256); raises KeyError if unknown

class StaticKeyProvider(KeyProvider):
    # keys: {key_id: 32-byte key}; current_key_id selects the encrypt key.
    def __init__(self, keys: dict[str, bytes], current_key_id: str): ...

class EnvKeyProvider(KeyProvider):
    # Reads keys from an env var. Default var "PYINFRA_ENC_KEY".
    # Accepts a single base64/hex 32-byte key (key_id defaults to "env") OR a
    # multi-key form "id1:base64key1,id2:base64key2" with current = the last/declared id.
    def __init__(self, env_var: str = "PYINFRA_ENC_KEY", current_key_id: str | None = None): ...
```
- Rotation model: load N keys (decrypt-any by tag), encrypt-with-current. Adding a new current
  key + keeping old keys lets new writes use the new key while old ciphertexts still decrypt.
  `infra.vault.rotate()` re-encrypts all vault values under the current key. Document that key
  LOSS = unrecoverable data loss (loud operator responsibility) and that env-var-only rotation
  is a manual re-encrypt path.
- `EncryptionConfig(provider: KeyProvider | None = None, key: bytes|str|None = None,
  env_var: str = "PYINFRA_ENC_KEY")`: convenience — if `key` given build a StaticKeyProvider;
  else if `provider` given use it; else EnvKeyProvider(env_var). Validate key length = 32.

## `infra.vault` (Docs/appconfig-style STRICT write-through)
```python
class VaultDomain:
    def put(self, name: str, value: Any) -> None       # serialize → encrypt → store ciphertext
    def get(self, name: str, default: Any = None) -> Any  # load → decrypt → deserialize
    def require(self, name: str) -> Any                  # KeyError if missing
    def has(self, name: str) -> bool
    def delete(self, name: str) -> bool
    def list(self) -> list[str]                          # NAMES ONLY — never values/ciphertext
    def rotate(self) -> int                              # re-encrypt all under current key; returns count
```
- Requires encryption configured; else every method raises a clear error (vault is meaningless
  without a key). STRICT write-through (secrets must be durable).
- SQLite: `vault_entries(name TEXT PRIMARY KEY, ciphertext BLOB NOT NULL, key_id TEXT NOT NULL,
  created_at INTEGER, updated_at INTEGER)`. (key_id stored for fast rotation targeting; also
  embedded in the blob.)

## appconfig secret integration (migration mandatory)
- When `appconfig.set(key, value, secret=True)` AND encryption configured → store the value
  ENCRYPTED (the stored blob is a crypto envelope). `get`/`require` detect `is_encrypted(blob)`
  → decrypt; a legacy NON-encrypted secret (pre-upgrade) is returned as-is (plaintext
  migration) and re-encrypted on its next write.
- When encryption NOT configured → today's behavior unchanged (plaintext at rest, masked in
  `list()`); document this is opt-in.
- Hard-fail: if encryption configured but `cryptography` missing → Infra init raises.

## SQLite (sqlite_store.py; bump schema version)
Add `vault_entries` table (above).

## Wiring
- `infra.py`: `encryption: EncryptionConfig | None = None` param; build the provider; if set,
  verify `cryptography` present (hard-fail) and expose `self._encryption`/`self.vault`. Construct
  `self.vault = VaultDomain(self)` in the try-block. appconfig reads `self._infra._encryption`.
- `async_infra.py`: `self.vault = _AsyncDomainProxy(self._infra.vault)`.
- `pyproject.toml`: add the `crypto` optional extra.
- metrics/admin: `pyinfra_vault_entries_total` (try/except wrapped).

## Rigor artifacts & gates (KAT + Hypothesis — NOT Z3; AEAD is the wrong fit for Z3, council)
Builder: `pip install cryptography` to run these.
1. **Frozen unit tests** `tests/test_encryption.py` (`# FROZEN`):
   - envelope round-trip (`decrypt(encrypt(x))==x`) for bytes; format bytes layout (magic,
     key_id, nonce length) asserted.
   - TAMPER detection: flipping any byte of the blob → `DecryptionError` (test several
     positions incl. tag region).
   - WRONG key → `DecryptionError`; unknown key_id → clear error.
   - ROTATION: encrypt under k1; add k2 as current; old blob still decrypts; new writes use k2;
     `vault.rotate()` re-encrypts all to k2 (verify stored key_id changes).
   - vault put/get/require/has/delete/list (list never returns values); STRICT durability
     (write → reopen → present & decryptable).
   - appconfig secret ENCRYPTED at rest: after `set(secret=True)`, a RAW sqlite read of the
     stored value is a crypto envelope (starts with magic), NOT the plaintext; `get` returns
     the plaintext.
   - MIGRATION: a legacy plaintext secret (written with encryption off) is still readable with
     encryption on, and is re-encrypted on next write.
   - HARD-FAIL: `Infra(encryption=...)` with `cryptography` unavailable raises (simulate by
     monkeypatching the import / availability flag) — never silent plaintext.
   - ZERO-DEP DEFAULT: with no encryption configured, appconfig/vault behavior unchanged;
     importing pyInfra does NOT import cryptography.
2. **Hypothesis** `tests/test_encryption_hypothesis.py` (`# FROZEN`): round-trip for arbitrary
   `st.binary()` and arbitrary JSON-able values; randomized property (same plaintext twice →
   different ciphertext, both decrypt equal); tamper at a random byte index always raises. High
   max_examples.
3. **Known-Answer Tests**: pin AES-GCM with a fixed key+nonce+plaintext to a known ciphertext
   (inject the nonce via a test-only seam or compute the expected with `cryptography` directly
   and assert equality) — guards against silent algorithm/format drift.
4. **No Z3 model** for crypto (documented methodological choice: property + KAT are the right
   tools; Z3 cannot verify AEAD). Existing formal suite must remain green.
5. **Gates:** `ruff check src/pyInfra/crypto.py src/pyInfra/domains/vault`; `mypy` the new
   files; `pytest tests/test_encryption*.py -q`; full `pytest tests/ -q` (stays green: baseline
   406 passed/1 skipped + new); confirm core import has no hard `cryptography` dependency
   (`python -c "import sys; import pyInfra; assert 'cryptography' not in sys.modules"`).
