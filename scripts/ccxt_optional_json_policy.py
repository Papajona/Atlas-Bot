"""Keep CCXT on its supported stdlib JSON fallback without vulnerable orjson.

CCXT 4.5.88 declares orjson as an install dependency, but its async WebSocket
client imports it opportunistically and explicitly falls back to stdlib json.
The repository lock policy removes that single optional acceleration package,
installs the complete remaining hash lock with --no-deps, and edits CCXT's
installed METADATA/RECORD to reflect the fallback actually used at runtime.

This is deliberately version-pinned and fails closed if upstream changes its
serializer implementation or package metadata.
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import importlib.metadata
import io
import re
from pathlib import Path

CCXT_VERSION = "4.5.88"
_PACKAGE_START_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:\[[^\]]+\])?=="
)
_ORJSON_START_RE = re.compile(r"^orjson(?:\[[^\]]+\])?==", re.IGNORECASE)
_ORJSON_REQUIREMENT_RE = re.compile(
    r"^Requires-Dist:\s*orjson(?:[\s;<>=!~]|$)", re.IGNORECASE
)
_ORJSON_IMPORT_RE = re.compile(r"^\s*(?:import\s+orjson|from\s+orjson\s+import)\b")


def strip_optional_orjson_lock_text(lock_text: str) -> str:
    """Remove one orjson stanza only when CCXT is its sole declared parent."""
    lines = lock_text.splitlines(keepends=True)
    starts = [index for index, line in enumerate(lines) if _ORJSON_START_RE.match(line)]
    if not starts:
        return lock_text
    if len(starts) != 1:
        raise ValueError("Expected at most one orjson entry in the generated lock")

    start = starts[0]
    end = next(
        (
            index
            for index in range(start + 1, len(lines))
            if _PACKAGE_START_RE.match(lines[index])
        ),
        len(lines),
    )
    stanza = lines[start:end]
    via_entries = [
        line.strip()[len("# via "):].strip()
        for line in stanza
        if line.strip().lower().startswith("# via ")
    ]
    if via_entries != ["ccxt"]:
        raise ValueError(
            "Refusing to omit orjson: the lock does not prove CCXT is its only parent"
        )
    if any(line.strip().startswith("#   ") for line in stanza):
        raise ValueError("Refusing to omit orjson with an unparsed multi-parent lock entry")

    return "".join(lines[:start] + lines[end:])


def strip_optional_orjson_lock(path: Path) -> bool:
    """Strip the optional orjson stanza from one generated lock file."""
    original = path.read_text(encoding="utf-8")
    updated = strip_optional_orjson_lock_text(original)
    if updated == original:
        return False
    path.write_text(updated, encoding="utf-8")
    return True


def _verify_ccxt_stdlib_fallback(package_root: Path) -> None:
    """Fail closed unless CCXT uses orjson only as an optional WS serializer."""
    client_path = package_root / "async_support" / "base" / "ws" / "client.py"
    if not client_path.is_file():
        raise RuntimeError("Pinned CCXT WebSocket serializer source is missing")

    source = client_path.read_text(encoding="utf-8")
    required_fragments = (
        "import json",
        "try:",
        "import orjson as json_parser",
        "except ImportError:",
        "json_parser = json",
        "return json.dumps(message, separators=(',', ':'))",
    )
    if not all(fragment in source for fragment in required_fragments):
        raise RuntimeError(
            "Pinned CCXT no longer provides the reviewed stdlib JSON fallback"
        )

    base_exchange_path = package_root / "base" / "exchange.py"
    if not base_exchange_path.is_file():
        raise RuntimeError("Pinned CCXT base exchange source is missing")

    base_source = base_exchange_path.read_text(encoding="utf-8")
    base_required_fragments = (
        "import json",
        "try:",
        "import orjson as json_parser",
        "except ImportError:",
        "json_parser = json",
        "def json_dumps(data):",
        "return json.dumps(data, separators=(',', ':'))",
        "on_json_response = staticmethod(json_parser.loads)",
    )
    if not all(fragment in base_source for fragment in base_required_fragments):
        raise RuntimeError(
            "Pinned CCXT base exchange no longer provides the reviewed stdlib JSON fallback"
        )

    imports: list[Path] = []
    for python_file in package_root.rglob("*.py"):
        try:
            file_text = python_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if any(_ORJSON_IMPORT_RE.match(line) for line in file_text.splitlines()):
            imports.append(python_file)

    expected_imports = {base_exchange_path, client_path}
    if set(imports) != expected_imports:
        found = ", ".join(str(path.relative_to(package_root)) for path in imports)
        raise RuntimeError(
            "CCXT orjson usage changed; expected only the two reviewed stdlib-fallback sites, "
            f"found: {found or 'none'}"
        )


def patch_ccxt_metadata_tree(dist_info: Path, package_root: Path) -> bool:
    """Remove CCXT's optional-orjson Requires-Dist line and refresh RECORD."""
    metadata_path = dist_info / "METADATA"
    record_path = dist_info / "RECORD"
    if not metadata_path.is_file() or not record_path.is_file():
        raise RuntimeError("CCXT wheel metadata or RECORD is missing")

    _verify_ccxt_stdlib_fallback(package_root)

    metadata_bytes = metadata_path.read_bytes()
    metadata_text = metadata_bytes.decode("utf-8")
    version_lines = [
        line.split(":", 1)[1].strip()
        for line in metadata_text.splitlines()
        if line.lower().startswith("version:")
    ]
    if version_lines != [CCXT_VERSION]:
        raise RuntimeError(
            f"CCXT version must remain {CCXT_VERSION}; found {version_lines!r}"
        )

    metadata_lines = metadata_text.splitlines(keepends=True)
    dependency_lines = [
        index
        for index, line in enumerate(metadata_lines)
        if _ORJSON_REQUIREMENT_RE.match(line.rstrip("\r\n"))
    ]
    if not dependency_lines:
        # A subsequent upstream release may already have made orjson optional.
        return False

    # CCXT 4.5.88 emits two declarations: the platform-marked runtime
    # requirement and the separate optional "dev" extra requirement. Both
    # refer to the same optional accelerator and must be removed; otherwise
    # wheel metadata would still advertise the known-vulnerable package.
    matched_lines = [
        metadata_lines[index].rstrip("\r\n")
        for index in dependency_lines
    ]
    normalized_lines = [line.lower().replace(" ", "") for line in matched_lines]
    has_runtime_constraint = any(
        "orjson" in line and ">=3.11.9" in line and "<4" in line
        for line in normalized_lines
    )
    has_dev_extra_constraint = any(
        "orjson==3.11.9" in line
        and ('extra=="dev"' in line or "extra=='dev'" in line)
        for line in normalized_lines
    )
    if (
        len(dependency_lines) != 2
        or not has_runtime_constraint
        or not has_dev_extra_constraint
    ):
        raise RuntimeError(
            "CCXT orjson metadata declarations changed; refusing an unreviewed patch"
        )

    updated_metadata = "".join(
        line for index, line in enumerate(metadata_lines)
        if index not in set(dependency_lines)
    ).encode("utf-8")

    record_rows = list(csv.reader(io.StringIO(record_path.read_text(encoding="utf-8"))))
    metadata_record = f"{dist_info.name}/METADATA"
    matches = [row for row in record_rows if row and row[0] == metadata_record]
    if len(matches) != 1 or len(matches[0]) < 3:
        raise RuntimeError("CCXT RECORD does not contain one METADATA checksum row")

    checksum = base64.urlsafe_b64encode(
        hashlib.sha256(updated_metadata).digest()
    ).decode("ascii").rstrip("=")
    matches[0][1] = f"sha256={checksum}"
    matches[0][2] = str(len(updated_metadata))

    metadata_path.write_bytes(updated_metadata)
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerows(record_rows)
    record_path.write_text(output.getvalue(), encoding="utf-8")
    return True


def patch_installed_ccxt_metadata() -> bool:
    """Patch the installed pinned CCXT distribution and verify orjson is absent."""
    distribution = importlib.metadata.distribution("ccxt")
    if distribution.version != CCXT_VERSION:
        raise RuntimeError(
            f"CCXT version must remain {CCXT_VERSION}, found {distribution.version}"
        )
    dist_info = Path(distribution._path)
    package_root = Path(distribution.locate_file("ccxt"))
    changed = patch_ccxt_metadata_tree(dist_info, package_root)

    try:
        importlib.metadata.distribution("orjson")
    except importlib.metadata.PackageNotFoundError:
        pass
    else:
        raise RuntimeError("orjson is still installed; the vulnerable module must be absent")
    return changed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--strip-lock",
        action="append",
        type=Path,
        default=[],
        help="Remove the CCXT-only optional orjson stanza from a pip-compile lock",
    )
    parser.add_argument(
        "--patch-installed-metadata",
        action="store_true",
        help="Patch the installed CCXT metadata and verify that orjson is absent",
    )
    args = parser.parse_args()

    if not args.strip_lock and not args.patch_installed_metadata:
        parser.error("choose --strip-lock and/or --patch-installed-metadata")

    for lock_path in args.strip_lock:
        changed = strip_optional_orjson_lock(lock_path)
        print(f"{lock_path}: {'removed optional orjson' if changed else 'already clean'}")

    if args.patch_installed_metadata:
        changed = patch_installed_ccxt_metadata()
        print(
            "CCXT metadata: "
            + ("removed optional orjson requirement" if changed else "already clean")
            + "; stdlib JSON fallback verified; orjson absent"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
