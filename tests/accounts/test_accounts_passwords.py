"""Passwords: argon2id hashes, verification, rehashing and the minimum length."""

import pytest
from argon2 import PasswordHasher

from lawc.accounts import passwords
from lawc.accounts.passwords import (
    MAX_PASSWORD_LENGTH,
    MIN_PASSWORD_LENGTH,
    check_new_password,
    hash_password,
    needs_rehash,
    verify_dummy,
    verify_password,
)


def test_a_hash_is_an_argon2id_phc_string_and_never_the_password() -> None:
    hashed = hash_password("correct horse battery")
    assert hashed.startswith("$argon2id$v=19$")
    assert "correct horse battery" not in hashed
    # A salt per hash: the same password never hashes the same twice.
    assert hash_password("correct horse battery") != hashed


def test_verify_accepts_the_password_and_refuses_anything_else() -> None:
    hashed = hash_password("correct horse battery")
    assert verify_password(hashed, "correct horse battery") is True
    assert verify_password(hashed, "correct horse batterY") is False
    assert verify_password(hashed, "") is False


def test_a_damaged_hash_verifies_nothing() -> None:
    assert verify_password("$argon2id$not-a-hash", "anything at all") is False
    assert verify_password("", "anything at all") is False


def test_a_hash_with_weaker_parameters_needs_a_rehash() -> None:
    weak = PasswordHasher(time_cost=1, memory_cost=8 * 1024, parallelism=1).hash("pw")
    assert needs_rehash(weak) is True
    assert needs_rehash(hash_password("correct horse battery")) is False
    assert needs_rehash("$argon2id$not-a-hash") is True


def test_the_dummy_verification_runs_a_real_argon2_check(monkeypatch: pytest.MonkeyPatch) -> None:
    checked: list[tuple[str, bool]] = []
    real = passwords.verify_password

    def spy(hashed: str, password: str) -> bool:
        result = real(hashed, password)
        checked.append((hashed, result))
        return result

    monkeypatch.setattr(passwords, "verify_password", spy)
    assert verify_dummy("whatever was typed") is False
    [(hashed, matched)] = checked
    assert hashed.startswith("$argon2id$") and matched is False


@pytest.mark.parametrize("password", ["", "short", "x" * (MIN_PASSWORD_LENGTH - 1)])
def test_a_new_password_needs_the_minimum_length(password: str) -> None:
    with pytest.raises(ValueError, match=f"at least {MIN_PASSWORD_LENGTH} characters"):
        check_new_password(password)


def test_a_new_password_has_a_maximum_length_too() -> None:
    check_new_password("x" * MIN_PASSWORD_LENGTH)
    check_new_password("x" * MAX_PASSWORD_LENGTH)
    with pytest.raises(ValueError, match=f"at most {MAX_PASSWORD_LENGTH}"):
        check_new_password("x" * (MAX_PASSWORD_LENGTH + 1))


def test_hashing_refuses_a_short_password_unless_told_it_is_the_demo_seed() -> None:
    with pytest.raises(ValueError, match="at least"):
        hash_password("short")
    assert hash_password("short", check=False).startswith("$argon2id$")
