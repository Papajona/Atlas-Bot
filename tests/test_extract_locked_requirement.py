import re
from pathlib import Path

import pytest

from scripts.extract_locked_requirement import extract_locked_requirement


HASH_ONE = "--hash=sha256:" + "1" * 64
HASH_TWO = "--hash=sha256:" + "2" * 64


def test_extract_locked_requirement_accepts_via_comment():
    lock_text = "\n".join(
        [
            "other-package==1.0.0 \\",
            "    --hash=sha256:" + "3" * 64,
            "    # via unrelated",
            "websockets==15.0.1 \\",
            f"    {HASH_ONE} \\",
            f"    {HASH_TWO}",
            "    # via uvicorn",
            "next-package==2.0.0 \\",
            "    --hash=sha256:" + "4" * 64,
        ]
    )

    assert extract_locked_requirement(lock_text, "websockets") == (
        f"websockets==15.0.1 {HASH_ONE} {HASH_TWO}\n"
    )


def test_extract_locked_requirement_does_not_require_via_comment():
    lock_text = "\n".join(
        [
            "websockets==15.0.1 \\",
            f"    {HASH_ONE}",
            "next-package==2.0.0 \\",
            "    --hash=sha256:" + "4" * 64,
        ]
    )

    assert extract_locked_requirement(lock_text, "websockets") == (
        f"websockets==15.0.1 {HASH_ONE}\n"
    )


@pytest.mark.parametrize(
    "lock_text",
    [
        "other-package==1.0.0\n",
        "websockets==15.0.1\n    # via uvicorn\n",
        "websockets==15.0.1 \\\n    --hash=sha512:" + "a" * 128,
        "websockets==15.0.1 \\\n    --extra-index-url https://example.invalid/simple",
    ],
)
def test_extract_locked_requirement_rejects_missing_or_invalid_hash_entry(lock_text):
    with pytest.raises(ValueError):
        extract_locked_requirement(lock_text, "websockets")


def test_extract_locked_requirement_rejects_duplicate_package_entries():
    lock_text = "\n".join(
        [
            "websockets==15.0.1 \\",
            f"    {HASH_ONE}",
            "websockets==15.0.1 \\",
            f"    {HASH_TWO}",
        ]
    )
    with pytest.raises(ValueError, match="exactly one"):
        extract_locked_requirement(lock_text, "websockets")


def test_extract_rejects_missing_backslash_after_package_pin():
    lock_text = f"websockets==15.0.1\n    {HASH_ONE}\n"
    with pytest.raises(ValueError, match="no SHA-256 hashes|orphaned continuation"):
        extract_locked_requirement(lock_text, "websockets")


def test_extract_rejects_missing_backslash_after_intermediate_hash():
    lock_text = "\n".join(
        [
            "websockets==15.0.1 \\",
            f"    {HASH_ONE}",
            f"    {HASH_TWO}",
        ]
    )
    with pytest.raises(ValueError, match="orphaned continuation"):
        extract_locked_requirement(lock_text, "websockets")


@pytest.mark.parametrize(
    "lock_text",
    [
        "websockets==15.0.1 \\\n",
        f"websockets==15.0.1 \\\n    {HASH_ONE} \\\n",
    ],
)
def test_extract_rejects_dangling_continuations(lock_text):
    with pytest.raises(ValueError, match="dangling continuation|missing an indented hash"):
        extract_locked_requirement(lock_text, "websockets")


def test_extract_rejects_orphan_hash_after_via_comment():
    lock_text = "\n".join(
        [
            "websockets==15.0.1 \\",
            f"    {HASH_ONE}",
            "    # via uvicorn",
            f"    {HASH_TWO}",
        ]
    )
    with pytest.raises(ValueError, match="orphaned continuation"):
        extract_locked_requirement(lock_text, "websockets")


def test_extract_selects_exact_package_and_returns_its_locked_version():
    lock_text = "\n".join(
        [
            "websocket-client==1.8.0 \\",
            f"    {HASH_ONE}",
            "websockets==16.2 \\",
            f"    {HASH_TWO}",
        ]
    )
    extracted = extract_locked_requirement(lock_text, "websockets")
    assert extracted == f"websockets==16.2 {HASH_TWO}\n"


def test_current_requirements_lock_contains_one_hash_pinned_websockets_entry():
    lock_text = (Path(__file__).resolve().parents[1] / "requirements.lock").read_text(
        encoding="utf-8"
    )
    extracted = extract_locked_requirement(lock_text, "websockets")
    assert re.fullmatch(
        r"websockets==[^\s]+(?: --hash=sha256:[0-9a-f]{64})+\n",
        extracted,
    )
    assert extracted.count("--hash=sha256:") > 1
