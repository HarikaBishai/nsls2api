# NSLS-II Facility API

This is the repository for the NSLS-II Facility API codebase.

## Current Status

[![Integration Tests for Deployed API](https://github.com/NSLS2/nsls2api/actions/workflows/test-production-deployment.yml/badge.svg)](https://github.com/NSLS2/nsls2api/actions/workflows/test-production-deployment.yml)

[![Integration Tests for DEV API](https://github.com/NSLS2/nsls2api/actions/workflows/test-dev-deployment.yml/badge.svg)](https://github.com/NSLS2/nsls2api/actions/workflows/test-dev-deployment.yml)

[![Data Consistency Checks between DEV and PROD APIs](https://github.com/NSLS2/nsls2api/actions/workflows/data-consistency-workflow.yml/badge.svg)](https://github.com/NSLS2/nsls2api/actions/workflows/data-consistency-workflow.yml)


## Developer Notes

In order to develop locally you will need to have a local MongoDB running.  
This can be installed using your preferred method, a native install
or [running a container](https://hub.docker.com/_/mongo) work perfectly fine.

Once you have MongoDB up and running you then need to 'seed' the facility and beamline information that
does not get pulled from any other source.

The files for the collections can be found within the `/nsls2/software/dssi/nsls2core/nsls2core-development.tgz`

1. Copy and unpack the archive into a directory (e.g. `nsls2core-development`) to your development machine

2. Import facility information into the local mongodb```
   ```bash
   mongorestore --uri="mongodb://localhost:27017" --nsFrom=nsls2core-development.facilities --nsTo=nsls2core-development.facilities ./nsls2core-development/facilities.bson
   ```
3. Import beamline information into the local mongodb
   ```bash
   mongorestore --uri="mongodb://localhost:27017" --nsFrom=nsls2core-development.beamlines --nsTo=nsls2core-development.beamlines ./nsls2core-development/beamlines.bson
   ```

You will then need to create a `.env` file that contains the configuration (an example can also be found in the same
directory as the json files).

1. Copy `/nsls2/software/dssi/nsls2core/.env.development` to your local machine
2. Rename to `.env` and place in the `src/nsls2api` directory in your cloned repo (in the same folder as `main.py`)
3. Ensure that you have the `bnlroot.crt` file (which is deployed to all BNL managed machines) in the location specified
   within the `.env` file.

### Proposal Slack channel specification and registration

These admin-only endpoints let an external job create Slack channels while
nsls2api supplies the naming rules and stores the resulting IDs. Neither new
endpoint calls Slack. Send an admin API key as the raw `Authorization` header
value, without a `Bearer` prefix. Do not put the key in a URL or request body.

`GET /v1/proposal/{proposal_id}/slack-channels/spec` returns a list: the general
channel first, followed by the beamline channels. For example, one list entry
is:

```json
{
  "proposal_id": "314159",
  "channel_name": "pass-314159",
  "channel_id": null,
  "topic": "Discussion channel for proposal 314159 - PI: Unknown Unknown - Title: Test Proposal",
  "beamlines": ["ZZZ"],
  "beamline_members": {
    "ZZZ": {
      "slack_channel_managers": [],
      "slack_beamline_bot_user_id": null
    }
  },
  "user_emails": ["member@example.org"]
}
```

`channel_id` is the stored ID matching that exact channel name, or `null`.
Each channel's `beamline_members` map contains only its beamlines, with raw
stored manager and bot user IDs. Proposal e-mails are trimmed, deduplicated,
and omit blank values. Missing Slack metadata yields empty manager lists and
null bot IDs. The spec includes all proposal beamlines, regardless of
`slack_autocreate_channels`; filtering enabled beamlines and truncating long
topics are the client's responsibility. GET never updates the proposal.

`PUT /v1/proposal/{proposal_id}/slack-channels` accepts a bare list:

```json
[
  {"channel_name": "pass-314159", "channel_id": "C_EXAMPLE"}
]
```

It atomically merges by name and returns the complete stored channel list
with those two fields. Submitted names must be generated for this proposal;
omitted entries, including historic names, are preserved. Registering an
existing name replaces its ID; repeating a request does not duplicate entries.
Concurrent registrations for different names are preserved, while the last
database write wins for the same name. A nonempty registration updates
`last_updated` without changing unrelated proposal fields. An empty list is
a no-op, including its timestamp; it does not clear channels.

Missing/invalid/non-admin keys return 401; a missing proposal returns 404.
Malformed bodies, extra fields, duplicate or unknown names, non-string values,
and empty or whitespace-padded names/IDs return 422 without a write. Slack IDs
are recorded without live Slack validation.

The existing `GET /v1/proposal/{proposal_id}/slack-channels` still returns live
Slack details with `conversation_id`, `name`, and `is_private`. For private
channels registered by a different bot, that GET still requires the API's bot
to be a member. The old POST at the same path is deprecated, but remains
available with its existing admin guard and behavior. Existing beamline Slack
readers are unchanged.

### Logging to Loki

When started with `uvicorn_log_config.yml` (as the container is), application (`uvicorn.error`) logs can also be pushed to
[Grafana Loki](https://grafana.com/oss/loki/) with [`loki-logger-handler`](https://pypi.org/project/loki-logger-handler/).
Access logs are not currently pushed to Loki.
This is off unless both `LOKI_URL` and `LOKI_PUSH_SECRET` are set (in the environment or the `.env` file); leave them
unset for local development.

| Variable | Default | Description |
| --- | --- | --- |
| `LOKI_URL` | (empty) | Loki push URL |
| `LOKI_PUSH_SECRET` | (empty) | Value of the `loki-push-secret` header |
| `LOKI_ENVIRONMENT` | (empty) | `deployment_environment_name` label, e.g. `production` or `development` |
| `LOKI_HOST` | the fully qualified hostname | `host` label |

Streams also carry `service_name="nsls2api"`, which is set in the code. The level is a field in each JSON line, not a
label; Loki detects it, so query it with `{service_name="nsls2api"} | detected_level="error"`.

### Username lookups

During a proposal sync the API looks up each person's username by life number, from BNL People or from the
Graph lookup service (`nsls2api-graph-lookup/`, which runs on the API host and answers over a unix socket).
There is no automatic fallback between the two. A lookup that fails, from either source, keeps the stored
username; only a "not found" answer can clear it, and only after a grace period.

A stored username that the lookup no longer finds is kept, and the person's life number is recorded in the
`username_misses` collection with the time it was first missing and the number of checks in a row. The username is
cleared only once the person has been missing for at least `USERNAME_MISSING_MIN_DAYS` and on at least
`USERNAME_MISSING_MIN_CHECKS` checks. A check counts at most once per `USERNAME_MISSING_CHECK_INTERVAL_HOURS`, so a
full resync of every cycle is one check, not one per cycle. A lookup that finds the person deletes the record; a
failed lookup neither counts nor deletes it. A record counted from one source starts again when the other source
answers, so after a switch only the new source's answers count. A record not counted for 90 days expires. Each job
logs one INFO line with counts only: `Usernames not found for job: kept <n>, cleared <n> (people)`. A cleared
username is a removal with the cause `cleared`, under the removal limit below.

| Variable | Default | Description |
| --- | --- | --- |
| `USERNAME_MISSING_MIN_DAYS` | `7` | Days a person must have been missing before their stored username is cleared |
| `USERNAME_MISSING_MIN_CHECKS` | `3` | "Not found" checks in a row needed as well; `0` days and `1` check clear at once |
| `USERNAME_MISSING_CHECK_INTERVAL_HOURS` | `1` | Shortest time between two counted checks of the same person |

Within one sync job (one proposal, or one cycle with its commissioning proposals) each person is looked up once,
and the answer, a failed one too, is used for the rest of the job; the next job asks again. At the end of the job
one INFO line gives the counts, with no identifiers:
`Username lookups for job: asked <n> (found <n>, not_found <n>, failed <n>), reused <n>`.

| Variable | Default | Description |
| --- | --- | --- |
| `USER_LOOKUP_SOURCE` | `bnl_people` | `bnl_people` or `graph_lookup` |
| `USER_LOOKUP_COMPARE` | `false` | With BNL People in charge, also ask the Graph lookup service and count and log the outcome (no identifiers); its answer is not used |
| `USER_LOOKUP_COMPARE_TIMEOUT` | `10` | Seconds a comparison waits for the Graph side; running out is `graph_failed` with reason `compare_timeout` |
| `GRAPH_LOOKUP_SOCKET` | `/run/nsls2api-graph-lookup/lookup.sock` | Socket of the Graph lookup service |
| `GRAPH_LOOKUP_TIMEOUT` | `60` | Seconds for one whole lookup, including the wait for a free slot; a timeout is a failed lookup |
| `GRAPH_LOOKUP_MAX_CONCURRENCY` | `8` | Lookups sent to the service at once, per process |

With the comparison on, each person's lookup in a sync job asks both sources at once and waits for both, so it takes
as long as the slower of BNL People and the Graph side, which `USER_LOOKUP_COMPARE_TIMEOUT` caps. If the lookup
service is slow or hangs, every person's lookup in the job takes up to that long; BNL People's answer is still the
one used.

The outcomes are `same`, `same_except_case` (the usernames differ only in case; the sync stores the username as
given, so a switch of source would still change the stored one), `different`, `graph_only`, `people_only`,
`neither`, `graph_failed`, `people_failed` and `both_failed`.

Each comparison writes one INFO log line, whatever the outcome, with no identifiers:
`User lookup comparison: outcome=<outcome> graph_account=<enabled|disabled|unknown|none>`, followed by
` graph_reason=<reason>` when the Graph lookup failed (the service's reason, such as `ambiguous`, or the client's,
such as `ConnectError`, `compare_timeout` or `malformed_id`). Only the reasons the service documents are passed on; any other value
is reported as `unrecognized_reason`, so nothing from a response reaches the log. **Count these lines to get the
comparison results for lookups.** For example, in Loki:

```logql
sum by (outcome, graph_account) (count_over_time({service_name="nsls2api"} |= "User lookup comparison"
  | regexp "outcome=(?P<outcome>\\w+) graph_account=(?P<graph_account>\\w+)" [24h]))
```

The Prometheus counter `nsls2api_user_lookup_comparisons_total` (same labels) is not a full count: the container
runs several uvicorn workers without Prometheus multiprocess mode, so a `/metrics` scrape sees one worker's counter,
which also starts again at zero when that worker restarts. Use it for trends only.

The log lines count **people per sync job, not distinct people**: a person is counted once in each job, so again at
every sync and in every cycle they have proposals in. That suits questions such as how often a Graph lookup fails. To
count **distinct people**, for example how many would get a different username, use the script below. A sync of a
whole cycle writes a line for each person in it, so check the expected volume before turning comparison on where syncs
are frequent or large.

To compare the two sources for stored proposals without waiting for syncs, run
`python scripts/compare_user_lookups.py --cycle <name>` (or `--recent N`, `--proposal ID`) where the API runs. It
asks both sources once for each person (IDs that differ only in case are one person), prints the counts, and writes
and logs nothing else. Each comparison also asks BNL People, so use `--concurrency 4` or less when replaying more
than one cycle.

### Username removal limit

A removal is a username stored on a proposal that a sync would no longer write there. Its cause is `cleared` (the
lookup no longer finds it), `left_proposal` (PASS no longer lists the person) or `changed` (the person's username is
now a different one); a username that changes only in case is not a removal. Each sync job (one proposal, or one
cycle with its commissioning proposals) counts its removals, once per proposal and username.

| Variable | Default | Description |
| --- | --- | --- |
| `USERNAME_REMOVAL_LIMIT` | `50` | Removals a sync job may make before it warns (`log`) or holds them back (`enforce`) |
| `USERNAME_REMOVAL_LIMIT_MODE` | `log` | `log`: write every removal, warn above the limit. `enforce`: hold them back above the limit |

In `enforce` mode a job writes everything else at once and leaves the removed usernames in place. When it ends, it
writes the removals if there are no more than the limit; a proposal that changed in the meantime is skipped, and the
next sync finds its removals again. With more than the limit, the job holds them all back and sets `removals_held` on
its job record, next to `removals_due`, `removal_causes` and `removal_proposals` (proposal ID and count). If the job
fails before it ends, no removal is written, and a job over the limit logs no warning, as there is nothing to
release. Writing the removals at the end does not fail the job: a proposal that changed in the meantime, or whose
read or write fails, is skipped and logged, and the next sync finds its removals again. A failed job still records the
removals it counted. If a finished sync's counts cannot be written to its job record, the job still succeeds and logs
an ERROR instead of the "holds" WARNING, as it cannot be released; the usernames stay in place and the next sync holds
them again.

Holding back a `changed` removal keeps the old username in place of the new one, so the new username is written only
once the removals are released (or a later job is within the limit). That keeps the person's access as it was, but
means a genuine username change waits for the release.

A job that holds removals logs its ID and how to release them, as a WARNING:
`Job <id> holds <n> username removals; an admin releases them with POST /v1/jobs/<id>/release-removals`.

An admin releases held removals with `POST /v1/jobs/{job_id}/release-removals`, once the job has finished. This queues
the same sync again with removals allowed, so it writes what is true when it runs; the held job records who released
it, when, and the new job's ID. That ID is reserved before the job is queued: if queueing fails, the next release of
the same job queues it with that ID, so a job is never released twice. The record keeps the admin who released it; the
log line `Removals held by job <id> released by <admin>; queued job <id>` names them too, adding
`, completed by <admin>` when a later attempt queued the job. Job records expire after 7 days; after that
the next scheduled sync holds the removals again.

Before releasing, check the causes. Many `cleared` usually means a lookup is wrongly answering "not found": fix that
first, because the release writes every removal it finds then, those included. `left_proposal` and `changed` are
ordinary changes in PASS and the directory.

Every job logs one INFO line, with counts only: `Username removals for job: due <n> on <n> proposals (cleared <n>,
left_proposal <n>, changed <n>), limit <n>, mode <log|enforce>, <outcome>`, where the outcome is `written`, `held`,
`allowed` (a release) or `failed`. Above the limit (except in a release) it also logs a WARNING with the same counts
that starts with `Username removals over limit for job`; alert on that text. For the removals per job by cause, which
separate ordinary PASS changes from usernames a lookup no longer finds:

```logql
{service_name="nsls2api"} |= "Username removals for job: due"
  | regexp "due (?P<due>\\d+) on (?P<proposals>\\d+) proposals \\(cleared (?P<cleared>\\d+), left_proposal (?P<left_proposal>\\d+), changed (?P<changed>\\d+)\\)"
```

### Code Style

This project uses `ruff` to format the code - in order to run the formatter simply type:
```bash
   uvx ruff format
```
### Code Linting

This project uses `ruff` to check the code - in order to run the linter simply type:
```bash
   uvx ruff check
```


### Updating Dependencies

The project uses `uv pip compile` to manage the `requirements.txt` and `requirements-dev.txt` files.

In order to upgrade the packages versions you will need to simply run

```
uv pip compile requirements-dev.in --upgrade -o requirements-dev.txt --exclude-newer "1 week"
uv pip compile requirements.in --upgrade -o requirements.txt --exclude-newer "1 week"
```

Then in order to actually upgrade the packages 
```
uv pip install -r requirements-dev.txt
uv pip install -r requirements.txt
```
Of course, you can drop the `uv` from these last commands if you want to wait longer. 
