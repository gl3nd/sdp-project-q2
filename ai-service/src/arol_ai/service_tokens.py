"""Short-lived internal JWTs, bound to one audience each.

Two signing schemes, so a deployment can migrate without a flag day:

* EdDSA (preferred). Each issuer signs with its own Ed25519 private key
  (``SERVICE_TOKEN_SIGNING_KEY``, with ``SERVICE_TOKEN_KEY_ID``). Verifiers
  hold only public keys (``SERVICE_TOKEN_PUBLIC_KEYS``: ``{kid: {"issuer",
  "key"}}``), so a service that can check a token cannot mint one, and a new
  key ID rotates a key without breaking tokens already in flight.
* HS256 (fallback). One shared secret per audience. Anything that can verify
  can also sign. Set ``AROL_SERVICE_TOKEN_ALGORITHM=EdDSA`` to refuse it.

Every value can also be given as a file: append ``_FILE`` to the name.
"""

import json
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
#: Allowed clock difference between services on different hosts.
CLOCK_SKEW_SECONDS = 5
_principal = ContextVar("mcp_service_principal", default={})
SERVICE_KEYS = {
    "arol-ai": "AI_SERVICE_TOKEN_KEY",
    "business-mcp": "BUSINESS_MCP_TOKEN_KEY",
    "doc-mcp": "DOC_MCP_TOKEN_KEY",
    "telemetry-mcp": "TELEMETRY_MCP_TOKEN_KEY",
}
_CLAIMS = {"require": ["iss", "aud", "sub", "iat", "exp"], "strict_aud": True}


def _setting(name: str, *, pem: bool = False) -> str:
    path = os.environ.get(f"{name}_FILE")
    if path:
        try:
            return Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    value = os.environ.get(name, "")
    # A PEM in an env file is usually written on one line with literal \n.
    return (value.replace("\\n", "\n") if pem else value).strip()


def tokens_required() -> bool:
    return os.environ.get("AROL_REQUIRE_SERVICE_TOKENS") == "1"


def eddsa_only() -> bool:
    return os.environ.get("AROL_SERVICE_TOKEN_ALGORITHM", "").upper() == "EDDSA"


def service_key(audience: str) -> str:
    return "" if eddsa_only() else _setting(SERVICE_KEYS[audience])


def signing_key() -> tuple[str, str] | None:
    key, kid = _setting("SERVICE_TOKEN_SIGNING_KEY", pem=True), _setting("SERVICE_TOKEN_KEY_ID")
    return (key, kid) if key and kid else None


def public_keys() -> dict[str, dict]:
    raw = _setting("SERVICE_TOKEN_PUBLIC_KEYS")
    if not raw:
        return {}
    try:
        keys = json.loads(raw)
    except ValueError:
        return {}
    return {
        str(kid): entry for kid, entry in keys.items()
        if isinstance(entry, dict) and isinstance(entry.get("issuer"), str)
        and isinstance(entry.get("key"), str)
    } if isinstance(keys, dict) else {}


def token_auth(audience: str) -> bool:
    """Whether calls to ``audience`` carry a service token rather than a secret."""
    return tokens_required() or bool(service_key(audience)) or signing_key() is not None


def verifier_ready(audience: str, issuers: tuple[str, ...]) -> bool:
    """Whether this service can verify tokens for ``audience`` from ``issuers``."""
    return len(service_key(audience).encode()) >= 32 or any(
        entry["issuer"] in issuers for entry in public_keys().values()
    )


def issue_service_token(audience: str, subject: dict, *, issuer: str = "arol-ai") -> str:
    now = int(time())
    claims = {**subject, "sub": subject.get("sub") or issuer, "iss": issuer, "aud": audience,
              "iat": now, "exp": now + TOKEN_LIFETIME}
    signing = signing_key()
    if signing is not None:
        key, kid = signing
        return jwt.encode(claims, key, algorithm="EdDSA", headers={"kid": kid})
    key = service_key(audience)
    if len(key.encode()) < 32:
        raise ValueError(
            "A signing key, or an audience-specific service token key of at least 32 bytes, "
            "is required."
        )
    return jwt.encode(claims, key, algorithm="HS256")


def verify_service_token(headers, audience: str, issuers: tuple[str, ...]) -> dict | None:
    authorization = headers.get("Authorization", "")
    prefix, _, token = authorization.partition(" ")
    if prefix.lower() != "bearer" or not token:
        return None
    try:
        header = jwt.get_unverified_header(token)
        if header.get("alg") == "EdDSA":
            entry = public_keys().get(str(header.get("kid")))
            # A key verifies only the issuer it was registered for.
            if entry is None or entry["issuer"] not in issuers:
                return None
            claims = jwt.decode(
                token, entry["key"], audience=audience, issuer=entry["issuer"],
                algorithms=["EdDSA"], options=_CLAIMS, leeway=CLOCK_SKEW_SECONDS,
            )
        elif header.get("alg") == "HS256":
            key = service_key(audience)
            if len(key.encode()) < 32:
                return None
            claims = jwt.decode(
                token, key, audience=audience, issuer=issuers, algorithms=["HS256"],
                options=_CLAIMS, leeway=CLOCK_SKEW_SECONDS,
            )
        else:
            return None
    except (jwt.PyJWTError, ValueError, TypeError):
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
    if token_auth(audience):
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
    if tokens_required() or service_key(audience) or public_keys():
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
