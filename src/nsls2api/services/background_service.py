import asyncio
import datetime
import traceback

import bson
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from nsls2api.infrastructure.logging import logger
from nsls2api.models.jobs import BackgroundJob, JobActions, JobStatus, JobSyncParameters
from nsls2api.services import sync_service
from nsls2api.services.username_removal_service import RemovalSummary


async def create_background_job(
    action: JobActions, sync_parameters: JobSyncParameters = None
) -> BackgroundJob:
    job = BackgroundJob(action=action, sync_parameters=sync_parameters)
    await job.save()

    return job


async def pending_jobs(limit=1_000) -> list[BackgroundJob]:
    try:
        return await (
            BackgroundJob.find(BackgroundJob.processing_status == JobStatus.awaiting)
            .sort("created_date")
            .limit(limit)
            .to_list()
        )
    except Exception as e:
        logger.error(f"Error retrieving pending jobs: {e}")
        return []


async def start_job(job_id: bson.ObjectId) -> BackgroundJob | None:
    """Claim an awaiting job for this worker, in one atomic write.

    Every application worker polls the same queue; only the one whose claim
    succeeds runs the job. Returns None if the job is no longer awaiting.
    """
    claimed = await BackgroundJob.get_pymongo_collection().find_one_and_update(
        {"_id": job_id, "processing_status": JobStatus.awaiting},
        {
            "$set": {
                "processing_status": JobStatus.processing,
                "started_date": datetime.datetime.now(),
            }
        },
        return_document=ReturnDocument.AFTER,
    )
    if claimed is None:
        if await job_by_id(job_id) is None:
            raise Exception(f"No job with ID {job_id} found.")
        return None
    # The claimed job itself: a separate read could fail after the claim and
    # leave the job processing, but never run.
    return BackgroundJob.model_validate(claimed)


async def complete_job(
    job_id: bson.ObjectId, processing_status: JobStatus, log_message: str | None = None
) -> BackgroundJob | None:
    job = await job_by_id(job_id)
    if not job:
        raise Exception(f"No job with ID {job_id} found.")

    if job.processing_status != JobStatus.processing:
        raise Exception(
            f"Cannot complete job {job_id} with status {job.processing_status}."
        )

    job.processing_status = processing_status
    job.finished_date = datetime.datetime.now()
    job.is_finished = True
    job.log_message = log_message
    await job.save()

    return job


async def record_removals(job_id: bson.ObjectId, summary: RemovalSummary) -> None:
    await BackgroundJob.get_pymongo_collection().update_one(
        {"_id": job_id},
        {
            "$set": {
                "removals_due": summary.due,
                "removal_causes": summary.causes,
                "removal_proposals": summary.proposals,
                "removals_held": summary.held,
            }
        },
    )
    # Only once recorded: before that, the job cannot be released.
    if summary.held:
        logger.warning(
            f"Job {job_id} holds {summary.due} username removals; an admin releases"
            f" them with POST /v1/jobs/{job_id}/release-removals"
        )


async def _record_removals_of_finished_sync(
    job_id: bson.ObjectId, summary: RemovalSummary
) -> None:
    """Record a sync's removals without failing the job: its sync is done either way.

    If the record cannot be written, held removals stay in place and the next
    sync holds them again, on a job that can be released.
    """
    try:
        await record_removals(job_id, summary)
    except Exception as error:
        logger.error(
            f"Could not record the username removals of job {job_id}"
            f" (due {summary.due}, held {summary.held}); the next sync counts them"
            f" again: {error!r}"
        )


class ReleaseError(Exception):
    pass


async def release_removals(job_id: bson.ObjectId, released_by: str) -> BackgroundJob:
    """Release a job's held removals: queue the same sync again, allowed to remove.

    The new job applies what is true when it runs, not what the held job saw.
    Only a finished job can be released, so its completion cannot overwrite the
    release. The claim reserves the new job's ID in the same write, so a release
    whose job was not queued (an error, a cancellation) is completed by the next
    attempt, with that ID: never a second job. Raises LookupError if there is no
    such job, and ReleaseError if it is not finished, holds no removals, or they
    have been released already.
    """
    job = await job_by_id(job_id)
    if job is None:
        raise LookupError(f"No job with ID {job_id} found.")
    if not job.removals_held:
        raise ReleaseError(f"Job {job_id} holds no removals.")
    if not job.is_finished:
        raise ReleaseError(f"Job {job_id} has not finished yet.")

    collection = BackgroundJob.get_pymongo_collection()
    release_id = bson.ObjectId()
    claimed = await collection.update_one(
        {
            "_id": job_id,
            "is_finished": True,
            "removals_held": True,
            "removals_release_job": None,
        },
        {
            "$set": {
                "removals_released_by": released_by,
                "removals_released_at": datetime.datetime.now(),
                "removals_release_job": str(release_id),
            }
        },
    )
    if claimed.modified_count != 1:
        job = await job_by_id(job_id)
        if job is None or job.removals_release_job is None:
            raise ReleaseError(f"Job {job_id} could not be released; try again.")
        release_id = bson.ObjectId(job.removals_release_job)
        if await job_by_id(release_id) is not None:
            raise ReleaseError(f"The removals of job {job_id} were released already.")
        # An earlier release reserved this ID but did not queue its job.

    try:
        release_job = await _queue_release(job, release_id)
    except DuplicateKeyError:
        raise ReleaseError(
            f"The removals of job {job_id} were released already."
        ) from None
    # The admin who claimed the release decided it; a retry only completes it.
    by = f"released by {job.removals_released_by or released_by}"
    if claimed.modified_count != 1:
        by += f", completed by {released_by}"
    logger.info(f"Removals held by job {job_id} {by}; queued job {release_job.id}.")
    return release_job


async def _queue_release(
    job: BackgroundJob, release_id: bson.ObjectId
) -> BackgroundJob:
    release_job = BackgroundJob(
        id=release_id,
        action=job.action,
        sync_parameters=job.sync_parameters.model_copy(update={"allow_removals": True}),
    )
    await release_job.insert()
    return release_job


async def job_by_id(job_id: bson.ObjectId) -> BackgroundJob | None:
    return await BackgroundJob.find_one(BackgroundJob.id == job_id)


async def is_job_finished(job_id: bson.ObjectId) -> bool:
    job: BackgroundJob | None = await job_by_id(job_id)
    if not job:
        return False

    return job.is_finished


async def worker_function():
    logger.info("Background asyncio service worker up and running.")
    await asyncio.sleep(1)

    while True:
        jobs = await pending_jobs()
        if len(jobs) == 0:
            # logger.debug("No new jobs to process.")
            await asyncio.sleep(1)
            continue

        # Only process one job per iteration
        job = jobs[0]
        try:
            if await start_job(job.id) is None:
                # Another worker claimed it first.
                continue
            logger.info(f"Starting new job {job.id} with action {job.action}.")
        except Exception as e:
            logger.error(f"Error starting new job {job.id}: {e}")
            continue

        try:
            match job.action:
                case JobActions.synchronize_admins:
                    logger.info(f"Processing job {job.id} to synchronize admins.")
                    await sync_service.worker_synchronize_dataadmins()
                case JobActions.update_cycle_information:
                    logger.info(
                        f"Processing job {job.id} to update cycle information for the {job.sync_parameters.facility} facility (from {job.sync_parameters.sync_source})."
                    )
                    await sync_service.worker_update_proposal_to_cycle_mapping(
                        job.sync_parameters.facility, job.sync_parameters.sync_source
                    )
                case JobActions.synchronize_cycles:
                    logger.info(
                        f"Processing job {job.id} to synchronize cycles for the {job.sync_parameters.facility} facility (from {job.sync_parameters.sync_source})."
                    )
                    await sync_service.worker_synchronize_cycles_from_pass(
                        job.sync_parameters.facility
                    )
                case JobActions.synchronize_proposal:
                    logger.info(
                        f"Processing job {job.id} to synchronize proposal {job.sync_parameters.proposal_id} for the {job.sync_parameters.facility} facility (from {job.sync_parameters.sync_source})."
                    )
                    summary = await sync_service.worker_synchronize_proposal_from_pass(
                        job.sync_parameters.proposal_id,
                        job.sync_parameters.facility,
                        allow_removals=job.sync_parameters.allow_removals,
                    )
                    await _record_removals_of_finished_sync(job.id, summary)
                case JobActions.synchronize_proposals_for_cycle:
                    logger.info(
                        f"Processing job {job.id} to synchronize proposals for the {job.sync_parameters.facility} facility's cycle {job.sync_parameters.cycle} (from {job.sync_parameters.sync_source})."
                    )
                    summary = await sync_service.worker_synchronize_proposals_for_cycle_from_pass(
                        job.sync_parameters.cycle,
                        job.sync_parameters.facility,
                        allow_removals=job.sync_parameters.allow_removals,
                    )
                    await _record_removals_of_finished_sync(job.id, summary)
                case JobActions.synchronize_proposal_types:
                    logger.info(
                        f"Processing job {job.id} to synchronize proposal types for the {job.sync_parameters.facility} facility (from {job.sync_parameters.sync_source})."
                    )
                    await sync_service.worker_synchronize_proposal_types_from_pass(
                        job.sync_parameters.facility
                    )
                case JobActions.create_slack_channel:
                    logger.info(
                        f"I would be Processing job {job.id} to create Slack channel for proposal {job.sync_parameters.proposal_id} if it was written."
                    )
                    # await proposal_service.worker_create_slack_channel(job.proposal_id)
                case _:
                    raise Exception(f"Unknown job action {job.action}.")

            await complete_job(job.id, JobStatus.success)

        except Exception as e:
            logger.exception(f"Error processing job {job.id} for {job.action}: {e}")
            error_message = traceback.format_exc()
            # A sync that failed partway still records the removals it counted.
            summary = getattr(e, "removal_summary", None)
            if summary is not None:
                try:
                    await record_removals(job.id, summary._replace(held=False))
                except Exception as record_error:
                    # The job must still be completed, and the worker keep running.
                    logger.error(
                        f"Could not record the removals of failed job {job.id}:"
                        f" {record_error!r}"
                    )
            await complete_job(job.id, JobStatus.failed, error_message)
