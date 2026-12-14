import asyncio
import logging
from unittest.mock import AsyncMock

import pytest

from nsls2api.infrastructure.config import get_settings
from nsls2api.models.pass_models import PassProposal
from nsls2api.models.user_lookup import UsernameLookupResult, UsernameLookupStatus
from nsls2api.services import (
    bnlpeople_service,
    facility_service,
    pass_service,
    proposal_service,
    sync_service,
    user_lookup_service,
)
from nsls2api.tests.services.helpers import (
    APP_LOGGER,
    LIFE_NUMBER,
    PROPOSAL_ID,
    answer,
    mock_pass,
    pass_person,
    use_graph_service,
)

FOUND = UsernameLookupStatus.FOUND
NOT_FOUND = UsernameLookupStatus.NOT_FOUND
FAILED = UsernameLookupStatus.FAILED


def mock_people(monkeypatch, *results: UsernameLookupResult) -> AsyncMock:
    people = AsyncMock(side_effect=list(results))
    monkeypatch.setattr(bnlpeople_service, "get_username_by_id", people)
    return people


def summaries(caplog) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("Username lookups for job:")
    ]


@pytest.mark.anyio
async def test_cycle_job_looks_up_each_person_once(monkeypatch):
    person = pass_person(LIFE_NUMBER, "one@example.org")
    # The same person on two proposals and a commissioning proposal, as PI and user.
    mock_pass(monkeypatch, [person], person)
    monkeypatch.setattr(facility_service, "cycle_year", AsyncMock(return_value="2026"))
    monkeypatch.setattr(
        proposal_service,
        "fetch_proposals_for_cycle",
        AsyncMock(return_value=[PROPOSAL_ID, PROPOSAL_ID]),
    )
    commissioning = PassProposal(
        Proposal_ID=int(PROPOSAL_ID), Proposal_Type_ID=123, Title="Commissioning"
    )
    monkeypatch.setattr(
        pass_service,
        "get_commissioning_proposals_by_year",
        AsyncMock(return_value=[commissioning]),
    )
    monkeypatch.setattr(sync_service, "update_proposals_with_cycle", AsyncMock())
    people = mock_people(monkeypatch, UsernameLookupResult(FOUND, "alice"))

    await sync_service.worker_synchronize_proposals_for_cycle_from_pass("2026-3")

    people.assert_awaited_once_with(LIFE_NUMBER)
    proposal = await proposal_service.proposal_by_id(PROPOSAL_ID)
    assert [u.username for u in proposal.users] == ["alice"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("service", "name"),
    [
        (facility_service, "cycle_year"),
        (proposal_service, "fetch_proposals_for_cycle"),
    ],
    ids=["cycle_year", "fetch_proposals_for_cycle"],
)
async def test_cycle_job_that_fails_early_still_logs_its_counts(
    monkeypatch, caplog, service, name
):
    monkeypatch.setattr(facility_service, "cycle_year", AsyncMock(return_value="2026"))
    monkeypatch.setattr(
        proposal_service, "fetch_proposals_for_cycle", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(service, name, AsyncMock(side_effect=RuntimeError("down")))

    with (
        caplog.at_level(logging.INFO, logger=APP_LOGGER),
        pytest.raises(RuntimeError),
    ):
        await sync_service.worker_synchronize_proposals_for_cycle_from_pass("2026-3")

    assert summaries(caplog) == [
        "Username lookups for job: asked 0 (found 0, not_found 0, failed 0), reused 0"
    ]


@pytest.mark.anyio
async def test_each_job_looks_up_again(monkeypatch):
    person = pass_person(LIFE_NUMBER, "one@example.org")
    mock_pass(monkeypatch, [person], person)
    people = mock_people(
        monkeypatch,
        UsernameLookupResult(FOUND, "alice"),
        UsernameLookupResult(FOUND, "alice2"),
    )

    await sync_service.worker_synchronize_proposal_from_pass(PROPOSAL_ID)
    await sync_service.worker_synchronize_proposal_from_pass(PROPOSAL_ID)

    assert people.await_count == 2
    proposal = await proposal_service.proposal_by_id(PROPOSAL_ID)
    assert [u.username for u in proposal.users] == ["alice2"]


@pytest.mark.anyio
async def test_ids_that_differ_only_in_case_are_one_lookup(monkeypatch):
    people = mock_people(monkeypatch, UsernameLookupResult(FOUND, "alice"))

    with user_lookup_service.lookup_cache():
        first = await user_lookup_service.get_username_by_id(" ab123 ")
        second = await user_lookup_service.get_username_by_id("AB123")

    assert first == second == UsernameLookupResult(FOUND, "alice")
    people.assert_awaited_once_with("ab123")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "result",
    [
        UsernameLookupResult(NOT_FOUND),
        UsernameLookupResult(FAILED, reason="http_500"),
    ],
)
async def test_not_found_and_failed_are_reused_within_the_job(monkeypatch, result):
    people = mock_people(monkeypatch, result)

    with user_lookup_service.lookup_cache():
        answers = [
            await user_lookup_service.get_username_by_id(LIFE_NUMBER) for _ in range(3)
        ]

    assert answers == [result] * 3
    people.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("handler", "expected"),
    [
        (answer(200, {"username": "alice"}), UsernameLookupResult(FOUND, "alice")),
        (answer(404, {"error": "not_found"}), UsernameLookupResult(NOT_FOUND)),
        (
            answer(503, {"error": "lookup_failed", "reason": "graph_unreachable"}),
            UsernameLookupResult(FAILED, reason="graph_unreachable"),
        ),
    ],
    ids=["found", "not_found", "failed"],
)
async def test_graph_source_is_asked_once_per_job(monkeypatch, handler, expected):
    monkeypatch.setattr(get_settings(), "user_lookup_source", "graph_lookup")
    requests = use_graph_service(monkeypatch, handler)
    people = AsyncMock()
    monkeypatch.setattr(bnlpeople_service, "get_username_by_id", people)

    with user_lookup_service.lookup_cache():
        answers = [
            await user_lookup_service.get_username_by_id(LIFE_NUMBER) for _ in range(3)
        ]

    assert [(a.status, a.username, a.reason) for a in answers] == [
        (expected.status, expected.username, expected.reason)
    ] * 3
    assert len(requests) == 1
    people.assert_not_awaited()


@pytest.mark.anyio
async def test_no_job_no_cache(monkeypatch):
    people = mock_people(
        monkeypatch,
        UsernameLookupResult(FOUND, "alice"),
        UsernameLookupResult(FOUND, "alice"),
    )

    with user_lookup_service.lookup_cache():
        await user_lookup_service.get_username_by_id(LIFE_NUMBER)
    await user_lookup_service.get_username_by_id(LIFE_NUMBER)

    assert people.await_count == 2


@pytest.mark.anyio
async def test_placeholders_are_not_cached_or_counted(monkeypatch, caplog):
    people = AsyncMock(return_value=UsernameLookupResult(NOT_FOUND))
    monkeypatch.setattr(bnlpeople_service, "get_username_by_id", people)

    with (
        caplog.at_level(logging.INFO, logger=APP_LOGGER),
        user_lookup_service.lookup_cache(),
    ):
        await user_lookup_service.get_username_by_id("TBD")
        await user_lookup_service.get_username_by_id(None)

    assert people.await_count == 2
    assert summaries(caplog) == [
        "Username lookups for job: asked 0 (found 0, not_found 0, failed 0), reused 0"
    ]


@pytest.mark.anyio
async def test_a_cache_opened_inside_a_job_keeps_the_jobs(monkeypatch, caplog):
    people = mock_people(monkeypatch, UsernameLookupResult(FOUND, "alice"))

    with (
        caplog.at_level(logging.INFO, logger=APP_LOGGER),
        user_lookup_service.lookup_cache(),
    ):
        await user_lookup_service.get_username_by_id(LIFE_NUMBER)
        with user_lookup_service.lookup_cache():
            await user_lookup_service.get_username_by_id(LIFE_NUMBER)
        await user_lookup_service.get_username_by_id(LIFE_NUMBER)

    people.assert_awaited_once()
    assert len(summaries(caplog)) == 1


@pytest.mark.anyio
async def test_jobs_running_at_the_same_time_do_not_share(monkeypatch):
    people = AsyncMock(return_value=UsernameLookupResult(FOUND, "alice"))
    monkeypatch.setattr(bnlpeople_service, "get_username_by_id", people)
    first_asked = asyncio.Event()
    second_done = asyncio.Event()

    async def first_job():
        with user_lookup_service.lookup_cache():
            await user_lookup_service.get_username_by_id(LIFE_NUMBER)
            first_asked.set()
            await second_done.wait()

    async def second_job():
        with user_lookup_service.lookup_cache():
            await first_asked.wait()
            await user_lookup_service.get_username_by_id(LIFE_NUMBER)
            second_done.set()

    await asyncio.wait_for(asyncio.gather(first_job(), second_job()), timeout=5)

    assert people.await_count == 2


@pytest.mark.anyio
async def test_comparison_runs_once_per_person_per_job(monkeypatch, caplog):
    monkeypatch.setattr(get_settings(), "user_lookup_compare", True)
    people = mock_people(monkeypatch, UsernameLookupResult(FOUND, "alice"))
    requests = use_graph_service(monkeypatch, answer(200, {"username": "alice"}))

    with (
        caplog.at_level(logging.INFO, logger=APP_LOGGER),
        user_lookup_service.lookup_cache(),
    ):
        for _ in range(3):
            result = await user_lookup_service.get_username_by_id(LIFE_NUMBER)

    assert result == UsernameLookupResult(FOUND, "alice")
    people.assert_awaited_once()
    assert len(requests) == 1
    comparisons = [
        r for r in caplog.records if "User lookup comparison" in r.getMessage()
    ]
    assert len(comparisons) == 1


@pytest.mark.anyio
async def test_job_summary_counts_without_identifiers(monkeypatch, caplog):
    mock_people(
        monkeypatch,
        UsernameLookupResult(FOUND, "alice"),
        UsernameLookupResult(NOT_FOUND),
        UsernameLookupResult(FAILED, reason="http_500"),
        UsernameLookupResult(FOUND, "bob"),
    )
    ids = ["50001", "50002", "50001", "50003", "50002", "50004", "50001"]

    with (
        caplog.at_level(logging.INFO, logger=APP_LOGGER),
        user_lookup_service.lookup_cache(),
    ):
        for bnl_id in ids:
            await user_lookup_service.get_username_by_id(bnl_id)

    assert summaries(caplog) == [
        "Username lookups for job: asked 4 (found 2, not_found 1, failed 1), reused 3"
    ]
    messages = [r.getMessage() for r in caplog.records]
    assert not any(i in m for i in ids + ["alice", "bob"] for m in messages)


@pytest.mark.anyio
async def test_summary_is_logged_when_the_job_fails(monkeypatch, caplog):
    mock_people(monkeypatch, UsernameLookupResult(FOUND, "alice"))

    with (
        caplog.at_level(logging.INFO, logger=APP_LOGGER),
        pytest.raises(RuntimeError),
        user_lookup_service.lookup_cache(),
    ):
        await user_lookup_service.get_username_by_id(LIFE_NUMBER)
        raise RuntimeError("PASS went away")

    assert summaries(caplog) == [
        "Username lookups for job: asked 1 (found 1, not_found 0, failed 0), reused 0"
    ]
