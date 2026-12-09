"""Extract one fully hash-pinned requirement from a pip compile lock file."""
from __future__ import annotations

import argparse
import re
from pathlib import Path


_HASH_RE = re.compile(r"--hash=sha256:[0-9a-f]{64}")


def extract_locked_requirement(lock_text: str, package: str, version: str) -> str:
    """Return one requirement and all its SHA-256 hashes without its '# via' comment.

    pip-compile lock entries are continued indented lines. The comment that
    describes why a package is present is optional, so termination is based on
    the next unindented requirement rather than a particular comment marker.
    """
    expected = f"{package}=={version}"
    lines = lock_text.splitlines()
    matches = [
        index
        for index, line in enumerate(lines)
        if line.strip().removesuffix("\\").strip() == expected
    ]
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one {expected} entry in requirements.lock")

    start = matches[0]
    hashes: list[str] = []
    for line in lines[start + 1:]:
        if not line.startswith((" ", "\t")):
            break
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        candidate = stripped.removesuffix("\\").strip()
        if not candidate.startswith("--hash="):
            raise ValueError(f"Unexpected continuation in {expected} lock entry")
        if not _HASH_RE.fullmatch(candidate):
            raise ValueError(f"Invalid SHA-256 hash in {expected} lock entry")
        hashes.append(candidate)

    if not hashes:
        raise ValueError(f"{expected} lock entry contains no SHA-256 hashes")
    return " ".join((expected, *hashes)) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lock-file", required=True)
    parser.add_argument("--package", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    try:
        lock_text = Path(args.lock_file).read_text(encoding="utf-8")
        requirement = extract_locked_requirement(lock_text, args.package, args.version)
        Path(args.output).write_text(requirement, encoding="utf-8")
    except (OSError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
