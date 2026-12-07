"""
test_pqc_kat_and_security.py — NIST ACVP Known-Answer Tests & Security Regression Suite

Verifies:
  1. Authoritative NIST ACVP-Server FIPS 203 (ML-KEM-768) KeyGen & encapsulationKeyCheck KATs.
  2. ML-KEM-768 FIPS 203 implicit rejection behavior (deterministic pseudorandom secret on tampered ciphertext).
  3. Authoritative NIST ACVP-Server FIPS 204 (ML-DSA-65) KeyGen & SigVer (positive + negative) KATs.
  4. Security audit regressions:
     - SIMULATED_DILITHIUM fail-closed rejection in service_auth.verify_cryptographic_signature
     - HKDF-SHA256 + ciphertext-bound KEM key confirmation & brute-force attempt lockout
     - Revoked key rejection when encapsulate() is called with recipient_public_key_b64
     - key_id / public_key_b64 consistency enforcement in verify_payload()
     - PQCProvider max_keys capacity bound
"""

import base64
import json
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric import mldsa, mlkem

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.common.pqc_provider import PQCProvider, PQCProviderError
from src.common.service_auth import verify_cryptographic_signature

VECTOR_FILE = PROJECT_ROOT / "tests" / "vectors" / "nist_acvp_fips203_204_mlkem768_mldsa65.json"


@pytest.fixture(scope="module")
def acvp_vectors() -> dict:
    return json.loads(VECTOR_FILE.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# NIST FIPS 203 (ML-KEM-768) ACVP Known-Answer Tests & Implicit Rejection
# ---------------------------------------------------------------------------

def test_acvp_fips203_ml_kem_768_keygen_kat(acvp_vectors: dict):
    vectors = acvp_vectors["mlkem_keygen"]
    assert len(vectors) >= 2
    for vec in vectors:
        seed = bytes.fromhex(vec["d"] + vec["z"])
        assert len(seed) == 64
        priv = mlkem.MLKEM768PrivateKey.from_seed_bytes(seed)
        ek = priv.public_key().public_bytes_raw()
        assert ek == bytes.fromhex(vec["ek"]), f"ML-KEM-768 KeyGen KAT failed tcId={vec['tcId']}"


def test_acvp_fips203_ml_kem_768_encap_key_check_kat(acvp_vectors: dict):
    vectors = acvp_vectors["mlkem_ek_check"]
    assert len(vectors) >= 2
    for vec in vectors:
        ek_bytes = bytes.fromhex(vec["ek"])
        if vec["testPassed"]:
            pub = mlkem.MLKEM768PublicKey.from_public_bytes(ek_bytes)
            assert len(pub.public_bytes_raw()) == 1184
        else:
            with pytest.raises(Exception):
                mlkem.MLKEM768PublicKey.from_public_bytes(ek_bytes)


def test_fips203_ml_kem_768_implicit_rejection_deterministic():
    provider = PQCProvider()
    kp = provider.generate_keypair("PQC-ML-KEM-768", owner_service_id="svc-a")
    encap = provider.encapsulate(recipient_key_id=kp.key_id, caller_service_id="svc-b")

    ct = bytearray(base64.b64decode(encap.ciphertext_b64))
    ct[0] ^= 0x01  # Tamper ciphertext
    tampered_ct_b64 = base64.b64encode(bytes(ct)).decode("ascii")

    # FIPS 203 implicit rejection: decapsulate succeeds without error, but derives pseudorandom K' != K
    decap1 = provider.decapsulate(kp.key_id, tampered_ct_b64, caller_service_id="svc-a")
    decap2 = provider.decapsulate(kp.key_id, tampered_ct_b64, caller_service_id="svc-a")
    assert decap1.decapsulated is True

    k_enc = provider._get_kem_session_secret_for_internal_verification(encap.session_id)
    k_bad1 = provider._get_kem_session_secret_for_internal_verification(decap1.session_id)
    k_bad2 = provider._get_kem_session_secret_for_internal_verification(decap2.session_id)
    assert len(k_bad1) == 32
    assert k_bad1 == k_bad2  # Deterministic implicit rejection
    assert k_bad1 != k_enc   # Differs from encapsulated shared secret

    # Key confirmation must fail against the original encapsulator MAC
    conf_enc = provider.confirm_key_establishment(encap.session_id, "ctx-implicit", caller_service_id="svc-b")
    conf_bad = provider.confirm_key_establishment(
        decap1.session_id,
        "ctx-implicit",
        expected_mac_hex=conf_enc.confirmation_mac_hex,
        caller_service_id="svc-a",
    )
    assert conf_bad.confirmed is False


# ---------------------------------------------------------------------------
# NIST FIPS 204 (ML-DSA-65) ACVP Known-Answer Tests
# ---------------------------------------------------------------------------

def test_acvp_fips204_ml_dsa_65_keygen_kat(acvp_vectors: dict):
    vectors = acvp_vectors["mldsa_keygen"]
    assert len(vectors) >= 2
    for vec in vectors:
        seed = bytes.fromhex(vec["seed"])
        assert len(seed) == 32
        priv = mldsa.MLDSA65PrivateKey.from_seed_bytes(seed)
        pk = priv.public_key().public_bytes_raw()
        assert pk == bytes.fromhex(vec["pk"]), f"ML-DSA-65 KeyGen KAT failed tcId={vec['tcId']}"


def test_acvp_fips204_ml_dsa_65_sigver_kat(acvp_vectors: dict):
    vectors = acvp_vectors["mldsa_sigver"]
    assert len(vectors) >= 4
    for vec in vectors:
        pub = mldsa.MLDSA65PublicKey.from_public_bytes(bytes.fromhex(vec["pk"]))
        sig = bytes.fromhex(vec["signature"])
        if vec["externalMu"]:
            mu = bytes.fromhex(vec["mu"])
            if vec["testPassed"]:
                pub.verify_mu(sig, mu)
            else:
                with pytest.raises(Exception):
                    pub.verify_mu(sig, mu)
        else:
            msg = bytes.fromhex(vec["message"])
            ctx = bytes.fromhex(vec["context"]) if vec.get("context") else None
            if vec["testPassed"]:
                pub.verify(sig, msg, ctx)
            else:
                with pytest.raises(Exception):
                    pub.verify(sig, msg, ctx)


# ---------------------------------------------------------------------------
# Security Audit Regressions
# ---------------------------------------------------------------------------

def test_security_simulated_dilithium_fails_closed():
    fake_sig = b"\x00" * 32
    assert verify_cryptographic_signature("CRYSTALS-Dilithium (simulated)", b"pk", b"msg", fake_sig) is False
    assert verify_cryptographic_signature("SIMULATED_DILITHIUM", b"pk", b"msg", fake_sig) is False
    assert verify_cryptographic_signature("DILITHIUM", b"pk", b"msg", fake_sig) is False


def test_security_kem_confirm_ciphertext_binding_and_attempt_lockout():
    provider = PQCProvider(max_confirm_attempts=3)
    kp = provider.generate_keypair("PQC-ML-KEM-768", owner_service_id="svc-a")
    enc1 = provider.encapsulate(recipient_key_id=kp.key_id, caller_service_id="svc-b")
    enc2 = provider.encapsulate(recipient_key_id=kp.key_id, caller_service_id="svc-b")

    # Cross-session MAC transplant with same context must fail (ciphertext-bound HKDF)
    mac1 = provider.confirm_key_establishment(enc1.session_id, "shared-ctx", caller_service_id="svc-b")
    cross = provider.confirm_key_establishment(
        enc2.session_id,
        "shared-ctx",
        expected_mac_hex=mac1.confirmation_mac_hex,
        caller_service_id="svc-b",
    )
    assert cross.confirmed is False

    # Repeated failed verification attempts invalidate the session
    for _ in range(2):
        r = provider.confirm_key_establishment(
            enc2.session_id, "shared-ctx", expected_mac_hex="00" * 32, caller_service_id="svc-b"
        )
        assert r.confirmed is False

    with pytest.raises(PQCProviderError) as exc:
        provider.confirm_key_establishment(enc2.session_id, "shared-ctx", caller_service_id="svc-b")
    assert exc.value.code == "SESSION_NOT_FOUND"


def test_security_encapsulate_rejects_revoked_key_by_public_key():
    provider = PQCProvider()
    kp = provider.generate_keypair("PQC-ML-KEM-768", owner_service_id="svc-a")
    provider.revoke_key(kp.key_id, caller_service_id="svc-a")
    with pytest.raises(PQCProviderError) as exc:
        provider.encapsulate(recipient_public_key_b64=kp.public_key_b64, caller_service_id="svc-b")
    assert exc.value.code == "KEY_REVOKED"


def test_security_verify_rejects_mismatched_key_id_and_public_key():
    provider = PQCProvider()
    kp1 = provider.generate_keypair("PQC-ML-DSA-65")
    kp2 = provider.generate_keypair("PQC-ML-DSA-65")
    sig = provider.sign_payload(kp1.key_id, {"x": 1})
    with pytest.raises(PQCProviderError) as exc:
        provider.verify_payload(
            {"x": 1},
            sig.signature_b64,
            profile_id="PQC-ML-DSA-65",
            key_id=kp2.key_id,
            public_key_b64=kp1.public_key_b64,
        )
    assert exc.value.code == "KEY_MISMATCH"


def test_security_provider_max_keys_bound():
    provider = PQCProvider(max_keys=2)
    provider.generate_keypair("PQC-ML-DSA-65")
    provider.generate_keypair("PQC-ML-DSA-65")
    with pytest.raises(PQCProviderError) as exc:
        provider.generate_keypair("PQC-ML-DSA-65")
    assert exc.value.code == "KEY_CAPACITY_EXCEEDED"
