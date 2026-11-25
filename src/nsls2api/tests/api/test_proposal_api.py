import pytest
from httpx import ASGITransport, AsyncClient

from nsls2api.api.models.proposal_model import RecentProposalsList
from nsls2api.infrastructure.security import set_user_role
from nsls2api.main import app
from nsls2api.models.apikeys import ApiUserRole
from nsls2api.models.beamlines import Beamline
from nsls2api.models.proposals import Proposal, User
from nsls2api.models.slack_models import SlackChannel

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
