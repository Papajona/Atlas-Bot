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


def test_extract_rejects_space_after_header_continuation_marker():
    lock_text = f"websockets==15.0.1 \\ \n    {HASH_ONE}\n"
    with pytest.raises(ValueError):
        extract_locked_requirement(lock_text, "websockets")


def test_extract_rejects_space_after_hash_continuation_marker():
    lock_text = f"websockets==15.0.1 \\\n    {HASH_ONE} \\ \n    {HASH_TWO}\n"
    with pytest.raises(ValueError):
        extract_locked_requirement(lock_text, "websockets")


def test_extract_rejects_hash_without_header_continuation():
    lock_text = f"websockets==15.0.1\n    {HASH_ONE}\n"
    with pytest.raises(ValueError):
        extract_locked_requirement(lock_text, "websockets")


def test_extract_rejects_hash_after_noncontinued_hash():
    lock_text = "\n".join(
        [
            "websockets==15.0.1 \\",
            f"    {HASH_ONE}",
            f"    {HASH_TWO}",
        ]
    )
    with pytest.raises(ValueError, match="detached hash|orphaned continuation"):
        extract_locked_requirement(lock_text, "websockets")


def test_extract_rejects_dangling_continuations():
    for lock_text in (
        "websockets==15.0.1 \\\n",
        f"websockets==15.0.1 \\\n    {HASH_ONE} \\\n",
    ):
        with pytest.raises(ValueError, match="dangling continuation"):
            extract_locked_requirement(lock_text, "websockets")


def test_extract_treats_package_after_continuation_comment_as_standalone():
    lock_text = "\n".join(
        [
            "parent-package==1.0.0 \\",
            "    # comment is consumed by the preceding continuation",
            "websockets==15.0.1 \\",
            f"    {HASH_ONE}",
        ]
    )
    assert extract_locked_requirement(lock_text, "websockets") == (
        f"websockets==15.0.1 {HASH_ONE}\n"
    )


def test_extract_rejects_comment_between_pin_and_hash():
    lock_text = "\n".join(
        [
            "websockets==15.0.1 \\",
            "    # this comment breaks the physical continuation",
            f"    {HASH_ONE}",
        ]
    )
    with pytest.raises(ValueError, match="invalid hash continuation"):
        extract_locked_requirement(lock_text, "websockets")


def test_extract_rejects_blank_line_between_pin_and_hash():
    lock_text = "\n".join(
        [
            "websockets==15.0.1 \\",
            "",
            f"    {HASH_ONE}",
        ]
    )
    with pytest.raises(ValueError, match="missing an indented hash"):
        extract_locked_requirement(lock_text, "websockets")


def test_extract_rejects_detached_hash_after_comment():
    lock_text = "\n".join(
        [
            "websockets==15.0.1 \\",
            f"    {HASH_ONE}",
            "    # via uvicorn",
            f"    {HASH_TWO}",
        ]
    )
    with pytest.raises(ValueError, match="detached hash|orphaned continuation"):
        extract_locked_requirement(lock_text, "websockets")


def test_extract_rejects_detached_hash_after_blank_line():
    lock_text = "\n".join(
        [
            "websockets==15.0.1 \\",
            f"    {HASH_ONE}",
            "",
            f"    {HASH_TWO}",
        ]
    )
    with pytest.raises(ValueError, match="detached hash|orphaned continuation"):
        extract_locked_requirement(lock_text, "websockets")


def test_extract_rejects_indented_conflicting_pin_before_column_zero_pin():
    lock_text = "\n".join(
        [
            "    websockets==14.0.0 \\",
            f"        {HASH_ONE}",
            "websockets==15.0.1 \\",
            f"    {HASH_TWO}",
        ]
    )
    with pytest.raises(ValueError, match="indented standalone pin"):
        extract_locked_requirement(lock_text, "websockets")


def test_extract_rejects_duplicate_column_zero_pins():
    lock_text = "\n".join(
        [
            "websockets==14.0.0 \\",
            f"    {HASH_ONE}",
            "websockets==15.0.1 \\",
            f"    {HASH_TWO}",
        ]
    )
    with pytest.raises(ValueError, match="exactly one"):
        extract_locked_requirement(lock_text, "websockets")


def test_extract_rejects_wildcard_or_non_pep440_version_even_with_hash():
    for version in ("15.*", "not-a-version"):
        lock_text = f"websockets=={version} \\\n    {HASH_ONE}\n"
        with pytest.raises(ValueError, match="concrete PEP 440 version"):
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


def test_extract_preserves_valid_extras_in_a_locked_requirement():
    lock_text = "\n".join(
        [
            "uvicorn[standard]==0.34.0 \\",
            f"    {HASH_ONE}",
        ]
    )
    assert extract_locked_requirement(lock_text, "uvicorn") == (
        f"uvicorn[standard]==0.34.0 {HASH_ONE}\n"
    )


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

def test_extract_does_not_let_comment_continuation_hide_standalone_pin():
    lock_text = "\\n".join(
        [
            "# generated comment with a trailing continuation slash \\\\",
            "websockets==15.0.1 \\\\",
            f"    {HASH_ONE}",
        ]
    )
    assert extract_locked_requirement(lock_text, "websockets") == (
        f"websockets==15.0.1 {HASH_ONE}\\n"
    )


def test_extract_rejects_duplicate_pin_after_comment_with_trailing_backslash():
    lock_text = "\\n".join(
        [
            "# generated comment with a trailing continuation slash \\\\",
            "websockets==14.0.0 \\\\",
            f"    {HASH_ONE}",
            "websockets==15.0.1 \\\\",
            f"    {HASH_TWO}",
        ]
    )
    with pytest.raises(ValueError, match="exactly one"):
        extract_locked_requirement(lock_text, "websockets")


def test_extract_rejects_detached_hash_after_column_zero_pip_option():
    lock_text = "\\n".join(
        [
            "websockets==15.0.1 \\\\",
            f"    {HASH_ONE}",
            "--index-url https://packages.example.invalid/simple",
            HASH_TWO,
            "next-package==2.0.0 \\\\",
            "    --hash=sha256:" + "3" * 64,
        ]
    )
    with pytest.raises(ValueError, match="detached hash"):
        extract_locked_requirement(lock_text, "websockets")
