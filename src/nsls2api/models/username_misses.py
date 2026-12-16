import datetime

import beanie
import pymongo

# A record not counted for this long is over: the next "not found" starts again.
EXPIRY = datetime.timedelta(days=90)


class UsernameMiss(beanie.Document):
    """A person whose stored username the directory no longer finds.

    One record per life number, kept until a lookup finds the person again. The
    username is cleared only once the person has been missing long enough and
    on enough checks in a row (nsls2api.services.username_miss_service).
    """

    # The life number, casefolded: IDs that differ only in case are one person.
    bnl_id: str
    # The lookup source whose answers are counted; another source starts again.
    source: str
    missing_since: datetime.datetime
    checks: int
    last_counted_at: datetime.datetime

    class Settings:
        name = "username_misses"
        indexes = [
            pymongo.IndexModel(
                keys=[("bnl_id", pymongo.ASCENDING)],
                name="bnl_id_unique",
                unique=True,
            ),
            # A person nobody has looked up for 90 days starts again from zero.
            pymongo.IndexModel(
                keys=[("last_counted_at", pymongo.ASCENDING)],
                name="last_counted_at_expiring",
                expireAfterSeconds=int(EXPIRY.total_seconds()),
            ),
        ]
