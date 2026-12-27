# Trakt To Pmdb Migration Utility

Migrate your Trakt data into The PublicMetaDb.

**[Open the migration website](https://trakt-migration.italianodoc.eu/)**

Web mode imports a Trakt export ZIP and pushes selected data to The PublicMetaDb.
The command line tool (`user.py`) does the same with the same ZIP. Neither needs a Trakt login.

This is a fork of [yodaluca23/Trakt-To-PMDB-Migration](https://github.com/yodaluca23/Trakt-To-PMDB-Migration).
It has its own version numbers, starting at 2.0.0.

## What it Migrates

- Watchlist
- Dropped shows. Trakt's export does not list them, so the website shows the series you have not finished
  and you select the ones you dropped
- Custom Trakt lists
- Movie and Show watch history
- Resume points (progress) for movies and shows

PMDB lists hold whole movies and shows. Single episodes, seasons and people in a Trakt list are
skipped, and the log says how many. A new watchlist is private. Custom lists are public only if
they are public on Trakt.

### Repeating an import

Importing the same export again is safe, and so is importing a newer one later. The tool first
reads what PMDB already has and then sends only what is missing. An import that stopped halfway
is completed by repeating the unfinished stages.

- Plays are compared by title, episode and time, to the second. Plays that occur several times in the
  export are kept as often as they occur.
- A Trakt list continues in the PMDB list with the same name if both share items, or if the PMDB list
  is empty. Other lists with that name are left alone. Items are only added, never removed.
- Duplicates created by versions before 2.0.0 are not removed.

### Limits and outages

PMDB allows 10 new lists per hour and counts them per IP address, so all visitors of a website share
that limit. When it is reached, the migration waits and continues by itself. It also waits out other
rate limits and short outages. If PMDB stays unreachable, the stage ends and can be repeated. A request
whose answer got lost is looked up in PMDB before it is sent again.

## Planned

Planned features and improvements:

- Only migrate select lists.
- A desktop GUI so migration can be run without using the terminal.
- ~~A website interface for account connection and migration management.~~
- Packaged desktop builds:
	- Windows `.exe`
	- macOS `.dmg`

## Requirements

- Python 3.10+
- Your Trakt export ZIP, from [Trakt Settings](https://app.trakt.tv/settings/data)
- A PMDB API key

## Local User Setup

1. Clone this repository.
2. Create and activate a virtual environment.
3. Install dependencies.
4. Create a `.env` file from `.env.example`.

For the CLI migration flow (`user.py`), install from `requirements_user.txt`.
For the web UI (`webserver.py`), install from `requirements.txt`.

Example:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements_user.txt
# or, for webserver usage:
# pip install -r requirements.txt
cp .env.example .env
```

Then edit `.env`:

```env
pmdb_api_key=Required
```

## Local User Migration

Run:

```bash
python user.py path/to/trakt-export.zip
```

Without a path, the script asks for it. You can then either:

- Migrate everything in one go, or
- Choose each area individually:
	- Watchlist
	- Show watch history
	- Movie watch history
	- Lists
	- Dropped shows (only if the export lists them; otherwise select them on the website)
	- Show resume points
	- Movie resume points

Only areas that the export contains are offered. Run the same command again to continue after an error.

Versions before 2.0.0 logged in to Trakt instead. Trakt's API now returns only the first 100 entries
to such a request, so larger libraries were silently cut short. If you used one of those versions,
delete `token.json`: it still contains a Trakt login.

## Webserver Usage

1. Install `requirements.txt` with Python 3.10 or later.
2. Set `domain` to the public HTTPS origin, or `http://127.0.0.1:8000` locally.
3. Run `python start.py` (`SERVER_PORT` is detected automatically, defaulting to 8000).
4. Open the site, connect your PMDB key, upload a Trakt export ZIP, select options,
   and start the migration. No Trakt OAuth or cookie encryption key is required.
5. Use Disconnect PMDB to invalidate your session. Sessions expire after one hour;
   a process restart also signs users out. A graceful shutdown waits for running
   jobs, except those waiting for a PMDB limit: they end and say how to continue.
   A forced restart or host termination can interrupt any job.
   Closing the browser or disconnecting PMDB does not stop a running migration
   while the server process remains alive.

### Behind a reverse proxy

Connection attempts are limited to 20 per minute for each visitor, and 200 for all visitors together.
For this the proxy must pass on the visitor's address, in nginx for example with:

```nginx
proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
```

Otherwise all visitors share one limit. The header is only believed when it comes from this machine
or a private network. Set `FORWARDED_ALLOW_IPS` if your proxy has another address.

### Exports and results

ZIP files may contain nested folders and split datasets. Resume points are read
directly from `watched-playback` without a Trakt login. Empty exported datasets
are valid; missing data for a selected stage is reported as a failure.

The interface reports completed, skipped and failed stages separately. Reaching
100% means processing has ended; success also requires every selected stage to
succeed. Partial failures preserve the export and preselect only failed or unrun
stages, which can then be repeated. The log names the items that failed by their
TMDB ID. API requests use a 5-second connection timeout and a 30-second read timeout.
Results remain available for 24 hours, or until the server restarts. If the server
no longer has a migration, the page says so and shows the form again. Each open tab
reads progress independently.

### Resume point outcomes

PMDB applies its own playback rules ([official API documentation](https://publicmetadb.com/api-docs)):

| Exported progress | PMDB outcome | Effect |
| --- | --- | --- |
| Below 2% | `ignored` | No resume point is saved. |
| 2% to below 80% | `saved` | The resume point is saved or updated. |
| 80% or more | `completed` | The resume point is cleared, including earlier episode resume points in the same show. |

The migration logs count these outcomes separately for each request. All three
are expected responses; actual errors, unknown outcomes and incomplete responses
still fail the stage. A successful stage therefore does not mean that every
resume point was saved. Playback percentages are preserved, never raised to bypass
PMDB's thresholds. Watch history is imported separately: a `completed` resume
response does not itself create a watched-history entry in this tool.
PMDB manages resume timestamps, so original pause dates cannot be backdated.
Repeating the same export will not change these threshold outcomes.

## Other scripts

- `main.py`: core API/migration implementation.
- `trakt_export.py`: reads the export ZIP for the command line tool.
- `debug.py`: deletes the whole watch history of a PublicMetaDb account.

Use `debug.py` carefully: it also deletes plays that did not come from Trakt, and this cannot be
undone. It shows how many plays there are and asks you to type `DELETE` first.

## Notes and current behavior

- Mapping from Trakt IDs to TMDB IDs is attempted when TMDB IDs are missing.
- Web migration progress and logs appear in the browser; console logging is configurable.

## Troubleshooting

- Web connection errors:
	- Check your PMDB key and reconnect after a server restart or session expiry.
	- If the sign-in box says that PMDB answered with status 403, PMDB or Cloudflare in front of it blocks
	  the server that runs the website. The key itself may be fine.
	- Open the exact public origin configured in `domain`; alternate hostnames fail the same-origin check.
- The CLI does not accept your key:
	- Check `pmdb_api_key` in `.env`.
- Items not migrating:
	- Confirm those items are in your export.
	- Check the log or the terminal output, which name each item that failed.
- Dependency import errors:
	- Re-activate your virtual environment.
	- Reinstall packages with the correct file:
		- `pip install -r requirements_user.txt` for CLI (`user.py`)
		- `pip install -r requirements.txt` for webserver (`webserver.py`)

## Security

Web credentials are retained encrypted in process memory and are never stored in cookies, files or
server environment variables. Cookies contain only opaque, one-hour session IDs.
Old encrypted credential cookies are rejected. Disconnecting invalidates the
session immediately; a running migration keeps its credential until completion.
Expired sessions are purged at least once per minute. State-changing requests
require a same-origin custom header, and credentials are omitted from responses
and redacted from job logs. Use one application worker because session and job
state live in process memory. Uploads are read only from a connected session, one
at a time per account and two at a time in total.

The CLI uses `.env` locally; never commit or share this file.
If a key was exposed on a previous deployment, revoke and replace it at its provider.
Retained credentials use authenticated encryption with a random key generated
for each process lifetime. Running-job registries and progress authorization use
owner digests. Linux startup disables core dumps and ordinary debugger attachment.
Plaintext is still required for outbound authentication and sensitive-log redaction.
This limits accidental disclosure of retained state; a fully compromised process
or privileged host can still recover credentials. Python does not guarantee
immediate zeroization of temporary plaintext copies.

### Browser privacy

Open progress streams recheck their session and close on logout or expiry.
The worker continues independently; reconnect with the same PMDB key to inspect it.
The browser sends only fields required by the selected stages. The export filename and Trakt profile stay local.
Exports expire 24 hours after import and logs expire independently 24 hours after their first entry (existing browser data gets
an initial 24-hour transition window). Cleanup runs on page load and every minute
while open; a closed browser cannot run cleanup. The manual delete button clears
exports and logs immediately but preserves the running-job reconnect link.
Downloaded logs and the original ZIP on disk are outside this cleanup.

### Automated security checks

GitHub Actions runs Python and browser regression tests, audits both dependency
files with pip-audit, and scans Git history with Gitleaks using redacted output.
It runs for main-branch pushes, pull requests and weekly. Dependabot proposes
weekly dependency and Action updates, but on a fork only after enabling it under
Settings > Advanced Security > Dependabot version updates. Actions are pinned to commit hashes and
workflow permissions are read-only. Check the workflow result before deployment;
a scan cannot prove that the application is free of vulnerabilities.

### Migration controls and resume review

Before submitting selected resume stages, review their titles, episode numbers,
percentages and pause dates. Items also present in watched history are flagged,
not automatically removed: a pause can represent a rewatch. Unchecked points
are excluded from this submission; the stored export is unchanged.

Disconnect PMDB invalidates the current session without cancelling a job.
Stop migration and disconnect removes the key from matching sessions and asks
that owner's worker to stop. The current session keeps identity-only access to
results until its original one-hour expiry. On every job end (success, failure,
cancellation or deadline), matching sessions lose their stored key as well.
A new migration requires reconnecting PMDB; reading retained results does not.

Workers check cancellation and a six-hour lifetime before outbound requests,
between stages and at processing checkpoints. This is cooperative: a request
already sent may complete, and the deadline is not a hard process kill. Existing
per-request timeouts still apply. Imported changes are not rolled back. Aborted
jobs are unsuccessful and preserve the local export, so they can be repeated.
The session status displays remaining time and whether only results access remains.
