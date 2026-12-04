"""Replace Zensical's floating CDN URL with a verified, same-origin Mermaid bundle."""
import argparse
import base64
import hashlib
import io
import tarfile
from pathlib import Path
from urllib.request import urlopen

VERSION = "12.4.1"
INTEGRITY = "8uCLCSeow+N6CrNzAB54lbNFipC1DOPXZeOTeSlfvJaNUohg0A9eebmJNxs4Ik/OyEDqmF2thvyCzkwkmNnTtg=="
TARBALL_URL = f"https://registry.npmjs.org/mermaid/-/mermaid-{VERSION}.tgz"
CDN = '"https://unpkg.com/mermaid@12/dist/mermaid.min.js"'
ASSETS = Path("assets/javascripts")
BUNDLE = f"mermaid-{VERSION}.min.js"
LOCAL = f'new URL("{(ASSETS / BUNDLE).as_posix()}", __md_scope).href'
LIMIT = 32 * 1024 * 1024


def package_files(tarball):
    if not 0 < len(tarball) <= LIMIT:
        raise ValueError("Mermaid tarball size is outside the expected limit")
    if base64.b64encode(hashlib.sha512(tarball).digest()).decode() != INTEGRITY:
        raise ValueError("Mermaid tarball did not match pinned SHA-512 integrity")
    with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as archive:
        files = []
        for name in ("package/dist/mermaid.min.js", "package/LICENSE"):
            member = archive.getmember(name)
            if not member.isfile() or not 0 < member.size <= LIMIT:
                raise ValueError(f"Unexpected Mermaid package entry {name}")
            with archive.extractfile(member) as stream:
                files.append(stream.read())
        return files


def install(site, tarball_path):
    assets = site / ASSETS
    hits = []
    for path in assets.glob("bundle.*.js"):
        source = path.read_text(encoding="utf-8")
        if CDN in source or LOCAL in source:
            hits.append((path, source))
    if len(hits) != 1 or hits[0][1].count(CDN) + hits[0][1].count(LOCAL) != 1:
        raise ValueError("Expected one Mermaid loader in the Zensical bundle")
    if tarball_path:
        with tarball_path.open("rb") as stream:
            tarball = stream.read(LIMIT + 1)
    else:
        with urlopen(TARBALL_URL, timeout=30) as stream:
            tarball = stream.read(LIMIT + 1)
    javascript, license_text = package_files(tarball)
    (assets / BUNDLE).write_bytes(javascript)
    (assets / f"mermaid-{VERSION}.LICENSE.txt").write_bytes(license_text)
    bundle, source = hits[0]
    if CDN in source:
        bundle.write_text(source.replace(CDN, LOCAL), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("site", type=Path, help="Generated Zensical site directory")
    parser.add_argument("--tarball", type=Path, help="Use a cached npm tarball with the same integrity pin")
    args = parser.parse_args()
    try:
        install(args.site, args.tarball)
    except (OSError, ValueError, tarfile.TarError, KeyError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
