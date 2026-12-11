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
    """Return whether a physical line starts a new pip logical line.

    Blank and comment-only lines are discarded by pip preprocessing. They do
    not make the next requirement a continuation, even when a comment happens
    to end with a backslash.
    """
    if index == 0:
        return True
    previous = lines[index - 1]
    return _is_comment_or_blank(previous) or not previous.endswith("\\\\")


def _is_comment_or_blank(line: str) -> bool:
    """Return whether pip will discard this line as blank or comment-only."""
    return not line.strip() or line.lstrip().startswith("#")


def extract_locked_requirement(lock_text: str, package: str) -> str:
    """Return the exact pinned requirement and attached SHA-256 hashes.

    The target must be one standalone, column-zero logical requirement. Each
    continuation hash must be on the immediately following physical line;
    comments and blank lines cannot be skipped inside that continuation.
    Detached hashes, duplicate/indented pins, wildcard versions, and dangling
    continuations are rejected. Optional provenance comments after the final
    hash are allowed.
    """
    if not package or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", package):
        raise ValueError("Package name must be a valid distribution name")

    target = _canonicalize_package(package)
    lines = lock_text.splitlines()
    matches: list[tuple[int, re.Match[str]]] = []

    for index, line in enumerate(lines):
        if not _starts_new_logical_line(lines, index) or _is_comment_or_blank(line):
            continue

        # pip accepts leading whitespace on a standalone requirement. Inspect
        # it for conflicts instead of silently omitting it from uniqueness
        # validation; this extractor deliberately emits only column-zero pins.
        candidate = line.lstrip(" \t")
        match = _PACKAGE_LINE_RE.fullmatch(candidate)
        if match is None or _canonicalize_package(match.group("name")) != target:
            continue
        if candidate != line:
            raise ValueError(
                f"{package} has an indented standalone pin; conflicting pins "
                "must be rejected rather than skipped"
            )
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
        raise ValueError(
            f"{package} lock entry is not a concrete PEP 440 version"
        ) from exc

    locked_name = package_line.group("name")
    extras = package_line.group("extras") or ""
    continued = pin.group("continuation") is not None
    hashes: list[str] = []
    index = start + 1

    while continued:
        # Do not skip comments or blanks here. pip joins adjacent physical
        # lines before stripping comments; skipping either would manufacture
        # a hash continuation that pip itself would not attach.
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

    # After the final hash, provenance comments/blank lines and unrelated
    # column-zero pip options are valid. Keep scanning through those options:
    # a detached hash must not escape detection merely because an option came
    # first. Stop only at the next standalone package requirement.
    while index < len(lines):
        physical_line = lines[index]
        if _is_comment_or_blank(physical_line):
            index += 1
            continue

        candidate = physical_line.lstrip(" \\t")
        next_package = _PACKAGE_LINE_RE.fullmatch(candidate)
        if (
            _starts_new_logical_line(lines, index)
            and next_package is not None
        ):
            break
        if candidate.startswith("--hash="):
            raise ValueError(f"{package} lock entry has a detached hash")
        if physical_line.startswith((" ", "\\t")):
            raise ValueError(
                f"{package} lock entry has an orphaned continuation after its final hash"
            )
        index += 1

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
