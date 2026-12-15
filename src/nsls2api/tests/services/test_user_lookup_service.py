import asyncio
import logging
from unittest.mock import AsyncMock

import httpx
import pytest
from prometheus_client import REGISTRY

from nsls2api.infrastructure.config import get_settings
from nsls2api.models.user_lookup import UsernameLookupResult, UsernameLookupStatus
from nsls2api.services import (
    bnlpeople_service,
    graph_lookup_service,
    proposal_service,
    sync_service,
    user_lookup_service,
)
from nsls2api.tests.services.helpers import (
    APP_LOGGER,
    FAULTS,
    LIFE_NUMBER,
    PROPOSAL_ID,
    answer,
    mock_pass,
    pass_person,
    store_proposal,
    stored_user,
    use_graph_service,
)

FOUND = UsernameLookupStatus.FOUND
NOT_FOUND = UsernameLookupStatus.NOT_FOUND
FAILED = UsernameLookupStatus.FAILED


@pytest.mark.anyio
@pytest.mark.parametrize("handler", FAULTS)
async def test_sync_from_graph_keeps_usernames_on_any_fault(monkeypatch, handler):
    monkeypatch.setattr(get_settings(), "user_lookup_source", "graph_lookup")
    await store_proposal([stored_user(LIFE_NUMBER, "one@example.org", "existing")])
    person = pass_person(LIFE_NUMBER, "one@example.org")
    mock_pass(monkeypatch, [person], person)
    use_graph_service(monkeypatch, handler)
    people = AsyncMock()
    monkeypatch.setattr(bnlpeople_service, "get_username_by_id", people)

    await sync_service.synchronize_proposal_from_pass(PROPOSAL_ID)

    proposal = await proposal_service.proposal_by_id(PROPOSAL_ID)
    assert [u.username for u in proposal.users] == ["existing"]
    people.assert_not_awaited()


@pytest.mark.anyio
async def test_sync_from_graph_keeps_usernames_when_socket_is_missing(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(get_settings(), "user_lookup_source", "graph_lookup")
    monkeypatch.setattr(
        get_settings(), "graph_lookup_socket", str(tmp_path / "missing.sock")
    )
    await store_proposal([stored_user(LIFE_NUMBER, "one@example.org", "existing")])
    person = pass_person(LIFE_NUMBER, "one@example.org")
    mock_pass(monkeypatch, [person], person)

    await sync_service.synchronize_proposal_from_pass(PROPOSAL_ID)

    proposal = await proposal_service.proposal_by_id(PROPOSAL_ID)
    assert [u.username for u in proposal.users] == ["existing"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("handler", "expected"),
    [
        (answer(200, {"username": "updated"}), "updated"),
        # A first "not found" keeps the stored username (username_miss_service).
        (answer(404, {"error": "not_found"}), "existing"),
    ],
)
async def test_sync_from_graph_uses_its_answer(monkeypatch, handler, expected):
    monkeypatch.setattr(get_settings(), "user_lookup_source", "graph_lookup")
    await store_proposal([stored_user(LIFE_NUMBER, "one@example.org", "existing")])
    person = pass_person(LIFE_NUMBER, "one@example.org")
    mock_pass(monkeypatch, [person], person)
    use_graph_service(monkeypatch, handler)

    await sync_service.synchronize_proposal_from_pass(PROPOSAL_ID)

    proposal = await proposal_service.proposal_by_id(PROPOSAL_ID)
    assert [u.username for u in proposal.users] == [expected]


@pytest.mark.parametrize(
    ("people", "graph", "outcome"),
    [
        ((FOUND, "alice"), (FOUND, "alice"), "same"),
        ((FOUND, "alice"), (FOUND, "Alice"), "same_except_case"),
        ((FOUND, "alice"), (FOUND, "bob"), "different"),
        ((NOT_FOUND, None), (FOUND, "alice"), "graph_only"),
        ((FOUND, "alice"), (NOT_FOUND, None), "people_only"),
        ((NOT_FOUND, None), (NOT_FOUND, None), "neither"),
        ((FOUND, "alice"), (FAILED, None), "graph_failed"),
        ((FAILED, None), (FOUND, "alice"), "people_failed"),
        ((FAILED, None), (FAILED, None), "both_failed"),
    ],
)
def test_comparison_outcome(people, graph, outcome):
    assert (
        user_lookup_service.comparison_outcome(
            UsernameLookupResult(*people), UsernameLookupResult(*graph)
        )
        == outcome
    )


def comparison_count(outcome: str, graph_account: str) -> float:
    value = REGISTRY.get_sample_value(
        "nsls2api_user_lookup_comparisons_total",
        {"outcome": outcome, "graph_account": graph_account},
    )
    return value or 0.0


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("handler", "outcome", "graph_account"),
    [
        (
            answer(200, {"username": "alice", "account_enabled": True}),
            "same",
            "enabled",
        ),
        (
            answer(200, {"username": "alice", "account_enabled": False}),
            "same",
            "disabled",
        ),
        (answer(200, {"username": "bob"}), "different", "unknown"),
        (
            answer(503, {"error": "lookup_failed", "reason": "token"}),
            "graph_failed",
            "none",
        ),
    ],
)
async def test_compare_mode_counts_but_bnl_people_decides(
    monkeypatch, caplog, handler, outcome, graph_account
):
    monkeypatch.setattr(get_settings(), "user_lookup_compare", True)
    monkeypatch.setattr(
        bnlpeople_service,
        "get_username_by_id",
        AsyncMock(return_value=UsernameLookupResult(FOUND, "alice")),
    )
    use_graph_service(monkeypatch, handler)
    before = comparison_count(outcome, graph_account)

    with caplog.at_level(logging.DEBUG, logger=APP_LOGGER):
        result = await user_lookup_service.get_username_by_id(LIFE_NUMBER)

    assert result == UsernameLookupResult(FOUND, "alice")
    assert comparison_count(outcome, graph_account) == before + 1
    expected = f"outcome={outcome} graph_account={graph_account}"
    # One INFO line per comparison, whatever the outcome: the log is the full count.
    assert [r.levelno for r in caplog.records if expected in r.getMessage()] == [
        logging.INFO
    ]
    messages = [r.getMessage() for r in caplog.records]
    assert all(LIFE_NUMBER not in m and "alice" not in m for m in messages)


@pytest.mark.anyio
async def test_compare_many_counts_ids_that_differ_only_in_case_once(monkeypatch):
    people = AsyncMock(return_value=UsernameLookupResult(FOUND, "alice"))
    monkeypatch.setattr(bnlpeople_service, "get_username_by_id", people)
    requests = use_graph_service(monkeypatch, answer(200, {"username": "alice"}))

    counts = await user_lookup_service.compare_many(["4569B", "4569b", " 4569B "])

    assert counts == {("same", "unknown", ""): 1}
    assert people.await_count == 1
    assert len(requests) == 1


@pytest.mark.anyio
async def test_comparison_does_not_wait_longer_than_its_own_timeout(monkeypatch):
    monkeypatch.setattr(get_settings(), "user_lookup_compare_timeout", 0.05)
    monkeypatch.setattr(
        bnlpeople_service,
        "get_username_by_id",
        AsyncMock(return_value=UsernameLookupResult(FOUND, "alice")),
    )

    async def hung(request):
        await asyncio.sleep(5)
        return httpx.Response(200, json={"username": "alice"})

    use_graph_service(monkeypatch, hung)

    loop = asyncio.get_running_loop()
    start = loop.time()
    c = await user_lookup_service.compare_sources(LIFE_NUMBER)
    elapsed = loop.time() - start

    assert (c.outcome, c.graph_reason) == ("graph_failed", "compare_timeout")
    assert c.people == UsernameLookupResult(FOUND, "alice")
    assert elapsed < 1


@pytest.mark.anyio
async def test_unexpected_graph_error_is_failed_with_its_type(monkeypatch):
    monkeypatch.setattr(
        bnlpeople_service,
        "get_username_by_id",
        AsyncMock(return_value=UsernameLookupResult(FOUND, "alice")),
    )
    monkeypatch.setattr(
        graph_lookup_service,
        "get_username_by_id",
        AsyncMock(side_effect=RuntimeError("boom")),
    )

    c = await user_lookup_service.compare_sources(LIFE_NUMBER)

    assert (c.outcome, c.graph_reason) == ("graph_failed", "RuntimeError")
    assert c.people == UsernameLookupResult(FOUND, "alice")


@pytest.mark.anyio
async def test_cancelled_graph_lookup_is_not_turned_into_failed(monkeypatch):
    monkeypatch.setattr(
        bnlpeople_service,
        "get_username_by_id",
        AsyncMock(return_value=UsernameLookupResult(FOUND, "alice")),
    )
    monkeypatch.setattr(
        graph_lookup_service,
        "get_username_by_id",
        AsyncMock(side_effect=asyncio.CancelledError()),
    )

    with pytest.raises(asyncio.CancelledError):
        await user_lookup_service.compare_sources(LIFE_NUMBER)


@pytest.mark.anyio
async def test_compare_many_counts_each_distinct_id_once_and_skips_placeholders(
    monkeypatch,
):
    people = AsyncMock(return_value=UsernameLookupResult(FOUND, "alice"))
    monkeypatch.setattr(bnlpeople_service, "get_username_by_id", people)
    requests = use_graph_service(
        monkeypatch, answer(200, {"username": "alice", "account_enabled": False})
    )

    counts = await user_lookup_service.compare_many(
        ["50001", "50001", " 50001 ", "50002", "TBD", "", "idk", None]
    )

    assert counts == {("same", "disabled", ""): 2}
    assert sorted(c.args[0] for c in people.await_args_list) == ["50001", "50002"]
    assert len(requests) == 2


@pytest.mark.anyio
async def test_compare_reports_why_graph_failed(monkeypatch, caplog):
    monkeypatch.setattr(get_settings(), "user_lookup_compare", True)
    monkeypatch.setattr(
        bnlpeople_service,
        "get_username_by_id",
        AsyncMock(return_value=UsernameLookupResult(FOUND, "alice")),
    )
    use_graph_service(
        monkeypatch, answer(503, {"error": "lookup_failed", "reason": "ambiguous"})
    )

    counts = await user_lookup_service.compare_many([LIFE_NUMBER])
    with caplog.at_level(logging.INFO, logger=APP_LOGGER):
        await user_lookup_service.get_username_by_id(LIFE_NUMBER)

    assert counts == {("graph_failed", "none", "ambiguous"): 1}
    assert any(
        "outcome=graph_failed graph_account=none graph_reason=ambiguous"
        in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.anyio
async def test_live_compare_and_replay_send_the_same_id(monkeypatch):
    """An ID with spaces is cleaned the same way on both paths, for both sources."""
    monkeypatch.setattr(get_settings(), "user_lookup_compare", True)
    people = AsyncMock(return_value=UsernameLookupResult(FOUND, "alice"))
    monkeypatch.setattr(bnlpeople_service, "get_username_by_id", people)
    requests = use_graph_service(monkeypatch, answer(200, {"username": "alice"}))

    await user_lookup_service.get_username_by_id(f" {LIFE_NUMBER} ")
    counts = await user_lookup_service.compare_many([f" {LIFE_NUMBER} "])

    assert [c.args[0] for c in people.await_args_list] == [LIFE_NUMBER, LIFE_NUMBER]
    assert [r.url.path for r in requests] == [
        f"/v1/users/by-life-number/{LIFE_NUMBER}"
    ] * 2
    assert counts == {("same", "unknown", ""): 1}


@pytest.mark.anyio
async def test_compare_off_asks_only_bnl_people(monkeypatch):
    requests = use_graph_service(monkeypatch, answer(200, {"username": "bob"}))
    monkeypatch.setattr(
        bnlpeople_service,
        "get_username_by_id",
        AsyncMock(return_value=UsernameLookupResult(FOUND, "alice")),
    )

    result = await user_lookup_service.get_username_by_id(LIFE_NUMBER)

    assert result == UsernameLookupResult(FOUND, "alice")
    assert requests == []
