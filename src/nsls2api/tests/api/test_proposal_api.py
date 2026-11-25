import asyncio
import datetime

import pytest
from httpx import ASGITransport, AsyncClient

from nsls2api.api.models.proposal_model import RecentProposalsList
from nsls2api.api.v1 import proposal_api
from nsls2api.infrastructure.security import set_user_role
from nsls2api.main import app
from nsls2api.models.apikeys import ApiUserRole
from nsls2api.models.beamlines import Beamline
from nsls2api.models.proposals import Proposal, User
from nsls2api.models.slack_models import (
    ProposalSlackChannel,
    SlackChannel,
    SlackConversation,
)
from nsls2api.services import proposal_service, slack_service

test_beamline_name = "ZZZ"


@pytest.mark.anyio
async def test_get_recent_proposals_with_null_title():
    await Proposal(
        proposal_id="271828",
        data_session="pass-271828",
        title=None,
        instruments=[test_beamline_name],
    ).insert()

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as ac:
        response = await ac.get(
            f"/v1/proposals/recent/10?beamline={test_beamline_name.lower()}"
        )

    assert response.status_code == 200

    recent = RecentProposalsList(**response.json())
    by_id = {p.proposal_id: p for p in recent.proposals}
    assert "271828" in by_id
    assert by_id["271828"].title is None


SLACK_PATH = "/v1/proposal/314159/slack-channels"


@pytest.fixture
async def slack_client(admin_api_key):
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": admin_api_key["key"]},
    ) as client:
        yield client


@pytest.mark.anyio
async def test_slack_spec_returns_generated_channels(slack_client):
    beamline = await Beamline.find_one(Beamline.name == "ZZZ")
    beamline.slack_channel_managers = ["U_MANAGER"]
    beamline.slack_beamline_bot_user_id = "U_BOT"
    await beamline.save()
    proposal = await Proposal.find_one(Proposal.proposal_id == "314159")
    proposal.users = [User(email="member@example.org")]
    proposal.slack_channels = [
        SlackChannel(channel_name="pass-314159", channel_id="C_EXISTING")
    ]
    await proposal.save()
    before = proposal.model_dump()

    response = await slack_client.get(f"{SLACK_PATH}/spec")

    assert response.status_code == 200
    members = {
        "ZZZ": {
            "slack_channel_managers": ["U_MANAGER"],
            "slack_beamline_bot_user_id": "U_BOT",
        }
    }
    common_topic = "for proposal 314159 - PI: Unknown Unknown - Title: Test Proposal"
    assert response.json() == [
        {
            "proposal_id": "314159",
            "channel_name": "pass-314159",
            "channel_id": "C_EXISTING",
            "topic": f"Discussion channel {common_topic}",
            "beamlines": ["ZZZ"],
            "beamline_members": members,
            "user_emails": ["member@example.org"],
        },
        {
            "proposal_id": "314159",
            "channel_name": "pass-314159-zzz",
            "channel_id": None,
            "topic": f"ZZZ Beamline notifications {common_topic}",
            "beamlines": ["ZZZ"],
            "beamline_members": members,
            "user_emails": ["member@example.org"],
        },
    ]
    assert (await Proposal.get(proposal.id)).model_dump() == before


@pytest.mark.anyio
async def test_slack_spec_multiple_beamlines(slack_client):
    proposal = await Proposal.find_one(Proposal.proposal_id == "314159")
    proposal.instruments = ["ZZZ", "OTHER"]
    await proposal.save()
    beamline = await Beamline.find_one(Beamline.name == "ZZZ")
    beamline.slack_autocreate_channels = False
    beamline.slack_channel_managers = ["U_MANAGER"]
    await beamline.save()

    response = await slack_client.get(f"{SLACK_PATH}/spec")

    assert response.status_code == 200
    channels = response.json()
    assert [c["channel_name"] for c in channels] == [
        "pass-314159",
        "pass-314159-zzz",
        "pass-314159-other",
    ]
    assert channels[0]["beamlines"] == ["ZZZ", "OTHER"]
    assert set(channels[0]["beamline_members"]) == {"ZZZ", "OTHER"}
    assert channels[1]["beamlines"] == ["ZZZ"]
    assert set(channels[1]["beamline_members"]) == {"ZZZ"}
    assert channels[1]["beamline_members"]["ZZZ"]["slack_channel_managers"] == [
        "U_MANAGER"
    ]
    assert channels[2]["beamlines"] == ["OTHER"]
    assert channels[2]["beamline_members"] == {
        "OTHER": {
            "slack_channel_managers": [],
            "slack_beamline_bot_user_id": None,
        }
    }


@pytest.mark.anyio
@pytest.mark.parametrize("empty", [None, []])
@pytest.mark.parametrize("no_instruments", [True, False])
async def test_slack_spec_nullable_lists(slack_client, empty, no_instruments):
    proposal = await Proposal.find_one(Proposal.proposal_id == "314159")
    proposal.title = None
    proposal.users = empty
    proposal.slack_channels = empty
    if no_instruments:
        proposal.instruments = empty
    await proposal.save()
    before = (await Proposal.get(proposal.id)).model_dump()
    beamline = await Beamline.find_one(Beamline.name == "ZZZ")
    beamline.slack_channel_managers = empty
    await beamline.save()

    response = await slack_client.get(f"{SLACK_PATH}/spec")

    assert response.status_code == 200
    channels = response.json()
    assert len(channels) == (1 if no_instruments else 2)
    assert channels[0]["channel_name"] == "pass-314159"
    for channel in channels:
        assert channel["user_emails"] == []
        assert channel["channel_id"] is None
        assert channel["topic"].endswith("PI: Unknown Unknown - Title: None")
        if no_instruments:
            assert channel["beamlines"] == []
            assert channel["beamline_members"] == {}
        else:
            assert channel["beamline_members"]["ZZZ"]["slack_channel_managers"] == []
    assert (await Proposal.get(proposal.id)).model_dump() == before


@pytest.mark.anyio
async def test_slack_spec_filters_duplicate_and_blank_emails(slack_client):
    proposal = await Proposal.find_one(Proposal.proposal_id == "314159")
    proposal.users = [
        User(email="member@example.org"),
        User(email=" member@example.org "),
        User(email=" "),
    ]
    await proposal.save()
    before = (await Proposal.get(proposal.id)).model_dump()

    response = await slack_client.get(f"{SLACK_PATH}/spec")

    assert response.status_code == 200
    assert all(c["user_emails"] == ["member@example.org"] for c in response.json())
    assert (await Proposal.get(proposal.id)).model_dump() == before


@pytest.mark.anyio
async def test_slack_spec_auth_and_missing_proposal(slack_client, api_key):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        for headers in (
            {},
            {"Authorization": "nsls2-api-invalid"},
            {"Authorization": api_key["key"]},
        ):
            response = await client.get(f"{SLACK_PATH}/spec", headers=headers)
            assert response.status_code == 401
        await set_user_role("test_user", ApiUserRole.staff)
        response = await client.get(
            f"{SLACK_PATH}/spec", headers={"Authorization": api_key["key"]}
        )
        assert response.status_code == 401
    response = await slack_client.get("/v1/proposal/missing/slack-channels/spec")
    assert response.status_code == 404
    assert (
        response.json()["detail"] == "Could not find a proposal with an ID of missing"
    )


@pytest.mark.anyio
async def test_slack_registration_merges_and_repeats(slack_client):
    proposal = await Proposal.find_one(Proposal.proposal_id == "314159")
    proposal.last_updated = datetime.datetime(1999, 1, 1)
    proposal.slack_channels = [
        SlackChannel(channel_name="pass-314159", channel_id="C_OLD"),
        SlackChannel(channel_name="pass-314159-old", channel_id="C_HISTORIC"),
    ]
    await proposal.save()
    before = (await Proposal.get(proposal.id)).model_dump()
    submitted = [
        {"channel_name": "pass-314159-zzz", "channel_id": "C_BEAMLINE"},
        {"channel_name": "pass-314159", "channel_id": "C_NEW"},
    ]
    expected = [
        {"channel_name": "pass-314159-old", "channel_id": "C_HISTORIC"},
        *submitted,
    ]
    response = await slack_client.put(SLACK_PATH, json=submitted)
    assert response.status_code == 200
    assert response.json() == expected
    after = (await Proposal.get(proposal.id)).model_dump()
    assert after["slack_channels"] == expected
    assert after["last_updated"] > before["last_updated"]
    unchanged = set(before) - {"slack_channels", "last_updated"}
    assert {k: after[k] for k in unchanged} == {k: before[k] for k in unchanged}
    repeated = await slack_client.put(SLACK_PATH, json=submitted)
    assert repeated.status_code == 200
    assert repeated.json() == expected
    spec = await slack_client.get(f"{SLACK_PATH}/spec")
    assert spec.status_code == 200
    assert [c["channel_id"] for c in spec.json()] == ["C_NEW", "C_BEAMLINE"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "storage",
    [None, [], [SlackChannel(channel_name="pass-314159", channel_id="C_OLD")]],
)
async def test_slack_registration_empty_and_null_storage(slack_client, storage):
    proposal = await Proposal.find_one(Proposal.proposal_id == "314159")
    proposal.slack_channels = storage
    await proposal.save()
    before = (await Proposal.get(proposal.id)).model_dump()
    response = await slack_client.put(SLACK_PATH, json=[])
    assert response.status_code == 200
    assert response.json() == [c.model_dump() for c in storage or []]
    assert (await Proposal.get(proposal.id)).model_dump() == before
    submitted = [{"channel_name": "pass-314159", "channel_id": "C_NEW"}]
    response = await slack_client.put(SLACK_PATH, json=submitted)
    assert response.status_code == 200
    assert response.json() == submitted
    assert (await Proposal.get(proposal.id)).slack_channels == [
        SlackChannel(**submitted[0])
    ]


INVALID_REGISTRATIONS = [
    {},
    None,
    "not-a-list",
    [{}],
    [{"channel_name": "pass-314159"}],
    [{"channel_id": "C_NEW"}],
    *[
        [{"channel_name": "pass-314159", "channel_id": value}]
        for value in (None, 123, "", " ", " C_NEW", "C_NEW ")
    ],
    *[
        [{"channel_name": value, "channel_id": "C_NEW"}]
        for value in (None, 123, "", " ", " pass-314159", "pass-314159 ")
    ],
    [{"channel_name": "pass-314159", "channel_id": "C_NEW", "extra": True}],
    [
        {"channel_name": "pass-314159", "channel_id": "C_NEW"},
        {"channel_name": "pass-314159", "channel_id": "C_OTHER"},
    ],
    [{"channel_name": "pass-999999", "channel_id": "C_NEW"}],
    [
        {"channel_name": "pass-314159", "channel_id": "C_NEW"},
        {"channel_name": "pass-999999", "channel_id": "C_OTHER"},
    ],
]


@pytest.mark.anyio
@pytest.mark.parametrize("body", INVALID_REGISTRATIONS)
async def test_slack_registration_invalid_body(slack_client, body):
    proposal = await Proposal.find_one(Proposal.proposal_id == "314159")
    proposal.slack_channels = [
        SlackChannel(channel_name="pass-314159", channel_id="C_OLD")
    ]
    await proposal.save()
    before = (await Proposal.get(proposal.id)).model_dump()
    response = await slack_client.put(SLACK_PATH, json=body)
    assert response.status_code == 422
    assert (await Proposal.get(proposal.id)).model_dump() == before


@pytest.mark.anyio
async def test_slack_registration_auth_and_missing_proposal(slack_client, api_key):
    proposal = await Proposal.find_one(Proposal.proposal_id == "314159")
    before = proposal.model_dump()
    body = [{"channel_name": "pass-314159", "channel_id": "C_NEW"}]
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        for headers in (
            {},
            {"Authorization": "nsls2-api-invalid"},
            {"Authorization": api_key["key"]},
        ):
            response = await client.put(SLACK_PATH, json=body, headers=headers)
            assert response.status_code == 401
        await set_user_role("test_user", ApiUserRole.staff)
        response = await client.put(
            SLACK_PATH, json=body, headers={"Authorization": api_key["key"]}
        )
        assert response.status_code == 401
    assert (await Proposal.get(proposal.id)).model_dump() == before
    response = await slack_client.put("/v1/proposal/missing/slack-channels", json=body)
    assert response.status_code == 404
    assert (
        response.json()["detail"] == "Could not find a proposal with an ID of missing"
    )


@pytest.mark.anyio
async def test_slack_registration_concurrent_partial_merges(slack_client, monkeypatch):
    proposal = await Proposal.find_one(Proposal.proposal_id == "314159")
    proposal.slack_channels = [
        SlackChannel(channel_name="pass-314159-old", channel_id="C_HISTORIC")
    ]
    await proposal.save()
    read_barrier = asyncio.Barrier(2)
    write_barrier = asyncio.Barrier(2)
    seen_tasks = set()
    lookup = proposal_service.proposal_by_id
    collection_type = type(Proposal.get_pymongo_collection())
    update = collection_type.find_one_and_update

    async def synchronized_lookup(proposal_id):
        result = await lookup(proposal_id)
        task = asyncio.current_task()
        if task not in seen_tasks:
            seen_tasks.add(task)
            await read_barrier.wait()
        return result

    async def synchronized_update(self, *args, **kwargs):
        if self.name == "proposals":
            await write_barrier.wait()
        return await update(self, *args, **kwargs)

    monkeypatch.setattr(proposal_service, "proposal_by_id", synchronized_lookup)
    monkeypatch.setattr(collection_type, "find_one_and_update", synchronized_update)
    responses = await asyncio.wait_for(
        asyncio.gather(
            slack_client.put(
                SLACK_PATH,
                json=[{"channel_name": "pass-314159", "channel_id": "C_GENERAL"}],
            ),
            slack_client.put(
                SLACK_PATH,
                json=[{"channel_name": "pass-314159-zzz", "channel_id": "C_BEAMLINE"}],
            ),
        ),
        timeout=10,
    )
    assert [r.status_code for r in responses] == [200, 200]
    stored = (await Proposal.get(proposal.id)).slack_channels
    assert len(stored) == 3
    assert {c.channel_name: c.channel_id for c in stored} == {
        "pass-314159-old": "C_HISTORIC",
        "pass-314159": "C_GENERAL",
        "pass-314159-zzz": "C_BEAMLINE",
    }


@pytest.mark.anyio
async def test_slack_registration_dollar_id_is_literal(slack_client):
    submitted = [{"channel_name": "pass-314159", "channel_id": "$title"}]
    response = await slack_client.put(SLACK_PATH, json=submitted)
    assert response.status_code == 200
    assert response.json() == submitted


@pytest.mark.anyio
async def test_slack_registration_deleted_before_write(slack_client, monkeypatch):
    collection_type = type(Proposal.get_pymongo_collection())
    update = collection_type.find_one_and_update

    async def delete_before_update(self, query, *args, **kwargs):
        await self.delete_one(query)
        return await update(self, query, *args, **kwargs)

    monkeypatch.setattr(collection_type, "find_one_and_update", delete_before_update)
    response = await slack_client.put(
        SLACK_PATH, json=[{"channel_name": "pass-314159", "channel_id": "C_NEW"}]
    )
    assert response.status_code == 404


def test_slack_endpoint_openapi_contract():
    schema = app.openapi()
    base = "/v1/proposal/{proposal_id}/slack-channels"
    paths = schema["paths"]
    components = schema["components"]["schemas"]
    for path, method, model in (
        (f"{base}/spec", "get", "ProposalSlackChannelSpec"),
        (base, "put", "SlackChannel"),
    ):
        response = paths[path][method]["responses"]["200"]["content"][
            "application/json"
        ]["schema"]
        assert response["type"] == "array"
        assert response["items"]["$ref"] == f"#/components/schemas/{model}"
    assert set(components["ProposalSlackChannelSpec"]["properties"]) == {
        "proposal_id",
        "channel_name",
        "channel_id",
        "topic",
        "beamlines",
        "beamline_members",
        "user_emails",
    }
    assert components["SlackChannelRegistration"]["additionalProperties"] is False
    assert set(components["SlackChannelRegistration"]["required"]) == {
        "channel_name",
        "channel_id",
    }
    old_get = paths[base]["get"]["responses"]["200"]["content"]["application/json"][
        "schema"
    ]
    assert old_get["items"]["$ref"] == "#/components/schemas/SlackConversation"
    assert {"conversation_id", "name", "is_private"} <= set(
        components["SlackConversation"]["properties"]
    )
    assert paths[base]["post"]["deprecated"] is True


@pytest.mark.anyio
async def test_slack_endpoint_legacy_calls(slack_client, api_key, monkeypatch):
    channel = ProposalSlackChannel(
        channel_name="pass-314159", channel_id="C_LEGACY", is_private=True
    )

    async def create_channels(proposal_id):
        assert proposal_id == "314159"
        return [channel]

    def details(channel_id):
        assert channel_id == "C_LEGACY"
        return SlackConversation(
            conversation_id=channel_id, name="pass-314159", is_private=True
        )

    monkeypatch.setattr(slack_service, "create_proposal_channels", create_channels)
    monkeypatch.setattr(proposal_api, "get_conversation_details", details)
    response = await slack_client.post(SLACK_PATH)
    assert response.status_code == 200
    assert response.json() == [channel.model_dump()]
    proposal = await Proposal.find_one(Proposal.proposal_id == "314159")
    assert proposal.slack_channels == [
        SlackChannel(channel_name="pass-314159", channel_id="C_LEGACY")
    ]
    response = await slack_client.get(SLACK_PATH)
    assert response.status_code == 200
    assert response.json()[0]["conversation_id"] == "C_LEGACY"
    assert response.json()[0]["name"] == "pass-314159"
    assert response.json()[0]["is_private"] is True
    response = await slack_client.post(
        SLACK_PATH, headers={"Authorization": api_key["key"]}
    )
    assert response.status_code == 401


@pytest.mark.anyio
async def test_slack_new_endpoints_make_no_slack_calls(slack_client, monkeypatch):
    def forbid_slack(*args, **kwargs):
        pytest.fail("New endpoints must not call Slack")

    monkeypatch.setattr(slack_service, "WebClient", forbid_slack)
    monkeypatch.setattr(slack_service, "create_proposal_channels", forbid_slack)
    monkeypatch.setattr(proposal_api, "get_conversation_details", forbid_slack)
    response = await slack_client.get(f"{SLACK_PATH}/spec")
    assert response.status_code == 200
    response = await slack_client.put(
        SLACK_PATH, json=[{"channel_name": "pass-314159", "channel_id": "C_NEW"}]
    )
    assert response.status_code == 200
    assert response.json() == [{"channel_name": "pass-314159", "channel_id": "C_NEW"}]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "method,service_name,suffix",
    [
        ("get", "get_slack_channel_spec_for_proposal", "/spec"),
        ("put", "register_slack_channels_for_proposal", ""),
    ],
)
async def test_slack_new_endpoints_unexpected_errors_are_private(
    admin_api_key, monkeypatch, method, service_name, suffix
):
    async def fail(*args, **kwargs):
        raise ValueError("synthetic-internal-database-details")

    monkeypatch.setattr(proposal_service, service_name, fail)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
        headers={"Authorization": admin_api_key["key"]},
    ) as client:
        kwargs = {"json": []} if method == "put" else {}
        response = await client.request(method, f"{SLACK_PATH}{suffix}", **kwargs)
    assert response.status_code == 500
    assert "synthetic-internal-database-details" not in response.text
