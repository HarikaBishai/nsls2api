import contextlib
import datetime
from collections.abc import AsyncIterator

from beanie import UpdateResponse
from beanie.odm.utils.encoder import Encoder
from beanie.operators import AddToSet, Set

from nsls2api.api.models.facility_model import FacilityName
from nsls2api.api.models.person_model import ActiveDirectoryUser
from nsls2api.infrastructure.config import get_settings
from nsls2api.infrastructure.logging import logger
from nsls2api.models.beamlines import Beamline
from nsls2api.models.cycles import Cycle
from nsls2api.models.jobs import JobSyncSource
from nsls2api.models.pass_models import (
    PassCycle,
    PassProposal,
    PassProposalType,
    PassSaf,
)
from nsls2api.models.proposal_types import ProposalType
from nsls2api.models.proposals import Proposal, SafetyForm, User
from nsls2api.models.user_lookup import UsernameLookupStatus, is_lookup_id
from nsls2api.services import (
    beamline_service,
    facility_service,
    n2sn_service,
    pass_service,
    proposal_service,
    user_lookup_service,
    username_miss_service,
    username_removal_service,
)


def _stored_users_by_bnl_id(users: list[User] | None) -> dict[str, User]:
    """Index stored users by BNL ID (case-insensitive); placeholder IDs are left out."""
    stored_users: dict[str, User] = {}
    for user in users or []:
        bnl_id = user.bnl_id
        if bnl_id is None or not is_lookup_id(bnl_id):
            continue
        key = bnl_id.casefold()
        # On a duplicate BNL ID, prefer the entry that has a username.
        if key not in stored_users or (
            user.username and not stored_users[key].username
        ):
            stored_users[key] = user
    return stored_users


def _stored_user(stored_users: dict[str, User], bnl_id: str | None) -> User | None:
    return stored_users.get(bnl_id.casefold()) if bnl_id is not None else None


async def _username_for_sync(bnl_id: str | None, stored: User | None) -> str | None:
    if not is_lookup_id(bnl_id):
        return None

    result = await user_lookup_service.get_username_by_id(bnl_id)
    if result.status == UsernameLookupStatus.FAILED:
        return stored.username if stored else None
    if result.status == UsernameLookupStatus.NOT_FOUND:
        # Keep a stored username until the person has been missing long enough.
        if stored is not None and stored.username:
            source = get_settings().user_lookup_source
            if not await username_miss_service.may_clear(bnl_id, source):
                return stored.username
        return None
    await username_miss_service.found(bnl_id)
    return result.username


async def worker_synchronize_dataadmins(skip_beamlines=False) -> None:
    """
    This method synchronizes the (data) admin permissions (both beamline and facility)
    for all users in the system.
    """
    start_time = datetime.datetime.now()

    facility_list = await facility_service.all_facilities()
    for facility in facility_list:
        logger.info(f"Synchronizing data admins for facility {facility.facility_id}.")
        data_admin_group_name = await facility_service.data_admin_group(
            facility.facility_id
        )
        if data_admin_group_name:
            ad_users: list[ActiveDirectoryUser] = await n2sn_service.get_users_in_group(
                data_admin_group_name
            )
            username_list = [
                u["sAMAccountName"] for u in ad_users if u["sAMAccountName"] is not None
            ]
            logger.info(f"Setting user list = {username_list} ")
            await facility_service.update_data_admins(
                facility.facility_id, username_list
            )
        else:
            logger.warning(
                f"There is no 'data_admin_group' for facility_id={facility.facility_id} defined in the database."
            )
    time_taken = datetime.datetime.now() - start_time
    logger.info(
        f"Facility Data Admin permissions synchronized in {time_taken.total_seconds():,.2f} seconds"
    )

    if skip_beamlines is False:
        beamline_list: list[Beamline] = await beamline_service.all_beamlines()
        for beamline in beamline_list:
            logger.info(f"Synchronizing data admins for beamline {beamline.name}.")
            data_admin_group_name = await beamline_service.data_admin_group(
                beamline.name
            )
            ad_users: list[ActiveDirectoryUser] = await n2sn_service.get_users_in_group(
                data_admin_group_name
            )
            username_list = [
                u["sAMAccountName"] for u in ad_users if u["sAMAccountName"] is not None
            ]
            await beamline_service.update_data_admins(beamline.name, username_list)

        time_taken = datetime.datetime.now() - start_time
        logger.info(
            f"Beamline Data Admin permissions synchronized in {time_taken.total_seconds():,.2f} seconds"
        )


async def worker_synchronize_cycles_from_pass(
    facility_name: FacilityName = FacilityName.nsls2,
) -> None:
    """
    Synchronize cycles for a facility from PASS and set the current cycle.
    """
    start_time = datetime.datetime.now()

    try:
        pass_cycles: list[PassCycle] = await pass_service.get_cycles(facility_name)
    except pass_service.PassException as error:
        error_message = f"Error retrieving cycle information from PASS for {facility_name} facility."
        logger.exception(error_message)
        raise Exception(error_message) from error

    for pass_cycle in pass_cycles:
        facility = await facility_service.facility_by_pass_id(
            pass_cycle.User_Facility_ID
        )

        logger.info(f"Synchronizing cycle: {pass_cycle.Name} for {facility.name}.")

        cycle = Cycle(
            name=pass_cycle.Name,
            accepting_proposals=pass_cycle.Active,
            facility=facility.facility_id,
            year=str(pass_cycle.Year),
            start_date=pass_cycle.Start_Date,
            end_date=pass_cycle.End_Date,
            pass_description=pass_cycle.Description,
            pass_id=str(pass_cycle.ID),
        )

        updated_cycle = await Cycle.find_one(
            Cycle.name == pass_cycle.Name, Cycle.facility == facility.facility_id
        ).upsert(
            Set(
                {
                    Cycle.accepting_proposals: cycle.accepting_proposals,
                    Cycle.facility: cycle.facility,
                    Cycle.pass_description: cycle.pass_description,
                    Cycle.pass_id: cycle.pass_id,
                    Cycle.year: cycle.year,
                    Cycle.start_date: cycle.start_date,
                    Cycle.end_date: cycle.end_date,
                    Cycle.last_updated: datetime.datetime.now(),
                }
            ),
            on_insert=cycle,
            response_type=UpdateResponse.NEW_DOCUMENT,
        )

        # Update proposals for this cycle
        proposals_list = await pass_service.get_proposals_allocated_by_cycle(
            cycle.name, facility=facility_name
        )
        for proposal in proposals_list:
            await updated_cycle.update(
                AddToSet({Cycle.proposals: str(proposal.Proposal_ID)})
            )
            updated_cycle.last_updated = datetime.datetime.now()
            await updated_cycle.save()

    # --- Set current operating cycle from today's date ---
    today = datetime.datetime.now()
    found_cycle = await facility_service.facility_cycle_by_date(facility_name, today)
    if not found_cycle:
        logger.warning(f"No cycle found for today's date in facility {facility_name}")
    else:
        logger.info(
            f"Found cycle {found_cycle.name} for today's date in facility {facility_name}"
        )
        # Set the current operating cycle for the facility
        await facility_service.set_current_operating_cycle(
            facility_name, found_cycle.name
        )
        logger.info(
            f"Set current operating cycle for {facility_name} to {found_cycle.name}"
        )

    time_taken = datetime.datetime.now() - start_time
    logger.info(
        f"Cycle information (for {facility_name}) synchronized in {time_taken.total_seconds():,.2f} seconds"
    )


async def worker_synchronize_proposal_types_from_pass(
    facility_name: FacilityName = FacilityName.nsls2,
) -> None:
    start_time = datetime.datetime.now()

    try:
        pass_proposal_types: list[
            PassProposalType
        ] = await pass_service.get_proposal_types(facility_name)
    except pass_service.PassException as error:
        error_message = (
            f"Error retrieving proposal types from PASS for {facility_name} facility."
        )
        logger.exception(error_message)
        raise Exception(error_message) from error

    for pass_proposal_type in pass_proposal_types:
        facility = await facility_service.facility_by_pass_id(
            pass_proposal_type.User_Facility_ID
        )

        proposal_type = ProposalType(
            code=pass_proposal_type.Code,
            facility_id=facility.facility_id,
            pass_id=str(pass_proposal_type.ID),
            description=pass_proposal_type.Description,
            pass_description=pass_proposal_type.Description,
        )

        await ProposalType.find_one(
            ProposalType.pass_id == str(pass_proposal_type.ID)
        ).upsert(
            Set(
                {
                    ProposalType.code: pass_proposal_type.Code,
                    ProposalType.pass_description: pass_proposal_type.Description,
                    ProposalType.description: pass_proposal_type.Description,
                    ProposalType.facility_id: facility.facility_id,
                    ProposalType.last_updated: datetime.datetime.now(),
                }
            ),
            on_insert=proposal_type,
            response_type=UpdateResponse.UPDATE_RESULT,
        )

    time_taken = datetime.datetime.now() - start_time
    logger.info(
        f"Proposal type information (for {facility_name}) synchronized in {time_taken.total_seconds():,.2f} seconds"
    )


_SYNC_ATTEMPTS = 3


class ProposalChangedError(Exception):
    """A proposal's users kept changing while it was being synchronized."""


async def synchronize_proposal_from_pass(
    proposal_id: str, facility_name: FacilityName = FacilityName.nsls2
) -> None:
    """
    Synchronize a proposal from PASS into the local database.

    This function fetches proposal details, associated SAFs, beamlines, and users from PASS,
    and updates or inserts the corresponding Proposal document in the database.
    PASS decides who is on the proposal. For each of those people, a failed
    directory lookup keeps the username stored for the same BNL ID; a
    not-found result clears it only once the person has been missing long
    enough and on enough checks in a row (username_miss_service).
    Empty IDs and the TBD and IDK placeholders are not looked up or matched.
    Inside a sync job, usernames taken off the proposal count towards the job's
    removal limit; in enforce mode they may be held back (username_removal_service).

    :param proposal_id: The PASS proposal ID to synchronize.
    :type proposal_id: str
    :param facility_name: The facility name (FacilityName) to use for synchronization.
    :type facility_name: FacilityName
    :return: None
    """
    # The users are written only if nobody changed them since they were read, so a
    # concurrent sync of the same proposal cannot drop usernames uncounted.
    for _ in range(_SYNC_ATTEMPTS):
        if await _synchronize_proposal_once(proposal_id, facility_name):
            return
        logger.info(
            f"Proposal {proposal_id} changed during its sync; synchronizing it again."
        )
    raise ProposalChangedError(
        f"Proposal {proposal_id} kept changing during {_SYNC_ATTEMPTS} sync attempts."
    )


async def _synchronize_proposal_once(
    proposal_id: str, facility_name: FacilityName
) -> bool:
    """One sync of a proposal; False if its users changed before they were written."""

    beamline_list = []
    user_list = []
    saf_list = []

    stored_raw = await Proposal.get_pymongo_collection().find_one(
        {"proposal_id": str(proposal_id)}, {"users": 1}
    )
    stored_list = (
        [User(**u) for u in stored_raw.get("users") or []]
        if stored_raw is not None
        else None
    )
    stored_users = _stored_users_by_bnl_id(stored_list)

    try:
        pass_proposal: PassProposal = await pass_service.get_proposal(
            proposal_id, facility_name
        )
    except pass_service.PassException as error:
        error_message = f"Error retrieving proposal {proposal_id} from PASS"
        logger.exception(error_message)
        raise Exception(error_message) from error

    # Get the SAFs for this proposal
    pass_saf_list: list[PassSaf] = await pass_service.get_saf_from_proposal(
        proposal_id, facility_name
    )
    for saf in pass_saf_list:
        saf_beamline_list = []
        for resource in saf.Resources:
            beamline = await beamline_service.beamline_by_pass_id(str(resource.ID))
            if beamline:
                saf_beamline_list.append(beamline.name)

        saf_list.append(
            SafetyForm(
                saf_id=str(saf.SAF_ID),
                status=saf.Status,
                instruments=list(set(saf_beamline_list)),
            )
        )

    # Get the beamlines for this proposal and add them
    for resource in pass_proposal.Resources:
        beamline = await beamline_service.beamline_by_pass_id(str(resource.ID))
        if beamline:
            beamline_list.append(beamline.name)

    pi_found_in_experimenters = False

    # Get the users for this proposal
    for user in pass_proposal.Experimenters:
        user_is_pi = False

        if pass_proposal.PI is None:
            logger.warning(f"Proposal {proposal_id} does not have a PI.")
            continue
        else:
            if (
                is_lookup_id(pass_proposal.PI.BNL_ID)
                and is_lookup_id(user.BNL_ID)
                and pass_proposal.PI.BNL_ID.casefold() == user.BNL_ID.casefold()
            ):
                user_is_pi = True
                pi_found_in_experimenters = True

        stored_user = _stored_user(stored_users, user.BNL_ID)
        bnl_username = await _username_for_sync(user.BNL_ID, stored_user)

        userinfo = User(
            first_name=user.First_Name,
            last_name=user.Last_Name,
            email=user.Email,
            bnl_id=user.BNL_ID,
            username=bnl_username,
            is_pi=user_is_pi,
            orcid=user.ORCID_ID,
        )
        user_list.append(userinfo)

    # Let's add the PI explicitly anyway as PASS sometimes includes the PI in the
    # Experimenters list and sometimes not.
    if pass_proposal.PI and not pi_found_in_experimenters:
        stored_user = _stored_user(stored_users, pass_proposal.PI.BNL_ID)
        bnl_username = await _username_for_sync(pass_proposal.PI.BNL_ID, stored_user)
        pi_info = User(
            first_name=pass_proposal.PI.First_Name,
            last_name=pass_proposal.PI.Last_Name,
            email=pass_proposal.PI.Email,
            bnl_id=pass_proposal.PI.BNL_ID,
            username=bnl_username,
            is_pi=True,
        )
        user_list.append(pi_info)

    users_written = username_removal_service.users_to_write(stored_list, user_list)

    data_session = proposal_service.generate_data_session_for_proposal(proposal_id)

    proposal = Proposal(
        proposal_id=str(pass_proposal.Proposal_ID),
        title=pass_proposal.Title,
        data_session=data_session,
        pass_type_id=str(pass_proposal.Proposal_Type_ID),
        type=pass_proposal.Proposal_Type_Description,
        instruments=list(set(beamline_list)),
        safs=saf_list,
        users=users_written,
        last_updated=datetime.datetime.now(),
    )

    fields = {
        Proposal.title: pass_proposal.Title,
        Proposal.data_session: data_session,
        Proposal.pass_type_id: str(pass_proposal.Proposal_Type_ID),
        Proposal.type: pass_proposal.Proposal_Type_Description,
        Proposal.instruments: beamline_list,
        Proposal.safs: saf_list,
        Proposal.users: users_written,
        Proposal.last_updated: datetime.datetime.now(),
    }
    if stored_raw is None:
        # Insert only: if another sync created the proposal since it was read, change
        # nothing and sync again, so its users are compared like any stored ones.
        response = await Proposal.get_pymongo_collection().update_one(
            {"proposal_id": str(proposal_id)},
            {
                # Leave _id out (the encoder names it so), for MongoDB to assign.
                "$setOnInsert": Encoder(
                    exclude={"_id", "id", "revision_id"}, to_db=True
                ).encode(proposal)
            },
            upsert=True,
        )
        if response.upserted_id is None:
            return False
    else:
        response = await Proposal.find_one(
            {"_id": stored_raw["_id"], "users": stored_raw.get("users")}
        ).update(Set(fields), response_type=UpdateResponse.UPDATE_RESULT)
        if response.matched_count == 0:
            return False
    logger.debug(f"Response: {response}")
    username_removal_service.record(
        str(proposal_id), stored_list, user_list, users_written
    )
    return True


@contextlib.asynccontextmanager
async def _sync_job(
    allow_removals: bool = False,
) -> AsyncIterator[username_removal_service.JobRemovals]:
    """One sync job: each person looked up and decided once, and the limit on
    removals."""
    with user_lookup_service.lookup_cache(), username_miss_service.miss_tracking():
        async with username_removal_service.removal_limit(allow_removals) as job:
            yield job


async def update_proposals_with_cycle(
    cycle_name: str, facility_name: FacilityName = FacilityName.nsls2
) -> None:
    """
    Update the mapping between cycles and proposals for the specified cycle.

    :param cycle_name: The name of the cycle to process proposals for.
    :type cycle_name: str
    :param facility_name: The facility name (FacilityName) to use for synchronization.
    :type facility_name: FacilityName
    :return: None
    """

    proposal_list = await proposal_service.fetch_proposals_for_cycle(
        cycle_name, facility_name=facility_name
    )

    logger.info(
        f"Found {len(proposal_list)} proposals for {facility_name} cycle {cycle_name}."
    )

    for proposal_id in proposal_list:
        # Add the cycle to the Proposal object
        try:
            proposal = await proposal_service.proposal_by_id(proposal_id)
            if proposal is not None:
                # Only these two fields: saving the whole proposal could overwrite
                # the users written by a sync in the meantime, uncounted.
                await Proposal.get_pymongo_collection().update_one(
                    {"_id": proposal.id},
                    {
                        "$addToSet": {"cycles": cycle_name},
                        "$set": {"last_updated": datetime.datetime.now()},
                    },
                )
            else:
                logger.warning(f"Proposal with ID {proposal_id} not found.")
        except LookupError as error:
            logger.warning(error)


async def worker_synchronize_proposal_from_pass(
    proposal_id: str,
    facility: FacilityName = FacilityName.nsls2,
    allow_removals: bool = False,
) -> username_removal_service.RemovalSummary:
    start_time = datetime.datetime.now()

    async with _sync_job(allow_removals) as job:
        await synchronize_proposal_from_pass(proposal_id, facility)

    time_taken = datetime.datetime.now() - start_time
    logger.info(
        f"Proposal {proposal_id} synchronized in {time_taken.total_seconds():,.0f} seconds"
    )
    return job.summary()


async def worker_synchronize_proposals_for_cycle_from_pass(
    cycle: str,
    facility_name: FacilityName = FacilityName.nsls2,
    allow_removals: bool = False,
) -> username_removal_service.RemovalSummary:
    start_time = datetime.datetime.now()

    async with _sync_job(allow_removals) as job:
        cycle_year = await facility_service.cycle_year(
            cycle, facility_name=facility_name
        )

        proposals = await proposal_service.fetch_proposals_for_cycle(
            cycle, facility_name=facility_name
        )
        logger.info(
            f"Synchronizing {len(proposals)} proposals for facility {facility_name} in {cycle} cycle."
        )

        for proposal_id in proposals:
            logger.info(f"Synchronizing proposal {proposal_id}.")
            await synchronize_proposal_from_pass(proposal_id, facility_name)

        commissioning_proposals: list[
            PassProposal
        ] = await pass_service.get_commissioning_proposals_by_year(
            cycle_year, facility_name=facility_name
        )
        logger.info(
            f"Synchronizing {len(commissioning_proposals)} commissioning proposals for the year {cycle_year}."
        )
        for proposal in commissioning_proposals:
            logger.info(f"Synchronizing commissioning proposal {proposal.Proposal_ID}.")
            await synchronize_proposal_from_pass(
                str(proposal.Proposal_ID), facility_name
            )

        # Now update the cycle information for each proposal
        await update_proposals_with_cycle(cycle, facility_name=facility_name)

    time_taken = datetime.datetime.now() - start_time
    logger.info(
        f"Proposals for the {cycle} cycle synchronized in {time_taken.total_seconds():,.0f} seconds"
    )
    return job.summary()


async def worker_update_proposal_to_cycle_mapping(
    facility: FacilityName = FacilityName.nsls2,
    sync_source: JobSyncSource = JobSyncSource.PASS,
) -> None:
    start_time = datetime.datetime.now()

    cycles = await Cycle.find(Cycle.facility == facility).to_list()

    for individual_cycle in cycles:
        if sync_source == JobSyncSource.PASS:
            if individual_cycle:
                logger.info(
                    f"Updating proposals with information for cycle {individual_cycle.name} (from PASS)"
                )
                await update_proposals_with_cycle(individual_cycle.name)
            else:
                logger.warning(f"The cycle {individual_cycle} is not valid.")
                return

    time_taken = datetime.datetime.now() - start_time
    logger.info(
        f"Proposal/Cycle information (for {facility}) populated in {time_taken.total_seconds():,.2f} seconds"
    )
