import datetime
import functools
import math
import os
import queue
import re
import sys
import time
from collections import Counter, namedtuple
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from http.cookiejar import DefaultCookiePolicy

import requests
from dotenv import load_dotenv

from credentials import ProtectedHeaders
from job_control import LONG_WAIT_SECONDS, checkpoint, pause, seconds_left

# Load environment variables from .env file
load_dotenv()

# A list name with characters the console cannot show must not end a migration.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")

pmdb_api_url = "https://publicmetadb.com/api"
version = "2.1.0"
userAgent = f"TraktMigration/{version}"

REQUEST_TIMEOUT = (5, 30)
PAGE_SIZE = 500  # The most rows PMDB returns per page, and items it accepts in one list update.
# Seconds to wait after each request in a row that PMDB leaves unanswered. After the last one, the stage stops.
OUTAGE_DELAYS = (2, 4, 8, 16, 30)
# Sent by a proxy when PMDB itself did not answer.
GATEWAY_STATUSES = {502, 503, 504, 520, 521, 522, 523, 524}
MAX_ATTEMPTS = 3
MAX_RATE_LIMIT_WAITS = 20
MAX_RATE_LIMIT_SECONDS = 2 * 60 * 60
# A rate limit may not use up the whole job: the stages after it need some time too.
TIME_RESERVE_SECONDS = 30 * 60
# A request that timed out here may still be running in PMDB; look at the result only after this long.
SETTLE_SECONDS = 5
REPEAT_HINT = "Repeat this stage to continue: items already in PMDB are skipped."


class BoundedSession(requests.Session):
    """Bound every API operation. What may be sent again is decided in call_pmdb, never here."""

    def __init__(self):
        super().__init__()
        # Every job shares this session: a cookie set for one PMDB account must not reach another.
        self.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))

    def request(self, method, url, **kwargs):
        checkpoint()
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = REQUEST_TIMEOUT
        return super().request(method, url, **kwargs)


session = BoundedSession()
session.headers.update({
    "Content-Type": "application/json",
    "User-Agent": userAgent
})

@dataclass
class SyncContext:
    pmdb_headers: dict
    trakt_data: dict
    trakt_profile: dict
    event_queue: queue.Queue | None = None
    tmdb_ids: dict = field(default_factory=dict)  # Trakt IDs already looked up in PMDB.
    unanswered: int = 0  # Requests in a row that PMDB left unanswered.
    totals: Counter = field(default_factory=Counter)  # Items the current stage added, found in PMDB or could not import.

    @property
    def username(self) -> str:
        return (self.trakt_profile or {}).get("username", "")
    
def log(message: str, ctx: SyncContext = None, level: str = "info", kind: str = "log", **details) -> None:
    checkpoint()
    event_queue = ctx.event_queue if ctx else None
    username = ctx.username if ctx and ctx.username else "SYSTEM"
    sensitive_values = [os.getenv(name) for name in ("pmdb_api_key", "trakt_client", "trakt_secret", "cookie_encryption_key")]
    if ctx and ctx.pmdb_headers and ctx.pmdb_headers.get("Authorization"):
        sensitive_values.append(ctx.pmdb_headers["Authorization"].split(" ")[-1])
    for secret in sensitive_values:
        if secret:
            message = str(message).replace(secret, "[REDACTED]")
            username = str(username).replace(secret, "[REDACTED]")

    def print_to_console():
        # Without flush, a hosting panel that reads the output through a pipe shows nothing for a long time.
        print(f"{username}: [{level.upper()}] {message}", flush=True)

    if event_queue and level.lower() != "verbose":
        try:
            event_queue.put_nowait({"type": kind, "message": message, "level": level, **details})
        except queue.Full:
            pass

    if os.getenv("log_to_console", "false").lower() == "true" and level.lower() != "verbose":
        print_to_console()
    elif os.getenv("log_to_console", "false").lower() == "verbose":
        print_to_console()
    elif (os.getenv("domain", "").replace(" ", "") == "" or os.getenv("domain", "").lower() == "required_if_using_as_a_webserver_with_webserver.py"):
        print_to_console()


def report_item_progress(ctx: SyncContext, completed: int, total: int, message: str, force: bool = False) -> None:
    """Publish at most about 100 safe updates per loop, without per-item payloads."""
    checkpoint()
    if not ctx.event_queue or total <= 0:
        return
    stride = max(1, math.ceil(total / 100))
    if not force and completed not in {0, 1, total} and completed % stride:
        return
    event = {"type": "item_progress", "completed": completed, "total": total, "message": message}
    if getattr(ctx, "migration_step", None) is not None:
        event["step"] = ctx.migration_step
    if getattr(ctx, "migration_stage", None) is not None:
        event["stage"] = ctx.migration_stage
    try:
        ctx.event_queue.put_nowait(event)
    except queue.Full:
        pass


class Progress:
    """Count finished items across a whole stage, so the progress bar never moves backwards."""

    def __init__(self, ctx: SyncContext, total: int, message: str):
        self.ctx, self.total, self.message, self.done = ctx, total, message, 0
        report_item_progress(ctx, 0, total, message)

    def advance(self, count: int = 1) -> None:
        if count:
            self.done += count
            report_item_progress(self.ctx, self.done, self.total, self.message, force=count > 1)


class StageStopped(Exception):
    """Ends one stage early. The message is shown to the user, so it must not contain request data."""


def stage(run):
    """Let PMDB cut one stage short without ending the stages after it."""
    @functools.wraps(run)
    def wrapper(ctx: SyncContext, *args) -> bool:
        try:
            return run(ctx, *args)
        except StageStopped as stopped:
            log(f"{stopped} {REPEAT_HINT}", level="error", ctx=ctx)
            return False
    return wrapper


def body_of(response) -> dict:
    """The JSON object in a response, or an empty one when PMDB sent anything else."""
    try:
        data = response.json() if response is not None else None
    except ValueError:
        data = None
    return data if isinstance(data, dict) else {}


def accepted(response) -> bool:
    return response is not None and 200 <= response.status_code < 300 and bool(body_of(response).get("success"))


def is_unclear(response) -> bool:
    """True when the request may or may not have been applied."""
    return response is None or response.status_code >= 500


def outcome(response) -> str:
    return "no answer" if response is None else f"status {response.status_code}"


def retry_after_seconds(response) -> int | None:
    """How long PMDB asks to wait. The header holds either seconds or a date."""
    value = response.headers.get("Retry-After")
    try:
        return max(1, math.ceil(float(value)))
    except (TypeError, ValueError, OverflowError):
        pass
    try:
        until = parsedate_to_datetime(value)
        return max(1, math.ceil((until - datetime.datetime.now(datetime.timezone.utc)).total_seconds()))
    except (TypeError, ValueError):
        return None


def wait_for_rate_limit(ctx: SyncContext, response, times: int, limited: str) -> None:
    seconds = retry_after_seconds(response) or min(600, 5 * 2 ** (times - 1))
    uses_up_job = seconds > LONG_WAIT_SECONDS and seconds > seconds_left() - TIME_RESERVE_SECONDS
    if times > MAX_RATE_LIMIT_WAITS or seconds > MAX_RATE_LIMIT_SECONDS or uses_up_job:
        raise StageStopped(f"PMDB's limit on {limited} lasts too long to finish this stage now.")
    if seconds >= 30:
        log(f"PMDB is limiting {limited}. Continuing automatically in about {math.ceil(seconds / 60)} minute(s).",
            level="warning", ctx=ctx, kind="waiting", until=int(time.time() + seconds))
    pause(seconds)


def call_pmdb(ctx: SyncContext, method: str, path: str, *, repeatable: bool = True, limited: str = "requests", **kwargs):
    """Send one request to PMDB, waiting out rate limits and short outages.

    Set repeatable=False when sending the request twice would store something twice. Such a request is
    never resent after an unclear answer (see is_unclear): the caller must look at PMDB first.
    Returns None when PMDB did not answer.
    """
    attempts = times_limited = 0
    while True:
        try:
            response = getattr(session, method)(f"{pmdb_api_url}/external{path}", headers=ctx.pmdb_headers, **kwargs)
        except requests.RequestException:
            response = None
        if response is not None and response.status_code == 429:
            # PMDB refused the request without applying it, so sending it again is always safe.
            times_limited += 1
            wait_for_rate_limit(ctx, response, times_limited, limited)
            continue
        if response is None or response.status_code in GATEWAY_STATUSES:
            ctx.unanswered += 1
            if ctx.unanswered > len(OUTAGE_DELAYS):
                raise StageStopped("PMDB stopped responding.")
            pause(OUTAGE_DELAYS[ctx.unanswered - 1])
        else:
            ctx.unanswered = 0
            if response.status_code == 401:
                raise StageStopped("PMDB no longer accepts this API key. Reconnect with a valid one.")
            if response.status_code < 500:
                return response
            pause(1)
        attempts += 1
        if not repeatable or attempts >= MAX_ATTEMPTS:
            return response


def read_pmdb_pages(ctx: SyncContext, path: str):
    """Yield every row of a PMDB collection."""
    page = 1
    while True:
        response = call_pmdb(ctx, "get", path, params={"page": page, "perPage": PAGE_SIZE})
        data = body_of(response)
        if response is None or response.status_code != 200 or not isinstance(data.get("items"), list):
            raise StageStopped(f"Could not check what PMDB already has ({outcome(response)}). "
                               "Nothing more was sent, because importing blindly could create duplicates.")
        yield from data["items"]
        total_pages = data.get("totalPages")
        if not isinstance(total_pages, int) or page >= total_pages:
            return
        page += 1


def as_id(value):
    """TMDB IDs are compared between Trakt and PMDB, so give them one type."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def label(media_type: str, tmdb_id, season=None, episode=None) -> str:
    """Name a title by its TMDB ID, because the website never sends names to the server."""
    text = f"{'movie' if media_type == 'movie' else 'show'} TMDB {tmdb_id}"
    return text if season is None else f"{text} S{season}E{episode}"


def resolve_tmdb_id(ctx: SyncContext, media: dict, media_type: str):
    ids = media.get("ids") or {}
    if ids.get("tmdb"):
        return as_id(ids["tmdb"])
    if not ids.get("trakt"):
        log("An item without TMDB or Trakt ID was not imported.", ctx=ctx, level="error")
        return None
    key = (media_type, ids["trakt"])
    if key in ctx.tmdb_ids:
        return ctx.tmdb_ids[key]
    response = call_pmdb(ctx, "get", "/mappings/lookup",
                         params={"id_type": "trakt", "id_value": ids["trakt"], "media_type": media_type})
    found = next((as_id(result["tmdb_id"]) for result in body_of(response).get("results") or []
                  if isinstance(result, dict) and result.get("tmdb_id")), None)
    if not is_unclear(response):
        # Remember misses too: a show may have hundreds of episodes.
        ctx.tmdb_ids[key] = found
    if found is None:
        log(f"PMDB has no TMDB ID for {'movie' if media_type == 'movie' else 'show'} Trakt {ids['trakt']} "
            f"({outcome(response)}), so it was not imported.", ctx=ctx, level="error")
    return found

def build_sync_context(pmdb_api_key: str, event_queue: queue.Queue = None, trakt_data: dict = None) -> SyncContext:
    return SyncContext(
        pmdb_headers=ProtectedHeaders(pmdb_api_key),
        event_queue=event_queue,
        trakt_data=trakt_data,
        trakt_profile=trakt_data.get("user-profile") if trakt_data else None,
    )

class PmdbUnavailable(Exception):
    """PMDB did not say whether it accepts a key. The message is shown to the user, so it must not contain the key."""


def check_pmdb_token(token: str) -> bool:
    """Return whether PMDB accepts the key, or raise PmdbUnavailable when PMDB does not say."""
    url = pmdb_api_url + "/external/ratings"
    querystring = {"tmdb_id":"550","media_type":"movie"}
    headers = {"Authorization": "Bearer " + token, "User-Agent": userAgent}

    try:
        response = requests.request("GET", url, headers=headers, params=querystring, timeout=20, allow_redirects=False)
    except requests.RequestException as error:
        # requests reports most problems as ConnectionError and keeps the cause inside, for example NameResolutionError.
        cause = getattr(error.args[0], "reason", None) if error.args else None
        problem = f"PMDB did not answer ({type(cause or error).__name__})"
    else:
        if 200 <= response.status_code < 300:
            return True
        if response.status_code == 401:
            log("PMDB does not accept the API key.", level="error")
            return False
        problem = f"PMDB answered with status {response.status_code}"
    log(f"{problem}, so the API key could not be checked.", level="error")
    raise PmdbUnavailable(problem)


EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)


def parse_date(value) -> datetime.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        # Older Python versions accept only some lengths of fractional seconds, which nothing here needs.
        parsed = datetime.datetime.fromisoformat(re.sub(r"\.\d+", "", value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


def parse_listed_at(value: str) -> datetime.datetime:
    return parse_date(value) or EPOCH


def exported(ctx: SyncContext, dataset: str, name: str) -> list | None:
    """Return a dataset of the export. A missing one is an error; an empty one is not."""
    rows = (ctx.trakt_data or {}).get(dataset)
    if isinstance(rows, list):
        return rows
    log(f"{name} data is missing from the export.", level="error", ctx=ctx)
    return None


# What PMDB lists can hold, by Trakt type. Single episodes, seasons and people have no equivalent.
LISTABLE = {"movie": "movie", "show": "tv"}


def identify_list_items(ctx: SyncContext, rows: list, place: str) -> tuple[list, int]:
    """Return the (media_type, tmdb_id) pairs in the order they were added, and how many rows had no usable ID."""
    items, unusable, unsupported = {}, 0, Counter()
    for row in sorted(rows, key=lambda row: parse_listed_at(row.get("listed_at"))):
        kind = row.get("type")
        if kind not in LISTABLE:
            unsupported[str(kind)] += 1
            continue
        tmdb_id = resolve_tmdb_id(ctx, row.get(kind) or {}, LISTABLE[kind])
        if tmdb_id is None:
            unusable += 1
        else:
            items[LISTABLE[kind], tmdb_id] = True
    if unsupported:
        kinds = ", ".join(f"{kind}: {count}" for kind, count in unsupported.items())
        log(f"{place}: skipped {sum(unsupported.values())} item(s) that are not whole movies or shows ({kinds}). "
            "PMDB lists cannot hold them.", level="warning", ctx=ctx)
    return list(items), unusable


def read_list_items(ctx: SyncContext, list_id: str) -> set:
    return {(row.get("media_type"), as_id(row.get("tmdb_id"))) for row in read_pmdb_pages(ctx, f"/lists/{list_id}/items")}


def add_to_pmdb_list(ctx: SyncContext, list_id: str, media_type: str, tmdb_id, place: str) -> bool:
    # PMDB leaves an item alone when the list already has it, so this can be repeated.
    response = call_pmdb(ctx, "post", f"/lists/{list_id}/items",
                         json={"listId": list_id, "media_type": media_type, "tmdb_id": tmdb_id})
    if accepted(response):
        return True
    log(f"{place}: could not add {label(media_type, tmdb_id)} ({outcome(response)}).", level="error", ctx=ctx)
    return False


def get_pmdb_watchlist_id(ctx: SyncContext) -> str | None:
    for row in read_pmdb_pages(ctx, "/lists"):
        if row.get("type") == "watchlist":
            return row.get("id")
    # PMDB keeps one watchlist per account and returns it if it exists after all, so this can be repeated.
    response = call_pmdb(ctx, "post", "/lists", limited="new lists",
                         json={"name": "Watchlist", "is_public": False, "type": "watchlist"})
    watchlist_id = (body_of(response).get("item") or {}).get("id")
    if watchlist_id:
        log("Created a private PMDB watchlist.", ctx=ctx)
        return watchlist_id
    log(f"Could not create the PMDB watchlist ({outcome(response)}).", level="error", ctx=ctx)
    return None


@stage
def sync_watchlist(ctx: SyncContext) -> bool:
    log("Syncing watchlist...", ctx=ctx)
    rows = exported(ctx, "lists-watchlist", "Watchlist")
    if rows is None:
        return False
    items, unusable = identify_list_items(ctx, rows, "Watchlist")
    if not items:
        log("No watchlist items to import.", ctx=ctx)
        return not unusable
    watchlist_id = get_pmdb_watchlist_id(ctx)
    if not watchlist_id:
        return False
    present = read_list_items(ctx, watchlist_id)
    missing = [item for item in items if item not in present]
    progress = Progress(ctx, len(items), "Importing watchlist items")
    progress.advance(len(items) - len(missing))
    failed = 0
    for media_type, tmdb_id in missing:
        failed += not add_to_pmdb_list(ctx, watchlist_id, media_type, tmdb_id, "Watchlist")
        progress.advance()
    return report_totals(ctx, "Watchlist", len(missing) - failed, len(items) - len(missing), failed + unusable)


def report_totals(ctx: SyncContext, place: str, added: int, present: int, failed: int) -> bool:
    ctx.totals.update(added=added, present=present, failed=failed)
    log(f"{place}: {added} added, {present} already in PMDB, {failed} not imported.",
        level="error" if failed else "info", ctx=ctx)
    return not failed


def same_name(row: dict, name) -> bool:
    return " ".join(str(row.get("name") or "").split()) == " ".join(str(name or "").split())


def find_earlier_import(ctx: SyncContext, name: str, items: list, pmdb_lists: list) -> tuple[dict | None, set]:
    """Find the PMDB list that an earlier import made for this Trakt list, with its items.

    Such a list has the same name and shares items, or is still empty. Any other list with that name
    belongs to the user and is left alone. Of several candidates, take the closest match.
    """
    best, best_items, best_match = None, set(), None
    for row in pmdb_lists:
        if row.get("type") == "watchlist" or not same_name(row, name):
            continue
        present = read_list_items(ctx, row["id"])
        shared = len(present.intersection(items))
        match = (shared, -len(present))  # Most items in common, then fewest others.
        if (shared or not present) and (best is None or match > best_match):
            best, best_items, best_match = row, present, match
    return best, best_items


def create_pmdb_list(ctx: SyncContext, trakt_list: dict, known_ids: set) -> str | None:
    name = trakt_list.get("name")
    for _ in range(MAX_ATTEMPTS):
        response = call_pmdb(ctx, "post", "/lists", repeatable=False, limited="new lists", json={
            "name": name,
            "description": trakt_list.get("description"),
            "is_public": trakt_list.get("privacy") == "public",
            "type": "custom",
        })
        if not is_unclear(response):
            list_id = (body_of(response).get("item") or {}).get("id")
            if list_id:
                return list_id
            break
        # The list may exist despite the missing answer. Creating it again would leave a copy.
        for row in read_pmdb_pages(ctx, "/lists"):
            if row.get("id") not in known_ids and row.get("type") != "watchlist" and same_name(row, name):
                return row["id"]
    log(f"Could not create list '{name}' in PMDB ({outcome(response)}).", level="error", ctx=ctx)
    return None


def fill_custom_list(ctx: SyncContext, list_id: str, items: list, present: set, place: str, progress: Progress) -> int:
    """Add the items the list lacks and return how many PMDB did not take."""
    missing = [item for item in items if item not in present]
    progress.advance(len(items) - len(missing))
    if missing and not present:
        # An empty list can be filled in one request. PMDB removes whatever is not in that request,
        # so never do this with a list that has items.
        batch = missing[:PAGE_SIZE]
        response = call_pmdb(ctx, "put", f"/lists/{list_id}/items", json={
            "items": [{"tmdb_id": tmdb_id, "media_type": media_type} for media_type, tmdb_id in batch]})
        if accepted(response) and body_of(response).get("total") == len(batch):
            stored = set(batch)
        else:
            # Do not let one refused item block the others: keep what was stored and add the rest one by one.
            stored = read_list_items(ctx, list_id)
        left = [item for item in missing if item not in stored]
        progress.advance(len(missing) - len(left))
        missing = left
    failed = 0
    for media_type, tmdb_id in missing:
        failed += not add_to_pmdb_list(ctx, list_id, media_type, tmdb_id, place)
        progress.advance()
    return failed


@stage
def sync_lists(ctx: SyncContext) -> bool:
    log("Syncing custom lists...", ctx=ctx)
    trakt_lists = exported(ctx, "lists-lists", "Custom list")
    if trakt_lists is None:
        return False
    success = True
    wanted = []
    for trakt_list in trakt_lists:
        place = f"List '{trakt_list.get('name')}'"
        if not isinstance(trakt_list.get("items"), list):
            log(f"{place} was not imported: its items are missing from the export.", level="error", ctx=ctx)
            success = False
            continue
        items, unusable = identify_list_items(ctx, trakt_list["items"], place)
        if items or not trakt_list["items"]:
            wanted.append((trakt_list, place, items, unusable))
        else:
            log(f"{place} was not created: it holds nothing that can be imported.", level="warning", ctx=ctx)
            success = success and not unusable
    if not wanted:
        log("No custom lists to import.", ctx=ctx)
        return success
    pmdb_lists = list(read_pmdb_pages(ctx, "/lists"))
    known_ids = {row.get("id") for row in pmdb_lists}
    progress = Progress(ctx, sum(len(items) for _, _, items, _ in wanted), "Importing custom list items")
    for trakt_list, place, items, unusable in wanted:
        earlier, present = find_earlier_import(ctx, trakt_list.get("name"), items, pmdb_lists)
        if earlier:
            pmdb_lists.remove(earlier)  # Two Trakt lists may share a name; each needs its own PMDB list.
            list_id = earlier["id"]
        else:
            list_id = create_pmdb_list(ctx, trakt_list, known_ids)
            if not list_id:
                success = False
                progress.advance(len(items))
                continue
            known_ids.add(list_id)
        failed = fill_custom_list(ctx, list_id, items, present, place, progress)
        already = len(present.intersection(items))
        success &= report_totals(ctx, place, len(items) - already - failed, already, failed + unusable)
    return success


# One entry of the watch history. watched_at is None when the date is unknown.
Play = namedtuple("Play", "media_type tmdb_id season episode watched_at")


def play_key(play: Play) -> tuple:
    """What makes two plays the same: the title, the episode and the second. PMDB may format dates differently."""
    is_movie = play.media_type == "movie"
    date = parse_date(play.watched_at)
    return (play.media_type, as_id(play.tmdb_id), None if is_movie else play.season, None if is_movie else play.episode,
            (int(date.timestamp()) if date else play.watched_at) or None)


def identify_play(ctx: SyncContext, item: dict) -> Play | None:
    is_movie = item.get("type") == "movie"
    media_type = "movie" if is_movie else "tv"
    tmdb_id = resolve_tmdb_id(ctx, item.get("movie") or item.get("show") or {}, media_type)
    if tmdb_id is None:
        return None
    episode = {} if is_movie else item.get("episode") or {}
    season, number = episode.get("season"), episode.get("number")
    if not is_movie and (season is None or number is None):
        log(f"A play of {label(media_type, tmdb_id)} without season or episode number was not imported.", level="error", ctx=ctx)
        return None
    watched_at = item.get("watched_at") or None
    if parse_date(watched_at) == EPOCH:
        watched_at = None  # Trakt exports an unknown date as 1970-01-01.
    return Play(media_type, tmdb_id, season, number, watched_at)


def missing_plays(ctx: SyncContext, plays: list[Play]) -> list[Play]:
    """Return the plays PMDB does not have yet. A title watched twice needs two entries, so count them."""
    wanted = {play_key(play) for play in plays}
    stored = Counter()
    for row in read_pmdb_pages(ctx, "/watched"):
        key = play_key(Play(*(row.get(name) for name in Play._fields)))
        if key in wanted:
            stored[key] += 1
    missing = []
    for play in plays:
        key = play_key(play)
        if stored[key]:
            stored[key] -= 1
        else:
            missing.append(play)
    return missing


def submit_play(ctx: SyncContext, play: Play) -> bool | None:
    """Return True when stored, False when refused, and None when only PMDB's history can tell."""
    body = {"media_type": play.media_type, "tmdb_id": play.tmdb_id, "watched_at": play.watched_at}
    if play.season is not None and play.episode is not None:
        body["season"] = play.season
        body["episode"] = play.episode
    # PMDB stores a new play for every request, even for the same title and date.
    response = call_pmdb(ctx, "post", "/watched", repeatable=False, json=body)
    if is_unclear(response):
        return None
    if accepted(response):
        return True
    log(f"PMDB refused a play of {label(*play[:4])} ({outcome(response)}).", level="error", ctx=ctx)
    return False


def submit_exported_history_to_pmdb(ctx: SyncContext, media_type: str, history: list, place: str = "Watch history") -> bool:
    if media_type not in {"movie", "episode"}:
        log("Invalid media type for history export.", level="error", ctx=ctx)
        return False
    rows = [item for item in history if item.get("type") == media_type]
    plays = [play for play in (identify_play(ctx, item) for item in rows) if play]
    unusable = len(rows) - len(plays)
    if not plays:
        log(f"{place}: nothing to import.", ctx=ctx)
        return not unusable
    missing = missing_plays(ctx, plays)
    present = len(plays) - len(missing)
    progress = Progress(ctx, len(rows), "Importing watch history")
    progress.advance(unusable + present)
    to_add, refused = len(missing), []
    for attempt in range(MAX_ATTEMPTS):
        unclear = False
        for play in missing:
            stored = submit_play(ctx, play)
            if stored is None:
                unclear = True
            elif not stored:
                refused.append(play)
            if attempt == 0:
                progress.advance()
        if not unclear:
            missing = []
            break
        # Some requests got no clear answer. See which of them PMDB applied, and send only the others again.
        pause(SETTLE_SECONDS)
        hopeless = set(refused)
        missing = missing_plays(ctx, [play for play in plays if play not in hopeless])
        if not missing:
            break
    for play in missing:
        log(f"PMDB did not store a play of {label(*play[:4])}.", level="error", ctx=ctx)
    failed = len(refused) + len(missing)
    return report_totals(ctx, place, to_add - failed, present, failed + unusable)


@stage
def sync_movie_watch_history(ctx: SyncContext) -> bool:
    log("Syncing movie watch history...", ctx=ctx)
    history = exported(ctx, "watched-history", "Movie history")
    return history is not None and submit_exported_history_to_pmdb(ctx, "movie", history, "Movie watch history")


@stage
def sync_show_watch_history(ctx: SyncContext) -> bool:
    log("Syncing show watch history...", ctx=ctx)
    history = exported(ctx, "watched-history", "Show history")
    return history is not None and submit_exported_history_to_pmdb(ctx, "episode", history, "Show watch history")


def report_resume_outcomes(ctx: SyncContext, data: dict, expected: int, labels: list | None = None) -> bool:
    """PMDB policy outcomes are handled successfully, but are not all saved."""
    counts = {"saved": 0, "ignored": 0, "completed": 0}
    if not isinstance(data, dict):
        log("Invalid PMDB resume response.", level="error", ctx=ctx)
        return False
    results = data.get("results")
    summary = data.get("summary", {})
    valid = True
    if results is not None:
        valid = isinstance(results, list) and len(results) == expected
        for index, result in enumerate(results if isinstance(results, list) else []):
            action = result.get("action") if isinstance(result, dict) else None
            if isinstance(action, str) and action in counts:
                counts[action] += 1
            else:
                valid = False
                if labels and index < len(labels):
                    log(f"PMDB did not save the resume point of {labels[index]}.", level="error", ctx=ctx)
        # Do not hide errors explicitly reported by the provider.
        if not isinstance(summary, dict) or summary.get("errors", 0) != 0:
            valid = False
        # If supplied, summary counts must agree with the per-item results.
        elif any(name in summary and (type(summary[name]) is not int or summary[name] != count)
                 for name, count in counts.items()):
            valid = False
    elif isinstance(summary, dict):
        for action in counts:
            value = summary.get(action, 0)
            if type(value) is not int or value < 0:
                valid = False
            else:
                counts[action] = value
        valid = valid and summary.get("errors", 0) == 0 and sum(counts.values()) == expected
    else:
        valid = False
    log(f"PMDB resume outcomes: {counts['saved']} saved, "
        f"{counts['ignored']} ignored (below 2% progress), "
        f"{counts['completed']} completed (at least 80%; resume point cleared).", ctx=ctx)
    if not valid:
        log("PMDB resume response contains errors, unknown outcomes or missing results.", level="error", ctx=ctx)
    return valid


def resume_point_body(item: dict) -> dict:
    item_type = "movie" if item.get("type") == "movie" else "tv"
    ids = item.get("movie", item.get("show", {})).get("ids", {})
    body = {
        "media_type": item_type,
        "tmdb_id": ids.get("tmdb"),
        "id_type": "trakt",
        "id_value": ids.get("trakt"),
        # PMDB takes positions, not percentages: use a runtime where 1% is 10,000 ms.
        "position_ms": round(item.get("progress", 0) * 10000),
        "runtime_ms": 100 * 10000,
    }
    if item_type == "tv":
        body["season"] = item.get("episode", {}).get("season")
        body["episode"] = item.get("episode", {}).get("number")
    return body


def resume_point_label(body: dict) -> str:
    if body["tmdb_id"]:
        return label(body["media_type"], body["tmdb_id"], body.get("season"), body.get("episode"))
    return f"{'movie' if body['media_type'] == 'movie' else 'show'} Trakt {body['id_value']}"


def submit_resume_point_batch_to_pmdb(ctx: SyncContext, batch: list) -> bool:
    if not batch:
        return True
    items = [resume_point_body(item) for item in batch]
    # A resume point replaces the previous one, so this can be repeated.
    response = call_pmdb(ctx, "post", "/resume/batch", limited="resume points", json={"items": items})
    if response is not None and 200 <= response.status_code < 300:
        return report_resume_outcomes(ctx, body_of(response), len(items), [resume_point_label(item) for item in items])
    log(f"PMDB did not accept {len(items)} resume points ({outcome(response)}).", level="error", ctx=ctx)
    return False


@stage
def sync_resume_points(ctx: SyncContext, sync_type: str) -> bool:
    log(f"Syncing {sync_type} resume points...", ctx=ctx)
    if sync_type not in {"movies", "episodes"}:
        log("Invalid resume-point media type.", level="error", ctx=ctx)
        return False
    singular = "movie" if sync_type == "movies" else "episode"
    playback = exported(ctx, "watched-playback", "Playback")
    if playback is None:
        return False
    progress_data = sorted((item for item in playback if item.get("type") == singular),
                           key=lambda item: parse_listed_at(item.get("paused_at")))
    if not progress_data:
        log(f"No {sync_type} resume points to import.", ctx=ctx)
        return True
    all_success = True
    progress = Progress(ctx, len(progress_data), "Importing resume points")
    for offset in range(0, len(progress_data), 50):
        batch = progress_data[offset:offset + 50]
        if not submit_resume_point_batch_to_pmdb(ctx, batch):
            all_success = False
        progress.advance(len(batch))
    log(f"{sync_type.capitalize()} resume points synced successfully!" if all_success else
        f"{sync_type.capitalize()} resume points synced with some errors; see the log.",
        level="info" if all_success else "error", ctx=ctx)
    return all_success


def submit_dropped_shows_to_pmdb(ctx: SyncContext, dropped_shows: list) -> bool:
    present = failed = 0
    progress = Progress(ctx, len(dropped_shows), "Importing dropped shows")
    for show in dropped_shows:
        tmdb_id = resolve_tmdb_id(ctx, show.get("show") or {}, "tv")
        if tmdb_id is None:
            failed += 1
        else:
            # Dropping a show again changes nothing; PMDB then answers {"already": true}.
            response = call_pmdb(ctx, "post", "/dropped", json={"media_type": "tv", "tmdb_id": tmdb_id})
            if response is not None and response.status_code < 300 and body_of(response).get("already"):
                present += 1
            elif not accepted(response):
                failed += 1
                log(f"Could not mark {label('tv', tmdb_id)} as dropped ({outcome(response)}).", level="error", ctx=ctx)
        progress.advance()
    return report_totals(ctx, "Dropped shows", len(dropped_shows) - present - failed, present, failed)


@stage
def sync_dropped_shows(ctx: SyncContext) -> bool:
    log("Syncing dropped shows...", ctx=ctx)
    dropped_shows = exported(ctx, "hidden-dropped", "Dropped-show")
    if dropped_shows is None:
        return False
    if not dropped_shows:
        log("No dropped shows to import.", ctx=ctx)
        return True
    return submit_dropped_shows_to_pmdb(ctx, dropped_shows)
