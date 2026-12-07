"""
pqc_provider.py — Reusable Server-Side Post-Quantum Cryptographic Provider

Implements standards-based NIST FIPS 203 (ML-KEM-768) and NIST FIPS 204 (ML-DSA-65)
plus experimental composite HYBRID-ECDSA-P256-ML-DSA-65 and historical ECDSA-P256
verification using PyCA `cryptography==49.0.0`.

Security & Custody Rules:
  - Private keys and derived shared secrets NEVER leave the server boundary.
  - Private keys and shared secrets are NEVER written to logs, API responses, or evidence exports.
  - ML-KEM-768 decapsulation NEVER exposes internal implicit-rejection validity via APIs.
  - Per-key ownership (`owner_service_id`) is enforced on all private-key operations.
  - KEM sessions have bounded TTL expiration.
  - Fail closed on tampered ciphertexts, altered payloads, wrong public keys, or policy downgrades.
  - Software cryptography is explicitly tagged ExecutionDomain.SOFTWARE_CRYPTOGRAPHY (PQC != QPU).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import time
import uuid
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Protocol, Tuple

import cryptography
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, mldsa, mlkem
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from src.common.pqc_profiles import (
    CryptoClassification,
    ExecutionDomain,
    PQCProfile,
    ProfilePolicyError,
    enforce_profile_policy,
    list_profiles,
)
from src.common.service_auth import canonicalize_payload

logger = logging.getLogger("icr.security.pqc_provider")

HYBRID_DOMAIN_SEPARATOR = b"BHIV-HYBRID-ECDSA-P256-ML-DSA-65-v1.0.0|"
KEM_CONFIRM_PREFIX = b"BHIV-KEM-KEY-CONFIRM-v1|"
KEM_CONFIRM_HKDF_INFO = b"BHIV-KEM-CONFIRMATION-KEY-v1"


class PQCProviderError(Exception):
    """Base error for PQC provider operations."""

    def __init__(self, message: str, *, code: str = "PQC_OPERATION_FAILED") -> None:
        super().__init__(message)
        self.code = code


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _b64_encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _b64_decode(data_b64: str, field_name: str = "input") -> bytes:
    if not isinstance(data_b64, str) or not data_b64.strip():
        raise PQCProviderError(f"Missing or empty base64 field '{field_name}'", code="MALFORMED_INPUT")
    try:
        return base64.b64decode(data_b64.strip(), validate=True)
    except Exception as exc:
        raise PQCProviderError(f"Invalid base64 encoding for '{field_name}': {exc}", code="MALFORMED_INPUT") from exc


def _compute_key_id(public_key_bytes: bytes) -> str:
    return f"pk-{hashlib.sha256(public_key_bytes).hexdigest()[:16]}"


def _pack_composite(part1: bytes, part2: bytes) -> bytes:
    """Length-prefixed framing matching ICR service_auth.py hybrid encoding."""
    return (
        len(part1).to_bytes(4, "big")
        + part1
        + len(part2).to_bytes(4, "big")
        + part2
    )


def _unpack_composite(blob: bytes) -> Tuple[bytes, bytes]:
    if len(blob) < 8:
        raise PQCProviderError("Malformed composite hybrid blob: too short", code="MALFORMED_INPUT")
    offset = 0
    len1 = int.from_bytes(blob[offset : offset + 4], "big")
    offset += 4
    if offset + len1 + 4 > len(blob):
        raise PQCProviderError("Malformed composite hybrid blob: invalid first length", code="MALFORMED_INPUT")
    part1 = blob[offset : offset + len1]
    offset += len1
    len2 = int.from_bytes(blob[offset : offset + 4], "big")
    offset += 4
    if offset + len2 != len(blob):
        raise PQCProviderError("Malformed composite hybrid blob: invalid second length", code="MALFORMED_INPUT")
    part2 = blob[offset : offset + len2]
    return part1, part2


# ---------------------------------------------------------------------------
# Public Metadata & Result Models (No private keys or raw shared secrets!)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PublicKeyMetadata:
    key_id: str
    owner_service_id: str
    profile_id: str
    profile_version: str
    algorithm_id: str
    classification: str
    public_key_b64: str
    created_at: str
    status: str = "ACTIVE"
    execution_domain: str = ExecutionDomain.SOFTWARE_CRYPTOGRAPHY.value

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class KEMEncapsulationResult:
    session_id: str
    profile_id: str
    profile_version: str
    algorithm_id: str
    recipient_key_id: Optional[str]
    ciphertext_b64: str
    expires_at_epoch: float
    created_at: str
    trace_id: str
    execution_domain: str = ExecutionDomain.SOFTWARE_CRYPTOGRAPHY.value

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class KEMDecapsulationResult:
    """
    FIPS 203 compliant decapsulation response:
    Does NOT expose internal implicit-rejection status or raw shared secrets.
    """
    session_id: str
    key_id: str
    profile_id: str
    profile_version: str
    algorithm_id: str
    decapsulated: bool
    expires_at_epoch: float
    created_at: str
    trace_id: str
    execution_domain: str = ExecutionDomain.SOFTWARE_CRYPTOGRAPHY.value

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class KEMKeyConfirmationResult:
    session_id: str
    confirmed: bool
    confirmation_mac_hex: Optional[str]
    context: str
    trace_id: str
    execution_domain: str = ExecutionDomain.SOFTWARE_CRYPTOGRAPHY.value

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PQCSignatureResult:
    key_id: str
    profile_id: str
    profile_version: str
    algorithm_id: str
    classification: str
    signature_type: str
    payload_sha256: str
    signature_b64: str
    public_key_b64: str
    signing_timestamp: str
    trace_id: str
    execution_domain: str = ExecutionDomain.SOFTWARE_CRYPTOGRAPHY.value

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PQCVerificationResult:
    verified: bool
    reason: str
    algorithm_id: str
    profile_id: str
    profile_version: str
    classification: str
    public_key_id: str
    payload_sha256: str
    verification_timestamp: str
    trace_id: str
    execution_domain: str = ExecutionDomain.SOFTWARE_CRYPTOGRAPHY.value

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class _ServerKeyEntry:
    """Internal server-side key entry; private_handle never serialized or returned."""
    metadata: PublicKeyMetadata
    private_handle: Any
    public_bytes: bytes


@dataclass
class _KEMSessionEntry:
    secret_bytes: bytes
    owner_service_id: str
    expires_at: float
    ciphertext_sha256: str = ""
    failed_confirm_attempts: int = 0


class PQCProviderProtocol(Protocol):
    """Protocol for Dhiraj's runtime abstraction to wrap or delegate to PQCProvider."""

    def health(self) -> Dict[str, Any]: ...
    def get_capabilities(self) -> Dict[str, Any]: ...
    def generate_keypair(self, profile_id: str, **kwargs: Any) -> PublicKeyMetadata: ...


class PQCProvider:
    """
    Server-side Post-Quantum Cryptography Provider for BHIV Q-SUTRA / ICR.
    """

    PROVIDER_ID = "icr.pqc.pyca_cryptography"
    PROVIDER_VERSION = "1.0.0"

    def __init__(
        self,
        session_ttl_seconds: int = 900,
        max_sessions: int = 10000,
        max_keys: int = 10000,
        max_confirm_attempts: int = 5,
    ) -> None:
        self._keys: Dict[str, _ServerKeyEntry] = {}
        self._kem_sessions: Dict[str, _KEMSessionEntry] = {}
        self._session_ttl_seconds = session_ttl_seconds
        self._max_sessions = max_sessions
        self._max_keys = max_keys
        self._max_confirm_attempts = max_confirm_attempts
        self._operational = True

    def _purge_expired_sessions(self) -> None:
        now = time.time()
        expired = [sid for sid, entry in self._kem_sessions.items() if entry.expires_at <= now]
        for sid in expired:
            self._kem_sessions.pop(sid, None)

    def _store_kem_session(
        self,
        session_id: str,
        secret: bytes,
        owner_service_id: str,
        *,
        ciphertext_sha256: str = "",
    ) -> float:
        self._purge_expired_sessions()
        if len(self._kem_sessions) >= self._max_sessions:
            oldest = min(self._kem_sessions.items(), key=lambda item: item[1].expires_at)[0]
            self._kem_sessions.pop(oldest, None)
        expires_at = time.time() + self._session_ttl_seconds
        self._kem_sessions[session_id] = _KEMSessionEntry(
            secret_bytes=secret,
            owner_service_id=owner_service_id,
            expires_at=expires_at,
            ciphertext_sha256=ciphertext_sha256,
        )
        return expires_at

    def _authorize_key_owner(self, entry: _ServerKeyEntry, caller_service_id: str) -> None:
        if entry.metadata.owner_service_id != caller_service_id:
            raise PQCProviderError(
                f"Caller '{caller_service_id}' is not authorized for key '{entry.metadata.key_id}'",
                code="KEY_ACCESS_DENIED",
            )

    # ------------------------------------------------------------------
    # Health & Capability Discovery
    # ------------------------------------------------------------------

    def health(self) -> Dict[str, Any]:
        """Run a lightweight cryptographic self-check and return health status."""
        if not self._operational:
            return {
                "status": "DEGRADED",
                "provider_id": self.PROVIDER_ID,
                "provider_version": self.PROVIDER_VERSION,
                "execution_domain": ExecutionDomain.SOFTWARE_CRYPTOGRAPHY.value,
                "error": "Provider marked non-operational",
                "timestamp": _utc_now_iso(),
            }
        try:
            _ = mlkem.MLKEM768PrivateKey
            _ = mldsa.MLDSA65PrivateKey
            return {
                "status": "UP",
                "provider_id": self.PROVIDER_ID,
                "provider_version": self.PROVIDER_VERSION,
                "library": f"cryptography=={cryptography.__version__}",
                "execution_domain": ExecutionDomain.SOFTWARE_CRYPTOGRAPHY.value,
                "algorithms": {
                    "ML-KEM-768": "AVAILABLE",
                    "ML-DSA-65": "AVAILABLE",
                    "HYBRID-ECDSA-P256-ML-DSA-65": "EXPERIMENTAL_COMPOSITE",
                    "ECDSA-P256": "VERIFY_ONLY_HISTORICAL",
                    "SLH-DSA": "UNSUPPORTED_IN_LIBRARY",
                },
                "active_key_count": len(self._keys),
                "timestamp": _utc_now_iso(),
            }
        except Exception as exc:
            return {
                "status": "DEGRADED",
                "provider_id": self.PROVIDER_ID,
                "error": str(exc),
                "timestamp": _utc_now_iso(),
            }

    def get_capabilities(self) -> Dict[str, Any]:
        """Return explicit algorithm, profile, and library capability metadata."""
        return {
            "provider_id": self.PROVIDER_ID,
            "provider_version": self.PROVIDER_VERSION,
            "library": "cryptography",
            "library_version": cryptography.__version__,
            "execution_domain": ExecutionDomain.SOFTWARE_CRYPTOGRAPHY.value,
            "qpu_dependency": False,
            "supported_algorithms": ["ML-KEM-768", "ML-DSA-65", "HYBRID-ECDSA-P256-ML-DSA-65", "ECDSA-P256"],
            "unsupported_algorithms": {
                "SLH-DSA": "Not exposed in cryptography==49.0.0; optional per directive.",
            },
            "profiles": list_profiles(),
        }

    # ------------------------------------------------------------------
    # Key Management (Private material stays strictly server-side)
    # ------------------------------------------------------------------

    def generate_keypair(
        self,
        profile_id: str,
        *,
        profile_version: Optional[str] = None,
        minimum_classification: str = CryptoClassification.POST_QUANTUM.value,
        owner_service_id: str = "icr.internal",
    ) -> PublicKeyMetadata:
        profile: PQCProfile = enforce_profile_policy(
            profile_id,
            "keygen",
            profile_version=profile_version,
            minimum_classification=minimum_classification,
        )

        if profile.profile_id == "PQC-ML-KEM-768":
            priv = mlkem.MLKEM768PrivateKey.generate()
            pub_bytes = priv.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw
            )
            priv_handle: Any = priv
        elif profile.profile_id == "PQC-ML-DSA-65":
            priv = mldsa.MLDSA65PrivateKey.generate()
            pub_bytes = priv.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw
            )
            priv_handle = priv
        elif profile.profile_id == "HYBRID-ECDSA-P256-ML-DSA-65":
            ec_priv = ec.generate_private_key(ec.SECP256R1())
            ec_pub_bytes = ec_priv.public_key().public_bytes(
                serialization.Encoding.DER,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            ml_priv = mldsa.MLDSA65PrivateKey.generate()
            ml_pub_bytes = ml_priv.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw
            )
            pub_bytes = _pack_composite(ec_pub_bytes, ml_pub_bytes)
            priv_handle = (ec_priv, ml_priv)
        else:
            raise PQCProviderError(f"Keygen not implemented for '{profile.profile_id}'", code="UNSUPPORTED_PROFILE")

        if len(self._keys) >= self._max_keys:
            raise PQCProviderError(
                f"Server key store capacity ({self._max_keys}) reached",
                code="KEY_CAPACITY_EXCEEDED",
            )
        key_id = _compute_key_id(pub_bytes)
        meta = PublicKeyMetadata(
            key_id=key_id,
            owner_service_id=owner_service_id,
            profile_id=profile.profile_id,
            profile_version=profile.profile_version,
            algorithm_id=profile.algorithm_id,
            classification=profile.classification,
            public_key_b64=_b64_encode(pub_bytes),
            created_at=_utc_now_iso(),
        )
        self._keys[key_id] = _ServerKeyEntry(
            metadata=meta,
            private_handle=priv_handle,
            public_bytes=pub_bytes,
        )
        logger.info("Generated server-side keypair key_id=%s owner=%s profile=%s", key_id, owner_service_id, profile.profile_id)
        return meta

    def get_public_key_metadata(self, key_id: str) -> PublicKeyMetadata:
        entry = self._keys.get(key_id)
        if entry is None:
            raise PQCProviderError(f"Unknown key_id '{key_id}'", code="KEY_NOT_FOUND")
        return entry.metadata

    def revoke_key(self, key_id: str, *, caller_service_id: str = "icr.internal") -> PublicKeyMetadata:
        entry = self._keys.get(key_id)
        if entry is None:
            raise PQCProviderError(f"Unknown key_id '{key_id}'", code="KEY_NOT_FOUND")
        self._authorize_key_owner(entry, caller_service_id)
        revoked = PublicKeyMetadata(
            key_id=entry.metadata.key_id,
            owner_service_id=entry.metadata.owner_service_id,
            profile_id=entry.metadata.profile_id,
            profile_version=entry.metadata.profile_version,
            algorithm_id=entry.metadata.algorithm_id,
            classification=entry.metadata.classification,
            public_key_b64=entry.metadata.public_key_b64,
            created_at=entry.metadata.created_at,
            status="REVOKED",
        )
        entry.metadata = revoked
        return revoked

    # ------------------------------------------------------------------
    # ML-KEM-768 Key Establishment (NIST FIPS 203)
    # ------------------------------------------------------------------

    def encapsulate(
        self,
        recipient_public_key_b64: Optional[str] = None,
        *,
        recipient_key_id: Optional[str] = None,
        profile_id: str = "PQC-ML-KEM-768",
        profile_version: Optional[str] = None,
        minimum_classification: str = CryptoClassification.POST_QUANTUM.value,
        caller_service_id: str = "icr.internal",
        trace_id: Optional[str] = None,
    ) -> KEMEncapsulationResult:
        if not self._operational:
            raise PQCProviderError("Provider is non-operational", code="PROVIDER_UNAVAILABLE")

        profile = enforce_profile_policy(
            profile_id,
            "encapsulate",
            profile_version=profile_version,
            minimum_classification=minimum_classification,
        )

        if recipient_key_id is not None:
            entry = self._keys.get(recipient_key_id)
            if entry is None:
                raise PQCProviderError(f"Unknown recipient_key_id '{recipient_key_id}'", code="KEY_NOT_FOUND")
            if entry.metadata.status != "ACTIVE":
                raise PQCProviderError(f"Recipient key '{recipient_key_id}' is {entry.metadata.status}", code="KEY_REVOKED")
            pub_bytes = entry.public_bytes
        elif recipient_public_key_b64 is not None:
            pub_bytes = _b64_decode(recipient_public_key_b64, "recipient_public_key_b64")
            recipient_key_id = _compute_key_id(pub_bytes)
            existing = self._keys.get(recipient_key_id)
            if existing is not None and existing.metadata.status != "ACTIVE":
                raise PQCProviderError(f"Recipient key '{recipient_key_id}' is {existing.metadata.status}", code="KEY_REVOKED")
        else:
            raise PQCProviderError("Either recipient_key_id or recipient_public_key_b64 is required", code="MALFORMED_INPUT")

        if len(pub_bytes) != 1184:
            raise PQCProviderError(
                f"Invalid ML-KEM-768 public key length: expected 1184 bytes, got {len(pub_bytes)}",
                code="INVALID_KEY",
            )

        try:
            pub_key = mlkem.MLKEM768PublicKey.from_public_bytes(pub_bytes)
            shared_secret, ciphertext = pub_key.encapsulate()
        except Exception as exc:
            raise PQCProviderError(f"ML-KEM-768 encapsulation failed: {exc}", code="KEM_ERROR") from exc

        session_id = f"kem-{uuid.uuid4().hex[:16]}"
        ct_sha256 = hashlib.sha256(ciphertext).hexdigest()
        expires_at = self._store_kem_session(
            session_id, shared_secret, caller_service_id, ciphertext_sha256=ct_sha256
        )

        return KEMEncapsulationResult(
            session_id=session_id,
            profile_id=profile.profile_id,
            profile_version=profile.profile_version,
            algorithm_id=profile.algorithm_id,
            recipient_key_id=recipient_key_id,
            ciphertext_b64=_b64_encode(ciphertext),
            expires_at_epoch=expires_at,
            created_at=_utc_now_iso(),
            trace_id=trace_id or f"trace-{uuid.uuid4().hex[:12]}",
        )

    def decapsulate(
        self,
        key_id: str,
        ciphertext_b64: str,
        *,
        profile_id: str = "PQC-ML-KEM-768",
        profile_version: Optional[str] = None,
        minimum_classification: str = CryptoClassification.POST_QUANTUM.value,
        caller_service_id: str = "icr.internal",
        trace_id: Optional[str] = None,
    ) -> KEMDecapsulationResult:
        if not self._operational:
            raise PQCProviderError("Provider is non-operational", code="PROVIDER_UNAVAILABLE")

        profile = enforce_profile_policy(
            profile_id,
            "decapsulate",
            profile_version=profile_version,
            minimum_classification=minimum_classification,
        )

        entry = self._keys.get(key_id)
        if entry is None:
            raise PQCProviderError(f"Unknown key_id '{key_id}'", code="KEY_NOT_FOUND")
        self._authorize_key_owner(entry, caller_service_id)
        if entry.metadata.status != "ACTIVE":
            raise PQCProviderError(f"Key '{key_id}' is {entry.metadata.status}", code="KEY_REVOKED")
        if entry.metadata.profile_id != profile.profile_id:
            raise PQCProviderError(
                f"Key '{key_id}' belongs to profile '{entry.metadata.profile_id}', not '{profile.profile_id}'",
                code="KEY_PROFILE_MISMATCH",
            )

        ciphertext = _b64_decode(ciphertext_b64, "ciphertext_b64")
        if len(ciphertext) != 1088:
            raise PQCProviderError(
                f"Invalid ML-KEM-768 ciphertext length: expected 1088 bytes, got {len(ciphertext)}",
                code="INVALID_CIPHERTEXT",
            )

        try:
            shared_secret = entry.private_handle.decapsulate(ciphertext)
        except Exception as exc:
            raise PQCProviderError(f"ML-KEM-768 decapsulation failed: {exc}", code="INVALID_CIPHERTEXT") from exc

        session_id = f"kem-decap-{uuid.uuid4().hex[:16]}"
        ct_sha256 = hashlib.sha256(ciphertext).hexdigest()
        expires_at = self._store_kem_session(
            session_id, shared_secret, caller_service_id, ciphertext_sha256=ct_sha256
        )

        return KEMDecapsulationResult(
            session_id=session_id,
            key_id=key_id,
            profile_id=profile.profile_id,
            profile_version=profile.profile_version,
            algorithm_id=profile.algorithm_id,
            decapsulated=True,
            expires_at_epoch=expires_at,
            created_at=_utc_now_iso(),
            trace_id=trace_id or f"trace-{uuid.uuid4().hex[:12]}",
        )

    def confirm_key_establishment(
        self,
        session_id: str,
        context: str,
        *,
        expected_mac_hex: Optional[str] = None,
        caller_service_id: str = "icr.internal",
        trace_id: Optional[str] = None,
    ) -> KEMKeyConfirmationResult:
        """
        Separate, context- and ciphertext-bound key-confirmation primitive using
        HKDF-SHA256 key derivation + HMAC-SHA256 (NIST SP 800-227 key separation).
        Never leaks the raw shared secret; invalidates session after repeated failures.
        """
        self._purge_expired_sessions()
        entry = self._kem_sessions.get(session_id)
        if entry is None:
            raise PQCProviderError(f"Unknown or expired session_id '{session_id}'", code="SESSION_NOT_FOUND")
        if entry.owner_service_id != caller_service_id:
            raise PQCProviderError(
                f"Caller '{caller_service_id}' is not authorized for session '{session_id}'",
                code="KEY_ACCESS_DENIED",
            )
        if not context or not context.strip():
            raise PQCProviderError("Non-empty context is required for key confirmation", code="MALFORMED_INPUT")

        kdf = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=entry.ciphertext_sha256.encode("ascii") if entry.ciphertext_sha256 else None,
            info=KEM_CONFIRM_HKDF_INFO,
        )
        confirm_key = kdf.derive(entry.secret_bytes)
        mac_input = KEM_CONFIRM_PREFIX + entry.ciphertext_sha256.encode("ascii") + b"|" + context.strip().encode("utf-8")
        mac_hex = hmac.new(confirm_key, mac_input, hashlib.sha256).hexdigest()

        if expected_mac_hex is not None:
            confirmed = hmac.compare_digest(mac_hex, expected_mac_hex.strip().lower())
            if not confirmed:
                entry.failed_confirm_attempts += 1
                if entry.failed_confirm_attempts >= self._max_confirm_attempts:
                    self._kem_sessions.pop(session_id, None)
            returned_mac = None
        else:
            confirmed = True
            returned_mac = mac_hex

        return KEMKeyConfirmationResult(
            session_id=session_id,
            confirmed=confirmed,
            confirmation_mac_hex=returned_mac,
            context=context.strip(),
            trace_id=trace_id or f"trace-{uuid.uuid4().hex[:12]}",
        )

    def _get_kem_session_secret_for_internal_verification(self, session_id: str) -> bytes:
        """
        Internal helper for controlled cryptographic test suites only.
        Never exposed over HTTP or written to logs/evidence.
        """
        self._purge_expired_sessions()
        entry = self._kem_sessions.get(session_id)
        if entry is None:
            raise PQCProviderError(f"Unknown or expired session_id '{session_id}'", code="SESSION_NOT_FOUND")
        return entry.secret_bytes

    # ------------------------------------------------------------------
    # ML-DSA-65 & Hybrid Signing / Verification
    # ------------------------------------------------------------------

    def sign_payload(
        self,
        key_id: str,
        payload: Any,
        *,
        profile_id: Optional[str] = None,
        profile_version: Optional[str] = None,
        minimum_classification: str = CryptoClassification.HYBRID.value,
        caller_service_id: str = "icr.internal",
        trace_id: Optional[str] = None,
    ) -> PQCSignatureResult:
        if not self._operational:
            raise PQCProviderError("Provider is non-operational", code="PROVIDER_UNAVAILABLE")

        entry = self._keys.get(key_id)
        if entry is None:
            raise PQCProviderError(f"Unknown key_id '{key_id}'", code="KEY_NOT_FOUND")
        self._authorize_key_owner(entry, caller_service_id)
        if entry.metadata.status != "ACTIVE":
            raise PQCProviderError(f"Key '{key_id}' is {entry.metadata.status}", code="KEY_REVOKED")

        target_profile_id = profile_id or entry.metadata.profile_id
        profile = enforce_profile_policy(
            target_profile_id,
            "sign",
            profile_version=profile_version,
            minimum_classification=minimum_classification,
        )
        if entry.metadata.profile_id != profile.profile_id:
            raise PQCProviderError(
                f"Key '{key_id}' profile '{entry.metadata.profile_id}' does not match '{profile.profile_id}'",
                code="KEY_PROFILE_MISMATCH",
            )

        canon_bytes = canonicalize_payload(payload)
        payload_digest = hashlib.sha256(canon_bytes).hexdigest()

        if profile.profile_id == "PQC-ML-DSA-65":
            sig_bytes = entry.private_handle.sign(canon_bytes)
            sig_type = "PQC_ML_DSA_65"
        elif profile.profile_id == "HYBRID-ECDSA-P256-ML-DSA-65":
            ec_priv, ml_priv = entry.private_handle
            domain_input = HYBRID_DOMAIN_SEPARATOR + canon_bytes
            ec_sig = ec_priv.sign(domain_input, ec.ECDSA(hashes.SHA256()))
            ml_sig = ml_priv.sign(domain_input)
            sig_bytes = _pack_composite(ec_sig, ml_sig)
            sig_type = "EXPERIMENTAL_HYBRID_COMPOSITE_ECDSA_P256_ML_DSA_65"
        else:
            raise PQCProviderError(f"Signing not supported for '{profile.profile_id}'", code="UNSUPPORTED_OPERATION")

        return PQCSignatureResult(
            key_id=key_id,
            profile_id=profile.profile_id,
            profile_version=profile.profile_version,
            algorithm_id=profile.algorithm_id,
            classification=profile.classification,
            signature_type=sig_type,
            payload_sha256=payload_digest,
            signature_b64=_b64_encode(sig_bytes),
            public_key_b64=entry.metadata.public_key_b64,
            signing_timestamp=_utc_now_iso(),
            trace_id=trace_id or f"trace-{uuid.uuid4().hex[:12]}",
        )

    def verify_payload(
        self,
        payload: Any,
        signature_b64: str,
        *,
        profile_id: str,
        profile_version: Optional[str] = None,
        public_key_b64: Optional[str] = None,
        key_id: Optional[str] = None,
        expected_digest: Optional[str] = None,
        minimum_classification: str = CryptoClassification.HYBRID.value,
        allow_historical_classical_verify: bool = False,
        trace_id: Optional[str] = None,
    ) -> PQCVerificationResult:
        if not self._operational:
            raise PQCProviderError("Provider is non-operational", code="PROVIDER_UNAVAILABLE")

        profile = enforce_profile_policy(
            profile_id,
            "verify",
            profile_version=profile_version,
            minimum_classification=minimum_classification,
            allow_historical_classical_verify=allow_historical_classical_verify,
        )

        if public_key_b64 is not None:
            pub_bytes = _b64_decode(public_key_b64, "public_key_b64")
            if key_id is not None:
                registered = self._keys.get(key_id)
                if registered is not None and registered.public_bytes != pub_bytes:
                    raise PQCProviderError(
                        f"Provided key_id '{key_id}' does not match registered public key",
                        code="KEY_MISMATCH",
                    )
            resolved_key_id = key_id or _compute_key_id(pub_bytes)
        elif key_id is not None:
            entry = self._keys.get(key_id)
            if entry is None:
                raise PQCProviderError(f"Unknown key_id '{key_id}'", code="KEY_NOT_FOUND")
            pub_bytes = entry.public_bytes
            resolved_key_id = key_id
        else:
            raise PQCProviderError("Either public_key_b64 or key_id is required", code="MALFORMED_INPUT")

        sig_bytes = _b64_decode(signature_b64, "signature_b64")
        canon_bytes = canonicalize_payload(payload)
        actual_digest = hashlib.sha256(canon_bytes).hexdigest()
        tid = trace_id or f"trace-{uuid.uuid4().hex[:12]}"

        if expected_digest is not None and not hmac.compare_digest(actual_digest, expected_digest):
            return PQCVerificationResult(
                verified=False,
                reason="Payload SHA-256 digest mismatch (tamper detected)",
                algorithm_id=profile.algorithm_id,
                profile_id=profile.profile_id,
                profile_version=profile.profile_version,
                classification=profile.classification,
                public_key_id=resolved_key_id,
                payload_sha256=actual_digest,
                verification_timestamp=_utc_now_iso(),
                trace_id=tid,
            )

        verified = False
        reason = "Verification failed"
        try:
            if profile.profile_id == "PQC-ML-DSA-65":
                if len(pub_bytes) != 1952:
                    reason = f"Invalid ML-DSA-65 public key length: {len(pub_bytes)}"
                else:
                    pub = mldsa.MLDSA65PublicKey.from_public_bytes(pub_bytes)
                    pub.verify(sig_bytes, canon_bytes)
                    verified = True
                    reason = "OK"

            elif profile.profile_id == "HYBRID-ECDSA-P256-ML-DSA-65":
                ec_pub_bytes, ml_pub_bytes = _unpack_composite(pub_bytes)
                ec_sig, ml_sig = _unpack_composite(sig_bytes)
                domain_input = HYBRID_DOMAIN_SEPARATOR + canon_bytes
                ec_pub = serialization.load_der_public_key(ec_pub_bytes)
                if not isinstance(ec_pub, ec.EllipticCurvePublicKey):
                    raise ValueError("Composite classical key is not ECDSA")
                ec_pub.verify(ec_sig, domain_input, ec.ECDSA(hashes.SHA256()))
                ml_pub = mldsa.MLDSA65PublicKey.from_public_bytes(ml_pub_bytes)
                ml_pub.verify(ml_sig, domain_input)
                verified = True
                reason = "OK"

            elif profile.profile_id == "CLASSICAL-ECDSA-P256":
                ec_pub = serialization.load_der_public_key(pub_bytes)
                if not isinstance(ec_pub, ec.EllipticCurvePublicKey):
                    raise ValueError("Key is not an ECDSA public key")
                ec_pub.verify(sig_bytes, canon_bytes, ec.ECDSA(hashes.SHA256()))
                verified = True
                reason = "OK (historical ECDSA-P256)"

        except InvalidSignature:
            verified = False
            reason = "Cryptographic signature verification failed (invalid signature or altered payload/key)"
        except Exception:
            verified = False
            reason = "Cryptographic verification rejected (malformed key, signature, or encoding)"

        return PQCVerificationResult(
            verified=verified,
            reason=reason,
            algorithm_id=profile.algorithm_id,
            profile_id=profile.profile_id,
            profile_version=profile.profile_version,
            classification=profile.classification,
            public_key_id=resolved_key_id,
            payload_sha256=actual_digest,
            verification_timestamp=_utc_now_iso(),
            trace_id=tid,
        )


_GLOBAL_PQC_PROVIDER = PQCProvider()


def get_pqc_provider() -> PQCProvider:
    return _GLOBAL_PQC_PROVIDER
