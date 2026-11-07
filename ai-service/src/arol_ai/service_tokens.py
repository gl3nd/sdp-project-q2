"""Short-lived internal JWTs. A separate key is configured for each audience."""

import os
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from hmac import compare_digest
from json import loads
from pathlib import Path
from time import time

import jwt

TOKEN_LIFETIME = 60
_principal = ContextVar("mcp_service_principal", default={})
SERVICE_KEYS = {
    "arol-ai": "AI_SERVICE_TOKEN_KEY",
    "business-mcp": "BUSINESS_MCP_TOKEN_KEY",
    "doc-mcp": "DOC_MCP_TOKEN_KEY",
    "telemetry-mcp": "TELEMETRY_MCP_TOKEN_KEY",
}


def tokens_required() -> bool:
    return os.environ.get("AROL_REQUIRE_SERVICE_TOKENS") == "1"


def service_key(audience: str) -> str:
    return os.environ.get(SERVICE_KEYS[audience], "")


def issue_service_token(audience: str, subject: dict, *, issuer: str = "arol-ai") -> str:
    key = service_key(audience)
    if len(key.encode()) < 32:
        raise ValueError("An audience-specific service token key of at least 32 bytes is required.")
    now = int(time())
    return jwt.encode(
        {**subject, "sub": subject.get("sub") or issuer, "iss": issuer, "aud": audience,
         "iat": now, "exp": now + TOKEN_LIFETIME},
        key,
        algorithm="HS256",
    )


def verify_service_token(headers, audience: str, issuers: tuple[str, ...]) -> dict | None:
    authorization = headers.get("Authorization", "")
    prefix, _, token = authorization.partition(" ")
    key = service_key(audience)
    if prefix.lower() != "bearer" or len(key.encode()) < 32:
        return None
    try:
        claims = jwt.decode(
            token, key, audience=audience, issuer=issuers, algorithms=["HS256"],
            options={"require": ["iss", "aud", "sub", "iat", "exp"], "strict_aud": True},
        )
    except jwt.PyJWTError:
        return None
    if type(claims["iat"]) is not int or type(claims["exp"]) is not int:
        return None
    if not 0 < claims["exp"] - claims["iat"] <= TOKEN_LIFETIME:
        return None
    for field in ("roles", "machines"):
        items = claims.get(field)
        if items is not None and (
            not isinstance(items, list) or not all(isinstance(item, str) for item in items)
        ):
            return None
    return claims


@contextmanager
def mcp_scope(access, machine_id: str):
    token = _principal.set({
        "sub": access.user_id, "company": access.company_id,
        "visibility": access.visibility, "staff": access.is_staff,
        "machines": [machine_id],
    })
    try:
        yield
    finally:
        _principal.reset(token)


def mcp_token(audience: str) -> str:
    return issue_service_token(audience, _principal.get())


def mcp_probe_headers(audience: str) -> dict[str, str]:
    if service_key(audience) or tokens_required():
        return {"Authorization": f"Bearer {issue_service_token(audience, {})}"}
    return {"X-Arol-Mcp-Secret": os.environ.get("MCP_SHARED_SECRET", "")}


def has_domain(claims: dict, domain: str) -> bool:
    allowed = {
        "full": ("common", "operational", "commercial"),
        "technician": ("common", "operational"),
        "commercial": ("common", "commercial"),
    }
    return claims.get("staff") is True or domain in allowed.get(str(claims.get("visibility")), ())


def allows_machine(claims: dict, machine_id: str, domain: str) -> bool:
    # Look up tenancy in authoritative asset identity before touching domain records.
    # The current implementation uses the same asset manifest as the AI service.
    if not isinstance(machine_id, str):
        return False
    company = _machine_companies().get(machine_id)
    return bool(
        company and has_domain(claims, domain)
        and (claims.get("staff") is True or claims.get("company") == company)
        and machine_id in (claims.get("machines") or [])
    )


def allows_company(claims: dict, company: str, domain: str) -> bool:
    return bool(company and any(
        _machine_companies().get(machine) == company and allows_machine(claims, machine, domain)
        for machine in (claims.get("machines") or [])
    ))


def authenticate_mcp(handler, audience: str) -> bool:
    handler.mcp_claims = None
    if service_key(audience) or tokens_required():
        issuers = ("arol-ai", "arol-gateway") if audience == "telemetry-mcp" else ("arol-ai",)
        handler.mcp_claims = verify_service_token(handler.headers, audience, issuers)
        return handler.mcp_claims is not None
    secret = os.environ.get("MCP_SHARED_SECRET", "")
    return bool(secret) and compare_digest(handler.headers.get("X-Arol-Mcp-Secret", ""), secret)


def tool_arguments(message: dict) -> tuple[str, dict]:
    params = message.get("params")
    if not isinstance(params, dict):
        return "", {}
    arguments = params.get("arguments")
    name = params.get("name")
    return name if isinstance(name, str) else "", arguments if isinstance(arguments, dict) else {}


@lru_cache(maxsize=1)
def _machine_companies() -> dict[str, str]:
    path = Path(os.environ.get("MCP_ASSET_MANIFEST", "/dataset/manuals-manifest.json"))
    try:
        payload = loads(path.read_text(encoding="utf-8"))
        return {
            entry["machineId"]: entry["machine"]["companyId"]
            for entry in payload["manuals"]
        }
    except (OSError, KeyError, TypeError, ValueError):
        return {}
