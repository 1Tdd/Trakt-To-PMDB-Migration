"""Read a Trakt export ZIP with the same rules as the website (static/app.js)."""
import json
import zipfile

DATASETS = ("watched-history", "lists-watchlist", "lists-lists", "watched-playback", "user-profile", "hidden-dropped")


class ExportError(Exception):
    """The message names files at most, never their contents."""


def _stem(filename: str) -> str | None:
    """File name without folders and .json, or None for any other kind of file."""
    base = filename.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return base[:-5] if base.endswith(".json") else None


def _is_part_of(stem: str, name: str) -> bool:
    """Trakt splits large datasets into parts such as watched-history-2.json."""
    return stem == name or stem.startswith((name + "-", name + "_", name + "."))


def _read_json(archive: zipfile.ZipFile, entry: zipfile.ZipInfo, expected: type):
    try:
        value = json.loads(archive.read(entry))
    except ValueError:
        raise ExportError(f"{entry.filename} is not valid JSON.") from None
    if not isinstance(value, expected):
        raise ExportError(f"{entry.filename} does not have the expected format.")
    return value


def read_export(path: str) -> dict:
    """Return the datasets found in the ZIP. Missing ones stay missing, so a stage can report them."""
    try:
        with zipfile.ZipFile(path) as archive:
            files = [(entry, _stem(entry.filename)) for entry in archive.infolist() if not entry.is_dir()]
            files = [(entry, stem) for entry, stem in files if stem]
            data = {}
            for entry, stem in files:
                name = next((name for name in DATASETS if _is_part_of(stem, name)), None)
                if name == "user-profile":
                    data[name] = _read_json(archive, entry, dict)
                elif name:
                    data.setdefault(name, []).extend(_read_json(archive, entry, list))
            if not data.keys() - {"user-profile"}:
                raise ExportError("The ZIP holds none of the supported Trakt datasets.")
            for trakt_list in data.get("lists-lists", []):
                name = f"lists-list-{(trakt_list.get('ids') or {}).get('trakt')}"
                parts = [entry for entry, stem in files if _is_part_of(stem, name)]
                if parts:
                    trakt_list["items"] = [item for entry in parts for item in _read_json(archive, entry, list)]
            return data
    except FileNotFoundError:
        raise ExportError("The export file does not exist.") from None
    except (OSError, zipfile.BadZipFile, RuntimeError, NotImplementedError):
        raise ExportError("The export could not be opened as a ZIP file.") from None
