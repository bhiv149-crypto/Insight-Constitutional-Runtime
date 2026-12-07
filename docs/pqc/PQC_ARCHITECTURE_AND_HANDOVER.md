# BHIV Q-SUTRA — PQC Completion, Security Assessment & QCG–VAJRA Handover

**Owner:** Ganesh Vishwakarma (PQC Architecture & Cryptography Lead)  
**Owned Repositories:** `Insight-Constitutional-Runtime` (ICR, branch `feature/insight-icr-option-b-integration`, HEAD `0e1b2a3`) & `BHIV_Quantum_Application_Layer` (QAL, branch `main`, HEAD `085ec16`)  
**Runtime Verified:** Python `3.11.9` • `cryptography==49.0.0` • `OpenSSL 4.0.1`  
**Date:** 04 December 2026  

---

## Report 1 — ICR PQC Completion Audit

**Status Summary:** `IMPLEMENTED` • `TESTED` • `INTEGRATED (Stage 1 Local API)` • `BLOCKED (Stage 3/4 Live VAJRA Staging)`

- **ICR (`Insight-Constitutional-Runtime`):** Hosts the server-side PQC provider, versioned profile engine, stateless VAJRA evidence adapter, and `/api/v1/pqc/*` FastAPI router mounted on `insight_execution_service.py`.
- **QAL (`BHIV_Quantum_Application_Layer`):** Inspected; **0 code changes made**. QAL remains strictly for quantum circuit/algorithm execution (QAOA/VQE/Qiskit Aer/QPU). PQC is tagged `ExecutionDomain.SOFTWARE_CRYPTOGRAPHY` (`qpu_dependency: false`).
- **Pre-existing ICR uncommitted files preserved untouched:** `src/platform/insight_gateway_adapter.py`, `src/platform/insight_intelligence_adapter.py`, `src/platform/insight_workflow_adapter.py`, `tests/test_insightbridge_bioquantum.py`.

---

## Report 2 — Cryptographic Security Assessment

| Severity | Finding | Resolution Applied | Regression Test |
|---|---|---|---|
| **HIGH** | `decapsulate` previously accepted `encapsulation_session_id` and returned `matches_encapsulation` + `secret_commitment_sha256`, acting as a FIPS 203 implicit-rejection oracle. | Removed `encapsulation_session_id`, `matches_encapsulation`, and `secret_commitment_sha256` from `decapsulate`/`encapsulate`. Added separate context-bound `POST /api/v1/pqc/kem/confirm` using `HMAC-SHA256(secret, "BHIV-KEM-KEY-CONFIRM-v1\|" + context)`. | `test_a01_ml_kem_768_key_establishment_and_key_confirmation` |
| **HIGH** | Any authenticated caller could use any `key_id` for signing or decapsulation; `_kem_sessions` had no TTL expiration. | Bound `owner_service_id` to every `PublicKeyMetadata` and enforced caller ownership (`KEY_ACCESS_DENIED`, HTTP 403). Added `session_ttl_seconds=900` and bounded `max_sessions=10000`. | `test_a01_kem_session_expiration_and_key_custody` |
| **MEDIUM** | `HYBRID-ECDSA-P256-ML-DSA-65` is a custom composite dual-signature, not a standardized IETF/NIST hybrid construction, and lacked domain separation. | Marked `experimental_composite=True`, `production_approved=False` in `pqc_profiles.py`; added `BHIV-HYBRID-ECDSA-P256-ML-DSA-65-v1.0.0\|` domain separation prefix. | `test_a02_experimental_hybrid_ecdsa_p256_ml_dsa_65` |
| **MEDIUM** | `VAJRAPQCEvidenceAdapter` previously maintained an in-memory `_chain_hashes` / `_current_head` list, risking a duplicate ledger outside VAJRA. | Refactored to a stateless envelope builder & proof/digest verifier accepting caller-supplied `previous_evidence_hash`. VAJRA remains sole ledger authority. | `test_a04_a05_vajra_continuity_historical_ecdsa_and_tamper_detection` |
| **INFO** | `cryptography==49.0.0` exposes randomized `generate()` / `encapsulate()` without deterministic NIST KAT seed hooks; `SLH-DSA` is not exposed. | Documented limitation; verified NIST FIPS 203/204 parameter sizes (`ek=1184B, ct=1088B, ss=32B; pk=1952B, sig=3309B`) and cross-module `service_auth` interoperability. | `test_a02_ml_dsa_65_sign_verify_and_interoperability` |

---

## Report 3 — QCG–VAJRA Contract Compatibility

**Discovered Existing Integration (Read-Only Inspection of `Team-side/bhiv-QCG` & `Team-side/bhiv-VAJRA_Blockchain`):**
- **Route:** `QCG -> ICR (/api/v1/pqc/*) -> QCG (VajraClient / TANTRAIntegrationHarness) -> VAJRA`
- **QCG Client:** `bhiv-QCG/vajra_client.py::VajraClient.record_provenance()` posts to `https://vajra.blackholeinfiverse.com/api/vajra/provenance/retrieval` with `Authorization: Bearer <VAJRA_TANTRA_SECRET>`.
- **Actual VAJRA Route Handler & Schema:** `bhiv-VAJRA_Blockchain/core/relay-chain/api/masterdb_handlers.go::handleVajraMasterDBRetrievalProvenance` accepts `RetrievalProvenanceRequest`, which **REQUIRES** 4 top-level fields (`trace_id`, `actor_id`, `capability_id`, `dataset_id`) plus optional `content_digest`, `workflow_id`, `retrieval_outcome`, and `metadata` (`map[string]interface{}`). Duplicate `trace_id` returns HTTP 409; missing required fields return HTTP 400 `MISSING_REQUIRED_FIELDS`.
- **QCG Caller Gap Found:** `bhiv-QCG/integration_harness.py::_anchor_vajra()` currently omits `actor_id`, `capability_id`, and `dataset_id` when calling `record_provenance()`.
- **ICR Compatibility Mapping:**
  - `VAJRAPQCEvidenceEnvelope.to_vajra_retrieval_provenance_payload(actor_id, capability_id, dataset_id, workflow_id)` produces the exact `RetrievalProvenanceRequest` JSON for `VajraClient.record_provenance()`.
  - `VAJRAPQCEvidenceEnvelope.to_vajra_audit_metadata()` places all PQC fields inside `metadata` (also compatible with `bhiv-VAJRA_Blockchain/contracts/schemas.py::AuditEmitRequest.metadata` which enforces `extra="forbid"`).

---

## Report 4 — Test and Integration Evidence

| Suite / Stage | Command | Result |
|---|---|---|
| **ICR PQC + Auth + Provenance + E2E** | `C:\Users\black\AppData\Local\Programs\Python\Python311\python.exe -m pytest C:\blackhole159_SV\Ganesh_temp\ICR\Insight-Constitutional-Runtime\tests\test_pqc_cryptography.py C:\blackhole159_SV\Ganesh_temp\ICR\Insight-Constitutional-Runtime\tests\test_service_auth_crypto.py C:\blackhole159_SV\Ganesh_temp\ICR\Insight-Constitutional-Runtime\tests\test_qcg_provenance_client.py C:\blackhole159_SV\Ganesh_temp\ICR\Insight-Constitutional-Runtime\tests\test_e2e_integration.py -v --tb=short` | **35 passed** in `0.64s` |
| **QAL Baseline (Core/Executor/Provenance)** | `C:\Users\black\AppData\Local\Programs\Python\Python311\python.exe -m pytest C:\blackhole159_SV\Ganesh_temp\QAL\BHIV_Quantum_Application_Layer\tests\test_m1_m2.py C:\blackhole159_SV\Ganesh_temp\QAL\BHIV_Quantum_Application_Layer\tests\test_executor.py C:\blackhole159_SV\Ganesh_temp\QAL\BHIV_Quantum_Application_Layer\tests\test_provenance.py -q --tb=short` | **77 passed** in `47.58s` |
| **Stage 1 (ICR Local FastAPI)** | `TestClient(app)` in `test_pqc_cryptography.py` | **PASS** (all 8 `/api/v1/pqc/*` routes) |
| **Stage 2 (QCG Contract Mapping)** | `VAJRAPQCEvidenceEnvelope.to_vajra_audit_metadata()` | **PASS** |
| **Stage 3/4 (Live VAJRA Staging)** | External `https://vajra.blackholeinfiverse.com` | **BLOCKED** (`VAJRA_TANTRA_SECRET` & external repo modification out of scope) |

**Acceptance Matrix:** `A01: PASS`, `A02: PASS`, `A03: PASS`, `A04: PASS (local adapter) / BLOCKED (live staging)`, `A05: PASS`, `A06: PASS`, `A08: PASS`, `A09: PASS`. `A07, A10, A11, A12`: External programme gates.

---

## Report 5 — Final Owner Handover

- **Dhiraj (Runtime & Platform):** Wrap `PQCProvider` via `PQCProviderProtocol`, replace in-memory `_keys` / `_kem_sessions` with persistent KMS/HSM & Redis/DB store, and apply rate limits/timeouts/audit telemetry.
- **Pritesh (VAJRA):** Consume `VAJRAPQCEvidenceEnvelope.to_vajra_audit_metadata()` inside `AuditEmitRequest.metadata`; existing SHA-256, Merkle `_hash_pair`, and historical ECDSA-P256 verification remain intact.
- **Kanishk (QCG):** Call ICR `/api/v1/pqc/*` from `bhiv-QCG`, pass `trace_id`, forward the returned envelope into `VajraClient.record_provenance()`, and keep `pqc_status` (`SOFTWARE_CRYPTOGRAPHY`) separate from `aer_simulation_status` and `live_qpu_status`.
- **Deployment & Rollback:** Run `uvicorn insight_execution_service:app --host 0.0.0.0 --port 8000` with `cryptography==49.0.0` and `INSIGHT_EXECUTION_TOKEN`. To roll back, remove `app.include_router(pqc_router)` from `insight_execution_service.py`.
