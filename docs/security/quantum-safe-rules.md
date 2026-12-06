# Quantum-safe rules (PROPOSED)

Status: **proposed, not yet adopted.** When the owner approves, this block goes into `CLAUDE.md`
(and the client repositories' equivalents) so that future changes stay quantum-safe while the
post-quantum migration is under way. It is adapted from the MIT-licensed rules block in
[quantum-safe](https://github.com/DrCintas/quantum-safe) (see CREDITS.md). The changes for Friday
are noted at the end.

```markdown
## Cryptography (quantum-safe)

Friday is migrating to post-quantum cryptography. Status and open items: `docs/security/quantum-safe-status.md`.

- Never implement cryptographic primitives. New app-level crypto goes through `agent_friday/security/pqc/`
  (pyca/cryptography >= 48 on OpenSSL >= 3.5; PyNaCl only for the classical half of an existing format).
  Don't add new direct imports of `cryptography`/`nacl` elsewhere; a test keeps the list of existing sites from growing.
- Key exchange: hybrid ML-KEM (`X25519MLKEM768` in TLS; HPKE `MLKEM768X25519` for app-level sealing;
  `mlkem768x25519-sha256` in SSH). Never add or pin a classical-only TLS group list, `ecdhCurve`, curve list
  or SSH `KexAlgorithms`. Keep the classical group as a fallback until the cutoff the owner sets.
- Signatures: hybrid ML-DSA-65 + the existing classical algorithm (Ed25519 or ECDSA P-256). Both must verify.
  Where ML-DSA isn't available yet, keep the classical algorithm behind a suite ID and leave `TODO(pqc)`.
- Symmetric: AES-256-GCM or ChaCha20-Poly1305. MACs: HMAC-SHA256 or stronger. Passwords: Argon2id (scrypt or
  PBKDF2 only where a format already uses them). Randomness: `secrets` / `os.urandom` / `SecureRandom` only.
- No MD5, SHA-1, DES/3DES, RC4, ECB or TLS < 1.2 in new security code. A protocol that mandates one (Twilio's
  HMAC-SHA1 webhook signature; SHA-1 certificate thumbprints shown because Windows displays them) is listed in
  `.pqcignore` with its reason.
- Every new ciphertext, signature, wrapped key and stored public key carries a format version, a suite ID and a
  key ID, inside the authenticated bytes. Unknown IDs fail closed. Never guess the algorithm from length or context.
- Readers ship before writers: a new suite is accepted everywhere before anything writes it, and an old suite is
  never removed from a reader in the same change that stops writing it.
- A device or peer that has moved to a hybrid suite is never accepted on a classical-only one again (sticky upgrade).
  Pairing and device-unlock rules never weaken: a hybrid key is enrolled only through the same on-PC confirmation
  as today's approval keys.
- Never read, print, commit, rotate or revoke real keys or credentials. Tests generate their keys at runtime,
  under an empty FRIDAY_HOME. Rotation steps are written down for the owner, never run.
- If something can't be post-quantum yet, leave `TODO(pqc): <what>, blocked on <library/version>` and add it to
  the status file.
- Every crypto change adds round-trip, old-format-still-reads, tamper, wrong-key, unknown-suite and size tests,
  plus a capability check that fails loudly if the runtime lacks ML-KEM/ML-DSA (so an old build never
  silently downgrades).
```

## How this differs from the upstream block

- **Hashes:** upstream asks for SHA-384+ for new security uses. Friday keeps SHA-256/HMAC-SHA256. Grover's
  algorithm leaves SHA-256 preimage resistance at about 2^128 and HMAC-SHA256 unaffected in practice, and dozens
  of existing formats use it. CNSA 2.0's SHA-384 preference is aimed at national-security systems.
- **Crypto module:** upstream wants one module to be the only importer. Friday already has about 40 crypto sites,
  so the rule is a ratchet: there are no new direct imports, and existing sites move behind the module when they
  are next touched.
- **Additions for Friday:** the sticky-upgrade rule, the device-unlock rule, the empty-FRIDAY_HOME rule for
  tests, and the HPKE suite name.
- **CI scan:** upstream suggests running `pqc_scan.py --fail-on high` in CI. That is proposed separately, as a
  ratchet over today's findings with a reasoned `.pqcignore`, and only after the owner agrees.
