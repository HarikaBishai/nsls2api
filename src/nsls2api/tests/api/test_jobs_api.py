import bson
import pytest
from httpx import ASGITransport, AsyncClient

from nsls2api.main import app
from nsls2api.models.jobs import BackgroundJob, JobActions, JobSyncParameters
from nsls2api.services import background_service
from nsls2api.services.username_removal_service import RemovalSummary


async def held_job() -> BackgroundJob:
    job = BackgroundJob(
        action=JobActions.synchronize_proposals_for_cycle,
        sync_parameters=JobSyncParameters(cycle="2026-3", facility="nsls2"),
        is_finished=True,
    )
    await job.save()
    await background_service.record_removals(
        job.id, RemovalSummary(812, {"cleared": 812}, {"314159": 812}, True)
    )
    return job


async def release(job_id, key=None):
    headers = {"Authorization": key} if key else {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.post(f"/v1/jobs/{job_id}/release-removals", headers=headers)


@pytest.mark.anyio
async def test_admin_releases_held_removals(admin_api_key):
    job = await held_job()

    response = await release(job.id, admin_api_key["key"])

    assert response.status_code == 200
    queued = response.json()
    assert queued["action"] == "synchronize_proposals_for_cycle"
    assert queued["sync_parameters"]["cycle"] == "2026-3"
    assert queued["sync_parameters"]["allow_removals"] is True
    held = await background_service.job_by_id(job.id)
    assert held.removals_released_by == "test_admin"
    assert held.removals_release_job == queued["_id"]


@pytest.mark.anyio
async def test_release_twice_is_a_conflict(admin_api_key):
    job = await held_job()
    assert (await release(job.id, admin_api_key["key"])).status_code == 200

    assert (await release(job.id, admin_api_key["key"])).status_code == 409


@pytest.mark.anyio
@pytest.mark.parametrize("key", ["user", "none"])
async def test_only_admins_release(api_key, key):
    job = await held_job()

    response = await release(job.id, api_key["key"] if key == "user" else None)

    assert response.status_code == 401
    held = await background_service.job_by_id(job.id)
    assert held.removals_released_by is None
    assert await BackgroundJob.count() == 1


@pytest.mark.anyio
@pytest.mark.parametrize("job_id", [str(bson.ObjectId()), "not-an-id"])
async def test_release_of_an_unknown_job_is_not_found(admin_api_key, job_id):
    assert (await release(job_id, admin_api_key["key"])).status_code == 404


@pytest.mark.anyio
async def test_an_unfinished_job_is_a_conflict(admin_api_key):
    job = await held_job()
    await BackgroundJob.get_pymongo_collection().update_one(
        {"_id": job.id}, {"$set": {"is_finished": False}}
    )

    assert (await release(job.id, admin_api_key["key"])).status_code == 409


@pytest.mark.anyio
async def test_a_job_without_held_removals_is_a_conflict(admin_api_key):
    job = BackgroundJob(action=JobActions.synchronize_proposal)
    await job.save()

    assert (await release(job.id, admin_api_key["key"])).status_code == 409
