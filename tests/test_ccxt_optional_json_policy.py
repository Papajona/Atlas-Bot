from __future__ import annotations

import base64
import csv
import hashlib
import importlib.metadata
import io
import json
from pathlib import Path

import pytest

from scripts.ccxt_optional_json_policy import (
    CCXT_VERSION,
    patch_ccxt_metadata_tree,
    strip_optional_orjson_lock_text,
)


def test_strip_orjson_only_when_ccxt_is_the_only_lock_parent():
    lock_text = (
        "ccxt==4.5.88 \\\n"
        "    --hash=sha256:" + "a" * 64 + "\\n"
        "orjson==3.13.0 \\\n"
        "    --hash=sha256:" + "b" * 64 + "\\n"
        "    # via ccxt\\n"
        "requests==2.32.5 \\\n"
        "    --hash=sha256:" + "c" * 64 + "\\n"
        "    # via ccxt\\n"
    )

    stripped = strip_optional_orjson_lock_text(lock_text)

    assert "orjson==" not in stripped
    assert "ccxt==4.5.88" in stripped
    assert "requests==2.32.5" in stripped


def test_strip_orjson_is_idempotent_when_no_entry_exists():
    lock_text = "ccxt==4.5.88 \\\n    --hash=sha256:" + "a" * 64 + "\\n"
    assert strip_optional_orjson_lock_text(lock_text) == lock_text


def test_strip_orjson_refuses_a_lock_entry_with_multiple_parents():
    lock_text = (
        "orjson==3.13.0 \\\n"
        "    --hash=sha256:" + "b" * 64 + "\\n"
        "    # via ccxt, another-package\\n"
        "requests==2.32.5 \\\n"
        "    --hash=sha256:" + "c" * 64 + "\\n"
    )
    with pytest.raises(ValueError, match="sole parent"):
        strip_optional_orjson_lock_text(lock_text)


def test_ccxt_metadata_patch_removes_only_orjson_and_updates_record(tmp_path: Path):
    dist_info = tmp_path / f"ccxt-{CCXT_VERSION}.dist-info"
    dist_info.mkdir()
    package_root = tmp_path / "ccxt"
    client_path = package_root / "async_support" / "base" / "ws" / "client.py"
    client_path.parent.mkdir(parents=True)
    client_path.write_text(
        "import json\\n"
        "try:\\n"
        "    import orjson as json_parser\\n"
        "except ImportError:\\n"
        "    json_parser = json\\n"
        "    def json_dumps(message):\\n"
        "        return json.dumps(message, separators=(',', ':'))\\n",
        encoding="utf-8",
    )

    metadata_path = dist_info / "METADATA"
    metadata_path.write_text(
        "Metadata-Version: 2.4\\n"
        "Name: ccxt\\n"
        f"Version: {CCXT_VERSION}\\n"
        "Requires-Dist: requests>=2.32,<3\\n"
        "Requires-Dist: orjson>=3.11.9,<4\\n"
        "\\n",
        encoding="utf-8",
    )
    record_path = dist_info / "RECORD"
    metadata_record = f"{dist_info.name}/METADATA"
    record_path.write_text(
        f"{metadata_record},sha256=old,1\\n{dist_info.name}/RECORD,,\\n",
        encoding="utf-8",
    )

    assert patch_ccxt_metadata_tree(dist_info, package_root) is True

    updated_metadata = metadata_path.read_text(encoding="utf-8")
    assert "Requires-Dist: requests>=2.32,<3" in updated_metadata
    assert "Requires-Dist: orjson" not in updated_metadata

    rows = list(csv.reader(io.StringIO(record_path.read_text(encoding="utf-8"))))
    row = next(entry for entry in rows if entry[0] == metadata_record)
    expected_digest = base64.urlsafe_b64encode(
        hashlib.sha256(metadata_path.read_bytes()).digest()
    ).decode("ascii").rstrip("=")
    assert row[1] == f"sha256={expected_digest}"
    assert row[2] == str(metadata_path.stat().st_size)


def test_ccxt_metadata_patch_fails_closed_when_fallback_is_missing(tmp_path: Path):
    dist_info = tmp_path / f"ccxt-{CCXT_VERSION}.dist-info"
    dist_info.mkdir()
    package_root = tmp_path / "ccxt"
    client_path = package_root / "async_support" / "base" / "ws" / "client.py"
    client_path.parent.mkdir(parents=True)
    client_path.write_text("import orjson\\n", encoding="utf-8")
    (dist_info / "METADATA").write_text(
        f"Name: ccxt\\nVersion: {CCXT_VERSION}\\nRequires-Dist: orjson>=3.11.9\\n",
        encoding="utf-8",
    )
    (dist_info / "RECORD").write_text(
        f"{dist_info.name}/METADATA,,\\n",
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="stdlib JSON fallback"):
        patch_ccxt_metadata_tree(dist_info, package_root)


def test_committed_runtime_and_development_locks_omit_orjson():
    root = Path(__file__).resolve().parents[1]
    for filename in ("requirements.lock", "requirements-dev.lock"):
        lock = (root / filename).read_text(encoding="utf-8")
        assert "ccxt==4.5.88" in lock
        assert "orjson==" not in lock

def test_ccxt_async_websocket_client_uses_stdlib_json_without_orjson():
    with pytest.raises(importlib.metadata.PackageNotFoundError):
        importlib.metadata.distribution("orjson")

    from ccxt.async_support.base.ws import client

    payload = {"channel": "ticker", "symbol": "BTC/USDT"}
    assert client.json_parser is json
    assert client.json_dumps(payload) == json.dumps(payload, separators=(",", ":"))
