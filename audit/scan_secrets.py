"""Check Git history for known credential formats without printing matched data."""
import re
import subprocess
import sys

PATTERNS = (
    rb"(?<![A-Za-z0-9])\d{7,15}:[A-Za-z0-9_-]{33,45}(?![A-Za-z0-9_-])",
    rb"-----BEGIN (?:OPENSSH |RSA |EC |DSA |ENCRYPTED )?PRIVATE KEY-----",
    rb"gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}",
    rb"(?:AKIA|ASIA)[A-Z0-9]{16}",
)


def main():
    pattern = re.compile(b"|".join(PATTERNS))
    objects = subprocess.check_output(["git", "rev-list", "--objects", "--all", "HEAD"])
    ids = b"\n".join(line.split(b" ", 1)[0] for line in objects.splitlines()) + b"\n"
    data = subprocess.check_output(["git", "cat-file", "--batch"], input=ids)
    hits = 0
    offset = 0
    while offset < len(data):
        end = data.index(b"\n", offset)
        _, kind, raw_size = data[offset:end].split()
        start = end + 1
        stop = start + int(raw_size)
        if kind in (b"blob", b"commit") and pattern.search(data, start, stop):
            hits += 1
        offset = stop + 1
    if hits:
        sys.exit(f"Credential scan rejected {hits} Git objects. Matched values and locations are redacted.")
    print("Credential scan passed for reachable Git objects.")


if __name__ == "__main__":
    main()
