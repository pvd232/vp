"""Fetch the same content-addressed CPU recipe on builders and verifiers."""

import hashlib
import io
import os
import re
import ssl
import sys
import tarfile
import time
import urllib.request
from functools import lru_cache
from pathlib import Path

DEFAULT = "8a320b595620a8cb34ddad329db3d25a2523bc922559b4a7fd932b49377b980a"
ROOT = "https://raw.githubusercontent.com/pvd232/vp/image-recipes"
LIMIT = 2 * 1024 * 1024


@lru_cache(maxsize=2)
def fetch(digest):
    """Only read regular files from an authenticated, bounded tar archive."""
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("Expected the full SHA-256 of a vp image recipe")
    cert = Path("/etc/ssl/cert.pem")
    context = ssl.create_default_context(
        cafile=str(cert)
        if cert.exists() and not os.environ.get("SSL_CERT_FILE")
        else None
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(
                f"{ROOT}/{digest}.tar", timeout=20, context=context
            ) as src:
                data = src.read(LIMIT + 1)
            break
        except OSError:
            if attempt == 2:
                raise
            time.sleep(attempt + 1)
    if len(data) > LIMIT or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Image recipe failed SHA-256 or size verification")
    files = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
        for item in archive:
            if (
                not item.isfile()
                or item.size > LIMIT
                or not re.fullmatch(r"[a-z][a-z0-9_.-]*", item.name)
                or item.name in files
            ):
                raise ValueError("Invalid image recipe member")
            files[item.name] = archive.extractfile(item).read()
    return files


if __name__ == "__main__":
    digest, *names = sys.argv[1:]
    recipe = fetch(digest)
    for name in names:
        with Path(name).open("xb") as out:
            out.write(recipe[name])
    print(f"Verified image recipe {digest}", flush=True)
