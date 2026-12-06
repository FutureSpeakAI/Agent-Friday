"""Post-quantum crypto-agility (PQC-0).

One place for new cryptography: a registry of suite IDs (`suites`), versioned envelope headers that
carry version + suite + key ID inside the authenticated bytes (`envelope`), a hybrid ML-DSA-65 +
Ed25519 signature helper where both halves must verify (`hybrid_sig`), and a runtime capability
check (`capability`). Everything delegates to pyca/cryptography (>= 48 on OpenSSL >= 3.5); nothing
here implements a primitive. Proposed rules for new code: docs/security/quantum-safe-rules.md.
"""
