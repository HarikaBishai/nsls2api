import logging
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from nsls2api.models.pass_models import PassExperimenter, PassPerson, PassProposal
from nsls2api.models.proposals import Proposal, User
from nsls2api.services import (
    bnlpeople_service,
    pass_service,
    proposal_service,
    sync_service,
)
from nsls2api.services.bnlpeople_service import UsernameLookupStatus

PROPOSAL_ID = "999888"
APP_LOGGER = "uvicorn.error.nsls2api"


def pass_person(bnl_id: str | None, email: str) -> dict:
    return {
        "BNL_ID": bnl_id,
        "Email": email,
        "First_Name": "First",
        "Last_Name": "Last",
    }


def stored_user(bnl_id: str | None, email: str, username: str | None) -> User:
    return User(bnl_id=bnl_id, email=email, username=username)


async def store_proposal(users: list[User]) -> None:
    await Proposal(
        proposal_id=PROPOSAL_ID,
        data_session=f"pass-{PROPOSAL_ID}",
        users=users,
    ).insert()


def mock_pass(monkeypatch, experimenters: list[dict], pi: dict | None) -> None:
    proposal = PassProposal(
        Proposal_ID=int(PROPOSAL_ID),
        Proposal_Type_ID=123,
        Title="Test proposal",
        Experimenters=[PassExperimenter(**person) for person in experimenters],
        PI=PassPerson(**pi) if pi else None,
    )
    monkeypatch.setattr(pass_service, "get_proposal", AsyncMock(return_value=proposal))
    monkeypatch.setattr(
        pass_service, "get_saf_from_proposal", AsyncMock(return_value=[])
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("response", "status", "username"),
    [
        ([{"ActiveDirectoryName": "alice"}], UsernameLookupStatus.FOUND, "alice"),
        ([], UsernameLookupStatus.NOT_FOUND, None),
        ([{"ActiveDirectoryName": ""}], UsernameLookupStatus.NOT_FOUND, None),
        ([{"ActiveDirectoryName": None}], UsernameLookupStatus.NOT_FOUND, None),
        ([{}, {}], UsernameLookupStatus.FAILED, None),
        ([{}], UsernameLookupStatus.FAILED, None),
        ([{"error": "unexpected response"}], UsernameLookupStatus.FAILED, None),
        ({"unexpected": "response"}, UsernameLookupStatus.FAILED, None),
        ([{"ActiveDirectoryName": 123}], UsernameLookupStatus.FAILED, None),
    ],
)
async def test_lookup_results(monkeypatch, response, status, username):
    monkeypatch.setattr(
        bnlpeople_service,
        "_call_bnlpeople_webservice",
        AsyncMock(return_value=response),
    )
    result = await bnlpeople_service.get_username_by_id("50001")
    assert result.status == status
    assert result.username == username


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("refused"),
        httpx.ReadTimeout("timeout"),
        httpx.HTTPStatusError(
            "503",
            request=httpx.Request("GET", "https://example.org"),
            response=httpx.Response(503),
        ),
        ValueError("bad json"),
        OSError("proxy socket closed"),
        RuntimeError("unexpected"),
    ],
)
async def test_any_directory_error_is_failed(monkeypatch, error):
    monkeypatch.setattr(
        bnlpeople_service,
        "_call_bnlpeople_webservice",
        AsyncMock(side_effect=error),
    )

    result = await bnlpeople_service.get_username_by_id("50001")

    assert result.status == UsernameLookupStatus.FAILED
    assert result.username is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("directory", "cause"),
    [
        (AsyncMock(side_effect=httpx.ConnectError("refused")), "ConnectError"),
        (AsyncMock(side_effect=httpx.ReadTimeout("")), "ReadTimeout"),
        (
            AsyncMock(
                side_effect=httpx.HTTPStatusError(
                    "Server error '500 Internal Server Error'\nFor more information",
                    request=httpx.Request("GET", "https://example.org"),
                    response=httpx.Response(500),
                )
            ),
            "500 Internal Server Error",
        ),
        (
            AsyncMock(return_value=[{"ActiveDirectoryName": 123}]),
            "ActiveDirectoryName: Input should be a valid string",
        ),
    ],
)
async def test_failed_lookup_logs_one_line_warning_without_traceback(
    monkeypatch, caplog, directory, cause
):
    monkeypatch.setattr(bnlpeople_service, "_call_bnlpeople_webservice", directory)

    with caplog.at_level(logging.DEBUG, logger=APP_LOGGER):
        await bnlpeople_service.get_username_by_id("50001")

    records = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert records[0].exc_info is None
    message = records[0].getMessage()
    assert "50001" in message
    assert cause in message
    assert "\n" not in message
    assert "123" not in message


@pytest.mark.anyio
async def test_directory_down_preserves_usernames(monkeypatch):
    await store_proposal(
        [
            stored_user("50001", "one@example.org", "existing"),
            stored_user("50002", "pi@example.org", "pi-user"),
            stored_user("50003", "removed@example.org", "removed"),
        ]
    )
    mock_pass(
        monkeypatch,
        [
            pass_person("50001", "one@example.org"),
            pass_person("50004", "new@example.org"),
        ],
        pass_person("50002", "pi@example.org"),
    )
    directory = AsyncMock(side_effect=httpx.ConnectError("directory unavailable"))
    monkeypatch.setattr(bnlpeople_service, "_call_bnlpeople_webservice", directory)

    await sync_service.synchronize_proposal_from_pass(PROPOSAL_ID)

    proposal = await proposal_service.proposal_by_id(PROPOSAL_ID)
    users = {user.bnl_id: user for user in proposal.users}
    # PASS decides membership: 50003 is no longer on the proposal in PASS.
    assert set(users) == {"50001", "50002", "50004"}
    assert users["50001"].username == "existing"
    assert users["50002"].username == "pi-user"
    assert users["50002"].is_pi
    assert users["50004"].username is None
    assert directory.await_count == 3


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("directory_response", "expected_username"),
    [
        (httpx.ConnectError("directory unavailable"), "existing"),
        ([{"ActiveDirectoryName": "updated"}], "updated"),
    ],
)
async def test_alphanumeric_id_is_looked_up_and_preserved_on_failure(
    monkeypatch, directory_response, expected_username
):
    await store_proposal([stored_user("4569B", "one@example.org", "existing")])
    person = pass_person("4569B", "one@example.org")
    mock_pass(monkeypatch, [person], person)
    if isinstance(directory_response, Exception):
        directory = AsyncMock(side_effect=directory_response)
    else:
        directory = AsyncMock(return_value=directory_response)
    monkeypatch.setattr(bnlpeople_service, "_call_bnlpeople_webservice", directory)

    await sync_service.synchronize_proposal_from_pass(PROPOSAL_ID)

    proposal = await proposal_service.proposal_by_id(PROPOSAL_ID)
    assert [(u.bnl_id, u.username, u.is_pi) for u in proposal.users] == [
        ("4569B", expected_username, True)
    ]
    directory.assert_awaited_once()
    assert parse_qs(urlparse(directory.await_args.args[0]).query) == {
        "employeeNumber": ["4569B"]
    }


@pytest.mark.anyio
async def test_bnl_ids_match_case_insensitively(monkeypatch):
    await store_proposal([stored_user("4569b", "pi@example.org", "existing")])
    mock_pass(
        monkeypatch,
        [pass_person("4569b", "pi@example.org")],
        pass_person("4569B", "pi@example.org"),
    )
    directory = AsyncMock(side_effect=httpx.ConnectError("directory unavailable"))
    monkeypatch.setattr(bnlpeople_service, "_call_bnlpeople_webservice", directory)

    await sync_service.synchronize_proposal_from_pass(PROPOSAL_ID)

    proposal = await proposal_service.proposal_by_id(PROPOSAL_ID)
    # One entry, marked as PI, keeping the stored username.
    assert [(u.bnl_id, u.username, u.is_pi) for u in proposal.users] == [
        ("4569b", "existing", True)
    ]
    directory.assert_awaited_once()


@pytest.mark.anyio
async def test_lookup_encodes_id_as_a_single_query_parameter(monkeypatch):
    directory = AsyncMock(return_value=[{"ActiveDirectoryName": "user"}])
    monkeypatch.setattr(bnlpeople_service, "_call_bnlpeople_webservice", directory)

    result = await bnlpeople_service.get_username_by_id("4569B&other=1")

    assert result.status == UsernameLookupStatus.FOUND
    assert parse_qs(urlparse(directory.await_args.args[0]).query) == {
        "employeeNumber": ["4569B&other=1"]
    }


@pytest.mark.anyio
async def test_malformed_directory_response_preserves_username(monkeypatch):
    await store_proposal([stored_user("50001", "one@example.org", "existing")])
    person = pass_person("50001", "one@example.org")
    mock_pass(monkeypatch, [person], person)
    monkeypatch.setattr(
        bnlpeople_service,
        "_call_bnlpeople_webservice",
        AsyncMock(return_value=[{"error": "unexpected response"}]),
    )

    await sync_service.synchronize_proposal_from_pass(PROPOSAL_ID)

    proposal = await proposal_service.proposal_by_id(PROPOSAL_ID)
    assert proposal.users[0].username == "existing"


@pytest.mark.anyio
async def test_username_is_not_reused_by_email_when_life_number_is_missing(monkeypatch):
    await store_proposal(
        [
            stored_user("TBD", "one@example.org", "old-one"),
            stored_user("50002", "two@example.org", "old-two"),
        ]
    )
    person = pass_person("50001", "one@example.org")
    mock_pass(monkeypatch, [person, pass_person("IDK", "two@example.org")], person)
    directory = AsyncMock(side_effect=httpx.ConnectError("directory unavailable"))
    monkeypatch.setattr(bnlpeople_service, "_call_bnlpeople_webservice", directory)

    await sync_service.synchronize_proposal_from_pass(PROPOSAL_ID)

    proposal = await proposal_service.proposal_by_id(PROPOSAL_ID)
    users = {user.email: user for user in proposal.users}
    assert users["one@example.org"].username is None
    assert users["two@example.org"].username is None
    assert directory.await_count == 1


@pytest.mark.anyio
async def test_success_and_not_found_update_existing_usernames(monkeypatch):
    await store_proposal(
        [
            stored_user("50001", "one@example.org", "old"),
            stored_user("50002", "two@example.org", "old-two"),
        ]
    )
    mock_pass(
        monkeypatch,
        [
            pass_person("50001", "one@example.org"),
            pass_person("50002", "two@example.org"),
        ],
        pass_person("50001", "one@example.org"),
    )
    directory = AsyncMock(side_effect=[[{"ActiveDirectoryName": "updated"}], []])
    monkeypatch.setattr(bnlpeople_service, "_call_bnlpeople_webservice", directory)

    await sync_service.synchronize_proposal_from_pass(PROPOSAL_ID)

    proposal = await proposal_service.proposal_by_id(PROPOSAL_ID)
    users = {user.bnl_id: user for user in proposal.users}
    assert users["50001"].username == "updated"
    assert users["50002"].username is None
    assert users["50001"].is_pi
    # The PI is also an experimenter, so is looked up once, not twice.
    assert directory.await_count == 2


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("directory_response", "expected_username"),
    [
        (httpx.ConnectError("directory unavailable"), "pi-user"),
        ([{"ActiveDirectoryName": "pi-user-new"}], "pi-user-new"),
    ],
)
async def test_pi_username_kept_when_pi_is_also_listed_with_placeholder_id(
    monkeypatch, directory_response, expected_username
):
    await store_proposal([stored_user("50001", "pi@example.org", "pi-user")])
    mock_pass(
        monkeypatch,
        [pass_person("TBD", "pi@example.org")],
        pass_person("50001", "pi@example.org"),
    )
    if isinstance(directory_response, Exception):
        directory = AsyncMock(side_effect=directory_response)
    else:
        directory = AsyncMock(return_value=directory_response)
    monkeypatch.setattr(bnlpeople_service, "_call_bnlpeople_webservice", directory)

    await sync_service.synchronize_proposal_from_pass(PROPOSAL_ID)

    proposal = await proposal_service.proposal_by_id(PROPOSAL_ID)
    assert [(u.bnl_id, u.username, u.is_pi) for u in proposal.users] == [
        ("TBD", None, False),
        ("50001", expected_username, True),
    ]
    directory.assert_awaited_once()


@pytest.mark.anyio
async def test_duplicate_stored_life_number_prefers_entry_with_username(monkeypatch):
    await store_proposal(
        [
            stored_user("50001", "one@example.org", None),
            stored_user("50001", "one@example.org", "existing"),
            stored_user("50001", "one@example.org", "later"),
        ]
    )
    person = pass_person("50001", "one@example.org")
    mock_pass(monkeypatch, [person], person)
    monkeypatch.setattr(
        bnlpeople_service,
        "_call_bnlpeople_webservice",
        AsyncMock(side_effect=httpx.ConnectError("directory unavailable")),
    )

    await sync_service.synchronize_proposal_from_pass(PROPOSAL_ID)

    proposal = await proposal_service.proposal_by_id(PROPOSAL_ID)
    assert [(u.bnl_id, u.username) for u in proposal.users] == [("50001", "existing")]


@pytest.mark.anyio
async def test_same_placeholder_id_does_not_identify_pi(monkeypatch):
    mock_pass(
        monkeypatch,
        [pass_person("TBD", "other@example.org")],
        pass_person("TBD", "pi@example.org"),
    )
    directory = AsyncMock()
    monkeypatch.setattr(bnlpeople_service, "_call_bnlpeople_webservice", directory)

    await sync_service.synchronize_proposal_from_pass(PROPOSAL_ID)

    proposal = await proposal_service.proposal_by_id(PROPOSAL_ID)
    assert [(u.email, u.is_pi) for u in proposal.users] == [
        ("other@example.org", False),
        ("pi@example.org", True),
    ]
    directory.assert_not_awaited()


@pytest.mark.anyio
async def test_people_removed_in_pass_are_removed_even_when_directory_is_down(
    monkeypatch,
):
    former_pi = stored_user("50003", "former@example.org", "former")
    former_pi.is_pi = True
    await store_proposal([former_pi, stored_user("50001", "pi@example.org", "new-pi")])
    mock_pass(monkeypatch, [], pass_person("50001", "pi@example.org"))
    monkeypatch.setattr(
        bnlpeople_service,
        "_call_bnlpeople_webservice",
        AsyncMock(side_effect=httpx.ConnectError("directory unavailable")),
    )

    await sync_service.synchronize_proposal_from_pass(PROPOSAL_ID)

    proposal = await proposal_service.proposal_by_id(PROPOSAL_ID)
    assert [(u.bnl_id, u.username, u.is_pi) for u in proposal.users] == [
        ("50001", "new-pi", True)
    ]


@pytest.mark.anyio
async def test_placeholder_ids_skip_directory_for_experimenters_and_pi(monkeypatch):
    await store_proposal([stored_user("TBD", "one@example.org", "existing")])
    mock_pass(
        monkeypatch,
        [pass_person("TBD", "one@example.org"), pass_person(None, "two@example.org")],
        pass_person("IDK", "pi@example.org"),
    )
    directory = AsyncMock()
    monkeypatch.setattr(bnlpeople_service, "_call_bnlpeople_webservice", directory)
    lookup = AsyncMock(wraps=bnlpeople_service.get_username_by_id)
    monkeypatch.setattr(bnlpeople_service, "get_username_by_id", lookup)

    await sync_service.synchronize_proposal_from_pass(PROPOSAL_ID)

    proposal = await proposal_service.proposal_by_id(PROPOSAL_ID)
    users = {user.email: user for user in proposal.users}
    assert set(users) == {"one@example.org", "two@example.org", "pi@example.org"}
    assert users["one@example.org"].username is None
    assert users["pi@example.org"].is_pi
    lookup.assert_not_awaited()
    directory.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("bnl_id", ["TBD", "IDK", "tbd", " idk ", "", "  ", None])
async def test_invalid_id_lookup_does_not_call_directory(monkeypatch, bnl_id):
    directory = AsyncMock()
    monkeypatch.setattr(bnlpeople_service, "_call_bnlpeople_webservice", directory)
    result = await bnlpeople_service.get_username_by_id(bnl_id)
    assert result.status == UsernameLookupStatus.NOT_FOUND
    directory.assert_not_awaited()


@pytest.mark.anyio
async def test_pass_failure_leaves_stored_users_untouched(monkeypatch):
    await store_proposal([stored_user("50001", "one@example.org", "existing")])
    monkeypatch.setattr(
        pass_service,
        "get_proposal",
        AsyncMock(side_effect=pass_service.PassException("PASS unavailable")),
    )

    with pytest.raises(Exception, match="Error retrieving proposal"):
        await sync_service.synchronize_proposal_from_pass(PROPOSAL_ID)

    proposal = await proposal_service.proposal_by_id(PROPOSAL_ID)
    assert [(u.bnl_id, u.username) for u in proposal.users] == [("50001", "existing")]


@pytest.mark.anyio
async def test_unexpected_stored_proposal_read_error_stops_sync(monkeypatch):
    await store_proposal([stored_user("50001", "one@example.org", "existing")])
    monkeypatch.setattr(
        Proposal, "find_one", AsyncMock(side_effect=RuntimeError("db error"))
    )
    pass_lookup = AsyncMock()
    monkeypatch.setattr(pass_service, "get_proposal", pass_lookup)

    with pytest.raises(RuntimeError, match="db error"):
        await sync_service.synchronize_proposal_from_pass(PROPOSAL_ID)
    pass_lookup.assert_not_awaited()
