import base64
import json
import re

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

MAX_PACKAGE_SIZE = 64 * 1024 * 1024


def version_parts(version):
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,4}){2}", version):
        raise ValueError("Invalid agent version")
    return tuple(map(int, version.split(".")))


def signed_bytes(manifest):
    return json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("ascii")


def verify_manifest(envelope, public_key):
    if not isinstance(envelope, dict) or set(envelope) != {"manifest", "signature"}:
        raise ValueError("Invalid release envelope")
    manifest = envelope["manifest"]
    if not isinstance(manifest, dict) or set(manifest) != {"version", "sha256", "size", "product"}:
        raise ValueError("Invalid release manifest")
    version_parts(manifest["version"])
    if manifest["product"] != "HomelabRmmAgent-windows-x64":
        raise ValueError("Unexpected agent product")
    if not isinstance(manifest["sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", manifest["sha256"]):
        raise ValueError("Invalid package digest")
    if type(manifest["size"]) is not int or not 0 < manifest["size"] <= MAX_PACKAGE_SIZE:
        raise ValueError("Invalid package size")
    if not isinstance(envelope["signature"], str) or len(envelope["signature"]) != 88:
        raise ValueError("Invalid release signature")
    signature = base64.b64decode(envelope["signature"], validate=True)
    Ed25519PublicKey.from_public_bytes(public_key).verify(signature, signed_bytes(manifest))
    return manifest
