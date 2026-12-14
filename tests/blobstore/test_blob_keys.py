"""Tests for the content-addressed key scheme: `sha256/ab/cd/<hash>`."""

import hashlib

import pytest

from lawc.blobstore import blob_key, sha256_hex

HASH = hashlib.sha256(b"Grondwet").hexdigest()


def test_key_shards_on_the_first_four_hex_digits() -> None:
    assert blob_key(HASH) == f"sha256/{HASH[:2]}/{HASH[2:4]}/{HASH}"


def test_prefix_goes_in_front_of_the_scheme() -> None:
    assert (
        blob_key(HASH, prefix="w4-tests/run1/")
        == f"w4-tests/run1/sha256/{HASH[:2]}/{HASH[2:4]}/{HASH}"
    )


def test_sha256_hex_matches_hashlib() -> None:
    assert sha256_hex(b"Grondwet") == HASH


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "abc",
        HASH.upper(),  # keys use lowercase hex only, so one hash has one key
        HASH[:-1] + "g",
        HASH + "0",
        "../" + HASH[3:],
    ],
)
def test_rejects_anything_but_64_lowercase_hex_digits(bad: str) -> None:
    with pytest.raises(ValueError, match="SHA-256"):
        blob_key(bad)


@pytest.mark.parametrize("bad_prefix", ["no-slash", "/abs/", "a/../b/"])
def test_rejects_a_malformed_prefix(bad_prefix: str) -> None:
    with pytest.raises(ValueError, match="prefix"):
        blob_key(HASH, prefix=bad_prefix)
