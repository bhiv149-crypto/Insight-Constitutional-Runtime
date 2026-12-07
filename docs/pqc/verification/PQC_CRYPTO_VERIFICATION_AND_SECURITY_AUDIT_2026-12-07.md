# BHIV Q-SUTRA — PQC Cryptographic Verification, Known-Answer Testing & Security Audit Report

**Assignment ID:** `BHQ-QSUTRA-PQC-CRYPTO-VERIFICATION-001`  
**Accountable Owner:** Ganesh Vishwakarma  
**Primary Repository:** `Insight-Constitutional-Runtime` (ICR), branch `feature/insight-icr-option-b-integration`, baseline commit `24d61c0043c24224007607ac85b49c32aac1dc0a`  
**Secondary / External Repositories:** `BHIV_Quantum_Application_Layer` (QAL), `bhiv-QCG`, `Marine_Quantum_runtime-final`, `bhiv-VAJRA_Blockchain` — untouched (read-only)  
**Verification Runtime:** Python `3.11.9` • `cryptography==49.0.0` • Backend `OpenSSL 4.0.1 9 Jun 2026`  
**Date:** 07 December 2026  

---

## 1. Executive Summary & Verdicts

| Area | Status | Evidence Summary |
|---|---|---|
| **ML-KEM-768 (NIST FIPS 203)** | `VERIFIED (KeyGen + EncapKeyCheck + Implicit Rejection)` / `PARTIAL (Encap/Decap KAT)` | `25/25` NIST ACVP `ML-KEM-keyGen-FIPS203` (`MLKEM768PrivateKey.from_seed_bytes`) and `10/10` `encapsulationKeyCheck` (`MLKEM768PublicKey.from_public_bytes`) passed; deterministic implicit rejection verified. ACVP `encapsulation` (needs deterministic `m`) and `decapsulation`/`decapsulationKeyCheck` (needs 2400B expanded `dk`) are not exposed by `cryptography==49.0.0` public API. |
| **ML-DSA-65 (NIST FIPS 204)** | `VERIFIED (KeyGen + SigVer)` / `PARTIAL (SigGen KAT)` | `25/25` NIST ACVP `ML-DSA-keyGen-FIPS204` (`MLDSA65PrivateKey.from_seed_bytes`) and `30/30` `ML-DSA-sigVer-FIPS204` (`external` + `externalMu` pure, positive + negative) passed. ACVP `sigGen` deterministic vectors use 4032B expanded `sk`, whereas `cryptography==49.0.0` exposes 32B `from_seed_bytes` and hedged `sign()`. |
| **Independent Interoperability** | `BLOCKED (NOT_AVAILABLE_IN_ENV)` | Only `cryptography==49.0.0` (`OpenSSL 4.0.1`) is installed locally (`liboqs-python`, `pqcrypto`, `openssl` CLI not present). Cross-module ICR interoperability (`PQCProvider` ↔ `service_auth` ↔ `VAJRAPQCEvidenceAdapter`) and NIST ACVP reference vectors passed. |
| **KEM Confirmation (NIST SP 800-227)** | `HARDENED & VERIFIED` | Upgraded `confirm_key_establishment()` to derive the confirmation key via `HKDF-SHA256` (`info=BHIV-KEM-CONFIRMATION-KEY-v1`), bind `ciphertext_sha256` into salt + MAC input, and enforce `max_confirm_attempts=5` lockout. |
| **Security Audit & Remediation** | `REMEDIATED (Bounded)` | Closed `SIMULATED_DILITHIUM` auth bypass in `src/common/service_auth.py`; added revoked-key check on raw-pubkey `encapsulate()`, `key_id`/`public_key_b64` consistency check in `verify_payload()`, `max_keys=10000` capacity bound, and sanitized verification error messages in `src/common/pqc_provider.py`. |

---

## 2. NIST ACVP Known-Answer Test (KAT) Results

Vectors sourced from `https://github.com/usnistgov/ACVP-Server/tree/master/gen-val/json-files` (representative subset committed at `tests/vectors/nist_acvp_fips203_204_mlkem768_mldsa65.json`):

| Standard / Test Group | Vector Count | Result | Notes |
|---|---|---|---|
| `ML-KEM-keyGen-FIPS203` (`ML-KEM-768`) | `25 / 25` | **PASS** | Exact byte-for-byte `ek` (1184B) from 64B `(d \|\| z)` via `from_seed_bytes` |
| `ML-KEM-encapDecap-FIPS203` (`encapsulationKeyCheck`) | `10 / 10` | **PASS** | Valid keys accepted; invalid modulus keys rejected by `from_public_bytes` |
| `ML-KEM-encapDecap-FIPS203` (`encapsulation` / `decapsulation` / `decapsulationKeyCheck`) | `0 / 45` | **NOT_EXPOSED_IN_API** | `cryptography==49.0.0` `encapsulate()` is randomized; `from_seed_bytes` takes 64B seed, not 2400B expanded `dk` |
| `ML-DSA-keyGen-FIPS204` (`ML-DSA-65`) | `25 / 25` | **PASS** | Exact byte-for-byte `pk` (1952B) from 32B `seed` via `from_seed_bytes` |
| `ML-DSA-sigVer-FIPS204` (`external` + `externalMu`, `pure`) | `30 / 30` | **PASS** | Covers both `testPassed: true` and `testPassed: false` (`verify` / `verify_mu`) |

---

## 3. Security Audit Findings & Bounded Remediations

1. **CRITICAL — `SIMULATED_DILITHIUM` Auth Bypass (`src/common/service_auth.py`):**  
   `verify_cryptographic_signature()` previously returned `len(signature_bytes) == 32` for any algorithm string containing `"SIMULATED"` or `"DILITHIUM"`. Combined with `ICR_ALLOW_UNREGISTERED_KEYS="1"`, any caller could auto-register and forge requests with an arbitrary 32-byte signature.  
   **Fix:** Removed the mock acceptance branch; `"SIMULATED"` / `"DILITHIUM"` now fails closed (`return False`).

2. **HIGH — KEM Key Confirmation Protocol (`src/common/pqc_provider.py`):**  
   `confirm_key_establishment()` previously used raw `entry.secret_bytes` directly as the HMAC key without KDF key separation, lacked ciphertext binding, and allowed unlimited MAC verification attempts.  
   **Fix:** Added `HKDF-SHA256` confirmation-key derivation (`KEM_CONFIRM_HKDF_INFO`), bound `ciphertext_sha256` into HKDF salt and HMAC input, and added `max_confirm_attempts=5` session invalidation on repeated failures.  
   **Remaining Architectural Note:** Static `INSIGHT_EXECUTION_TOKEN` callers share `owner_service_id="service-principal"`, and when both initiator and responder pass the same `context` string without a role label, reflection between peer roles remains possible unless callers include distinct role/direction tags in `context`.

3. **MEDIUM — Key Custody, Revocation & Error Hygiene (`src/common/pqc_provider.py`):**  
   - `encapsulate(recipient_public_key_b64=...)` now checks if `_compute_key_id(pub_bytes)` is a revoked server-managed key (`KEY_REVOKED`).
   - `verify_payload()` now rejects mismatched `(key_id, public_key_b64)` when `key_id` is registered in `self._keys` (`KEY_MISMATCH`), while preserving historical external `key_id` labels.
   - Added `max_keys=10000` bound (`KEY_CAPACITY_EXCEEDED`) and sanitized unexpected verification exception strings.
   - **Remaining Production Custody Gap:** `_keys` and `_kem_sessions` remain process-local in-memory structures (`bytes` secrets are not zeroizable in CPython and are not persisted across restarts/workers).

4. **INFO — `ICR_ALLOW_UNREGISTERED_KEYS` Default (`src/common/service_auth.py`):**  
   Defaults to `"1"` for staging/SDK compatibility (`test_execution_service_asymmetric_ecdsa_mode`). Production deployments MUST set `ICR_ALLOW_UNREGISTERED_KEYS=0`.

---

## 4. Acceptance Matrix (`A01`–`A05`, `A08`, `A09`, `A12`)

- **A01 (ML-KEM-768):** `PASS` (ACVP KeyGen + EncapKeyCheck KATs, implicit-rejection non-exposure, HKDF + ciphertext-bound key confirmation, TTL/lockout).
- **A02 (ML-DSA-65 & Hybrid):** `PASS` (ACVP KeyGen + SigVer KATs, domain-separated `HYBRID-ECDSA-P256-ML-DSA-65` flagged `experimental_composite=True, production_approved=False`).
- **A03 (Crypto Agility & Downgrade):** `PASS` (profile/version enforcement, `DOWNGRADE_REJECTED` HTTP 403).
- **A04 (VAJRA Continuity):** `PASS (Local Adapter)` / `BLOCKED (Live VAJRA Staging)`.
- **A05 (Tamper Detection):** `PASS` (payload, digest, signature, Merkle chain link).
- **A08 (API Security):** `PASS` (401/403/400/404, `SIMULATED_DILITHIUM` bypass closed, zero secret exposure).
- **A09 (Resilience):** `PASS` (revoked key rejection by `key_id` or `public_key_b64`, `max_keys`/`max_sessions`, HTTP 503 degraded mode).
- **A12 (Independent Interoperability & Production Custody):** `PARTIAL / BLOCKED` (no second PQC library installed locally; persistent HSM/KMS + Redis custody deferred to Runtime/Platform owner).

---

## 5. Regression Verification Command & Output

```powershell
C:\Users\black\AppData\Local\Programs\Python\Python311\python.exe -m pytest `
  tests/test_pqc_cryptography.py `
  tests/test_pqc_kat_and_security.py `
  tests/test_service_auth_crypto.py `
  tests/test_qcg_provenance_client.py `
  tests/test_e2e_integration.py -v --tb=short
```
**Observed Result:** `46 passed, 3 warnings in 0.64s` (exit code `0`).
