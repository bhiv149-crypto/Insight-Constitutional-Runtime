"""
test_pqc_cryptography.py — Executable PQC Acceptance, Security & Contract Test Suite

Covers Mandatory Release Acceptance Matrix:
  - A01: ML-KEM-768 key establishment, FIPS 203 implicit-rejection non-exposure,
         context-bound key confirmation, TTL expiration, per-key custody
  - A02: ML-DSA-65 & experimental Hybrid signing/verification, Unicode canonicalization,
         tamper & wrong-key rejection, interoperability
  - A03: Crypto agility, explicit profile/version, downgrade rejection
  - A04: VAJRA continuity (stateless envelope, SHA-256, Merkle, historical ECDSA-P256,
         AuditEmitRequest.metadata compatibility)
  - A05: Tamper detection (payload, digest, signature, Merkle chain link)
  - A06: QCG distinction (SOFTWARE_CRYPTOGRAPHY != SIMULATOR / PHYSICAL_QPU)
  - A08: API security (401 unauthorized, 403 key-ownership/downgrade, 400 malformed, zero secret exposure)
  - A09: Resilience (revoked key, expired session, degraded provider HTTP 503, no silent fallback)
"""

import base64
import hashlib
import json
import sys
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, mldsa
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from insight_execution_service import app
from src.common.pqc_profiles import CryptoClassification, ExecutionDomain, ProfilePolicyError, get_profile
from src.common.pqc_provider import PQCProvider, PQCProviderError, get_pqc_provider
from src.common.service_auth import canonicalize_payload, verify_cryptographic_signature
from src.platform.vajra_pqc_adapter import (
    GENESIS_HASH,
    VAJRAPQCEvidenceAdapter,
    VAJRAPQCEvidenceEnvelope,
    _hash_pair,
)


@pytest.fixture
def provider() -> PQCProvider:
    return PQCProvider()


@pytest.fixture
def auth_headers(monkeypatch) -> dict:
    token = "test-pqc-service-token-2026"
    monkeypatch.setenv("INSIGHT_EXECUTION_TOKEN", token)
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


# ---------------------------------------------------------------------------
# A01 — ML-KEM-768 Key Establishment & FIPS 203 Implicit-Rejection Hygiene
# ---------------------------------------------------------------------------

def test_a01_ml_kem_768_key_establishment_and_key_confirmation(provider: PQCProvider):
    kp = provider.generate_keypair("PQC-ML-KEM-768", owner_service_id="qcg.platform.gateway.v1")
    pub_bytes = base64.b64decode(kp.public_key_b64)
    assert len(pub_bytes) == 1184  # NIST FIPS 203 ML-KEM-768 ek size
    assert "private" not in json.dumps(kp.to_dict()).lower()

    encap = provider.encapsulate(
        recipient_public_key_b64=kp.public_key_b64,
        caller_service_id="qcg.platform.gateway.v1",
        trace_id="trace-a01",
    )
    ct_bytes = base64.b64decode(encap.ciphertext_b64)
    assert len(ct_bytes) == 1088  # NIST FIPS 203 ML-KEM-768 ciphertext size

    decap = provider.decapsulate(
        key_id=kp.key_id,
        ciphertext_b64=encap.ciphertext_b64,
        caller_service_id="qcg.platform.gateway.v1",
        trace_id="trace-a01",
    )
    assert decap.decapsulated is True
    # FIPS 203: decapsulate MUST NOT expose implicit-rejection flag or raw shared secret
    decap_dict = decap.to_dict()
    assert "matches_encapsulation" not in decap_dict
    assert "shared_secret" not in decap_dict
    assert "secret_commitment" not in decap_dict

    # Internal test-only verification of shared-secret equality
    s_enc = provider._get_kem_session_secret_for_internal_verification(encap.session_id)
    s_dec = provider._get_kem_session_secret_for_internal_verification(decap.session_id)
    assert len(s_enc) == 32
    assert s_enc == s_dec

    # Separate context-bound HMAC-SHA256 key confirmation
    mac_res = provider.confirm_key_establishment(
        encap.session_id,
        context="trace-a01|qcg-session",
        caller_service_id="qcg.platform.gateway.v1",
    )
    assert mac_res.confirmation_mac_hex is not None
    verify_res = provider.confirm_key_establishment(
        decap.session_id,
        context="trace-a01|qcg-session",
        expected_mac_hex=mac_res.confirmation_mac_hex,
        caller_service_id="qcg.platform.gateway.v1",
    )
    assert verify_res.confirmed is True

    # Corrupted ciphertext (1-bit flip -> FIPS 203 implicit rejection produces different secret)
    bad_ct = bytes([ct_bytes[0] ^ 0x01]) + ct_bytes[1:]
    decap_bad = provider.decapsulate(
        key_id=kp.key_id,
        ciphertext_b64=base64.b64encode(bad_ct).decode("ascii"),
        caller_service_id="qcg.platform.gateway.v1",
    )
    s_bad = provider._get_kem_session_secret_for_internal_verification(decap_bad.session_id)
    assert s_bad != s_enc
    verify_bad = provider.confirm_key_establishment(
        decap_bad.session_id,
        context="trace-a01|qcg-session",
        expected_mac_hex=mac_res.confirmation_mac_hex,
        caller_service_id="qcg.platform.gateway.v1",
    )
    assert verify_bad.confirmed is False

    # Wrong-length ciphertext rejected explicitly
    with pytest.raises(PQCProviderError) as exc_info:
        provider.decapsulate(
            key_id=kp.key_id,
            ciphertext_b64=base64.b64encode(b"short").decode("ascii"),
            caller_service_id="qcg.platform.gateway.v1",
        )
    assert exc_info.value.code == "INVALID_CIPHERTEXT"


def test_a01_kem_session_expiration_and_key_custody():
    short_ttl_provider = PQCProvider(session_ttl_seconds=0)
    kp = short_ttl_provider.generate_keypair("PQC-ML-KEM-768", owner_service_id="svc.a")
    enc = short_ttl_provider.encapsulate(recipient_key_id=kp.key_id, caller_service_id="svc.a")
    time.sleep(0.01)
    with pytest.raises(PQCProviderError) as exc_exp:
        short_ttl_provider.confirm_key_establishment(enc.session_id, context="ctx", caller_service_id="svc.a")
    assert exc_exp.value.code == "SESSION_NOT_FOUND"

    # Per-key ownership enforcement: svc.b cannot decapsulate using svc.a's key
    with pytest.raises(PQCProviderError) as exc_own:
        short_ttl_provider.decapsulate(kp.key_id, enc.ciphertext_b64, caller_service_id="svc.b")
    assert exc_own.value.code == "KEY_ACCESS_DENIED"


# ---------------------------------------------------------------------------
# A02 — ML-DSA-65 Signing, Verification, Canonicalization & Interoperability
# ---------------------------------------------------------------------------

def test_a02_ml_dsa_65_sign_verify_and_interoperability(provider: PQCProvider):
    kp = provider.generate_keypair("PQC-ML-DSA-65")
    pub_bytes = base64.b64decode(kp.public_key_b64)
    assert len(pub_bytes) == 1952  # NIST FIPS 204 ML-DSA-65 pk size

    payload = {"workload_id": "wl-pqc-001", "domain": "QCG", "unicode": "सुरक्षा-2026", "step": 1}
    sig_res = provider.sign_payload(kp.key_id, payload, trace_id="trace-a02")
    sig_bytes = base64.b64decode(sig_res.signature_b64)
    assert len(sig_bytes) == 3309  # NIST FIPS 204 ML-DSA-65 signature size

    # 1. Valid verification (including key-order independence)
    reordered_payload = {"step": 1, "unicode": "सुरक्षा-2026", "domain": "QCG", "workload_id": "wl-pqc-001"}
    ver_ok = provider.verify_payload(
        reordered_payload,
        sig_res.signature_b64,
        profile_id="PQC-ML-DSA-65",
        public_key_b64=kp.public_key_b64,
        expected_digest=sig_res.payload_sha256,
    )
    assert ver_ok.verified is True

    # 2. Direct interoperability with PyCA cryptography & ICR service_auth
    canon_bytes = canonicalize_payload(payload)
    mldsa.MLDSA65PublicKey.from_public_bytes(pub_bytes).verify(sig_bytes, canon_bytes)
    assert verify_cryptographic_signature("ML-DSA-65", pub_bytes, canon_bytes, sig_bytes) is True

    # 3. Altered payload fails
    tampered_payload = {**payload, "step": 999}
    ver_tampered = provider.verify_payload(
        tampered_payload,
        sig_res.signature_b64,
        profile_id="PQC-ML-DSA-65",
        public_key_b64=kp.public_key_b64,
    )
    assert ver_tampered.verified is False

    # 4. Wrong public key fails
    other_kp = provider.generate_keypair("PQC-ML-DSA-65")
    ver_wrong_key = provider.verify_payload(
        payload,
        sig_res.signature_b64,
        profile_id="PQC-ML-DSA-65",
        public_key_b64=other_kp.public_key_b64,
    )
    assert ver_wrong_key.verified is False

    # 5. Altered signature fails
    bad_sig = bytes([sig_bytes[0] ^ 0xFF]) + sig_bytes[1:]
    ver_bad_sig = provider.verify_payload(
        payload,
        base64.b64encode(bad_sig).decode("ascii"),
        profile_id="PQC-ML-DSA-65",
        public_key_b64=kp.public_key_b64,
    )
    assert ver_bad_sig.verified is False


def test_a02_experimental_hybrid_ecdsa_p256_ml_dsa_65(provider: PQCProvider):
    profile = get_profile("HYBRID-ECDSA-P256-ML-DSA-65")
    assert profile.experimental_composite is True
    assert profile.production_approved is False

    kp = provider.generate_keypair(
        "HYBRID-ECDSA-P256-ML-DSA-65",
        minimum_classification=CryptoClassification.HYBRID.value,
    )
    payload = {"event": "hybrid-migration-test", "seq": 42}
    sig_res = provider.sign_payload(kp.key_id, payload)

    ver_ok = provider.verify_payload(
        payload,
        sig_res.signature_b64,
        profile_id="HYBRID-ECDSA-P256-ML-DSA-65",
        public_key_b64=kp.public_key_b64,
    )
    assert ver_ok.verified is True
    assert ver_ok.classification == CryptoClassification.HYBRID.value

    # Tamper payload -> fails
    ver_bad = provider.verify_payload(
        {"event": "hybrid-migration-test", "seq": 43},
        sig_res.signature_b64,
        profile_id="HYBRID-ECDSA-P256-ML-DSA-65",
        public_key_b64=kp.public_key_b64,
    )
    assert ver_bad.verified is False


# ---------------------------------------------------------------------------
# A03 — Crypto Agility & Policy-Disallowed Downgrade Rejection
# ---------------------------------------------------------------------------

def test_a03_crypto_agility_and_downgrade_rejection(provider: PQCProvider):
    with pytest.raises(ProfilePolicyError) as exc1:
        provider.generate_keypair("RSA-1024")
    assert exc1.value.code == "UNSUPPORTED_PROFILE"

    with pytest.raises(ProfilePolicyError) as exc2:
        provider.generate_keypair("PQC-ML-DSA-65", profile_version="9.9.9")
    assert exc2.value.code == "UNSUPPORTED_PROFILE_VERSION"

    with pytest.raises(ProfilePolicyError) as exc3:
        provider.generate_keypair("CLASSICAL-ECDSA-P256")
    assert exc3.value.code == "DOWNGRADE_REJECTED"

    with pytest.raises(ProfilePolicyError) as exc4:
        provider.verify_payload(
            {"x": 1},
            base64.b64encode(b"sig").decode("ascii"),
            profile_id="CLASSICAL-ECDSA-P256",
            public_key_b64=base64.b64encode(b"pk").decode("ascii"),
            allow_historical_classical_verify=False,
        )
    assert exc4.value.code == "DOWNGRADE_REJECTED"


# ---------------------------------------------------------------------------
# A04 & A05 — VAJRA Continuity (Stateless Adapter, SHA-256, Merkle, ECDSA)
# ---------------------------------------------------------------------------

def test_a04_a05_vajra_continuity_historical_ecdsa_and_tamper_detection(provider: PQCProvider):
    adapter = VAJRAPQCEvidenceAdapter(provider)

    # 1. Historical ECDSA-P256 record
    ec_priv = ec.generate_private_key(ec.SECP256R1())
    ec_pub_der = ec_priv.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    hist_payload = {"historical_record": "vajra-2025-001", "shots": 1024}
    hist_canon = canonicalize_payload(hist_payload)
    hist_digest = hashlib.sha256(hist_canon).hexdigest()
    hist_sig = ec_priv.sign(hist_canon, ec.ECDSA(hashes.SHA256()))
    hist_chain = _hash_pair(GENESIS_HASH, hist_digest)

    hist_env = VAJRAPQCEvidenceEnvelope(
        envelope_id="ev-hist-001",
        schema_version="2.1.0-pqc-adapter",
        trace_id="trace-hist-001",
        execution_domain=ExecutionDomain.SOFTWARE_CRYPTOGRAPHY.value,
        payload=hist_payload,
        canonical_digest=hist_digest,
        previous_evidence_hash=GENESIS_HASH,
        chain_hash=hist_chain,
        merkle_root=hist_chain,
        algorithm_id="ECDSA-P256",
        profile_id="CLASSICAL-ECDSA-P256",
        profile_version="1.0.0",
        classification=CryptoClassification.CLASSICAL.value,
        public_key_id="pk-hist-ecdsa",
        public_key_b64=base64.b64encode(ec_pub_der).decode("ascii"),
        signature_type="CLASSICAL_ECDSA_P256",
        signature_b64=base64.b64encode(hist_sig).decode("ascii"),
        signing_timestamp="2025-11-01T00:00:00+00:00",
        verification_outcome="SIGNED",
    )
    ok_hist, reason_hist, _ = adapter.verify_envelope(hist_env, allow_historical_classical_verify=True)
    assert ok_hist is True, reason_hist

    # 2. Stateless PQC ML-DSA-65 envelopes chained via caller-supplied previous_evidence_hash
    kp = provider.generate_keypair("PQC-ML-DSA-65")
    env1 = adapter.create_signed_envelope(kp.key_id, {"workload": "qcg-1", "result": "ok"})
    env2 = adapter.create_signed_envelope(
        kp.key_id,
        {"workload": "qcg-2", "result": "ok"},
        previous_evidence_hash=env1.chain_hash,
        prior_chain_hashes=[env1.chain_hash],
    )

    assert env2.previous_evidence_hash == env1.chain_hash
    assert env2.merkle_root == _hash_pair(env1.chain_hash, env2.chain_hash)

    # AuditEmitRequest.metadata compatibility (no extra top-level fields)
    audit_meta = env2.to_vajra_audit_metadata()
    assert audit_meta["algorithm_id"] == "ML-DSA-65"
    assert audit_meta["profile_id"] == "PQC-ML-DSA-65"
    assert "private" not in json.dumps(audit_meta).lower()

    # RetrievalProvenanceRequest compatibility (POST /api/vajra/provenance/retrieval)
    ret_req = env2.to_vajra_retrieval_provenance_payload(
        actor_id="qcg.platform.gateway.v1",
        capability_id="pqc_sign",
        dataset_id="qcg_workload_evidence",
        workflow_id="wf-001",
    )
    for req_field in ("trace_id", "actor_id", "capability_id", "dataset_id", "content_digest", "metadata"):
        assert req_field in ret_req and ret_req[req_field]
    assert ret_req["metadata"]["algorithm_id"] == "ML-DSA-65"

    ok1, r1, _ = adapter.verify_envelope(env1, expected_previous_hash=GENESIS_HASH)
    ok2, r2, _ = adapter.verify_envelope(env2, expected_previous_hash=env1.chain_hash)
    assert ok1 is True and r1 == "VERIFIED"
    assert ok2 is True and r2 == "VERIFIED"

    # 3. A05 Tamper detection: payload, digest, signature, chain link
    tampered_payload_env = VAJRAPQCEvidenceEnvelope(**{**env1.to_dict(), "payload": {"workload": "TAMPERED"}})
    ok_tp, r_tp, _ = adapter.verify_envelope(tampered_payload_env)
    assert ok_tp is False and "digest mismatch" in r_tp

    tampered_chain_env = VAJRAPQCEvidenceEnvelope(**{**env2.to_dict(), "chain_hash": "0" * 64})
    ok_tc, r_tc, _ = adapter.verify_envelope(tampered_chain_env)
    assert ok_tc is False and "chain_hash mismatch" in r_tc

    bad_sig_bytes = base64.b64decode(env1.signature_b64)
    bad_sig_b64 = base64.b64encode(bytes([bad_sig_bytes[0] ^ 0xFF]) + bad_sig_bytes[1:]).decode("ascii")
    tampered_sig_env = VAJRAPQCEvidenceEnvelope(**{**env1.to_dict(), "signature_b64": bad_sig_b64})
    ok_ts, _, _ = adapter.verify_envelope(tampered_sig_env)
    assert ok_ts is False


def test_kat_nist_fips_180_4_sha256_and_rfc_4231_hmac():
    """
    Known-Answer Tests (KAT) for deterministic primitives used in evidence
    canonicalization and KEM key confirmation:
      - NIST FIPS 180-4 SHA-256 ('abc')
      - RFC 4231 Test Case 2 HMAC-SHA256 ('Jefe' / 'what do ya want for nothing?')
    Note: cryptography==49.0.0 does not expose deterministic seed hooks for
    ML-KEM-768 or ML-DSA-65; those are validated via FIPS 203/204 parameter sizes
    and cross-module verification in test_a01_* and test_a02_*.
    """
    import hmac as _hmac

    assert (
        hashlib.sha256(b"abc").hexdigest()
        == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )
    mac = _hmac.new(b"Jefe", b"what do ya want for nothing?", hashlib.sha256).hexdigest()
    assert mac == "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843"


# ---------------------------------------------------------------------------
# A06, A08, A09 — HTTP API Security, QCG Distinction & Resilience
# ---------------------------------------------------------------------------

def test_a06_a08_a09_pqc_http_api_security_and_resilience(client: TestClient, auth_headers: dict):
    cap_resp = client.get("/api/v1/pqc/capabilities")
    assert cap_resp.status_code == 200
    cap_data = cap_resp.json()
    assert cap_data["execution_domain"] == ExecutionDomain.SOFTWARE_CRYPTOGRAPHY.value
    assert cap_data["qpu_dependency"] is False
    assert "ML-KEM-768" in cap_data["supported_algorithms"]
    assert "ML-DSA-65" in cap_data["supported_algorithms"]

    # A08: Unauthorized request denied (401)
    unauth = client.post("/api/v1/pqc/keys/generate", json={"profile_id": "PQC-ML-DSA-65"})
    assert unauth.status_code == 401

    # A08: Authorized keygen + sign + verify + KEM without exposing secrets or implicit rejection
    kg_dsa = client.post("/api/v1/pqc/keys/generate", json={"profile_id": "PQC-ML-DSA-65"}, headers=auth_headers)
    assert kg_dsa.status_code == 200
    dsa_key_id = kg_dsa.json()["key_id"]
    assert "private" not in json.dumps(kg_dsa.json()).lower()

    sign_resp = client.post(
        "/api/v1/pqc/sign",
        json={"key_id": dsa_key_id, "payload": {"msg": "hello-qsutra"}},
        headers=auth_headers,
    )
    assert sign_resp.status_code == 200
    sig_data = sign_resp.json()
    assert sig_data["execution_domain"] == ExecutionDomain.SOFTWARE_CRYPTOGRAPHY.value

    ver_resp = client.post(
        "/api/v1/pqc/verify",
        json={
            "payload": {"msg": "hello-qsutra"},
            "signature_b64": sig_data["signature_b64"],
            "profile_id": "PQC-ML-DSA-65",
            "key_id": dsa_key_id,
        },
        headers=auth_headers,
    )
    assert ver_resp.status_code == 200
    assert ver_resp.json()["verified"] is True

    # A03 via HTTP: Downgrade rejected with 403
    dg_resp = client.post(
        "/api/v1/pqc/keys/generate",
        json={"profile_id": "CLASSICAL-ECDSA-P256"},
        headers=auth_headers,
    )
    assert dg_resp.status_code == 403
    assert dg_resp.json()["detail"]["error_code"] == "DOWNGRADE_REJECTED"

    # A08: Malformed base64 rejected with 400
    bad_b64 = client.post(
        "/api/v1/pqc/verify",
        json={
            "payload": {"msg": "x"},
            "signature_b64": "!!!not-base64!!!",
            "profile_id": "PQC-ML-DSA-65",
            "key_id": dsa_key_id,
        },
        headers=auth_headers,
    )
    assert bad_b64.status_code == 400

    # A09: Unknown key returns 404
    missing_key = client.post(
        "/api/v1/pqc/sign",
        json={"key_id": "pk-does-not-exist", "payload": {"x": 1}},
        headers=auth_headers,
    )
    assert missing_key.status_code == 404

    # A01/A08: KEM via HTTP never exposes raw shared secret or implicit-rejection flag
    kg_kem = client.post("/api/v1/pqc/keys/generate", json={"profile_id": "PQC-ML-KEM-768"}, headers=auth_headers)
    assert kg_kem.status_code == 200
    kem_key_id = kg_kem.json()["key_id"]
    enc_resp = client.post(
        "/api/v1/pqc/kem/encapsulate",
        json={"recipient_key_id": kem_key_id},
        headers=auth_headers,
    )
    assert enc_resp.status_code == 200
    assert "shared_secret" not in enc_resp.json()
    dec_resp = client.post(
        "/api/v1/pqc/kem/decapsulate",
        json={
            "key_id": kem_key_id,
            "ciphertext_b64": enc_resp.json()["ciphertext_b64"],
        },
        headers=auth_headers,
    )
    assert dec_resp.status_code == 200
    assert "matches_encapsulation" not in dec_resp.json()
    assert "shared_secret" not in dec_resp.json()

    # Context-bound key confirmation endpoint
    conf1 = client.post(
        "/api/v1/pqc/kem/confirm",
        json={"session_id": enc_resp.json()["session_id"], "context": "ctx-http-1"},
        headers=auth_headers,
    )
    assert conf1.status_code == 200
    conf2 = client.post(
        "/api/v1/pqc/kem/confirm",
        json={
            "session_id": dec_resp.json()["session_id"],
            "context": "ctx-http-1",
            "expected_mac_hex": conf1.json()["confirmation_mac_hex"],
        },
        headers=auth_headers,
    )
    assert conf2.status_code == 200
    assert conf2.json()["confirmed"] is True


def test_a09_revoked_key_and_degraded_provider_resilience(provider: PQCProvider, client: TestClient, auth_headers: dict):
    kp = provider.generate_keypair("PQC-ML-DSA-65")
    provider.revoke_key(kp.key_id)
    with pytest.raises(PQCProviderError) as exc_info:
        provider.sign_payload(kp.key_id, {"test": "revoked"})
    assert exc_info.value.code == "KEY_REVOKED"

    # Health reports UP normally and DEGRADED + 503 on operations when provider is marked non-operational
    h_ok = client.get("/api/v1/pqc/health")
    assert h_ok.status_code == 200
    assert h_ok.json()["status"] == "UP"

    gp = get_pqc_provider()
    gp._operational = False
    try:
        h_deg = client.get("/api/v1/pqc/health")
        assert h_deg.status_code == 200
        assert h_deg.json()["status"] == "DEGRADED"

        sign_deg = client.post(
            "/api/v1/pqc/sign",
            json={"key_id": "any", "payload": {"x": 1}},
            headers=auth_headers,
        )
        assert sign_deg.status_code == 503
    finally:
        gp._operational = True
