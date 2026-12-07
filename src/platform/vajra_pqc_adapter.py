"""
vajra_pqc_adapter.py — Stateless VAJRA PQC Evidence Envelope Adapter

Owner: Ganesh Vishwakarma (PQC Architecture & Cryptography)
Integration Route: QCG -> ICR PQC -> QCG existing VAJRA adapter -> VAJRA

Architectural Rule:
  - ICR does NOT maintain an independent authoritative evidence ledger.
  - VAJRA remains the sole owner of evidence persistence, replay sequence, and
    historical chain authority.
  - This adapter is a stateless envelope builder & proof/digest verifier that
    formats PQC/Hybrid/Historical-Classical signatures for QCG's existing VAJRA
    integration (`AuditEmitRequest.metadata` / `VajraClient.record_provenance`).
"""

from __future__ import annotations

import hashlib
import hmac
import uuid
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional, Tuple

from src.common.pqc_profiles import CryptoClassification, ExecutionDomain
from src.common.pqc_provider import (
    PQCProvider,
    PQCSignatureResult,
    PQCVerificationResult,
    get_pqc_provider,
)
from src.common.service_auth import canonicalize_payload


ADAPTER_SCHEMA_VERSION = "2.1.0-pqc-adapter"
GENESIS_HASH = hashlib.sha256(b"GENESIS").hexdigest()


def _hash_pair(left: str, right: str) -> str:
    """Deterministic SHA-256 Merkle pair hash matching bhiv-QCG/evidence_ledger.py."""
    return hashlib.sha256(f"{left}{right}".encode("utf-8")).hexdigest()


def compute_merkle_root(chain_hashes: List[str]) -> str:
    """Compute SHA-256 Merkle root over a caller-supplied list of chain hashes."""
    if not chain_hashes:
        return hashlib.sha256(b"EMPTY_LEDGER").hexdigest()
    level = list(chain_hashes)
    while len(level) > 1:
        next_level: List[str] = []
        for i in range(0, len(level), 2):
            left = level[i]
            right = level[i + 1] if i + 1 < len(level) else left
            next_level.append(_hash_pair(left, right))
        level = next_level
    return level[0]


@dataclass(frozen=True)
class VAJRAPQCEvidenceEnvelope:
    """
    Versioned evidence envelope bridging PQC/Hybrid/Historical-Classical signatures
    with QCG's existing VAJRA submission path.
    """
    envelope_id: str
    schema_version: str
    trace_id: str
    execution_domain: str
    payload: Dict[str, Any]
    canonical_digest: str
    previous_evidence_hash: str
    chain_hash: str
    merkle_root: str
    algorithm_id: str
    profile_id: str
    profile_version: str
    classification: str
    public_key_id: str
    public_key_b64: str
    signature_type: str
    signature_b64: str
    signing_timestamp: str
    verification_outcome: str
    migration_metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def to_vajra_audit_metadata(self) -> Dict[str, Any]:
        """
        Format PQC metadata for `bhiv-VAJRA_Blockchain/contracts/schemas.py::AuditEmitRequest.metadata`
        (which enforces extra='forbid' at the top level).
        """
        return {
            "envelope_id": self.envelope_id,
            "schema_version": self.schema_version,
            "trace_id": self.trace_id,
            "execution_domain": self.execution_domain,
            "canonical_digest": self.canonical_digest,
            "previous_evidence_hash": self.previous_evidence_hash,
            "chain_hash": self.chain_hash,
            "merkle_root": self.merkle_root,
            "algorithm_id": self.algorithm_id,
            "profile_id": self.profile_id,
            "profile_version": self.profile_version,
            "classification": self.classification,
            "public_key_id": self.public_key_id,
            "signature_type": self.signature_type,
            "signing_timestamp": self.signing_timestamp,
            "verification_outcome": self.verification_outcome,
            "migration_metadata": self.migration_metadata,
        }

    def to_vajra_retrieval_provenance_payload(
        self,
        *,
        actor_id: str,
        capability_id: str,
        dataset_id: str,
        workflow_id: Optional[str] = None,
        access_grant_ref: Optional[str] = None,
        retrieval_outcome: str = "SUCCESS",
    ) -> Dict[str, Any]:
        """
        Format envelope for QCG's `VajraClient.record_provenance()` -> VAJRA's
        `POST /api/vajra/provenance/retrieval` (`RetrievalProvenanceRequest` in
        `bhiv-VAJRA_Blockchain/core/relay-chain/api/masterdb_handlers.go`).
        """
        payload: Dict[str, Any] = {
            "trace_id": self.trace_id,
            "actor_id": actor_id,
            "capability_id": capability_id,
            "dataset_id": dataset_id,
            "content_digest": self.canonical_digest,
            "retrieval_outcome": retrieval_outcome,
            "metadata": self.to_vajra_audit_metadata(),
        }
        if workflow_id is not None:
            payload["workflow_id"] = workflow_id
        if access_grant_ref is not None:
            payload["access_grant_ref"] = access_grant_ref
        return payload


class VAJRAPQCEvidenceAdapter:
    """
    Stateless helper for building and verifying VAJRA-compatible PQC evidence
    envelopes without maintaining an authoritative ledger in ICR.
    """

    def __init__(self, provider: Optional[PQCProvider] = None) -> None:
        self._provider = provider or get_pqc_provider()

    def create_signed_envelope(
        self,
        key_id: str,
        payload: Dict[str, Any],
        *,
        previous_evidence_hash: str = GENESIS_HASH,
        prior_chain_hashes: Optional[List[str]] = None,
        profile_id: Optional[str] = None,
        minimum_classification: str = CryptoClassification.HYBRID.value,
        caller_service_id: str = "icr.internal",
        trace_id: Optional[str] = None,
        migration_metadata: Optional[Dict[str, Any]] = None,
    ) -> VAJRAPQCEvidenceEnvelope:
        sig_res: PQCSignatureResult = self._provider.sign_payload(
            key_id=key_id,
            payload=payload,
            profile_id=profile_id,
            minimum_classification=minimum_classification,
            caller_service_id=caller_service_id,
            trace_id=trace_id,
        )

        chain_hash = _hash_pair(previous_evidence_hash, sig_res.payload_sha256)
        all_hashes = list(prior_chain_hashes or []) + [chain_hash]

        return VAJRAPQCEvidenceEnvelope(
            envelope_id=f"ev-{uuid.uuid4().hex[:16]}",
            schema_version=ADAPTER_SCHEMA_VERSION,
            trace_id=sig_res.trace_id,
            execution_domain=ExecutionDomain.SOFTWARE_CRYPTOGRAPHY.value,
            payload=payload,
            canonical_digest=sig_res.payload_sha256,
            previous_evidence_hash=previous_evidence_hash,
            chain_hash=chain_hash,
            merkle_root=compute_merkle_root(all_hashes),
            algorithm_id=sig_res.algorithm_id,
            profile_id=sig_res.profile_id,
            profile_version=sig_res.profile_version,
            classification=sig_res.classification,
            public_key_id=sig_res.key_id,
            public_key_b64=sig_res.public_key_b64,
            signature_type=sig_res.signature_type,
            signature_b64=sig_res.signature_b64,
            signing_timestamp=sig_res.signing_timestamp,
            verification_outcome="SIGNED",
            migration_metadata=migration_metadata or {
                "adapter_status": "PROPOSED_BACKWARD_COMPATIBLE",
                "authoritative_ledger_owner": "VAJRA",
                "historical_ecdsa_supported": True,
                "sha256_merkle_preserved": True,
            },
        )

    def verify_envelope(
        self,
        envelope: VAJRAPQCEvidenceEnvelope,
        *,
        expected_previous_hash: Optional[str] = None,
        allow_historical_classical_verify: bool = False,
    ) -> Tuple[bool, str, Optional[PQCVerificationResult]]:
        """
        Independently verify:
          1. Canonical payload SHA-256 digest
          2. Chain link (previous_evidence_hash + digest -> chain_hash)
          3. Cryptographic signature (PQC, Hybrid, or Historical ECDSA-P256 when explicitly allowed)
        """
        canon_bytes = canonicalize_payload(envelope.payload)
        computed_digest = hashlib.sha256(canon_bytes).hexdigest()
        if not hmac.compare_digest(computed_digest, envelope.canonical_digest):
            return False, "SHA-256 canonical_digest mismatch (payload or digest tampered)", None

        if expected_previous_hash is not None and not hmac.compare_digest(
            envelope.previous_evidence_hash, expected_previous_hash
        ):
            return False, "Merkle chain link mismatch (previous_evidence_hash altered)", None

        expected_chain_hash = _hash_pair(envelope.previous_evidence_hash, envelope.canonical_digest)
        if not hmac.compare_digest(expected_chain_hash, envelope.chain_hash):
            return False, "Merkle chain_hash mismatch (chain link tampered)", None

        ver_res = self._provider.verify_payload(
            payload=envelope.payload,
            signature_b64=envelope.signature_b64,
            profile_id=envelope.profile_id,
            profile_version=envelope.profile_version,
            public_key_b64=envelope.public_key_b64,
            key_id=envelope.public_key_id,
            expected_digest=envelope.canonical_digest,
            minimum_classification=CryptoClassification.HYBRID.value,
            allow_historical_classical_verify=allow_historical_classical_verify,
            trace_id=envelope.trace_id,
        )
        if not ver_res.verified:
            return False, ver_res.reason, ver_res

        return True, "VERIFIED", ver_res
