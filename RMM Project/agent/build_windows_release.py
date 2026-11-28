"""Build the Windows bootstrap installer and optionally publish a signed release."""
import argparse
import re
import shutil
import ssl
import subprocess
import tempfile
from pathlib import Path

import win32crypt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from PyInstaller.__main__ import run

from prepare_release import write_release
from release_signature import version_parts

AGENT_DIR = Path(__file__).resolve().parent


def get_key(path):
    if path.exists():
        _, raw = win32crypt.CryptUnprotectData(path.read_bytes(), None, None, None, 1)
        return Ed25519PrivateKey.from_private_bytes(raw)
    path.parent.mkdir(parents=True, exist_ok=True)
    key = Ed25519PrivateKey.generate()
    protected = win32crypt.CryptProtectData(key.private_bytes_raw(), "Homelab RMM release signing key", None, None, None, 1)
    with path.open("xb") as handle:
        handle.write(protected)
    return key


def build_agent(source_version, version, directory, public_key):
    directory.mkdir()
    source = (AGENT_DIR / "windows_agent.py").read_text(encoding="utf-8")
    source = source.replace(f'VERSION = "{source_version}"', f'VERSION = "{version}"', 1)
    (directory / "windows_agent.py").write_text(source, encoding="utf-8")
    for name in ("windows_service.py", "windows_updater.py", "release_signature.py", "windows_inventory.ps1", "windows_patch_scan.ps1", "windows_patch_install.ps1"):
        shutil.copyfile(AGENT_DIR / name, directory / name)
    (directory / "update-public-key.bin").write_bytes(public_key)
    args = [
        "--log-level", "WARN", "--onefile", "--console", "--name", "HomelabRmmAgent",
        "--distpath", str(directory / "dist"), "--workpath", str(directory / "build"),
        "--specpath", str(directory),
    ]
    for name in ("windows_inventory.ps1", "windows_patch_scan.ps1", "windows_patch_install.ps1", "update-public-key.bin"):
        args.extend(["--add-data", f"{directory / name}:."])
    # Some build runtimes ship an additional SSL trust-policy file.
    policy = Path(ssl.__file__).with_name("codex-rejected-cas.pem")
    if policy.is_file():
        args.extend(["--add-data", f"{policy}:."])
    run([*args, str(directory / "windows_agent.py")])
    executable = directory / "dist" / "HomelabRmmAgent.exe"
    output = subprocess.check_output([str(executable), "--version"], text=True, timeout=30).strip()
    if output != f"Homelab RMM Agent {version}":
        raise RuntimeError("The compiled executable reported an unexpected version.")
    return executable


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--key", type=Path, required=True, help="DPAPI-protected signing key path outside this repository")
    parser.add_argument("--release-version", help="Also build and sign this version for the dashboard")
    args = parser.parse_args()
    key_path = args.key.resolve()
    if key_path.is_relative_to(AGENT_DIR.parent):
        parser.error("Keep the private signing key outside the repository.")
    source = (AGENT_DIR / "windows_agent.py").read_text(encoding="utf-8")
    source_version = re.search(r'^VERSION = "([^"]+)"', source, re.MULTILINE)[1]
    if args.release_version and version_parts(args.release_version) < version_parts(source_version):
        parser.error("The published release must be at least as new as the bootstrap build.")
    key = get_key(key_path)
    public = key.public_key().public_bytes_raw()
    pin = AGENT_DIR / "update-public-key.bin"
    if pin.exists() and pin.read_bytes() != public:
        parser.error("The signing key does not match the existing agent trust key.")
    with tempfile.TemporaryDirectory(prefix="homelab-rmm-release-") as folder:
        directory = Path(folder)
        bootstrap = build_agent(source_version, source_version, directory / "bootstrap", public)
        output = AGENT_DIR / "dist"
        output.mkdir(exist_ok=True)
        shutil.copyfile(bootstrap, output / bootstrap.name)
        pin.write_bytes(public)
        print(f"Built agent bootstrap {source_version}.")
        if args.release_version:
            release = bootstrap if args.release_version == source_version else build_agent(
                source_version, args.release_version, directory / "release", public
            )
            write_release(release, args.release_version, key, AGENT_DIR / "release")


if __name__ == "__main__":
    main()
