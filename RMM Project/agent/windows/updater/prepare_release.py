"""Sign an agent executable for the Homelab RMM dashboard."""
import argparse
import base64
import hashlib
import json
import subprocess
from pathlib import Path

import win32crypt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from release_signature import MAX_PACKAGE_SIZE, signed_bytes, version_parts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path)
    parser.add_argument("--key", required=True, type=Path, help="DPAPI-protected Ed25519 private key stored outside the repository")
    parser.add_argument("--output", type=Path, default=Path(__file__).resolve().parents[1] / "release")
    args = parser.parse_args()
    _, private_bytes = win32crypt.CryptUnprotectData(args.key.read_bytes(), None, None, None, 1)
    key = Ed25519PrivateKey.from_private_bytes(private_bytes)
    artifact = args.executable.resolve(strict=True)
    if not 0 < artifact.stat().st_size <= MAX_PACKAGE_SIZE:
        parser.error("Agent package is outside the supported size range.")
    version = subprocess.check_output([str(artifact), "--version"], text=True, timeout=30).strip()
    prefix = "Homelab RMM Agent "
    if not version.startswith(prefix):
        parser.error("The executable did not identify itself as the Windows agent.")
    version = version[len(prefix):]
    version_parts(version)
    write_release(artifact, version, key, args.output)


def write_release(artifact, version, key, output):
    binary = artifact.read_bytes()
    manifest = {
        "product": "HomelabRmmAgent-windows-x64",
        "version": version,
        "sha256": hashlib.sha256(binary).hexdigest(),
        "size": len(binary),
    }
    signed = {"manifest": manifest, "signature": base64.b64encode(key.sign(signed_bytes(manifest))).decode("ascii")}
    output.mkdir(parents=True, exist_ok=True)
    (output / "HomelabRmmAgent.exe").write_bytes(binary)
    (output / "manifest.json").write_text(json.dumps(signed), encoding="utf-8")
    print(f"Signed agent release {version} in {output}")


if __name__ == "__main__":
    main()
