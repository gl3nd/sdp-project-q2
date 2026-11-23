import json
import os
import shutil
import subprocess
from pathlib import Path
from time import time

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from arol_ai import service_tokens
from arol_ai.service_tokens import issue_service_token, verify_service_token

GATEWAY = Path(__file__).resolve().parents[2] / "gateway-service" / "src" / "service-tokens.js"
HS_KEY = "h" * 40


def _pem_pair():
    private = Ed25519PrivateKey.generate()
    private_pem = private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    public_pem = private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode()
    return private_pem, public_pem


@pytest.fixture
def keys(monkeypatch):
    for name in ("AROL_SERVICE_TOKEN_ALGORITHM", "SERVICE_TOKEN_SIGNING_KEY",
                 "SERVICE_TOKEN_KEY_ID", "SERVICE_TOKEN_PUBLIC_KEYS",
                 *service_tokens.SERVICE_KEYS.values()):
        monkeypatch.delenv(name, raising=False)
    ai_private, ai_public = _pem_pair()
    gateway_private, gateway_public = _pem_pair()
    monkeypatch.setenv("SERVICE_TOKEN_PUBLIC_KEYS", json.dumps({
        "ai-1": {"issuer": "arol-ai", "key": ai_public},
        "gw-1": {"issuer": "arol-gateway", "key": gateway_public},
    }))

    def sign_as_ai():
        # PEMs in env files are written on one line with literal \n.
        monkeypatch.setenv("SERVICE_TOKEN_SIGNING_KEY", ai_private.replace("\n", "\\n"))
        monkeypatch.setenv("SERVICE_TOKEN_KEY_ID", "ai-1")

    return {"sign_as_ai": sign_as_ai, "gateway_private": gateway_private}


def _headers(token):
    return {"Authorization": f"Bearer {token}"}


def test_eddsa_token_round_trip_with_key_id(keys):
    keys["sign_as_ai"]()
    token = issue_service_token("business-mcp", {"sub": "USR-1", "machines": ["MCH-0004"]})
    assert jwt.get_unverified_header(token) == {"alg": "EdDSA", "kid": "ai-1", "typ": "JWT"}
    claims = verify_service_token(_headers(token), "business-mcp", ("arol-ai",))
    assert claims["sub"] == "USR-1"


def test_a_key_verifies_only_its_own_issuer(keys, monkeypatch):
    keys["sign_as_ai"]()
    # Register the AI service's key under the gateway's key ID.
    token = issue_service_token("arol-ai", {}, issuer="arol-gateway")
    forged = jwt.encode(
        jwt.decode(token, options={"verify_signature": False}),
        service_tokens.signing_key()[0], algorithm="EdDSA", headers={"kid": "gw-1"},
    )
    assert verify_service_token(_headers(forged), "arol-ai", ("arol-gateway",)) is None
    # And a correctly signed token from the wrong issuer is refused too.
    assert verify_service_token(_headers(token), "arol-ai", ("arol-gateway",)) is None


def test_verifiers_without_a_signing_key_cannot_mint(keys):
    with pytest.raises(ValueError):
        issue_service_token("business-mcp", {})


def test_wrong_audience_and_expired_tokens_are_refused(keys, monkeypatch):
    keys["sign_as_ai"]()
    token = issue_service_token("doc-mcp", {})
    assert verify_service_token(_headers(token), "business-mcp", ("arol-ai",)) is None
    past = int(time()) - 120
    expired = jwt.encode(
        {"sub": "x", "iss": "arol-ai", "aud": "doc-mcp", "iat": past, "exp": past + 60},
        service_tokens.signing_key()[0], algorithm="EdDSA", headers={"kid": "ai-1"},
    )
    assert verify_service_token(_headers(expired), "doc-mcp", ("arol-ai",)) is None


def test_small_clock_skew_is_tolerated(keys):
    keys["sign_as_ai"]()
    ahead = int(time()) + 3
    token = jwt.encode(
        {"sub": "x", "iss": "arol-ai", "aud": "doc-mcp", "iat": ahead, "exp": ahead + 60},
        service_tokens.signing_key()[0], algorithm="EdDSA", headers={"kid": "ai-1"},
    )
    assert verify_service_token(_headers(token), "doc-mcp", ("arol-ai",)) is not None


def test_hs256_is_refused_in_eddsa_only_mode(keys, monkeypatch):
    monkeypatch.setenv("BUSINESS_MCP_TOKEN_KEY", HS_KEY)
    token = issue_service_token("business-mcp", {})
    assert verify_service_token(_headers(token), "business-mcp", ("arol-ai",)) is not None
    monkeypatch.setenv("AROL_SERVICE_TOKEN_ALGORITHM", "EdDSA")
    assert verify_service_token(_headers(token), "business-mcp", ("arol-ai",)) is None


def test_none_algorithm_is_refused(keys):
    token = jwt.encode({"sub": "x", "iss": "arol-ai", "aud": "doc-mcp"}, None, algorithm="none")
    assert verify_service_token(_headers(token), "doc-mcp", ("arol-ai",)) is None


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_gateway_eddsa_tokens_verify_in_python(keys, monkeypatch):
    script = (
        f"const m = await import({json.dumps(GATEWAY.as_uri())});"
        "const h = m.serviceAuthorization('arol-ai', {subject: 'USR-9', roles: ['operator'],"
        " machineIds: ['MCH-0004'], hasMachineRestriction: true, companyId: 'CMP-003'}, 'MCH-0004');"
        "process.stdout.write(h.Authorization);"
    )
    env = {
        **os.environ,
        "GATEWAY_SERVICE_TOKEN_SIGNING_KEY": keys["gateway_private"].replace("\n", "\\n"),
        "GATEWAY_SERVICE_TOKEN_KEY_ID": "gw-1",
    }
    authorization = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True, text=True, env=env, timeout=30, check=True,
    ).stdout
    claims = verify_service_token(
        {"Authorization": authorization}, "arol-ai", ("arol-gateway",)
    )
    assert claims is not None
    assert (claims["sub"], claims["machines"]) == ("USR-9", ["MCH-0004"])
