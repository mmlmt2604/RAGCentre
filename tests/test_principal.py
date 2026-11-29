"""The Principal dataclass: immutable, and it cannot describe an impossible caller."""

from __future__ import annotations

import dataclasses

import pytest

from ragcentre.api.principal import Principal, anonymous


def test_principal_is_frozen_and_hides_the_csrf_secret() -> None:
    principal = Principal(kind="session", scope="full", user_id="u1", csrf_secret="s3cret")
    with pytest.raises(dataclasses.FrozenInstanceError):
        principal.scope = "read"  # type: ignore[misc]
    assert "s3cret" not in repr(principal)


def test_team_fields_are_unset_for_every_principal_today() -> None:
    assert anonymous().team_id is None
    assert anonymous().platform_admin is False


@pytest.mark.parametrize(
    "kwargs",
    [
        {"kind": "none", "scope": "full"},
        {"kind": "key", "scope": "none", "key_id": "k"},
        {"kind": "session", "scope": "full", "user_id": "u"},
        {"kind": "session", "scope": "full", "csrf_secret": "c"},
        {"kind": "key", "scope": "read"},
    ],
)
def test_impossible_principals_are_rejected(kwargs: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        Principal(**kwargs)  # type: ignore[arg-type]
