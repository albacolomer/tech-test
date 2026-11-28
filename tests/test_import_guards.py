"""The guard decision on its own: which file-level problems --force can override."""

from __future__ import annotations

import pytest

from catalog_sync.enums import RejectionReason
from catalog_sync.feed import FileIssue, ParsedFeed
from catalog_sync.importer import RemovalCheck, decide

R = RejectionReason


def feed(*codes: RejectionReason) -> ParsedFeed:
    return ParsedFeed(file_issues=tuple(FileIssue(code, f"problema {code}") for code in codes))


def removal(active: int, removed: int, max_ratio: float = 0.20) -> RemovalCheck:
    return RemovalCheck(active, frozenset(f"P{i}" for i in range(removed)), max_ratio)


def test_clean_feed_is_accepted_without_overriding_anything() -> None:
    decision = decide(feed(), removal(10, 2), force=False)

    assert decision.accepted
    assert (decision.reason, decision.overridden, decision.messages) == (None, (), ())


@pytest.mark.parametrize(
    ("active", "removed", "exceeded"),
    [(0, 0, False), (10, 2, False), (10, 3, True), (600, 120, False), (600, 121, True)],
)
def test_removal_guard_trips_only_above_the_limit(
    active: int, removed: int, exceeded: bool
) -> None:
    check = removal(active, removed)

    assert check.exceeded is exceeded
    assert decide(feed(), check, force=False).accepted is not exceeded


def test_removal_message_gives_the_numbers() -> None:
    assert removal(10, 3).message == (
        "el feed retiraría 3 de 10 productos activos (30.0%; el máximo es 20%)"
    )


@pytest.mark.parametrize("code", [R.TRUNCATED, R.TOO_MANY_INVALID])
def test_forceable_file_issues_need_force(code: RejectionReason) -> None:
    rejected = decide(feed(code), removal(10, 0), force=False)
    forced = decide(feed(code), removal(10, 0), force=True)

    assert (rejected.accepted, rejected.reason, rejected.overridden) == (False, code, ())
    assert (forced.accepted, forced.reason, forced.overridden) == (True, None, (code,))
    assert forced.messages == (f"problema {code}",)


def test_removal_guard_needs_force() -> None:
    rejected = decide(feed(), removal(10, 3), force=False)
    forced = decide(feed(), removal(10, 3), force=True)

    assert (rejected.accepted, rejected.reason) == (False, R.TOO_MANY_REMOVED)
    assert (forced.accepted, forced.overridden) == (True, (R.TOO_MANY_REMOVED,))


@pytest.mark.parametrize("code", [R.UNDECODABLE, R.HEADER_MISMATCH, R.NO_ROWS])
def test_structural_issues_cannot_be_forced(code: RejectionReason) -> None:
    decision = decide(feed(code), None, force=True)

    assert (decision.accepted, decision.reason, decision.overridden) == (False, code, ())


def test_every_tripped_guard_is_reported_and_the_first_is_the_reason() -> None:
    decision = decide(feed(R.TRUNCATED, R.TOO_MANY_INVALID), removal(10, 5), force=False)

    assert decision.reason is R.TRUNCATED
    assert len(decision.messages) == 3
    assert decision.messages[2].startswith("el feed retiraría 5 de 10")

    forced = decide(feed(R.TRUNCATED, R.TOO_MANY_INVALID), removal(10, 5), force=True)
    assert forced.overridden == (R.TRUNCATED, R.TOO_MANY_INVALID, R.TOO_MANY_REMOVED)
