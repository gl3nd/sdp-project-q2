"""Generate Ed25519 service-token keys for the gateway and the AI service.

Writes an env file with each issuer's private key and key ID, and the shared
public-key set every verifier reads. Private keys stay on the issuing service:
in production, put each one in that service's secret store, not in a shared
file. Key IDs carry the date, so a rotation adds a new ID next to the old one.

Usage
-----
    python scripts/generate_service_keys.py .env.service-keys

The output file must not exist yet, and must not be committed.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def _pair() -> tuple[str, str]:
    private = Ed25519PrivateKey.generate()
    private_pem = private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    public_pem = private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode()
    return private_pem, public_pem


def _one_line(pem: str) -> str:
    return pem.strip().replace("\n", "\\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.output.exists():
        print(f"{args.output} exists; refusing to overwrite keys.", file=sys.stderr)
        return 1
    stamp = dt.date.today().strftime("%Y%m%d")
    gateway_private, gateway_public = _pair()
    ai_private, ai_public = _pair()
    gateway_kid, ai_kid = f"arol-gateway-{stamp}", f"arol-ai-{stamp}"
    public = {
        gateway_kid: {"issuer": "arol-gateway", "key": gateway_public},
        ai_kid: {"issuer": "arol-ai", "key": ai_public},
    }
    lines = [
        "# Service-token keys. Private keys belong to one service each.",
        "AROL_REQUIRE_SERVICE_TOKENS=1",
        "AROL_SERVICE_TOKEN_ALGORITHM=EdDSA",
        f"GATEWAY_SERVICE_TOKEN_KEY_ID={gateway_kid}",
        f'GATEWAY_SERVICE_TOKEN_SIGNING_KEY="{_one_line(gateway_private)}"',
        f"AI_SERVICE_TOKEN_KEY_ID={ai_kid}",
        f'AI_SERVICE_TOKEN_SIGNING_KEY="{_one_line(ai_private)}"',
        f"SERVICE_TOKEN_PUBLIC_KEYS='{json.dumps(public, separators=(',', ':'))}'",
    ]
    args.output.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"wrote {args.output}; keep it out of version control")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
