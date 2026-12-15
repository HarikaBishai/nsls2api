"""When a stored username that the lookup no longer finds may be cleared.

A "not found" for a person with a stored username keeps the username and counts
a check: the first one records since when the person has been missing. The
username is cleared only once the person has been missing for at least
``USERNAME_MISSING_MIN_DAYS`` and on at least ``USERNAME_MISSING_MIN_CHECKS``
checks in a row. A check counts at most once per
``USERNAME_MISSING_CHECK_INTERVAL_HOURS``, so one full resync of every cycle is
not several checks. A "found" ends the run; a failed lookup neither counts nor
ends it. A run counted from one source starts again when another source answers.

Inside ``miss_tracking()``, which the sync jobs open, each person is decided once
per job and the job logs how many usernames it kept and cleared.
"""

import collections
import contextlib
import contextvars
import datetime
from collections.abc import Iterator

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from nsls2api.infrastructure.config import get_settings
from nsls2api.infrastructure.logging import logger
from nsls2api.models.username_misses import EXPIRY, UsernameMiss


class _JobMisses:
    def __init__(self) -> None:
        # Life number (casefolded) -> may its username be cleared in this job?
        self.decided: dict[str, bool] = {}
        self.found: set[str] = set()


_job_misses: contextvars.ContextVar[_JobMisses | None] = contextvars.ContextVar(
    "username_misses_job", default=None
)


@contextlib.contextmanager
def miss_tracking() -> Iterator[None]:
    """Decide each person once until the block ends, then log the counts.

    Opening it inside an open one keeps the outer job.
    """
    if _job_misses.get() is not None:
        yield
        return
    job = _JobMisses()
    token = _job_misses.set(job)
    try:
        yield
    finally:
        _job_misses.reset(token)
        decisions = collections.Counter(job.decided.values())
        logger.info(
            "Usernames not found for job: kept "
            f"{decisions[False]}, cleared {decisions[True]} (people)"
        )


async def may_clear(bnl_id: str, source: str) -> bool:
    """Count a "not found" for a person with a stored username, and say whether
    the username may now be cleared."""
    key = bnl_id.strip().casefold()
    job = _job_misses.get()
    if job is not None and key in job.decided:
        return job.decided[key]
    miss = await _count_miss(key, source)
    settings = get_settings()
    missing_for = datetime.datetime.now() - miss["missing_since"]
    decision = (
        missing_for >= datetime.timedelta(days=settings.username_missing_min_days)
        and miss["checks"] >= settings.username_missing_min_checks
    )
    if job is not None:
        job.decided[key] = decision
    return decision


async def found(bnl_id: str) -> None:
    """The lookup found the person: end any run of "not found"."""
    key = bnl_id.strip().casefold()
    job = _job_misses.get()
    if job is not None:
        if key in job.found:
            return
        job.found.add(key)
    await UsernameMiss.get_pymongo_collection().delete_one({"bnl_id": key})


async def _count_miss(key: str, source: str) -> dict:
    """Record one check of a "not found", in single atomic writes, and return the
    record. Concurrent jobs count a person at most once per interval."""
    collection = UsernameMiss.get_pymongo_collection()
    now = datetime.datetime.now()
    interval = datetime.timedelta(
        hours=get_settings().username_missing_check_interval_hours
    )
    first_check = {
        "source": source,
        "missing_since": now,
        "checks": 1,
        "last_counted_at": now,
    }
    expired = now - EXPIRY
    # The run continues: count this check if the last one is old enough, but not
    # expired (MongoDB deletes expired records only some time after they expire).
    counted = await collection.find_one_and_update(
        {
            "bnl_id": key,
            "source": source,
            "last_counted_at": {"$lte": now - interval, "$gt": expired},
        },
        {"$inc": {"checks": 1}, "$set": {"last_counted_at": now}},
        return_document=ReturnDocument.AFTER,
    )
    if counted is not None:
        return counted
    # A run counted from another source, or expired but not yet deleted, starts
    # again.
    restarted = await collection.find_one_and_update(
        {
            "bnl_id": key,
            "$or": [
                {"source": {"$ne": source}},
                {"last_counted_at": {"$lte": expired}},
            ],
        },
        {"$set": first_check},
        return_document=ReturnDocument.AFTER,
    )
    if restarted is not None:
        return restarted
    # The first check, or one too soon after the last (which does not count).
    try:
        current = await collection.find_one_and_update(
            {"bnl_id": key},
            {"$setOnInsert": {"bnl_id": key, **first_check}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
    except DuplicateKeyError:
        # Another job inserted it at the same moment.
        current = await collection.find_one({"bnl_id": key})
    # Found, and the record deleted, by yet another job in between: this is then a
    # first check, which keeps the username.
    return current or {"bnl_id": key, **first_check}
