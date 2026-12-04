"""
pqc_profiles.py — Versioned Cryptographic Profiles & Downgrade Policy Engine

Defines explicit, versioned cryptographic profiles for BHIV Q-SUTRA:
  - CLASSICAL-ECDSA-P256 (v1.0.0) — historical verification only under PQC policy
  - PQC-ML-KEM-768 (v1.0.0)       — NIST FIPS 203 key establishment
  - PQC-ML-DSA-65 (v1.0.0)        — NIST FIPS 204 digital signatures
  - HYBRID-ECDSA-P256-ML-DSA-65 (v1.0.0) — composite dual-signature migration profile

Enforces explicit policy-disallowed downgrade rejection (A03) and maintains
strict separation between software cryptography and quantum circuit execution (A06).
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple


class CryptoClassification(str, Enum):
    """Cryptographic security posture classification."""
    CLASSICAL = "CLASSICAL"
    HYBRID = "HYBRID"
    POST_QUANTUM = "POST_QUANTUM"


class ExecutionDomain(str, Enum):
    """Explicitly separates software PQC from quantum circuit simulation/QPU."""
    SOFTWARE_CRYPTOGRAPHY = "SOFTWARE_CRYPTOGRAPHY"


_CLASSIFICATION_RANK: Dict[str, int] = {
    CryptoClassification.CLASSICAL.value: 1,
    CryptoClassification.HYBRID.value: 2,
    CryptoClassification.POST_QUANTUM.value: 3,
}


class ProfilePolicyError(ValueError):
    """Raised when a requested cryptographic profile or version violates policy."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "PROFILE_POLICY_VIOLATION",
        requested_profile: Optional[str] = None,
        requested_version: Optional[str] = None,
        policy_minimum: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.requested_profile = requested_profile
        self.requested_version = requested_version
        self.policy_minimum = policy_minimum


@dataclass(frozen=True)
class PQCProfile:
    """Immutable specification of a versioned cryptographic profile."""
    profile_id: str
    profile_version: str
    algorithm_id: str
    classification: str
    nist_standard: str
    supported_operations: Tuple[str, ...]
    public_key_bytes: Optional[int]
    signature_or_ciphertext_bytes: Optional[int]
    verify_only_under_pqc_policy: bool = False
    deprecated_for_new_operations: bool = False
    experimental_composite: bool = False
    production_approved: bool = True
    execution_domain: str = ExecutionDomain.SOFTWARE_CRYPTOGRAPHY.value
    notes: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Canonical Profile Registry
# ---------------------------------------------------------------------------

PROFILE_REGISTRY: Dict[str, PQCProfile] = {
    "PQC-ML-KEM-768": PQCProfile(
        profile_id="PQC-ML-KEM-768",
        profile_version="1.0.0",
        algorithm_id="ML-KEM-768",
        classification=CryptoClassification.POST_QUANTUM.value,
        nist_standard="NIST FIPS 203",
        supported_operations=("keygen", "encapsulate", "decapsulate"),
        public_key_bytes=1184,
        signature_or_ciphertext_bytes=1088,
        notes="Primary post-quantum key encapsulation mechanism (Category 3).",
    ),
    "PQC-ML-DSA-65": PQCProfile(
        profile_id="PQC-ML-DSA-65",
        profile_version="1.0.0",
        algorithm_id="ML-DSA-65",
        classification=CryptoClassification.POST_QUANTUM.value,
        nist_standard="NIST FIPS 204",
        supported_operations=("keygen", "sign", "verify"),
        public_key_bytes=1952,
        signature_or_ciphertext_bytes=3309,
        notes="Primary post-quantum digital signature algorithm (Category 3).",
    ),
    "HYBRID-ECDSA-P256-ML-DSA-65": PQCProfile(
        profile_id="HYBRID-ECDSA-P256-ML-DSA-65",
        profile_version="1.0.0",
        algorithm_id="HYBRID-ECDSA-P256-ML-DSA-65",
        classification=CryptoClassification.HYBRID.value,
        nist_standard="NON_STANDARD_COMPOSITE_MIGRATION_PROPOSAL (ECDSA-P256 + FIPS 204 ML-DSA-65)",
        supported_operations=("keygen", "sign", "verify"),
        public_key_bytes=None,  # Length-prefixed composite: 4B len + DER(P-256) + 4B len + raw(ML-DSA-65)
        signature_or_ciphertext_bytes=None,  # Length-prefixed composite: 4B len + DER(ECDSA) + 4B len + raw(ML-DSA-65)
        experimental_composite=True,
        production_approved=False,
        notes=(
            "Experimental composite dual-signature migration profile (not a standardized IETF/NIST "
            "hybrid). Uses domain-separated input; both ECDSA-P256 (SHA-256) and ML-DSA-65 must verify."
        ),
    ),
    "CLASSICAL-ECDSA-P256": PQCProfile(
        profile_id="CLASSICAL-ECDSA-P256",
        profile_version="1.0.0",
        algorithm_id="ECDSA-P256",
        classification=CryptoClassification.CLASSICAL.value,
        nist_standard="FIPS 186-5 / SEC 1 secp256r1",
        supported_operations=("verify",),
        public_key_bytes=None,  # DER SubjectPublicKeyInfo
        signature_or_ciphertext_bytes=None,  # DER ASN.1 ECDSA signature
        verify_only_under_pqc_policy=True,
        deprecated_for_new_operations=True,
        notes=(
            "Retained exclusively for historical VAJRA/QCG record verification during "
            "migration. Rejected for new signing or KEM operations when PQC policy is active."
        ),
    ),
}


def get_profile(profile_id: str, profile_version: Optional[str] = None) -> PQCProfile:
    """
    Resolve a cryptographic profile by ID and optional version.
    Fails closed on unknown profile ID or mismatched version.
    """
    profile = PROFILE_REGISTRY.get(profile_id)
    if profile is None:
        raise ProfilePolicyError(
            f"Unsupported cryptographic profile: '{profile_id}'",
            code="UNSUPPORTED_PROFILE",
            requested_profile=profile_id,
            requested_version=profile_version,
        )
    if profile_version is not None and profile_version != profile.profile_version:
        raise ProfilePolicyError(
            (
                f"Profile version mismatch for '{profile_id}': "
                f"requested '{profile_version}', supported '{profile.profile_version}'"
            ),
            code="UNSUPPORTED_PROFILE_VERSION",
            requested_profile=profile_id,
            requested_version=profile_version,
        )
    return profile


def enforce_profile_policy(
    profile_id: str,
    operation: str,
    *,
    profile_version: Optional[str] = None,
    minimum_classification: str = CryptoClassification.POST_QUANTUM.value,
    allow_historical_classical_verify: bool = False,
) -> PQCProfile:
    """
    Validate that the requested profile supports `operation` and satisfies
    `minimum_classification` without silent downgrade.

    Raises ProfilePolicyError on any policy violation or downgrade attempt.
    """
    profile = get_profile(profile_id, profile_version=profile_version)

    op = operation.lower().strip()
    if op not in profile.supported_operations:
        # Check if this is a classical profile attempting a new operation
        if profile.deprecated_for_new_operations:
            raise ProfilePolicyError(
                (
                    f"Policy-disallowed downgrade: profile '{profile_id}' is classical/historical-only "
                    f"and cannot be used for '{op}'."
                ),
                code="DOWNGRADE_REJECTED",
                requested_profile=profile_id,
                requested_version=profile.profile_version,
                policy_minimum=minimum_classification,
            )
        raise ProfilePolicyError(
            f"Operation '{op}' is not supported by profile '{profile_id}'.",
            code="UNSUPPORTED_OPERATION",
            requested_profile=profile_id,
            requested_version=profile.profile_version,
            policy_minimum=minimum_classification,
        )

    # Historical classical verification is explicitly permitted only when flagged
    if (
        op == "verify"
        and profile.classification == CryptoClassification.CLASSICAL.value
        and allow_historical_classical_verify
    ):
        return profile

    min_rank = _CLASSIFICATION_RANK.get(minimum_classification)
    if min_rank is None:
        raise ProfilePolicyError(
            f"Invalid policy minimum classification: '{minimum_classification}'",
            code="INVALID_POLICY",
            policy_minimum=minimum_classification,
        )

    actual_rank = _CLASSIFICATION_RANK.get(profile.classification, 0)
    if actual_rank < min_rank:
        raise ProfilePolicyError(
            (
                f"Policy-disallowed downgrade: profile '{profile_id}' has classification "
                f"'{profile.classification}', below required minimum '{minimum_classification}'."
            ),
            code="DOWNGRADE_REJECTED",
            requested_profile=profile_id,
            requested_version=profile.profile_version,
            policy_minimum=minimum_classification,
        )

    return profile


def list_profiles() -> List[Dict[str, Any]]:
    """Return serializable metadata for all registered profiles."""
    return [p.to_dict() for p in PROFILE_REGISTRY.values()]
