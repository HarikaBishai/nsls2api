import asyncio
import datetime
import logging
import random
from types import SimpleNamespace
from unittest.mock import AsyncMock

import bson
import pymongo
import pytest
from pymongo.errors import AutoReconnect

from nsls2api.infrastructure.config import get_settings
from nsls2api.models.jobs import (
    BackgroundJob,
    JobActions,
    JobStatus,
    JobSyncParameters,
)
from nsls2api.models.proposals import Proposal, User
from nsls2api.models.user_lookup import UsernameLookupResult, UsernameLookupStatus
from nsls2api.services import (
    background_service,
    bnlpeople_service,
    facility_service,
    pass_service,
    proposal_service,
    sync_service,
    username_removal_service,
)
from nsls2api.services.username_removal_service import (
    OVER_LIMIT,
    RemovalSummary,
    hold_removals,
    removals,
    removed_usernames,
)
from nsls2api.tests.services.helpers import (
    APP_LOGGER,
    PROPOSAL_ID,
    mock_pass,
    pass_person,
    store_proposal,
    stored_user,
)

FOUND = UsernameLookupStatus.FOUND
NOT_FOUND = UsernameLookupStatus.NOT_FOUND


@pytest.fixture(autouse=True)
def no_missing_grace(monkeypatch):
    # These tests are about the removal limit: a "not found" clears at once here.
    # The grace period itself is tested in test_username_misses.py.
    monkeypatch.setattr(get_settings(), "username_missing_min_days", 0)
    monkeypatch.setattr(get_settings(), "username_missing_min_checks", 1)


ALICE = stored_user("50001", "a@example.org", "alice")
BOB = stored_user("50002", "b@example.org", "bob")
CAROL = stored_user("50003", "c@example.org", "carol")


def user(bnl_id, username, email=None):
    return User(
        bnl_id=bnl_id, email=email or f"{bnl_id}@example.org", username=username
    )


# What counts as a removal


def test_removed_usernames():
    stored = [ALICE, BOB, CAROL, user("50005", "Erin")]
    new = [
        ALICE,
        user("50002", None),  # not found: cleared
        # CAROL: no longer in PASS
        user("50004", "dave"),  # new person: not a removal
        user("50005", "erin"),  # case only: not a removal
    ]
    assert removed_usernames(stored, new) == {"bob", "carol"}


def test_a_changed_username_removes_the_old_one():
    assert removed_usernames([ALICE], [user("50001", "alice2")]) == {"alice"}


def test_each_removal_has_its_cause():
    stored = [ALICE, BOB, CAROL, user(None, "dan"), user("TBD", "eve")]
    new = [
        user("50001", None),
        user("50002", "bob2"),
        user("tbd", None),  # a placeholder is never the same person
    ]
    assert removals(stored, new) == {
        "alice": "cleared",
        "bob": "changed",
        "carol": "left_proposal",
        "dan": "left_proposal",
        "eve": "left_proposal",
    }


def test_no_stored_proposal_removes_nothing():
    assert removed_usernames(None, [ALICE]) == set()


def test_hold_removals_puts_back_every_removed_username():
    stored = [ALICE, BOB, CAROL, user("50006", "frank")]
    new = [
        ALICE,
        user("50002", None, "new-b@example.org"),
        user("50004", "dave"),
        user("50006", "frank2"),
    ]

    held = hold_removals(stored, new)

    assert [(u.bnl_id, u.username, u.email) for u in held] == [
        ("50001", "alice", "a@example.org"),
        ("50002", "bob", "new-b@example.org"),  # other fields from PASS
        ("50004", "dave", "50004@example.org"),
        ("50006", "frank", "50006@example.org"),  # the change waits too
        ("50003", "carol", "c@example.org"),  # kept on the proposal
    ]
    assert removed_usernames(stored, held) == set()
    assert [u.username for u in new] == ["alice", None, "dave", "frank2"]


@pytest.mark.parametrize(
    ("stored", "new"),
    [
        # Two stored usernames for one ID: holding "later" must not drop "existing".
        (
            [user("50001", "existing"), user("50001", "later")],
            [user("50001", "existing")],
        ),
        # The new username of one person is the stored username of another.
        ([user("50001", "alice"), user("50002", "bob")], [user("50001", "bob")]),
    ],
)
def test_hold_removals_never_drops_a_stored_username(stored, new):
    held = hold_removals(stored, new)

    assert removed_usernames(stored, held) == set()
    assert {u.username for u in held} >= {u.username for u in new if u.username}


def test_hold_removals_never_removes_anything_on_random_lists():
    rng = random.Random(486488)
    ids = ["50001", "50002", "50003", "TBD", None]
    names = ["alice", "Alice", "bob", "carol", None]

    def people():
        return [
            user(rng.choice(ids), rng.choice(names)) for _ in range(rng.randint(0, 5))
        ]

    for _ in range(2000):
        stored, new = people(), people()
        held = hold_removals(stored, new)
        assert removed_usernames(stored, held) == set(), (stored, new, held)


# The sync, in each mode


async def setup_two_removals(monkeypatch):
    """Stored alice, bob and carol; PASS lists alice, bob (not found) and dave."""
    await store_proposal([ALICE, BOB, CAROL])
    pi = pass_person("50001", "a@example.org")
    mock_pass(
        monkeypatch,
        [
            pi,
            pass_person("50002", "b@example.org"),
            pass_person("50004", "d@example.org"),
        ],
        pi,
    )
    answers = {
        "50001": UsernameLookupResult(FOUND, "alice"),
        "50002": UsernameLookupResult(NOT_FOUND),
        "50004": UsernameLookupResult(FOUND, "dave"),
    }
    monkeypatch.setattr(
        bnlpeople_service,
        "get_username_by_id",
        AsyncMock(side_effect=lambda bnl_id: answers[bnl_id]),
    )


def use_limit(monkeypatch, limit, mode):
    monkeypatch.setattr(get_settings(), "username_removal_limit", limit)
    monkeypatch.setattr(get_settings(), "username_removal_limit_mode", mode)


async def stored_usernames():
    proposal = await proposal_service.proposal_by_id(PROPOSAL_ID)
    return sorted((u.bnl_id, u.username) for u in proposal.users)


# bob is cleared and carol left the proposal.
TWO = "due 2 on 1 proposals (cleared 1, left_proposal 1, changed 0)"
TWO_CAUSES = {"cleared": 1, "left_proposal": 1, "changed": 0}

ALL_WRITTEN = [("50001", "alice"), ("50002", None), ("50004", "dave")]
ALL_HELD = [("50001", "alice"), ("50002", "bob"), ("50003", "carol"), ("50004", "dave")]


def removal_lines(caplog):
    return [
        (r.levelno, r.getMessage())
        for r in caplog.records
        if r.getMessage().startswith("Username removals")
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("limit", [2, 1, 0])
async def test_log_mode_writes_every_removal(monkeypatch, caplog, limit):
    use_limit(monkeypatch, limit, "log")
    await setup_two_removals(monkeypatch)

    with caplog.at_level(logging.INFO, logger=APP_LOGGER):
        summary = await sync_service.worker_synchronize_proposal_from_pass(PROPOSAL_ID)

    assert await stored_usernames() == ALL_WRITTEN
    assert summary == RemovalSummary(2, TWO_CAUSES, {PROPOSAL_ID: 2}, False)
    counts = f"{TWO}, limit {limit}, mode log"
    expected = [(logging.INFO, f"Username removals for job: {counts}, written")]
    if limit < 2:
        expected.append((logging.WARNING, f"{OVER_LIMIT}: {counts}, written"))
    assert removal_lines(caplog) == expected


@pytest.mark.anyio
async def test_enforce_mode_at_the_limit_writes_the_removals(monkeypatch, caplog):
    use_limit(monkeypatch, 2, "enforce")
    await setup_two_removals(monkeypatch)

    with caplog.at_level(logging.INFO, logger=APP_LOGGER):
        summary = await sync_service.worker_synchronize_proposal_from_pass(PROPOSAL_ID)

    assert await stored_usernames() == ALL_WRITTEN
    assert summary == RemovalSummary(2, TWO_CAUSES, {PROPOSAL_ID: 2}, False)
    assert removal_lines(caplog) == [
        (
            logging.INFO,
            f"Username removals for job: {TWO}, limit 2, mode enforce, written",
        )
    ]


@pytest.mark.anyio
async def test_enforce_mode_over_the_limit_holds_the_removals(monkeypatch, caplog):
    use_limit(monkeypatch, 1, "enforce")
    await setup_two_removals(monkeypatch)

    with caplog.at_level(logging.INFO, logger=APP_LOGGER):
        summary = await sync_service.worker_synchronize_proposal_from_pass(PROPOSAL_ID)

    # Everything else is written: dave is added and the title updated.
    assert await stored_usernames() == ALL_HELD
    proposal = await proposal_service.proposal_by_id(PROPOSAL_ID)
    assert proposal.title == "Test proposal"
    assert summary == RemovalSummary(2, TWO_CAUSES, {PROPOSAL_ID: 2}, True)
    counts = f"{TWO}, limit 1, mode enforce"
    assert removal_lines(caplog) == [
        (logging.INFO, f"Username removals for job: {counts}, held"),
        (logging.WARNING, f"{OVER_LIMIT}: {counts}, held"),
    ]


@pytest.mark.anyio
async def test_allowed_removals_are_written_over_the_limit(monkeypatch, caplog):
    use_limit(monkeypatch, 0, "enforce")
    await setup_two_removals(monkeypatch)

    with caplog.at_level(logging.INFO, logger=APP_LOGGER):
        summary = await sync_service.worker_synchronize_proposal_from_pass(
            PROPOSAL_ID, allow_removals=True
        )

    assert await stored_usernames() == ALL_WRITTEN
    assert summary == RemovalSummary(2, TWO_CAUSES, {PROPOSAL_ID: 2}, False)
    assert removal_lines(caplog) == [
        (
            logging.INFO,
            f"Username removals for job: {TWO}, limit 0, mode enforce, allowed",
        )
    ]


@pytest.mark.anyio
async def test_enforce_mode_writes_nothing_removed_when_the_job_fails(
    monkeypatch, caplog
):
    use_limit(monkeypatch, 50, "enforce")
    await setup_two_removals(monkeypatch)

    with (
        caplog.at_level(logging.INFO, logger=APP_LOGGER),
        pytest.raises(RuntimeError),
    ):
        async with sync_service._sync_job():
            await sync_service.synchronize_proposal_from_pass(PROPOSAL_ID)
            raise RuntimeError("PASS went away")

    assert await stored_usernames() == ALL_HELD
    assert removal_lines(caplog) == [
        (
            logging.INFO,
            f"Username removals for job: {TWO}, limit 50, mode enforce, failed",
        )
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["log", "enforce"])
async def test_a_failed_job_over_the_limit_warns_only_if_it_wrote(
    monkeypatch, caplog, mode
):
    use_limit(monkeypatch, 1, mode)
    await setup_two_removals(monkeypatch)

    with (
        caplog.at_level(logging.INFO, logger=APP_LOGGER),
        pytest.raises(RuntimeError),
    ):
        async with sync_service._sync_job():
            await sync_service.synchronize_proposal_from_pass(PROPOSAL_ID)
            raise RuntimeError("PASS went away")

    counts = f"{TWO}, limit 1, mode {mode}"
    expected = [(logging.INFO, f"Username removals for job: {counts}, failed")]
    if mode == "log":
        # The removals up to the failure were written.
        assert await stored_usernames() == ALL_WRITTEN
        expected.append((logging.WARNING, f"{OVER_LIMIT}: {counts}, failed"))
    else:
        assert await stored_usernames() == ALL_HELD
    assert removal_lines(caplog) == expected


@pytest.mark.anyio
async def test_a_failed_job_carries_what_it_counted(monkeypatch):
    use_limit(monkeypatch, 50, "log")
    await setup_two_removals(monkeypatch)

    with pytest.raises(RuntimeError) as failure:
        async with sync_service._sync_job():
            await sync_service.synchronize_proposal_from_pass(PROPOSAL_ID)
            raise RuntimeError("PASS went away")

    assert failure.value.removal_summary == RemovalSummary(
        2, TWO_CAUSES, {PROPOSAL_ID: 2}, False
    )


@pytest.mark.anyio
async def test_enforce_mode_skips_a_proposal_changed_during_the_job(
    monkeypatch, caplog
):
    use_limit(monkeypatch, 50, "enforce")
    await setup_two_removals(monkeypatch)

    with caplog.at_level(logging.INFO, logger=APP_LOGGER):
        async with sync_service._sync_job():
            await sync_service.synchronize_proposal_from_pass(PROPOSAL_ID)
            proposal = await proposal_service.proposal_by_id(PROPOSAL_ID)
            proposal.users.append(user("50009", "zed"))
            await proposal.save()

    assert await stored_usernames() == sorted([*ALL_HELD, ("50009", "zed")])
    assert (
        logging.WARNING,
        (
            "Username removals for job not written on 1 proposals (1 changed during"
            " the job, 0 failed to write: none); the next sync finds them again"
        ),
    ) in removal_lines(caplog)


@pytest.mark.anyio
async def test_a_proposal_changed_by_another_sync_is_synced_again(monkeypatch, caplog):
    use_limit(monkeypatch, 0, "enforce")
    await store_proposal([ALICE])
    pi = pass_person("50001", "a@example.org")
    mock_pass(monkeypatch, [pi], pi)
    pass_proposal = pass_service.get_proposal.return_value

    async def another_sync_writes_first(proposal_id, facility_name):
        if pass_service.get_proposal.await_count == 1:
            proposal = await proposal_service.proposal_by_id(PROPOSAL_ID)
            proposal.users.append(user("50004", "dave"))
            await proposal.save()
        return pass_proposal

    monkeypatch.setattr(
        pass_service,
        "get_proposal",
        AsyncMock(side_effect=another_sync_writes_first),
    )
    monkeypatch.setattr(
        bnlpeople_service,
        "get_username_by_id",
        AsyncMock(return_value=UsernameLookupResult(FOUND, "alice")),
    )

    with caplog.at_level(logging.INFO, logger=APP_LOGGER):
        summary = await sync_service.worker_synchronize_proposal_from_pass(PROPOSAL_ID)

    # dave, added by the other sync, is a removal now: counted and held, not lost.
    assert pass_service.get_proposal.await_count == 2
    assert await stored_usernames() == [("50001", "alice"), ("50004", "dave")]
    assert summary.due == 1 and summary.held
    assert any("changed during its sync" in r.getMessage() for r in caplog.records)


@pytest.mark.anyio
async def test_a_proposal_created_by_another_sync_is_not_overwritten(monkeypatch):
    use_limit(monkeypatch, 0, "enforce")
    pi = pass_person("50001", "a@example.org")
    mock_pass(monkeypatch, [pi], pi)
    pass_proposal = pass_service.get_proposal.return_value

    async def another_sync_creates_it_first(proposal_id, facility_name):
        if pass_service.get_proposal.await_count == 1:
            await store_proposal([ALICE, user("50004", "dave")])
        return pass_proposal

    monkeypatch.setattr(
        pass_service,
        "get_proposal",
        AsyncMock(side_effect=another_sync_creates_it_first),
    )
    monkeypatch.setattr(
        bnlpeople_service,
        "get_username_by_id",
        AsyncMock(return_value=UsernameLookupResult(FOUND, "alice")),
    )

    summary = await sync_service.worker_synchronize_proposal_from_pass(PROPOSAL_ID)

    # The second attempt compares with the created proposal: dave is held, not lost.
    assert pass_service.get_proposal.await_count == 2
    assert await stored_usernames() == [("50001", "alice"), ("50004", "dave")]
    assert summary.due == 1 and summary.held
    assert await Proposal.find(Proposal.proposal_id == PROPOSAL_ID).count() == 1


@pytest.mark.anyio
async def test_a_new_proposal_is_created_with_every_field(monkeypatch):
    await setup_two_removals(monkeypatch)
    await Proposal.find(Proposal.proposal_id == PROPOSAL_ID).delete()

    await sync_service.synchronize_proposal_from_pass(PROPOSAL_ID)

    # Created on the first attempt, with an ID of its own.
    pass_service.get_proposal.assert_awaited_once()
    raw = await Proposal.get_pymongo_collection().find_one({"proposal_id": PROPOSAL_ID})
    assert isinstance(raw["_id"], bson.ObjectId)
    proposal = await proposal_service.proposal_by_id(PROPOSAL_ID)
    assert proposal.title == "Test proposal"
    assert proposal.data_session == f"pass-{PROPOSAL_ID}"
    assert proposal.pass_type_id == "123"
    assert await stored_usernames() == ALL_WRITTEN


@pytest.mark.anyio
async def test_several_new_proposals_can_be_created(monkeypatch):
    await setup_two_removals(monkeypatch)
    pass_proposal = pass_service.get_proposal.return_value
    monkeypatch.setattr(
        pass_service,
        "get_proposal",
        AsyncMock(
            side_effect=lambda proposal_id, facility_name: pass_proposal.model_copy(
                update={"Proposal_ID": int(proposal_id)}
            )
        ),
    )

    for proposal_id in ["111111", "222222", "333333"]:
        await sync_service.synchronize_proposal_from_pass(proposal_id)

    ids = [
        d["_id"]
        async for d in Proposal.get_pymongo_collection().find(
            {"proposal_id": {"$in": ["111111", "222222", "333333"]}}
        )
    ]
    assert len(ids) == 3 and all(isinstance(i, bson.ObjectId) for i in ids)


@pytest.mark.anyio
async def test_a_proposal_that_keeps_changing_fails_the_sync(monkeypatch):
    await store_proposal([ALICE])
    pi = pass_person("50001", "a@example.org")
    mock_pass(monkeypatch, [pi], pi)
    pass_proposal = pass_service.get_proposal.return_value
    count = iter(range(100))

    async def always_changed(proposal_id, facility_name):
        proposal = await proposal_service.proposal_by_id(PROPOSAL_ID)
        proposal.users.append(user(f"6000{next(count)}", None))
        await proposal.save()
        return pass_proposal

    monkeypatch.setattr(
        pass_service, "get_proposal", AsyncMock(side_effect=always_changed)
    )
    monkeypatch.setattr(
        bnlpeople_service,
        "get_username_by_id",
        AsyncMock(return_value=UsernameLookupResult(FOUND, "alice")),
    )

    with pytest.raises(
        sync_service.ProposalChangedError, match="kept changing during 3 sync attempts"
    ):
        await sync_service.synchronize_proposal_from_pass(PROPOSAL_ID)
    assert pass_service.get_proposal.await_count == 3


@pytest.mark.anyio
async def test_a_removal_that_fails_to_write_is_skipped_not_the_job(
    monkeypatch, caplog
):
    use_limit(monkeypatch, 50, "enforce")
    await setup_two_removals(monkeypatch)
    await Proposal(
        proposal_id="999777", data_session="pass-999777", users=[ALICE, BOB, CAROL]
    ).insert()
    collection = Proposal.get_pymongo_collection()
    writes = []

    async def second_write_fails(*args, **kwargs):
        writes.append(args)
        if len(writes) == 2:
            raise AutoReconnect("database went away")
        return await collection.update_one(*args, **kwargs)

    with caplog.at_level(logging.INFO, logger=APP_LOGGER):
        async with sync_service._sync_job():
            for proposal_id in [PROPOSAL_ID, "999777"]:
                await sync_service.synchronize_proposal_from_pass(proposal_id)
            # Only the writes of the held removals at the end of the job fail.
            monkeypatch.setattr(
                Proposal,
                "get_pymongo_collection",
                lambda *args: SimpleNamespace(
                    find_one=collection.find_one, update_one=second_write_fails
                ),
            )

    # The first proposal's removals are written, the second's stay held.
    assert await stored_usernames() == ALL_WRITTEN
    second = await proposal_service.proposal_by_id("999777")
    assert sorted((u.bnl_id, u.username) for u in second.users) == ALL_HELD
    lines = removal_lines(caplog)
    assert lines[0] == (
        logging.WARNING,
        (
            "Username removals for job not written on 1 proposals (0 changed during"
            " the job, 1 failed to write: AutoReconnect); the next sync finds them"
            " again"
        ),
    )
    assert lines[1][1].endswith("mode enforce, written")


async def run_cycle_job(monkeypatch, proposal_ids):
    monkeypatch.setattr(facility_service, "cycle_year", AsyncMock(return_value="2026"))
    monkeypatch.setattr(
        proposal_service,
        "fetch_proposals_for_cycle",
        AsyncMock(return_value=proposal_ids),
    )
    monkeypatch.setattr(
        pass_service, "get_commissioning_proposals_by_year", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(sync_service, "update_proposals_with_cycle", AsyncMock())
    return await sync_service.worker_synchronize_proposals_for_cycle_from_pass("2026-3")


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["log", "enforce"])
async def test_a_proposal_synced_twice_counts_once(monkeypatch, mode):
    use_limit(monkeypatch, 50, mode)
    await setup_two_removals(monkeypatch)

    summary = await run_cycle_job(monkeypatch, [PROPOSAL_ID, PROPOSAL_ID])

    assert summary == RemovalSummary(2, TWO_CAUSES, {PROPOSAL_ID: 2}, False)
    assert await stored_usernames() == ALL_WRITTEN


@pytest.mark.anyio
async def test_enforce_mode_drops_a_removal_the_next_sync_no_longer_finds(
    monkeypatch,
):
    use_limit(monkeypatch, 50, "enforce")
    await store_proposal([ALICE, BOB])
    pi = pass_person("50001", "a@example.org")
    mock_pass(monkeypatch, [pi, pass_person("50002", "b@example.org")], pi)
    answers = iter(
        [
            UsernameLookupResult(FOUND, "alice"),
            UsernameLookupResult(NOT_FOUND),
            UsernameLookupResult(FOUND, "alice"),
            UsernameLookupResult(FOUND, "bob"),
        ]
    )
    monkeypatch.setattr(
        bnlpeople_service,
        "get_username_by_id",
        AsyncMock(side_effect=lambda bnl_id: next(answers)),
    )
    # Two jobs' worth of answers in one: each sync of the proposal asks again.
    monkeypatch.setattr(
        sync_service.user_lookup_service, "lookup_cache", _no_lookup_cache
    )

    summary = await run_cycle_job(monkeypatch, [PROPOSAL_ID, PROPOSAL_ID])

    assert summary == RemovalSummary(0, dict.fromkeys(TWO_CAUSES, 0), {}, False)
    assert await stored_usernames() == [("50001", "alice"), ("50002", "bob")]


class _no_lookup_cache:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False


@pytest.mark.anyio
async def test_cycle_job_counts_removals_across_proposals(monkeypatch, caplog):
    use_limit(monkeypatch, 3, "enforce")
    await setup_two_removals(monkeypatch)
    await Proposal(
        proposal_id="999777", data_session="pass-999777", users=[ALICE, BOB, CAROL]
    ).insert()

    with caplog.at_level(logging.INFO, logger=APP_LOGGER):
        summary = await run_cycle_job(monkeypatch, [PROPOSAL_ID, "999777"])

    assert summary == RemovalSummary(
        4,
        {"cleared": 2, "left_proposal": 2, "changed": 0},
        {PROPOSAL_ID: 2, "999777": 2},
        True,
    )
    assert await stored_usernames() == ALL_HELD
    messages = [m for _, m in removal_lines(caplog)]
    assert messages[0].endswith(
        "due 4 on 2 proposals (cleared 2, left_proposal 2, changed 0), limit 3,"
        " mode enforce, held"
    )
    # Counts only: no usernames, life numbers or proposal IDs.
    for m in [r.getMessage() for r in caplog.records if "removals" in r.getMessage()]:
        for secret in ["alice", "bob", "carol", "5000", PROPOSAL_ID, "999777"]:
            assert secret not in m


@pytest.mark.anyio
async def test_outside_a_job_the_sync_writes_as_before(monkeypatch):
    use_limit(monkeypatch, 0, "enforce")
    await setup_two_removals(monkeypatch)

    await sync_service.synchronize_proposal_from_pass(PROPOSAL_ID)

    assert await stored_usernames() == ALL_WRITTEN


# The job record and the release


async def held_job(action=JobActions.synchronize_proposal) -> BackgroundJob:
    job = BackgroundJob(
        action=action,
        sync_parameters=JobSyncParameters(proposal_id=PROPOSAL_ID, facility="nsls2"),
        processing_status=JobStatus.success,
        is_finished=True,
    )
    await job.save()
    await background_service.record_removals(
        job.id, RemovalSummary(812, {"cleared": 812}, {PROPOSAL_ID: 812}, True)
    )
    return job


@pytest.mark.anyio
async def test_release_queues_the_same_sync_with_removals_allowed(caplog):
    job = await held_job()

    with caplog.at_level(logging.INFO, logger=APP_LOGGER):
        release = await background_service.release_removals(job.id, "admin1")

    assert (
        f"Removals held by job {job.id} released by admin1; queued job {release.id}."
    ) in caplog.messages
    assert release.action == JobActions.synchronize_proposal
    assert release.processing_status == JobStatus.awaiting
    assert release.sync_parameters.proposal_id == PROPOSAL_ID
    assert release.sync_parameters.allow_removals is True
    held = await background_service.job_by_id(job.id)
    assert held.removals_due == 812
    assert held.removal_causes == {"cleared": 812}
    assert held.removal_proposals == {PROPOSAL_ID: 812}
    assert held.removals_released_by == "admin1"
    assert held.removals_released_at is not None
    assert held.removals_release_job == str(release.id)


@pytest.mark.anyio
@pytest.mark.parametrize("held", [True, False])
async def test_a_held_job_logs_how_to_release_it(caplog, held):
    job = BackgroundJob(action=JobActions.synchronize_proposal)
    await job.save()

    with caplog.at_level(logging.INFO, logger=APP_LOGGER):
        await background_service.record_removals(
            job.id, RemovalSummary(812, {"cleared": 812}, {PROPOSAL_ID: 812}, held)
        )

    lines = [
        (r.levelno, r.getMessage()) for r in caplog.records if "holds" in r.getMessage()
    ]
    expected = (
        f"Job {job.id} holds 812 username removals; an admin releases them with"
        f" POST /v1/jobs/{job.id}/release-removals"
    )
    assert lines == ([(logging.WARNING, expected)] if held else [])


@pytest.mark.anyio
async def test_removals_are_released_once():
    job = await held_job()
    await background_service.release_removals(job.id, "admin1")

    with pytest.raises(background_service.ReleaseError):
        await background_service.release_removals(job.id, "admin2")

    assert (await background_service.job_by_id(job.id)).removals_released_by == "admin1"
    assert (
        await BackgroundJob.find(BackgroundJob.action == "synchronize_proposal").count()
        == 2
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "failure",
    [RuntimeError("database went away"), asyncio.CancelledError()],
    ids=["error", "cancelled"],
)
async def test_a_release_that_did_not_queue_its_job_is_completed_by_the_next(
    monkeypatch, caplog, failure
):
    job = await held_job()
    queue = background_service._queue_release
    monkeypatch.setattr(
        background_service, "_queue_release", AsyncMock(side_effect=failure)
    )

    with pytest.raises(type(failure)):
        await background_service.release_removals(job.id, "admin1")

    # Claimed, with the new job's ID reserved, but no job queued yet.
    held = await background_service.job_by_id(job.id)
    assert held.removals_released_by == "admin1"
    reserved = held.removals_release_job
    assert await background_service.job_by_id(bson.ObjectId(reserved)) is None

    monkeypatch.setattr(background_service, "_queue_release", queue)
    with caplog.at_level(logging.INFO, logger=APP_LOGGER):
        release = await background_service.release_removals(job.id, "admin2")

    assert str(release.id) == reserved
    # The record keeps who decided the release; the log also says who completed it.
    assert (await background_service.job_by_id(job.id)).removals_released_by == "admin1"
    assert (
        f"Removals held by job {job.id} released by admin1, completed by admin2;"
        f" queued job {reserved}."
    ) in caplog.messages
    assert release.sync_parameters.allow_removals is True
    with pytest.raises(background_service.ReleaseError, match="released already"):
        await background_service.release_removals(job.id, "admin2")
    assert await BackgroundJob.find(BackgroundJob.id == release.id).count() == 1


@pytest.mark.anyio
async def test_an_unfinished_job_cannot_be_released():
    job = await held_job()
    await BackgroundJob.get_pymongo_collection().update_one(
        {"_id": job.id}, {"$set": {"is_finished": False}}
    )

    with pytest.raises(background_service.ReleaseError, match="not finished"):
        await background_service.release_removals(job.id, "admin1")

    assert (await background_service.job_by_id(job.id)).removals_released_by is None


@pytest.mark.anyio
async def test_the_job_worker_records_the_counts_of_a_failed_sync(monkeypatch):
    job = BackgroundJob(
        action=JobActions.synchronize_proposals_for_cycle,
        sync_parameters=JobSyncParameters(cycle="2026-3", facility="nsls2"),
    )
    await job.save()
    failure = RuntimeError("PASS went away")
    failure.removal_summary = RemovalSummary(
        3, {"left_proposal": 3}, {PROPOSAL_ID: 3}, True
    )
    monkeypatch.setattr(
        sync_service,
        "worker_synchronize_proposals_for_cycle_from_pass",
        AsyncMock(side_effect=failure),
    )
    monkeypatch.setattr(
        background_service,
        "pending_jobs",
        AsyncMock(side_effect=[[job], asyncio.CancelledError()]),
    )

    with pytest.raises(asyncio.CancelledError):
        await background_service.worker_function()

    done = await background_service.job_by_id(job.id)
    assert done.processing_status == JobStatus.failed
    assert (done.removals_due, done.removal_causes, done.removal_proposals) == (
        3,
        {"left_proposal": 3},
        {PROPOSAL_ID: 3},
    )
    # Nothing is held by a failed job, so there is nothing to release.
    assert done.removals_held is False


@pytest.mark.anyio
async def test_the_job_worker_survives_a_failure_to_record_a_failed_syncs_counts(
    monkeypatch,
):
    job = BackgroundJob(
        action=JobActions.synchronize_proposals_for_cycle,
        sync_parameters=JobSyncParameters(cycle="2026-3", facility="nsls2"),
    )
    await job.save()
    failure = RuntimeError("PASS went away")
    failure.removal_summary = RemovalSummary(1, {"cleared": 1}, {PROPOSAL_ID: 1}, False)
    monkeypatch.setattr(
        sync_service,
        "worker_synchronize_proposals_for_cycle_from_pass",
        AsyncMock(side_effect=failure),
    )
    monkeypatch.setattr(
        background_service,
        "record_removals",
        AsyncMock(side_effect=AutoReconnect("database went away")),
    )
    pending = AsyncMock(side_effect=[[job], [], asyncio.CancelledError()])
    monkeypatch.setattr(background_service, "pending_jobs", pending)

    with pytest.raises(asyncio.CancelledError):
        await background_service.worker_function()

    # The loop went on to look for the next job, and the failed job was completed.
    assert pending.await_count == 3
    done = await background_service.job_by_id(job.id)
    assert done.processing_status == JobStatus.failed
    assert done.is_finished


@pytest.mark.anyio
async def test_a_job_that_held_nothing_cannot_be_released():
    job = BackgroundJob(action=JobActions.synchronize_proposal)
    await job.save()

    with pytest.raises(background_service.ReleaseError):
        await background_service.release_removals(job.id, "admin1")


@pytest.mark.anyio
async def test_only_one_worker_can_start_a_job():
    job = BackgroundJob(action=JobActions.synchronize_proposal)
    await job.save()

    starts = await asyncio.gather(
        *(background_service.start_job(job.id) for _ in range(4))
    )

    assert sum(s is not None for s in starts) == 1
    started = await background_service.job_by_id(job.id)
    assert started.processing_status == JobStatus.processing
    assert started.started_date is not None


@pytest.mark.anyio
async def test_a_claimed_job_is_returned_without_another_read(monkeypatch):
    job = BackgroundJob(action=JobActions.synchronize_proposal)
    await job.save()
    monkeypatch.setattr(
        background_service,
        "job_by_id",
        AsyncMock(side_effect=AutoReconnect("database went away")),
    )

    started = await background_service.start_job(job.id)

    # Claimed and returned, so the worker runs it rather than leaving it processing.
    assert started.id == job.id
    assert started.action == JobActions.synchronize_proposal
    assert started.processing_status == JobStatus.processing
    assert started.started_date is not None


@pytest.mark.anyio
async def test_adding_a_cycle_keeps_users_another_sync_wrote(monkeypatch):
    await store_proposal([ALICE])
    monkeypatch.setattr(
        proposal_service,
        "fetch_proposals_for_cycle",
        AsyncMock(return_value=[PROPOSAL_ID]),
    )
    # Another sync writes dave while the cycle is being added: just before the
    # cycle update writes its timestamp, the only call between its read and write.
    client = pymongo.MongoClient(get_settings().mongodb_dsn.unicode_string())
    proposals = client.get_default_database()[Proposal.get_collection_name()]
    now = datetime.datetime.now

    class AnotherSyncWritesFirst(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            proposals.update_one(
                {"proposal_id": PROPOSAL_ID},
                {"$push": {"users": user("50004", "dave").model_dump()}},
            )
            return now(tz)

    monkeypatch.setattr(
        sync_service, "datetime", SimpleNamespace(datetime=AnotherSyncWritesFirst)
    )
    try:
        await sync_service.update_proposals_with_cycle("2026-3")
    finally:
        client.close()

    assert await stored_usernames() == [("50001", "alice"), ("50004", "dave")]
    assert (await proposal_service.proposal_by_id(PROPOSAL_ID)).cycles == ["2026-3"]


@pytest.mark.anyio
async def test_the_job_worker_passes_the_release_on_and_records_the_counts(
    monkeypatch,
):
    job = BackgroundJob(
        action=JobActions.synchronize_proposal,
        sync_parameters=JobSyncParameters(
            proposal_id=PROPOSAL_ID, facility="nsls2", allow_removals=True
        ),
    )
    await job.save()
    worker = AsyncMock(
        return_value=RemovalSummary(3, {"changed": 3}, {PROPOSAL_ID: 3}, False)
    )
    monkeypatch.setattr(sync_service, "worker_synchronize_proposal_from_pass", worker)
    monkeypatch.setattr(
        background_service,
        "pending_jobs",
        AsyncMock(side_effect=[[job], asyncio.CancelledError()]),
    )

    with pytest.raises(asyncio.CancelledError):
        await background_service.worker_function()

    worker.assert_awaited_once_with(PROPOSAL_ID, "nsls2", allow_removals=True)
    done = await background_service.job_by_id(job.id)
    assert done.processing_status == JobStatus.success
    assert (
        done.removals_due,
        done.removal_causes,
        done.removal_proposals,
        done.removals_held,
    ) == (3, {"changed": 3}, {PROPOSAL_ID: 3}, False)


@pytest.mark.anyio
async def test_a_sync_whose_counts_cannot_be_recorded_still_succeeds(
    monkeypatch, caplog
):
    job = BackgroundJob(
        action=JobActions.synchronize_proposal,
        sync_parameters=JobSyncParameters(proposal_id=PROPOSAL_ID, facility="nsls2"),
    )
    await job.save()
    monkeypatch.setattr(
        sync_service,
        "worker_synchronize_proposal_from_pass",
        AsyncMock(
            return_value=RemovalSummary(812, {"cleared": 812}, {PROPOSAL_ID: 812}, True)
        ),
    )
    monkeypatch.setattr(
        background_service,
        "pending_jobs",
        AsyncMock(side_effect=[[job], asyncio.CancelledError()]),
    )
    collection = BackgroundJob.get_pymongo_collection()

    class RecordingFails:
        def __getattr__(self, name):
            return getattr(collection, name)

        async def update_one(self, query, update, *args, **kwargs):
            if "removals_held" in update.get("$set", {}):
                raise AutoReconnect("database went away")
            return await collection.update_one(query, update, *args, **kwargs)

    monkeypatch.setattr(
        BackgroundJob, "get_pymongo_collection", lambda *args: RecordingFails()
    )

    with (
        caplog.at_level(logging.INFO, logger=APP_LOGGER),
        pytest.raises(asyncio.CancelledError),
    ):
        await background_service.worker_function()

    done = await background_service.job_by_id(job.id)
    # The sync did its work: the job is a success, just without its counts.
    assert done.processing_status == JobStatus.success
    assert (done.removals_due, done.removals_held) == (None, False)
    # No admin is told to release what the job record cannot show as held.
    assert not any("holds 812" in m for m in caplog.messages)
    assert any(
        m.startswith(f"Could not record the username removals of job {job.id}")
        for m in caplog.messages
    )


def test_the_alert_text_is_fixed():
    # The alert rule matches this text.
    assert username_removal_service.OVER_LIMIT == "Username removals over limit for job"
