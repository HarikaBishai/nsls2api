"""The limit on usernames a sync job may take off proposals.

A removal is a username stored on a proposal that the sync would no longer write
there: the directory no longer finds it, PASS no longer lists the person, or the
person's username changed (the causes cleared, left_proposal and changed). Each
sync job counts its removals, once per proposal and username, and logs the counts
by cause when it ends.

With ``USERNAME_REMOVAL_LIMIT_MODE=log`` the removals are written as they are found
and a job with more than ``USERNAME_REMOVAL_LIMIT`` of them logs a warning. With
``enforce`` the job writes everything else at once and keeps the removed usernames
in place; at the end it applies the removals if there are no more than the limit,
and otherwise holds them back and logs the same warning. An admin then releases
them, which runs the sync again with removals allowed.
"""

import contextlib
import contextvars
import datetime
from collections.abc import AsyncIterator
from typing import NamedTuple

from pydantic import ValidationError
from pymongo.errors import PyMongoError

from nsls2api.infrastructure.config import get_settings
from nsls2api.infrastructure.logging import logger
from nsls2api.models.proposals import Proposal, User
from nsls2api.models.user_lookup import is_lookup_id

# The alert matches this text: keep it fixed.
OVER_LIMIT = "Username removals over limit for job"

# Why a username is removed: the lookup no longer finds it, PASS no longer lists
# the person, or the person's username is now a different one.
CAUSES = ("cleared", "left_proposal", "changed")


class RemovalSummary(NamedTuple):
    due: int
    causes: dict[str, int]
    proposals: dict[str, int]
    held: bool


class _PendingRemoval(NamedTuple):
    written: list[User]
    full: list[User]


class JobRemovals:
    def __init__(self, allow: bool) -> None:
        settings = get_settings()
        self.limit = settings.username_removal_limit
        self.mode = settings.username_removal_limit_mode
        self.allow = allow
        # Proposal ID -> username (casefolded) taken off it in this job -> cause.
        self.removed: dict[str, dict[str, str]] = {}
        # Enforce mode: what was written, and what would have been, per proposal.
        self.pending: dict[str, _PendingRemoval] = {}
        self.held = False

    @property
    def enforcing(self) -> bool:
        return self.mode == "enforce" and not self.allow

    @property
    def due(self) -> int:
        return sum(len(names) for names in self.removed.values())

    def summary(self) -> RemovalSummary:
        causes = dict.fromkeys(CAUSES, 0)
        for names in self.removed.values():
            for cause in names.values():
                causes[cause] += 1
        return RemovalSummary(
            self.due,
            causes,
            {pid: len(names) for pid, names in self.removed.items() if names},
            self.held,
        )


_job_removals: contextvars.ContextVar[JobRemovals | None] = contextvars.ContextVar(
    "username_removals_job", default=None
)


def _same_person(users: list[User], old: User) -> User | None:
    if not is_lookup_id(old.bnl_id):
        return None
    return next(
        (
            u
            for u in users
            if is_lookup_id(u.bnl_id) and u.bnl_id.casefold() == old.bnl_id.casefold()
        ),
        None,
    )


def removals(stored: list[User] | None, new: list[User]) -> dict[str, str]:
    """Usernames on the stored proposal that the new user list leaves out
    (casefolded), each with its cause."""
    kept = {u.username.casefold() for u in new if u.username}
    found: dict[str, str] = {}
    for old in stored or []:
        if not old.username:
            continue
        name = old.username.casefold()
        if name in kept or name in found:
            continue
        person = _same_person(new, old)
        if person is None:
            found[name] = "left_proposal"
        else:
            found[name] = "changed" if person.username else "cleared"
    return found


def removed_usernames(stored: list[User] | None, new: list[User]) -> set[str]:
    """Usernames on the stored proposal that the new user list leaves out, casefolded."""
    return set(removals(stored, new))


def hold_removals(stored: list[User] | None, new: list[User]) -> list[User]:
    """The new user list with every removed username put back.

    A person still on the proposal keeps the stored username; a person PASS no
    longer lists stays on it as stored.
    """
    held = [u.model_copy() for u in new]
    removed = removed_usernames(stored, new)
    stored_names = {u.username.casefold() for u in stored or [] if u.username}
    for old in stored or []:
        if not old.username or old.username.casefold() not in removed:
            continue
        same_person = _same_person(held, old)
        # Replace only an empty or new username: one that is also stored must stay.
        if same_person is not None and (
            not same_person.username
            or same_person.username.casefold() not in stored_names
        ):
            same_person.username = old.username
        else:
            held.append(old.model_copy())
        removed.discard(old.username.casefold())
    # Whatever the matching did, a held list must not remove a stored username.
    kept = {u.username.casefold() for u in held if u.username}
    for old in stored or []:
        if old.username and old.username.casefold() not in kept:
            held.append(old.model_copy())
            kept.add(old.username.casefold())
    return held


def users_to_write(stored: list[User] | None, new: list[User]) -> list[User]:
    """The user list a sync should write now: the new one, or in enforce mode,
    while the job may not yet remove anything, the new one with removals held."""
    job = _job_removals.get()
    if job is None or not job.enforcing or not removed_usernames(stored, new):
        return new
    return hold_removals(stored, new)


def record(
    proposal_id: str, stored: list[User] | None, new: list[User], written: list[User]
) -> None:
    """Count a proposal's removals once its write has succeeded."""
    job = _job_removals.get()
    if job is None:
        return
    removed = removals(stored, new)
    if not job.enforcing:
        # Written already: every one counts, even if the proposal is synced again.
        if removed:
            job.removed.setdefault(proposal_id, {}).update(removed)
        return
    # Held: only the latest sync of the proposal says what is still due.
    job.removed.pop(proposal_id, None)
    job.pending.pop(proposal_id, None)
    if removed:
        job.removed[proposal_id] = removed
        job.pending[proposal_id] = _PendingRemoval(written, new)


class _Unwritten(NamedTuple):
    changed: int
    failed: int
    errors: set[str]


async def _apply(job: JobRemovals) -> _Unwritten:
    """Write the held removals, proposal by proposal.

    A proposal that changed in the meantime, or whose read or write fails (a
    database error, or stored users that no longer parse), is skipped rather
    than failing the job: every removal written is within the
    limit, and the next sync finds the skipped ones again. So a job that fails
    has written no removals.
    """
    changed = failed = 0
    errors: set[str] = set()
    collection = Proposal.get_pymongo_collection()
    for proposal_id, pending in job.pending.items():
        try:
            current = await collection.find_one({"proposal_id": proposal_id})
            if (
                current is None
                or [User(**u) for u in current.get("users") or []] != pending.written
            ):
                changed += 1
                continue
            result = await collection.update_one(
                {"_id": current["_id"], "users": current["users"]},
                {
                    "$set": {
                        "users": [u.model_dump() for u in pending.full],
                        "last_updated": datetime.datetime.now(),
                    }
                },
            )
        except (PyMongoError, ValidationError) as error:
            failed += 1
            errors.add(type(error).__name__)
            continue
        if result.modified_count != 1:
            changed += 1
    return _Unwritten(changed, failed, errors)


@contextlib.asynccontextmanager
async def removal_limit(allow: bool = False) -> AsyncIterator[JobRemovals]:
    """Count a sync job's removals and, in enforce mode, apply or hold them at the end.

    Opening it inside an open one keeps the outer job.
    """
    outer = _job_removals.get()
    if outer is not None:
        yield outer
        return
    job = JobRemovals(allow)
    token = _job_removals.set(job)
    outcome = "failed"
    try:
        yield job
        if not job.enforcing:
            outcome = "allowed" if job.allow and job.due else "written"
        elif not job.pending:
            outcome = "written"
        elif job.due > job.limit:
            job.held = True
            outcome = "held"
        else:
            unwritten = await _apply(job)
            outcome = "written"
            if unwritten.changed or unwritten.failed:
                errors = ", ".join(sorted(unwritten.errors)) or "none"
                logger.warning(
                    "Username removals for job not written on"
                    f" {unwritten.changed + unwritten.failed} proposals"
                    f" ({unwritten.changed} changed during the job,"
                    f" {unwritten.failed} failed to write: {errors});"
                    " the next sync finds them again"
                )
    except Exception as error:
        # For the job record: what the job counted before it failed.
        error.removal_summary = job.summary()
        raise
    finally:
        _job_removals.reset(token)
        summary = job.summary()
        causes = ", ".join(f"{c} {n}" for c, n in summary.causes.items())
        counts = (
            f"due {job.due} on {len(summary.proposals)} proposals ({causes}), "
            f"limit {job.limit}, mode {job.mode}"
        )
        logger.info(f"Username removals for job: {counts}, {outcome}")
        # A failed job in enforce mode wrote no removal and holds none to release.
        failed_unwritten = outcome == "failed" and job.enforcing
        if job.due > job.limit and not job.allow and not failed_unwritten:
            logger.warning(f"{OVER_LIMIT}: {counts}, {outcome}")
