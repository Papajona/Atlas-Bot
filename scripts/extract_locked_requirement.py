"""Extract one strictly hash-pinned package entry from a pip-compile lock file."""
from __future__ import annotations

import argparse
import re
from pathlib import Path


_HASH_LINE_RE = re.compile(r"--hash=sha256:[0-9a-f]{64}(\s*\\)?")
_PACKAGE_LINE_RE = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)(?P<rest>.*)$")
_PIN_RE = re.compile(r"==(?P<version>[^\s\\;]+)(?P<continuation>\s*\\)?\s*$")


def _canonicalize_package(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def extract_locked_requirement(lock_text: str, package: str) -> str:
    """Return the exact pinned requirement and its hashes for *package*.

    Only top-level package entries are candidates. Hashes are accepted only
    while the preceding physical line ends in a continuation backslash. The
    final hash must terminate the logical entry; orphaned or dangling
    continuations are rejected rather than reconstructed permissively.
    """
    if not package or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", package):
        raise ValueError("Package name must be a valid distribution name")

    target = _canonicalize_package(package)
    lines = lock_text.splitlines()
    matches: list[tuple[int, str]] = []

    for index, line in enumerate(lines):
        if not line or line[0].isspace() or line.startswith("#"):
            continue
        match = _PACKAGE_LINE_RE.fullmatch(line)
        if match and _canonicalize_package(match.group("name")) == target:
            matches.append((index, match.group("rest")))

    if len(matches) != 1:
        raise ValueError(
            f"Expected exactly one top-level {package} entry in requirements.lock"
        )

    start, rest = matches[0]
    pin = _PIN_RE.fullmatch(rest)
    if pin is None:
        raise ValueError(f"{package} must have one exact == version pin")
    version = pin.group("version")
    continued = pin.group("continuation") is not None
    hashes: list[str] = []
    index = start + 1

    while continued:
        if index >= len(lines):
            raise ValueError(f"{package} lock entry ends with a dangling continuation")
        physical_line = lines[index]
        if not physical_line.startswith((" ", "\t")):
            raise ValueError(f"{package} lock entry continuation is missing an indented hash")
        candidate = physical_line.strip()
        hash_match = _HASH_LINE_RE.fullmatch(candidate)
        if hash_match is None:
            raise ValueError(f"{package} lock entry contains an invalid hash continuation")
        hashes.append(candidate.removesuffix("\\").strip())
        continued = hash_match.group(1) is not None
        index += 1

    if not hashes:
        raise ValueError(f"{package} lock entry contains no SHA-256 hashes")

    # pip-compile's optional "# via" comments follow the completed logical
    # requirement. They are metadata, not continuation lines. Any indented
    # non-comment content after them is an orphaned option/hash and is unsafe.
    while index < len(lines):
        physical_line = lines[index]
        if not physical_line.strip():
            index += 1
            continue
        if physical_line.startswith((" ", "\t")) and physical_line.strip().startswith("#"):
            index += 1
            continue
        if physical_line.startswith((" ", "\t")):
            raise ValueError(
                f"{package} lock entry has an orphaned continuation after its final hash"
            )
        break

    return " ".join((f"{package}=={version}", *hashes)) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lock-file", required=True)
    parser.add_argument("--package", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    try:
        lock_text = Path(args.lock_file).read_text(encoding="utf-8")
        requirement = extract_locked_requirement(lock_text, args.package)
        Path(args.output).write_text(requirement, encoding="utf-8")
    except (OSError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
