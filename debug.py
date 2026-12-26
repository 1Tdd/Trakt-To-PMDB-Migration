"""Delete the whole watch history of a PMDB account, for example to start over: python debug.py"""
import os

from main import PmdbUnavailable, StageStopped, build_sync_context, call_pmdb, check_pmdb_token, read_pmdb_pages


def clear_watch_history() -> int:
    pmdb_api_key = (os.getenv("pmdb_api_key") or "").strip()
    if not pmdb_api_key:
        print("Set pmdb_api_key in .env first.")
        return 1
    try:
        accepted = check_pmdb_token(pmdb_api_key)
    except PmdbUnavailable as problem:
        print(f"{problem}, so the API key could not be checked. Nothing was deleted.")
        return 1
    if not accepted:
        print("PMDB does not accept this API key. Nothing was deleted.")
        return 1
    context = build_sync_context(pmdb_api_key)
    try:
        plays = list(read_pmdb_pages(context, "/watched"))
        titles = {(play["media_type"], play["tmdb_id"]) for play in plays}
        if not plays:
            print("The watch history is already empty.")
            return 0
        print(f"This deletes all {len(plays)} plays of {len(titles)} movies and shows from this PMDB account, "
              "including plays that did not come from Trakt. It cannot be undone.")
        if input("Type DELETE to continue: ").strip() != "DELETE":
            print("Nothing was deleted.")
            return 1
        print("Deleting...")
        for media_type, tmdb_id in sorted(titles):
            call_pmdb(context, "delete", "/watched", params={"tmdb_id": tmdb_id, "media_type": media_type})
        left = sum(1 for _ in read_pmdb_pages(context, "/watched"))
    except StageStopped:
        print("PMDB did not answer or refused to continue. Whatever was not deleted is still there: run this again to continue.")
        return 1
    if left:
        print(f"{left} plays could not be deleted. Run this again to try once more.")
        return 1
    print(f"Deleted {len(plays)} plays.")
    return 0


if __name__ == "__main__":
    raise SystemExit(clear_watch_history())
