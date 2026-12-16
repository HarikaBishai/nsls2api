import asyncio
import datetime
import logging
from unittest.mock import AsyncMock

import pytest
from pymongo.errors import DuplicateKeyError

from nsls2api.infrastructure.config import get_settings
from nsls2api.models.proposals import Proposal
from nsls2api.models.user_lookup import UsernameLookupResult, UsernameLookupStatus
from nsls2api.models.username_misses import UsernameMiss
from nsls2api.services import (
    bnlpeople_service,
    proposal_service,
    sync_service,
    username_miss_service,
)
from nsls2api.tests.services.helpers import (
    APP_LOGGER,
    LIFE_NUMBER,
    PROPOSAL_ID,
    mock_pass,
    pass_person,
    store_proposal,
    stored_user,
)

FOUND = UsernameLookupStatus.FOUND
NOT_FOUND = UsernameLookupStatus.NOT_FOUND
FAILED = UsernameLookupStatus.FAILED
SOURCE = "bnl_people"


async def miss() -> dict | None:
    return await UsernameMiss.get_pymongo_collection().find_one({"bnl_id": LIFE_NUMBER})


async def age_miss(*, missing_days=0.0, counted_hours_ago=0.0, bnl_id=LIFE_NUMBER):
    """Move a record back in time, as if its checks had happened earlier."""
    now = datetime.datetime.now()
    await UsernameMiss.get_pymongo_collection().update_one(
        {"bnl_id": bnl_id},
        {
            "$set": {
                "missing_since": now - datetime.timedelta(days=missing_days),
                "last_counted_at": now - datetime.timedelta(hours=counted_hours_ago),
            }
        },
    )


async def checks_after_hours(n: int) -> bool:
    """Count n checks, each more than an interval after the one before."""
    decision = False
    for _ in range(n):
        decision = await username_miss_service.may_clear(LIFE_NUMBER, SOURCE)
        record = await miss()
        await age_miss(
            missing_days=(datetime.datetime.now() - record["missing_since"]).days,
            counted_hours_ago=2,
        )
    return decision


# The rule


@pytest.mark.anyio
async def test_a_first_not_found_keeps_the_username_and_starts_a_run():
    assert await username_miss_service.may_clear(LIFE_NUMBER, SOURCE) is False

    record = await miss()
    assert record["checks"] == 1
    assert record["source"] == SOURCE
    assert record["missing_since"] == record["last_counted_at"]


@pytest.mark.anyio
async def test_checks_within_the_interval_count_once():
    for _ in range(5):
        await username_miss_service.may_clear(LIFE_NUMBER, SOURCE)

    assert (await miss())["checks"] == 1


@pytest.mark.anyio
async def test_a_check_after_the_interval_counts():
    await username_miss_service.may_clear(LIFE_NUMBER, SOURCE)
    await age_miss(counted_hours_ago=2)

    await username_miss_service.may_clear(LIFE_NUMBER, SOURCE)

    assert (await miss())["checks"] == 2


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("missing_days", "checks", "cleared"),
    [
        (8, 2, False),  # long enough, too few checks
        (6, 5, False),  # enough checks, not long enough
        (7, 3, True),  # both: at least 7 days and 3 checks
    ],
)
async def test_cleared_only_after_7_days_and_3_checks(missing_days, checks, cleared):
    await username_miss_service.may_clear(LIFE_NUMBER, SOURCE)
    await UsernameMiss.get_pymongo_collection().update_one(
        {"bnl_id": LIFE_NUMBER},
        {
            "$set": {
                "checks": checks - 1,
                "missing_since": datetime.datetime.now()
                - datetime.timedelta(days=missing_days),
                "last_counted_at": datetime.datetime.now()
                - datetime.timedelta(hours=2),
            }
        },
    )

    assert await username_miss_service.may_clear(LIFE_NUMBER, SOURCE) is cleared
    assert (await miss())["checks"] == checks


@pytest.mark.anyio
async def test_three_checks_in_a_few_hours_are_not_enough():
    assert await checks_after_hours(3) is False
    assert (await miss())["checks"] == 3


@pytest.mark.anyio
async def test_a_found_ends_the_run():
    await username_miss_service.may_clear(LIFE_NUMBER, SOURCE)

    await username_miss_service.found(LIFE_NUMBER)

    assert await miss() is None


@pytest.mark.anyio
async def test_another_source_starts_the_run_again():
    await username_miss_service.may_clear(LIFE_NUMBER, SOURCE)
    await UsernameMiss.get_pymongo_collection().update_one(
        {"bnl_id": LIFE_NUMBER},
        {"$set": {"checks": 9, "missing_since": datetime.datetime(2026, 1, 1)}},
    )

    assert await username_miss_service.may_clear(LIFE_NUMBER, "graph_lookup") is False

    record = await miss()
    assert (record["source"], record["checks"]) == ("graph_lookup", 1)
    assert record["missing_since"] > datetime.datetime(2026, 1, 1)


@pytest.mark.anyio
async def test_an_expired_record_not_yet_deleted_starts_the_run_again():
    # MongoDB deletes expired records some time after they expire.
    await username_miss_service.may_clear(LIFE_NUMBER, SOURCE)
    await UsernameMiss.get_pymongo_collection().update_one(
        {"bnl_id": LIFE_NUMBER},
        {
            "$set": {
                "checks": 9,
                "missing_since": datetime.datetime.now() - datetime.timedelta(days=120),
                "last_counted_at": datetime.datetime.now()
                - datetime.timedelta(days=91),
            }
        },
    )

    assert await username_miss_service.may_clear(LIFE_NUMBER, SOURCE) is False

    record = await miss()
    assert record["checks"] == 1
    assert record["missing_since"] > datetime.datetime.now() - datetime.timedelta(
        minutes=1
    )


@pytest.mark.anyio
async def test_ids_that_differ_only_in_case_are_one_person():
    await username_miss_service.may_clear(" ab123 ", SOURCE)
    await username_miss_service.found("AB123")

    assert await UsernameMiss.count() == 0


@pytest.mark.anyio
async def test_concurrent_checks_make_one_record_and_one_check():
    await asyncio.gather(
        *(username_miss_service.may_clear(LIFE_NUMBER, SOURCE) for _ in range(5))
    )

    assert await UsernameMiss.count() == 1
    assert (await miss())["checks"] == 1


@pytest.mark.anyio
async def test_a_record_deleted_during_a_concurrent_first_check_keeps_the_username(
    monkeypatch,
):
    # Another job inserts the first record, then a third finds the person and
    # deletes it, between this job's insert and its read.
    collection = UsernameMiss.get_pymongo_collection()

    class RacingJobs:
        def __getattr__(self, name):
            return getattr(collection, name)

        async def find_one_and_update(self, query, update, *args, **kwargs):
            if kwargs.get("upsert"):
                raise DuplicateKeyError("E11000 duplicate key error")
            return await collection.find_one_and_update(query, update, *args, **kwargs)

        async def find_one(self, *args, **kwargs):
            return None

    monkeypatch.setattr(UsernameMiss, "get_pymongo_collection", lambda *a: RacingJobs())

    assert await username_miss_service.may_clear(LIFE_NUMBER, SOURCE) is False


@pytest.mark.anyio
async def test_no_grace_clears_at_once(monkeypatch):
    monkeypatch.setattr(get_settings(), "username_missing_min_days", 0)
    monkeypatch.setattr(get_settings(), "username_missing_min_checks", 1)

    assert await username_miss_service.may_clear(LIFE_NUMBER, SOURCE) is True


@pytest.mark.anyio
async def test_records_expire_90_days_after_the_last_check():
    await username_miss_service.may_clear(LIFE_NUMBER, SOURCE)

    indexes = await UsernameMiss.get_pymongo_collection().index_information()
    assert indexes["last_counted_at_expiring"]["expireAfterSeconds"] == 90 * 86400
    assert indexes["bnl_id_unique"]["unique"] is True


# Through the sync


def directory_answers(monkeypatch, *results):
    people = AsyncMock(side_effect=list(results))
    monkeypatch.setattr(bnlpeople_service, "get_username_by_id", people)
    return people


async def stored_username() -> str | None:
    proposal = await proposal_service.proposal_by_id(PROPOSAL_ID)
    return proposal.users[0].username


@pytest.fixture
async def alice_on_a_proposal(monkeypatch):
    await store_proposal([stored_user(LIFE_NUMBER, "a@example.org", "alice")])
    person = pass_person(LIFE_NUMBER, "a@example.org")
    mock_pass(monkeypatch, [person], person)


@pytest.mark.anyio
async def test_the_sync_keeps_a_username_not_found_until_the_grace_ends(
    monkeypatch, alice_on_a_proposal
):
    directory_answers(monkeypatch, *[UsernameLookupResult(NOT_FOUND)] * 2)

    await sync_service.worker_synchronize_proposal_from_pass(PROPOSAL_ID)
    assert await stored_username() == "alice"

    # Missing for 7 days, on 3 checks: the next "not found" clears it.
    await UsernameMiss.get_pymongo_collection().update_one(
        {"bnl_id": LIFE_NUMBER},
        {
            "$set": {
                "checks": 2,
                "missing_since": datetime.datetime.now() - datetime.timedelta(days=7),
                "last_counted_at": datetime.datetime.now()
                - datetime.timedelta(hours=2),
            }
        },
    )
    summary = await sync_service.worker_synchronize_proposal_from_pass(PROPOSAL_ID)

    assert await stored_username() is None
    # The clearing is a removal like any other, under the removal limit.
    assert summary.causes["cleared"] == 1


@pytest.mark.anyio
async def test_a_found_in_the_sync_ends_the_run(monkeypatch, alice_on_a_proposal):
    directory_answers(
        monkeypatch,
        UsernameLookupResult(NOT_FOUND),
        UsernameLookupResult(FOUND, "alice"),
    )

    await sync_service.worker_synchronize_proposal_from_pass(PROPOSAL_ID)
    assert await miss() is not None
    await sync_service.worker_synchronize_proposal_from_pass(PROPOSAL_ID)

    assert await miss() is None
    assert await stored_username() == "alice"


@pytest.mark.anyio
async def test_a_failed_lookup_neither_counts_nor_ends_the_run(
    monkeypatch, alice_on_a_proposal
):
    directory_answers(
        monkeypatch,
        UsernameLookupResult(NOT_FOUND),
        UsernameLookupResult(FAILED, reason="http_500"),
    )
    await sync_service.worker_synchronize_proposal_from_pass(PROPOSAL_ID)
    before = await miss()
    await age_miss(counted_hours_ago=2)

    await sync_service.worker_synchronize_proposal_from_pass(PROPOSAL_ID)

    after = await miss()
    assert after["checks"] == before["checks"] == 1
    assert await stored_username() == "alice"


@pytest.mark.anyio
async def test_no_record_for_a_person_without_a_stored_username(monkeypatch):
    await store_proposal([stored_user(LIFE_NUMBER, "a@example.org", None)])
    person = pass_person(LIFE_NUMBER, "a@example.org")
    mock_pass(monkeypatch, [person], person)
    directory_answers(monkeypatch, UsernameLookupResult(NOT_FOUND))

    await sync_service.worker_synchronize_proposal_from_pass(PROPOSAL_ID)

    assert await miss() is None
    assert await stored_username() is None


@pytest.mark.anyio
async def test_one_check_and_one_decision_per_person_per_job(monkeypatch, caplog):
    await store_proposal([stored_user(LIFE_NUMBER, "a@example.org", "alice")])
    await Proposal(
        proposal_id="999777",
        data_session="pass-999777",
        users=[stored_user(LIFE_NUMBER, "a@example.org", "alice")],
    ).insert()
    person = pass_person(LIFE_NUMBER, "a@example.org")
    mock_pass(monkeypatch, [person], person)
    directory_answers(monkeypatch, UsernameLookupResult(NOT_FOUND))
    collection = UsernameMiss.get_pymongo_collection()
    writes = AsyncMock(wraps=collection.find_one_and_update)
    monkeypatch.setattr(
        UsernameMiss,
        "get_pymongo_collection",
        lambda *args: type(
            "Recording",
            (),
            {
                "find_one_and_update": writes,
                "find_one": collection.find_one,
                "delete_one": collection.delete_one,
            },
        )(),
    )

    with caplog.at_level(logging.INFO, logger=APP_LOGGER):
        async with sync_service._sync_job():
            for proposal_id in [PROPOSAL_ID, "999777", PROPOSAL_ID]:
                await sync_service.synchronize_proposal_from_pass(proposal_id)

    # The first sync counts the check; the others reuse the job's decision.
    assert writes.await_count == 3
    assert (await collection.find_one({"bnl_id": LIFE_NUMBER}))["checks"] == 1
    lines = [m for m in caplog.messages if m.startswith("Usernames not found")]
    assert lines == ["Usernames not found for job: kept 1, cleared 0 (people)"]
    assert not any(LIFE_NUMBER in m or "alice" in m for m in caplog.messages)
