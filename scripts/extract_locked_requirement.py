"""Extract one strictly hash-pinned package entry from a pip-compile lock file."""
from __future__ import annotations

import argparse
import re
from pathlib import Path

# pip is installed by the Python runtime before this helper runs; use its
# vendored PEP 440 parser so the preflight has no extra bootstrap dependency.
from pip._vendor.packaging.version import InvalidVersion, Version


_PACKAGE_LINE_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)"
    r"(?P<extras>\[(?:[A-Za-z0-9][A-Za-z0-9._-]*"
    r"(?:,[A-Za-z0-9][A-Za-z0-9._-]*)*)\])?"
    r"(?P<rest>.*)$"
)
_PIN_RE = re.compile(
    r"==(?P<version>[^\s;\\]+)(?P<continuation>[ \t]*\\)?$"
)
_HASH_LINE_RE = re.compile(
    r"(?P<hash>--hash=sha256:[0-9a-f]{64})(?P<continuation>[ \t]*\\)?$"
)


def _canonicalize_package(name: str) -> str:
    """Normalize package-name separators as specified by Python packaging."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _starts_new_logical_line(lines: list[str], index: int) -> bool:
    """Return whether this physical line begins a new pip logical line.

    Blank and comment-only lines are ignored by pip and therefore do not end a
    continuation from the preceding non-comment physical line.
    """
    line = lines[index]
    if not line.strip() or line.lstrip().startswith("#"):
        return False

    previous_index = index - 1
    while previous_index >= 0:
        previous = lines[previous_index]
        if not previous.strip() or previous.lstrip().startswith("#"):
            previous_index -= 1
            continue
        return not previous.endswith("\\")
    return True


def extract_locked_requirement(lock_text: str, package: str) -> str:
    """Return the exact pinned requirement and attached SHA-256 hashes.

    Only a top-level logical requirement is eligible. Each continuation marker
    must be the final character on its original physical line. Hashes on
    detached lines, wildcard/non-PEP-440 versions, and dangling continuations
    are rejected. Optional pip-compile provenance comments are ignored.
    """
    if not package or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", package):
        raise ValueError("Package name must be a valid distribution name")

    target = _canonicalize_package(package)
    lines = lock_text.splitlines()
    matches: list[tuple[int, re.Match[str]]] = []

    for index, line in enumerate(lines):
        if not _starts_new_logical_line(lines, index):
            continue
        if line[0].isspace():
            continue
        match = _PACKAGE_LINE_RE.fullmatch(line)
        if match and _canonicalize_package(match.group("name")) == target:
            matches.append((index, match))

    if len(matches) != 1:
        raise ValueError(
            f"Expected exactly one top-level {package} entry in requirements.lock"
        )

    start, package_line = matches[0]
    pin = _PIN_RE.fullmatch(package_line.group("rest"))
    if pin is None:
        raise ValueError(f"{package} must have one exact == version pin")

    version = pin.group("version")
    try:
        Version(version)
    except InvalidVersion as exc:
        raise ValueError(f"{package} lock entry is not a concrete PEP 440 version") from exc

    locked_name = package_line.group("name")
    extras = package_line.group("extras") or ""
    expected = f"{locked_name}{extras}=={version}"
    continued = pin.group("continuation") is not None
    hashes: list[str] = []
    index = start + 1

    while continued:
        # pip ignores blank and comment-only lines while joining continuations.
        while index < len(lines) and (
            not lines[index].strip() or lines[index].lstrip().startswith("#")
        ):
            index += 1

        if index >= len(lines):
            raise ValueError(f"{package} lock entry ends with a dangling continuation")

        physical_line = lines[index]
        if not physical_line.startswith((" ", "\t")):
            raise ValueError(
                f"{package} lock entry continuation is missing an indented hash"
            )

        hash_match = _HASH_LINE_RE.fullmatch(physical_line.lstrip(" \t"))
        if hash_match is None:
            raise ValueError(
                f"{package} lock entry contains an invalid hash continuation"
            )

        hashes.append(hash_match.group("hash"))
        continued = hash_match.group("continuation") is not None
        index += 1

    if not hashes:
        raise ValueError(f"{package} lock entry contains no SHA-256 hashes")

    # Provenance comments may follow the completed logical entry. Any later
    # indented content before the next top-level requirement is orphaned.
    while index < len(lines):
        physical_line = lines[index]
        if not physical_line.strip() or physical_line.lstrip().startswith("#"):
            index += 1
            continue
        if physical_line.startswith((" ", "\t")):
            raise ValueError(
                f"{package} lock entry has an orphaned continuation after its final hash"
            )
        break

    return " ".join((f"{locked_name}{extras}=={version}", *hashes)) + "\n"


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
