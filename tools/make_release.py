"""Publish a LocalHarness GitHub release from dist/ assets.

Usage:
    python tools/make_release.py v1.09
    python tools/make_release.py v1.09 --notes docs/releases/v1.09.md --prerelease

The script reads the release token from the local git credential helper
(host=github.com), creates or updates the GitHub Release, and uploads:
    dist/LocalHarness-Setup-<version>.exe
    dist/LocalHarness-<version>-windows.zip
"""
import argparse
import os
import socket
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from harness import dnsfix  # noqa: E402, F401 — enables GitHub API DNS fallback

# Some Windows machines resolve api.github.com to a poisoned address while raw
# DNS over UDP still works. Pin api/uploads hosts through harness.dnsfix so
# requests connects to the real GitHub address while keeping SNI/Host intact.
_ORIG_GETADDRINFO = socket.getaddrinfo
_PINNED_HOSTS = {"api.github.com", "uploads.github.com"}


def _pinned_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    name = host.decode("utf-8", "ignore") if isinstance(host, bytes) else str(host or "")
    if name.lower() in _PINNED_HOSTS:
        try:
            ip = dnsfix.resolve(name)
            return _ORIG_GETADDRINFO(ip, port, socket.AF_INET, type, proto, flags)
        except Exception:
            pass
    return _ORIG_GETADDRINFO(host, port, family, type, proto, flags)


socket.getaddrinfo = _pinned_getaddrinfo

import requests  # noqa: E402


REPO = "lenovolquser15-ai/Local-AI-IDE"
API = f"https://api.github.com/repos/{REPO}/releases"


def get_token():
    proc = subprocess.run(
        ["git", "credential", "fill"],
        input="protocol=https\nhost=github.com\n\n",
        text=True,
        capture_output=True,
        check=True,
    )
    for line in proc.stdout.splitlines():
        if line.startswith("password="):
            return line.split("=", 1)[1].strip()
    raise RuntimeError("Could not find a GitHub token in `git credential fill`")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("version", help="Release tag, for example v1.09")
    parser.add_argument("--notes", help="Markdown file with release notes (default: docs/releases/<version>.md)")
    parser.add_argument("--prerelease", action="store_true", help="Mark the release as a pre-release")
    args = parser.parse_args()

    version = args.version.strip()
    notes_path = args.notes or os.path.join(ROOT, "docs", "releases", f"{version}.md")
    with open(notes_path, "r", encoding="utf-8") as fh:
        body = fh.read()
    if not body.strip():
        raise SystemExit(f"Release notes are empty: {notes_path}")

    name = f"LocalHarness {version}"
    prerelease = bool(args.prerelease or "-beta" in version or "-rc" in version)
    token = get_token()
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "LocalHarness-Release-Script",
    }

    # Reuse an existing release for this tag (e.g. after assets were rebuilt).
    chk = requests.get(f"{API}/tags/{version}", headers=headers, timeout=30)
    if chk.status_code == 200:
        rel = chk.json()
        print(f"Updating existing release {version}: {rel.get('html_url')}")
        resp = requests.patch(
            f"{API}/{rel['id']}",
            headers=headers,
            json={"name": name, "body": body, "draft": False, "prerelease": prerelease},
            timeout=30,
        )
        resp.raise_for_status()
        rel = resp.json()
    else:
        print(f"Creating release {version} on {REPO}...")
        resp = requests.post(
            API,
            headers=headers,
            json={
                "tag_name": version,
                "target_commitish": "main",
                "name": name,
                "body": body,
                "draft": False,
                "prerelease": prerelease,
            },
            timeout=30,
        )
        if resp.status_code != 201:
            print("Failed to create release:", resp.status_code, resp.text)
            sys.exit(1)
        rel = resp.json()

    rel_url = rel.get("html_url")
    print(f"Release live at: {rel_url}")

    upload_base = rel["upload_url"].split("{")[0]
    existing = {a["name"]: a["id"] for a in (rel.get("assets") or [])}
    assets = [
        (f"LocalHarness-Setup-{version}.exe",
         os.path.join(ROOT, "dist", f"LocalHarness-Setup-{version}.exe"),
         "application/octet-stream"),
        (f"LocalHarness-{version}-windows.zip",
         os.path.join(ROOT, "dist", f"LocalHarness-{version}-windows.zip"),
         "application/zip"),
    ]

    for fname, fpath, ctype in assets:
        if not os.path.exists(fpath):
            print(f"ERROR: Missing asset: {fpath}")
            sys.exit(1)
        if fname in existing:
            requests.delete(f"{API}/assets/{existing[fname]}", headers=headers, timeout=30)
        size = os.path.getsize(fpath)
        print(f"Uploading {fname} ({size:,} bytes)...")
        with open(fpath, "rb") as fh:
            up = requests.post(
                f"{upload_base}?name={fname}",
                headers={
                    "Authorization": f"token {token}",
                    "Content-Type": ctype,
                    "User-Agent": "LocalHarness-Release-Script",
                },
                data=fh,
                timeout=900,
            )
        if up.status_code not in (200, 201):
            print(f"Upload failed for {fname}:", up.status_code, up.text)
            sys.exit(1)
        print(f"Uploaded {fname}: {up.json().get('browser_download_url')}")

    print("RELEASE_PUBLISHED_OK:", rel_url)


if __name__ == "__main__":
    main()
