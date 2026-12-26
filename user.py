"""Import a Trakt export ZIP into PMDB from the command line: python user.py export.zip"""
import os
import sys

from main import (
    build_sync_context, check_pmdb_token, sync_dropped_shows, sync_lists, sync_movie_watch_history,
    sync_resume_points, sync_show_watch_history, sync_watchlist,
)
from trakt_export import ExportError, read_export

REPEAT_HINT = "Run the same command again to continue: items already in PMDB are skipped."


def confirm(prompt: str) -> bool:
    return input(prompt).strip().lower() in {"y", "yes"}


def run_cli(arguments: list[str]) -> int:
    # .env.example sets a domain, which would otherwise silence every message below.
    if os.getenv("log_to_console", "").lower() != "verbose":
        os.environ["log_to_console"] = "true"

    pmdb_api_key = (os.getenv("pmdb_api_key") or "").strip()
    if not pmdb_api_key:
        print("Set pmdb_api_key in .env before starting the migration.")
        return 1
    path = arguments[0] if arguments else input("Path to your Trakt export ZIP: ")
    try:
        # Windows' "Copy as path" adds quotes.
        data = read_export(path.strip().strip('"'))
    except ExportError as problem:
        print(problem)
        return 1
    if not check_pmdb_token(pmdb_api_key):
        print("PMDB did not accept the API key, or could not be reached. Nothing was imported.")
        return 1

    # Lists come before dropped shows because adding a show to a PMDB list un-drops it.
    stages = [
        ("watchlist", sync_watchlist),
        ("show watch history", sync_show_watch_history),
        ("movie watch history", sync_movie_watch_history),
        ("lists", sync_lists),
        ("dropped shows", sync_dropped_shows),
        ("show resume points", lambda context: sync_resume_points(context, "episodes")),
        ("movie resume points", lambda context: sync_resume_points(context, "movies")),
    ]
    if data.get("hidden-dropped") is None:
        # Trakt often leaves this dataset out; only the website can pick dropped shows by title.
        stages = [stage for stage in stages if stage[0] != "dropped shows"]
    if not confirm(f"Import everything ({', '.join(name for name, _ in stages)})? (y/n): "):
        stages = [stage for stage in stages if confirm(f"Import your {stage[0]}? (y/n): ")]
    if not stages:
        print("Nothing selected.")
        return 0

    context = build_sync_context(pmdb_api_key, trakt_data=data)
    failed = []
    try:
        for name, run in stages:
            if run(context) is not True:
                failed.append(name)
    except KeyboardInterrupt:
        print("\nStopped. " + REPEAT_HINT)
        return 1
    except Exception:
        # The exception text may contain request data.
        print("Migration failed; sensitive error details suppressed. " + REPEAT_HINT)
        return 1
    if failed:
        print(f"Not fully imported: {', '.join(failed)}. {REPEAT_HINT}")
        return 1
    print("Migration complete.")
    return 0


if __name__ == "__main__":
    raise SystemExit(run_cli(sys.argv[1:]))
