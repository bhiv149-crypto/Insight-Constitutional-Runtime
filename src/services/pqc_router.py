"""
pqc_router.py — FastAPI Router for the Server-Side PQC Cryptographic Service

Exposes versioned PQC endpoints under /api/v1/pqc/* on ICR's FastAPI service,
reusing ICR's existing `verify_dual_mode_auth` security boundary.

Security Rules:
  - Private keys and shared secrets are NEVER returned or logged.
  - ML-KEM decapsulation NEVER exposes implicit-rejection validity.
  - Per-key ownership (`principal.service_id`) is enforced on private-key operations.
  - Policy-disallowed downgrades and key ownership violations return HTTP 403.
  - Malformed inputs or invalid ciphertexts return HTTP 400.
  - Unknown keys/sessions return HTTP 404.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from src.common.pqc_profiles import CryptoClassification, ProfilePolicyError
from src.common.pqc_provider import PQCProviderError, get_pqc_provider
from src.common.service_auth import AuthenticatedPrincipal, verify_dual_mode_auth
from src.platform.vajra_pqc_adapter import GENESIS_HASH, VAJRAPQCEvidenceAdapter


router = APIRouter(prefix="/api/v1/pqc", tags=["PQC Cryptographic Service"])

_VAJRA_ADAPTER: Optional[VAJRAPQCEvidenceAdapter] = None


def _get_vajra_adapter() -> VAJRAPQCEvidenceAdapter:
    global _VAJRA_ADAPTER
    if _VAJRA_ADAPTER is None:
        _VAJRA_ADAPTER = VAJRAPQCEvidenceAdapter(get_pqc_provider())
    return _VAJRA_ADAPTER


def _caller_identity(principal: Any) -> str:
    if isinstance(principal, AuthenticatedPrincipal):
        return principal.service_id
    if isinstance(principal, dict):
        return str(principal.get("sub") or principal.get("service_id") or "bearer_token_principal")
    return "bearer_token_principal"


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------

class KeyGenerateRequest(BaseModel):
    profile_id: str = Field(..., description="e.g. PQC-ML-KEM-768, PQC-ML-DSA-65, HYBRID-ECDSA-P256-ML-DSA-65")
    profile_version: Optional[str] = Field(default=None)
    minimum_classification: str = Field(default=CryptoClassification.POST_QUANTUM.value)


class KEMEncapsulateRequest(BaseModel):
    recipient_key_id: Optional[str] = None
    recipient_public_key_b64: Optional[str] = None
    profile_id: str = Field(default="PQC-ML-KEM-768")
    profile_version: Optional[str] = None
    minimum_classification: str = Field(default=CryptoClassification.POST_QUANTUM.value)
    trace_id: Optional[str] = None


class KEMDecapsulateRequest(BaseModel):
    key_id: str
    ciphertext_b64: str
    profile_id: str = Field(default="PQC-ML-KEM-768")
    profile_version: Optional[str] = None
    minimum_classification: str = Field(default=CryptoClassification.POST_QUANTUM.value)
    trace_id: Optional[str] = None


class KEMConfirmRequest(BaseModel):
    session_id: str
    context: str
    expected_mac_hex: Optional[str] = None
    trace_id: Optional[str] = None


class PQCSignRequest(BaseModel):
    key_id: str
    payload: Any
    profile_id: Optional[str] = None
    profile_version: Optional[str] = None
    minimum_classification: str = Field(default=CryptoClassification.HYBRID.value)
    trace_id: Optional[str] = None


class PQCVerifyRequest(BaseModel):
    payload: Any
    signature_b64: str
    profile_id: str
    profile_version: Optional[str] = None
    public_key_b64: Optional[str] = None
    key_id: Optional[str] = None
    expected_digest: Optional[str] = None
    minimum_classification: str = Field(default=CryptoClassification.HYBRID.value)
    allow_historical_classical_verify: bool = False
    trace_id: Optional[str] = None


class VAJRAEnvelopeRequest(BaseModel):
    key_id: str
    payload: Dict[str, Any]
    previous_evidence_hash: str = Field(default=GENESIS_HASH)
    prior_chain_hashes: Optional[List[str]] = None
    profile_id: Optional[str] = None
    minimum_classification: str = Field(default=CryptoClassification.HYBRID.value)
    trace_id: Optional[str] = None


def _raise_for_pqc_error(exc: Exception) -> None:
    if isinstance(exc, ProfilePolicyError):
        status_code = 403 if exc.code == "DOWNGRADE_REJECTED" else 400
        raise HTTPException(
            status_code=status_code,
            detail={
                "error_code": exc.code,
                "message": str(exc),
                "requested_profile": exc.requested_profile,
                "policy_minimum": exc.policy_minimum,
            },
        )
    if isinstance(exc, PQCProviderError):
        if exc.code in ("KEY_NOT_FOUND", "SESSION_NOT_FOUND"):
            status_code = 404
        elif exc.code in ("KEY_REVOKED", "KEY_ACCESS_DENIED"):
            status_code = 403
        elif exc.code == "PROVIDER_UNAVAILABLE":
            status_code = 503
        else:
            status_code = 400
        raise HTTPException(
            status_code=status_code,
            detail={"error_code": exc.code, "message": str(exc)},
        )
    raise HTTPException(status_code=500, detail={"error_code": "INTERNAL_PQC_ERROR", "message": str(exc)})


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.get("/health")
async def pqc_health():
    return get_pqc_provider().health()


@router.get("/capabilities")
async def pqc_capabilities():
    return get_pqc_provider().get_capabilities()


@router.post("/keys/generate")
async def pqc_generate_keypair(
    req: KeyGenerateRequest,
    principal: Any = Depends(verify_dual_mode_auth),
):
    try:
        meta = get_pqc_provider().generate_keypair(
            req.profile_id,
            profile_version=req.profile_version,
            minimum_classification=req.minimum_classification,
            owner_service_id=_caller_identity(principal),
        )
        return meta.to_dict()
    except (ProfilePolicyError, PQCProviderError) as exc:
        _raise_for_pqc_error(exc)


@router.post("/kem/encapsulate")
async def pqc_kem_encapsulate(
    req: KEMEncapsulateRequest,
    principal: Any = Depends(verify_dual_mode_auth),
):
    try:
        res = get_pqc_provider().encapsulate(
            recipient_public_key_b64=req.recipient_public_key_b64,
            recipient_key_id=req.recipient_key_id,
            profile_id=req.profile_id,
            profile_version=req.profile_version,
            minimum_classification=req.minimum_classification,
            caller_service_id=_caller_identity(principal),
            trace_id=req.trace_id,
        )
        return res.to_dict()
    except (ProfilePolicyError, PQCProviderError) as exc:
        _raise_for_pqc_error(exc)


@router.post("/kem/decapsulate")
async def pqc_kem_decapsulate(
    req: KEMDecapsulateRequest,
    principal: Any = Depends(verify_dual_mode_auth),
):
    try:
        res = get_pqc_provider().decapsulate(
            key_id=req.key_id,
            ciphertext_b64=req.ciphertext_b64,
            profile_id=req.profile_id,
            profile_version=req.profile_version,
            minimum_classification=req.minimum_classification,
            caller_service_id=_caller_identity(principal),
            trace_id=req.trace_id,
        )
        return res.to_dict()
    except (ProfilePolicyError, PQCProviderError) as exc:
        _raise_for_pqc_error(exc)


@router.post("/kem/confirm")
async def pqc_kem_confirm(
    req: KEMConfirmRequest,
    principal: Any = Depends(verify_dual_mode_auth),
):
    try:
        res = get_pqc_provider().confirm_key_establishment(
            session_id=req.session_id,
            context=req.context,
            expected_mac_hex=req.expected_mac_hex,
            caller_service_id=_caller_identity(principal),
            trace_id=req.trace_id,
        )
        return res.to_dict()
    except (ProfilePolicyError, PQCProviderError) as exc:
        _raise_for_pqc_error(exc)


@router.post("/sign")
async def pqc_sign(
    req: PQCSignRequest,
    principal: Any = Depends(verify_dual_mode_auth),
):
    try:
        res = get_pqc_provider().sign_payload(
            key_id=req.key_id,
            payload=req.payload,
            profile_id=req.profile_id,
            profile_version=req.profile_version,
            minimum_classification=req.minimum_classification,
            caller_service_id=_caller_identity(principal),
            trace_id=req.trace_id,
        )
        return res.to_dict()
    except (ProfilePolicyError, PQCProviderError) as exc:
        _raise_for_pqc_error(exc)


@router.post("/verify")
async def pqc_verify(
    req: PQCVerifyRequest,
    principal: Any = Depends(verify_dual_mode_auth),
):
    try:
        res = get_pqc_provider().verify_payload(
            payload=req.payload,
            signature_b64=req.signature_b64,
            profile_id=req.profile_id,
            profile_version=req.profile_version,
            public_key_b64=req.public_key_b64,
            key_id=req.key_id,
            expected_digest=req.expected_digest,
            minimum_classification=req.minimum_classification,
            allow_historical_classical_verify=req.allow_historical_classical_verify,
            trace_id=req.trace_id,
        )
        return res.to_dict()
    except (ProfilePolicyError, PQCProviderError) as exc:
        _raise_for_pqc_error(exc)


@router.post("/evidence/envelope")
async def pqc_create_vajra_envelope(
    req: VAJRAEnvelopeRequest,
    principal: Any = Depends(verify_dual_mode_auth),
):
    try:
        env = _get_vajra_adapter().create_signed_envelope(
            key_id=req.key_id,
            payload=req.payload,
            previous_evidence_hash=req.previous_evidence_hash,
            prior_chain_hashes=req.prior_chain_hashes,
            profile_id=req.profile_id,
            minimum_classification=req.minimum_classification,
            caller_service_id=_caller_identity(principal),
            trace_id=req.trace_id,
        )
        return env.to_dict()
    except (ProfilePolicyError, PQCProviderError) as exc:
        _raise_for_pqc_error(exc)
