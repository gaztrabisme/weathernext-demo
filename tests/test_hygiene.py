import re

import wn_helpers as h

SKIP_DIRS = {".venv", "cache", "vendor", ".git", "__pycache__", ".pytest_cache",
             ".ruff_cache", "node_modules"}
# patterns are assembled so that this file does not match itself
PATTERNS = {
    "private key block": re.compile("-----BEGIN [A-Z ]*" + "PRIVATE KEY-----"),
    "client secret": re.compile("client" + "_secret"),
    "service account private key field": re.compile('"private' + '_key"'),
}


def test_no_credentials_anywhere_in_workspace():
    hits = []
    for path in h.WORKSPACE.rglob("*"):
        rel = path.relative_to(h.WORKSPACE)
        if any(part in SKIP_DIRS for part in rel.parts) or not path.is_file():
            continue
        text = path.read_bytes().decode("utf-8", errors="ignore")
        for label, pat in PATTERNS.items():
            if pat.search(text):
                hits.append(f"{rel}: {label}")
    assert hits == []
