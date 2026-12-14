"""Username lookups for the sync, from the source chosen by ``USER_LOOKUP_SOURCE``.

``bnl_people`` (the default) asks BNL People; ``graph_lookup`` asks the Graph
lookup service. There is no automatic fallback from one to the other. With
``USER_LOOKUP_COMPARE`` set and BNL People in charge, the Graph lookup service is
asked as well and the outcome is counted, but its answer is not used.

Inside ``lookup_cache()``, which the sync jobs open, each person is looked up
once and the answer, failed or not, is reused for the rest of the job.
"""

import asyncio
import collections
import contextlib
import contextvars
from collections.abc import Iterable, Iterator
from typing import NamedTuple

from prometheus_client import Counter

from nsls2api.infrastructure.config import get_settings
from nsls2api.infrastructure.logging import logger
from nsls2api.models.user_lookup import (
    UsernameLookupResult,
    UsernameLookupStatus,
    normalize_lookup_id,
)
from nsls2api.services import bnlpeople_service, graph_lookup_service

COMPARISONS = Counter(
    "nsls2api_user_lookup_comparisons",
    "Username lookups answered by BNL People and the Graph lookup service, by outcome",
    ["outcome", "graph_account"],
)

_FOUND = UsernameLookupStatus.FOUND
_FAILED = UsernameLookupStatus.FAILED


def comparison_outcome(
    people: UsernameLookupResult, graph: UsernameLookupResult
) -> str:
    if people.status == _FAILED and graph.status == _FAILED:
        return "both_failed"
    if graph.status == _FAILED:
        return "graph_failed"
    if people.status == _FAILED:
        return "people_failed"
    if people.status == _FOUND and graph.status == _FOUND:
        if people.username == graph.username:
            return "same"
        # The sync stores the username as given, so a difference in case alone
        # would still change stored usernames after a switch of source.
        if people.username.casefold() == graph.username.casefold():
            return "same_except_case"
        return "different"
    if graph.status == _FOUND:
        return "graph_only"
    if people.status == _FOUND:
        return "people_only"
    return "neither"


def graph_account_state(graph: UsernameLookupResult) -> str:
    """Whether the account Graph found is enabled: enabled, disabled, unknown or none."""
    if graph.status != _FOUND:
        return "none"
    if graph.account_enabled is None:
        return "unknown"
    return "enabled" if graph.account_enabled else "disabled"


def graph_failure_reason(graph: UsernameLookupResult) -> str:
    """Why the Graph lookup failed ("unknown" if it does not say), or "" if it did not."""
    if graph.status != _FAILED:
        return ""
    return graph.reason or "unknown"


class Comparison(NamedTuple):
    people: UsernameLookupResult
    graph: UsernameLookupResult
    outcome: str
    graph_account: str
    graph_reason: str


async def compare_sources(bnl_id: str) -> Comparison:
    """Ask both sources for one normalized ID. Nothing is counted or logged here.

    The Graph side is limited to USER_LOOKUP_COMPARE_TIMEOUT, so a slow lookup
    service delays a comparison by at most that; running out is graph_failed.
    """
    people, graph = await asyncio.gather(
        bnlpeople_service.get_username_by_id(bnl_id),
        asyncio.wait_for(
            graph_lookup_service.get_username_by_id(bnl_id),
            timeout=get_settings().user_lookup_compare_timeout,
        ),
        return_exceptions=True,
    )
    if isinstance(people, BaseException):
        raise people
    if isinstance(graph, TimeoutError):
        # The client turns its own timeout into a FAILED result, so a TimeoutError
        # here is the comparison's limit.
        graph = UsernameLookupResult(_FAILED, reason="compare_timeout")
    elif isinstance(graph, Exception):
        graph = UsernameLookupResult(_FAILED, reason=type(graph).__name__)
    elif isinstance(graph, BaseException):
        # Cancellation and the like are not an answer about the person.
        raise graph
    return Comparison(
        people,
        graph,
        comparison_outcome(people, graph),
        graph_account_state(graph),
        graph_failure_reason(graph),
    )


async def compare_many(
    bnl_ids: Iterable[str | None], concurrency: int = 8
) -> collections.Counter[tuple[str, str, str]]:
    """Compare both sources for each distinct ID.

    Counts (outcome, graph_account, graph_reason), once per person: IDs are
    normalized as in a live lookup, and IDs that differ only in case are one
    person, as when the sync matches stored users. For replaying stored proposals
    when few syncs run; it keeps nothing else and writes nothing.
    """
    distinct: dict[str, str] = {}
    for lookup_id in map(normalize_lookup_id, bnl_ids):
        if lookup_id is not None:
            distinct.setdefault(lookup_id.casefold(), lookup_id)
    ids = sorted(distinct.values(), key=str.casefold)
    semaphore = asyncio.Semaphore(concurrency)
    counts: collections.Counter[tuple[str, str, str]] = collections.Counter()

    async def one(bnl_id: str) -> None:
        async with semaphore:
            c = await compare_sources(bnl_id)
        counts[(c.outcome, c.graph_account, c.graph_reason)] += 1

    await asyncio.gather(*(one(i) for i in ids))
    return counts


class _JobCache:
    def __init__(self) -> None:
        self.answers: dict[str, UsernameLookupResult] = {}
        self.reused = 0


_job_cache: contextvars.ContextVar[_JobCache | None] = contextvars.ContextVar(
    "username_lookup_job_cache", default=None
)


@contextlib.contextmanager
def lookup_cache() -> Iterator[None]:
    """Look up each person once until the block ends, then log the counts.

    Opening it inside an open one keeps the outer cache.
    """
    if _job_cache.get() is not None:
        yield
        return
    cache = _JobCache()
    token = _job_cache.set(cache)
    try:
        yield
    finally:
        _job_cache.reset(token)
        statuses = collections.Counter(r.status for r in cache.answers.values())
        logger.info(
            f"Username lookups for job: asked {len(cache.answers)} "
            f"(found {statuses[_FOUND]}, "
            f"not_found {statuses[UsernameLookupStatus.NOT_FOUND]}, "
            f"failed {statuses[_FAILED]}), reused {cache.reused}"
        )


async def get_username_by_id(bnl_id: str | None) -> UsernameLookupResult:
    lookup_id = normalize_lookup_id(bnl_id)
    cache = _job_cache.get()
    if cache is None or lookup_id is None:
        return await _ask_source(lookup_id)

    # IDs that differ only in case are one person, as when the sync matches stored users.
    key = lookup_id.casefold()
    if key in cache.answers:
        cache.reused += 1
        return cache.answers[key]
    result = await _ask_source(lookup_id)
    cache.answers[key] = result
    return result


async def _ask_source(lookup_id: str | None) -> UsernameLookupResult:
    settings = get_settings()

    if settings.user_lookup_source == "graph_lookup":
        return await graph_lookup_service.get_username_by_id(lookup_id)

    if not settings.user_lookup_compare or lookup_id is None:
        return await bnlpeople_service.get_username_by_id(lookup_id)

    c = await compare_sources(lookup_id)
    # The counter is per worker process, so a scrape sees only part of it. The log
    # line, one per comparison and at INFO whatever the outcome, is the full count.
    COMPARISONS.labels(outcome=c.outcome, graph_account=c.graph_account).inc()
    message = (
        f"User lookup comparison: outcome={c.outcome} graph_account={c.graph_account}"
    )
    if c.graph_reason:
        message += f" graph_reason={c.graph_reason}"
    logger.info(message)
    return c.people
