"""Importing watch history from other trackers, each described by a JSON definition.

Plain Python and no Kodi imports, so it runs (and is tested) outside Kodi. A definition in
resources/importers/<id>.json (or the profile's importers folder) names the file format and how
each of Tally's fields is read from a row; ``Importer`` turns rows into ``Record`` dicts and
``apply`` merges them into the store. Formats (FORMATS): "csv", a header row and a row per
entry; "json" (JsonImporter), objects flattened into rows whose columns are their dotted keys.
Others subclass ``Importer`` and register there. A zip of exports reads as one JSON object of
its JSON files (export_text).

A field spec is a column name, a dict, or a list of either (the first that gives a value wins):
    "title"                                       the column's text
    {"column": "x", "convert": "int"}             converted (int, float, minutes, year, time, json)
    {"columns": ["a", "b"], "convert": "time"}    the first of several columns
    {"column": "x", "convert": "json", "key": "tmdb_id"}   a key of a JSON object column
    {"column": "x", "map": {"a": "b"}}            looked up (lower-cased); unmapped gives nothing
    {"column": "x", "when": {"source": "tmdb"}}   only on rows where those columns match
    {"column": "x", "present": ["a", "b"]}        only on rows where one of those has a value
    {"column": "x", "value": "movie"}             this value wherever the column has one
A repeated column name is read as "name#2", "name#3", ...

A definition's "detect" names columns an export has all of to be recognised as its app's, and
"detect_any" columns it has at least one of.

Record fields: kind ("movie", "tv", "season" or "episode"; other rows are skipped), tmdb, imdb,
tvdb, title, titles (other titles to match it by on TMDb, when the title isn't found), year,
poster, season, episode, episode_title (an episode's name, matched on TMDb when it has no
number; its season too when that is missing), label (what to call it when neither its reading
nor its fallback is found),
fallback (a dict of fields reading the entry another way, tried when it isn't found: a
Netflix title that may be a movie or a show's episode), status (planning, in_progress, paused, completed,
dropped), position, duration (seconds), progress (percent watched: the position, when there is
a duration and no position), watched_at, added_at, updated_at (epoch seconds).
Episode and season rows are identified by their show's ids; their title, year and poster are
the episode's own and left out, unless the definition's "show_details" says they are the show's
(Trakt's). The definition's "statuses" maps statuses Tally has no state for onto one it has (or
null: the title keeps no status).
"""

import calendar
import collections
import csv
import io
import json
import os
import re
import time
import unicodedata
import zipfile

from . import model

FIELDS = ("kind", "tmdb", "imdb", "tvdb", "title", "titles", "year", "poster", "season", "episode",
          "episode_title", "label", "fallback", "status", "position", "duration", "progress", "watched_at", "added_at",
          "updated_at")
KINDS = ("movie", "tv", "season", "episode")
TALLY_STATUSES = {"planning": model.STATUS_PLANNING, "in_progress": model.STATUS_IN_PROGRESS,
                  "completed": model.STATUS_COMPLETED}
_RANK = {model.STATUS_PLANNING: 0, model.STATUS_IN_PROGRESS: 1, model.STATUS_COMPLETED: 2}

BOM = "\ufeff"
ZIP_MAGIC = b"PK\x03\x04"
_ISO = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?)?"
                  r"\s*(Z|[+-]\d{2}:?\d{2})?$")


# -- conversions --------------------------------------------------------------------------

def _to_int(value):
    return int(float(value))


def _to_time(value):
    """Epoch seconds from an ISO date/time (UTC unless it says otherwise) or a number."""
    try:
        number = float(value)
        return number / 1000 if number > 1e11 else number  # milliseconds
    except ValueError:
        pass
    match = _ISO.match(value.strip())
    if not match:
        return None
    y, mo, d, h, mi, s, zone = match.groups()
    stamp = calendar.timegm((int(y), int(mo), int(d), int(h or 0), int(mi or 0), int(s or 0)))
    if zone and zone != "Z":
        sign = -1 if zone[0] == "-" else 1
        digits = zone[1:].replace(":", "")
        stamp -= sign * (int(digits[:2]) * 3600 + int(digits[2:]) * 60)
    return float(stamp)


def _to_year(value):
    match = re.match(r"\s*(\d{4})", value)
    return int(match.group(1)) if match else None


CONVERT = {
    "text": lambda v: v,
    "int": _to_int,
    "float": float,
    "minutes": lambda v: float(v) * 60,
    "year": _to_year,
    "time": _to_time,
    "json": json.loads,
}


def _empty(value):
    return value is None or value == "" or value == [] or value == {}


def read_field(spec, row):
    """The value a field spec gives for a row, or None."""
    if isinstance(spec, list):
        for part in spec:
            value = read_field(part, row)
            if not _empty(value):
                return value
        return None
    if isinstance(spec, str):
        spec = {"column": spec}
    for column, wanted in (spec.get("when") or {}).items():
        if (row.get(column) or "").strip().lower() != str(wanted).lower():
            return None
    if "present" in spec and not any((row.get(c) or "").strip() for c in spec["present"]):
        return None
    columns = spec.get("columns") or [spec.get("column")]
    for column in columns:
        value = _read_one(spec, (row.get(column) or "").strip())
        if not _empty(value):
            return value
    return None


def _read_one(spec, raw):
    if raw == "":
        return None
    if "value" in spec:
        return spec["value"]
    try:
        value = CONVERT[spec.get("convert", "text")](raw)
    except (ValueError, TypeError, OverflowError):
        return None
    if "key" in spec:
        value = value.get(spec["key"]) if isinstance(value, dict) else None
    if "map" in spec:
        value = spec["map"].get(str(value).strip().lower()) if value is not None else None
    return value


# -- definitions --------------------------------------------------------------------------

def definitions(*folders):
    """{id: definition} of every importer JSON in the folders; later folders override earlier ones."""
    found = {}
    for folder in folders:
        if not folder or not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder)):
            if not name.lower().endswith(".json"):
                continue
            with open(os.path.join(folder, name), encoding="utf-8") as handle:
                definition = json.load(handle)
            definition.setdefault("id", os.path.splitext(name)[0])
            definition.setdefault("name", definition["id"])
            found[definition["id"]] = definition
    return found


def create(definition):
    """The importer for a definition, by its format."""
    cls = FORMATS.get(definition.get("format", "csv"))
    if cls is None:
        raise ValueError("Unknown import format: {}".format(definition.get("format")))
    return cls(definition)


class Importer:
    """Turns an export into records. Subclasses read their format's rows (dicts of text)."""

    def __init__(self, definition):
        self.definition = definition
        self.id = definition["id"]
        self.name = definition.get("name", self.id)
        self.fields = definition.get("fields") or {}
        self.statuses = definition.get("statuses") or {}

    def rows(self, text):
        raise NotImplementedError

    def columns(self, text):
        """The column names an export has, for detection."""
        raise NotImplementedError

    def detects(self, text):
        """True when the export has every column the definition's "detect" names, and one of
        its "detect_any" ones."""
        wanted, some = self.definition.get("detect") or [], self.definition.get("detect_any") or []
        if not wanted and not some:
            return False
        try:
            columns = set(self.columns(text))
        except ValueError:  # not this format at all
            return False
        return set(wanted) <= columns and (not some or bool(set(some) & columns))

    def record(self, row):
        """A Record dict for a row, or None when it is not a movie, show, season or episode."""
        rec = {name: read_field(spec, row) for name, spec in self.fields.items() if name in FIELDS}
        if rec.get("kind") not in KINDS:
            return None
        status = rec.get("status")
        if status in self.statuses:
            status = self.statuses[status]
        rec["status"] = status if status in TALLY_STATUSES else None
        for name in ("tmdb", "imdb", "tvdb"):
            rec[name] = str(rec[name]) if not _empty(rec.get(name)) else ""
        for name in ("season", "episode", "year"):
            if rec.get(name) is not None:
                try:
                    rec[name] = int(rec[name])
                except (ValueError, TypeError):
                    rec[name] = None
        if rec.get("position") is None and rec.get("progress") and rec.get("duration"):
            rec["position"] = rec["duration"] * float(rec["progress"]) / 100
        rec["show_details"] = bool(self.definition.get("show_details"))
        return rec

    def records(self, text):
        for row in self.rows(text):
            rec = self.record(row)
            if rec is not None:
                yield rec


class CsvImporter(Importer):
    @staticmethod
    def _reader(text):
        csv.field_size_limit(16 * 1024 * 1024)
        return csv.reader(io.StringIO(text.lstrip("﻿"), newline=""))

    @staticmethod
    def _names(header):
        seen = {}
        names = []
        for name in header:
            name = name.strip()
            seen[name] = seen.get(name, 0) + 1
            names.append(name if seen[name] == 1 else "{}#{}".format(name, seen[name]))
        return names

    def columns(self, text):
        for header in self._reader(text):
            return self._names(header)
        return []

    def rows(self, text):
        reader = self._reader(text)
        names = None
        for values in reader:
            if names is None:
                names = self._names(values)
                continue
            if any(values):
                yield dict(zip(names, values))


class JsonImporter(Importer):
    """A JSON export: an array of objects, or an object whose arrays of objects (at any depth:
    a zip's files, an export tool's sections) are each read. An object is one row whose columns
    are its keys, nested objects' joined with dots ("movie.ids.tmdb"); other arrays are their
    JSON text. The definition's "expand" names arrays (dotted, as columns) whose items each make
    a row of their own, with their parents' columns: a watched show's "seasons", and
    "seasons.episodes" in them ("seasons.episodes.number"). Its "skip" names sections that aren't
    read: an object key (a file's name, from a zip or a single file) containing one of its words,
    lower-cased (Trakt's favorites, which look like its watchlist)."""

    def _rows(self, text):
        expand = set(self.definition.get("expand") or [])
        skip = [word.lower() for word in self.definition.get("skip") or []]

        def flatten(value, name):
            if isinstance(value, dict):
                rows = [{}]
                for key, sub in value.items():
                    subrows = flatten(sub, "{}.{}".format(name, key) if name else key)
                    rows = [dict(a, **b) for a in rows for b in subrows]
                return rows
            if isinstance(value, list) and name in expand:
                rows = [row for item in value for row in flatten(item, name)]
                return rows or [{}]
            if isinstance(value, (list, dict)):
                return [{name: json.dumps(value)}]
            if isinstance(value, bool):
                return [{name: "true" if value else "false"}]
            return [{name: "" if value is None else str(value)}]

        def walk(value):
            if isinstance(value, list):
                if value and all(isinstance(item, dict) for item in value):
                    for item in value:
                        for row in flatten(item, ""):
                            yield row
            elif isinstance(value, dict):
                for key, sub in value.items():
                    if any(word in key.lower() for word in skip):
                        continue
                    for row in walk(sub):
                        yield row
        return walk(json.loads(text.lstrip(BOM)))

    def columns(self, text):
        found = set()
        for row in self._rows(text):
            found.update(row)
        return sorted(found)

    def rows(self, text):
        return self._rows(text)


class NetflixImporter(CsvImporter):
    """Netflix's viewing history (Account, Profile, Viewing activity, Download all): a Title and a
    Date per play, an episode's title being "Show: Season 2: Episode name". Its rows are given as
    columns kind, title, titles (JSON), season, episode, episode_title and watched_at, for the
    definition's fields.

    A title is an episode's when one of its parts (after the first, before the last) names a
    season: "Season 2", "Series 2", "Part 2", "Volume 2", "Vol. 2", "Book 2", "Limited Series"
    (season 1), or the show's name (or its first words) and a number ("Stranger Things 5"). Without
    one, a title is an episode's when what comes before its last parts is a show named so by
    another title, or is shared by more than one title ("Wellmania: The Cleanse"): its season is
    then unknown. Other titles are movies. A show's titles to match it by on TMDb are its name and
    each ending of it after a colon ("Masterpiece Classic: Downton Abbey", then "Downton Abbey").
    Each reading of an ambiguous title has the other as its fallback: a show's episode found by
    the title's start can be a movie ("Ricky Gervais: SuperNature"), and a movie with a colon a
    show's episode ("Breeders: No Sleep", "Detectorists: Episode 1"). The row's label is the title.
    Dates are month first (US) unless one of them can't be ("28/11/26"), and two-digit years are
    20xx; a play is at noon UTC of its day. Titles with no show name (": Episode 9") are left out.
    """

    _SEASON = re.compile(r"^(?:season|series|part|volume|vol\.?|book|collection)\s+(\d+)$", re.IGNORECASE)
    _LIMITED = re.compile(r"^(?:limited series|miniseries|mini-series)$", re.IGNORECASE)
    _PART = re.compile(r"^(?:part|pt\.?)\s+\w+$", re.IGNORECASE)
    _DATE = re.compile(r"^\s*(\d{1,4})[/.-](\d{1,2})[/.-](\d{1,4})\s*$")

    def _season(self, show, part):
        """The season number a title's part names, or None."""
        match = self._SEASON.match(part)
        if match:
            return int(match.group(1))
        if self._LIMITED.match(part):
            return 1
        words = part.split()
        if len(words) >= 2 and words[-1].isdigit():
            head = " ".join(words[:-1]).lower()
            if (show.lower() + " ").startswith(head + " "):
                return int(words[-1])
        return None

    @staticmethod
    def _date_order(dates):
        """"mdy", "dmy" or "ymd" for a file's dates."""
        first, second = [], []
        for date in dates:
            match = NetflixImporter._DATE.match(date)
            if match:
                if len(match.group(1)) == 4:
                    return "ymd"
                first.append(int(match.group(1)))
                second.append(int(match.group(2)))
        return "dmy" if any(n > 12 for n in first) and not any(n > 12 for n in second) else "mdy"

    @classmethod
    def _time(cls, date, order):
        match = cls._DATE.match(date)
        if not match:
            return _to_time(date) if date.strip() else None
        a, b, c = (int(n) for n in match.groups())
        y, mo, d = {"ymd": (a, b, c), "dmy": (c, b, a), "mdy": (c, a, b)}[order]
        if y < 100:
            y += 2000
        try:
            return float(calendar.timegm((y, mo, d, 12, 0, 0)))
        except (ValueError, OverflowError):
            return None

    def rows(self, text):
        plays = [(row.get("Title") or "", row.get("Date") or "") for row in super().rows(text)]
        order = self._date_order(date for _, date in plays)
        split = {title: [p.strip() for p in title.split(": ")] for title, _ in plays}
        found = {}  # title -> (show, season, episode name)
        for title, parts in split.items():
            for i in range(1, len(parts) - 1):
                season = self._season(": ".join(parts[:i]), parts[i])
                if season is not None:
                    found[title] = (": ".join(parts[:i]), season, ": ".join(parts[i + 1:]))
                    break
        shows = {show for show, _, _ in found.values()}
        shared = collections.Counter(": ".join(parts[:k]) for title, parts in split.items()
                                     if title not in found for k in range(1, len(parts)))
        guessed = set()
        for title, parts in split.items():
            if title in found or len(parts) < 2:
                continue
            # "Part 2" alone is the end of an episode's name ("Psych: Pilot: Part 2"), not a name.
            ks = [k for k in range(len(parts) - 1, 0, -1)
                  if not (k == len(parts) - 1 and self._PART.match(parts[k]))]
            for test in (lambda prefix: prefix in shows, lambda prefix: shared[prefix] > 1):
                k = next((k for k in ks if test(": ".join(parts[:k]))), None)
                if k:
                    found[title] = (": ".join(parts[:k]), None, ": ".join(parts[k:]))
                    guessed.add(title)
                    break

        for title, date in plays:
            when = self._time(date, order)
            row = {"watched_at": "" if when is None else str(when)}
            if not split[title][0]:
                continue  # Netflix lost the show's name
            parts = split[title]
            movie = {"kind": "movie", "title": title.strip(), "titles": None, "season": None,
                     "episode_title": None, "status": "completed"}
            if title in found:
                episode = self._episode(*found[title])
                row.update({k: v if isinstance(v, str) else json.dumps(v) for k, v in episode.items()})
                if title in guessed:
                    row["fallback"] = json.dumps(movie)
            else:
                row.update(kind="movie", title=title.strip())
                if len(parts) > 1:
                    row["fallback"] = json.dumps(self._episode(": ".join(parts[:-1]), None, parts[-1]))
            row["label"] = title.strip()
            yield row

    @staticmethod
    def _episode(show, season, name):
        parts = show.split(": ")
        return {"kind": "episode", "title": show, "season": season, "episode_title": name, "status": None,
                "titles": [": ".join(parts[j:]) for j in range(1, len(parts))]}


FORMATS = {"csv": CsvImporter, "json": JsonImporter, "netflix": NetflixImporter}


# -- matching episodes by name ------------------------------------------------------------

_NUMBERS = {w: n for n, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
    "sixteen seventeen eighteen nineteen twenty".split())}
_NUMBERED = re.compile(r"^(?:episode|ep\.?|chapter|part)\s+(\w+)$", re.IGNORECASE)


def _name_key(name):
    """An episode name compared loosely: no accents, case, punctuation or spacing."""
    name = unicodedata.normalize("NFKD", name or "")
    name = "".join(c for c in name if not unicodedata.combining(c)).lower().replace("&", " and ")
    return " ".join(re.findall(r"[a-z0-9]+", name))


_LEADING_NUMBER = re.compile(r"^(?:episode|ep\.?|chapter|part)\s+\w+\s*[:.-]\s*(.+)$", re.IGNORECASE)


def _name_keys(name):
    """The ways an episode's name may be given: as it is, and without a leading "Part Four: "."""
    name = (name or "").strip()
    stripped = _LEADING_NUMBER.match(name)
    keys = {_name_key(name), _name_key(stripped.group(1)) if stripped else ""}
    return keys - {""}


def match_episode(name, seasons):
    """(season, episode) of the episode called ``name`` among ``seasons``, an iterable of (season,
    {episode number: {"title": ...}}) read in order (so it can fetch lazily); or None. In each
    season an episode whose name matches wins; failing that, a name that is only a number
    ("Episode 8", "Chapter Four") is that episode of the season, when it has one."""
    wanted = _name_keys(name)
    numbered = _NUMBERED.match((name or "").strip())
    number = None
    if numbered:
        word = numbered.group(1).lower()
        number = int(word) if word.isdigit() else _NUMBERS.get(word)
    for season, episodes in seasons:
        for episode, info in sorted((episodes or {}).items()):
            if wanted & _name_keys(info.get("title")):
                return season, episode
        if number is not None and number in (episodes or {}):
            return season, number
    return None


def export_text(data, name=None):
    """An export's text from its bytes: a zip's JSON files as one JSON object ({file name: its
    JSON}), a JSON file's (with its name) as {name: its JSON} too, anything else as UTF-8."""
    if data[:4] == ZIP_MAGIC:
        combined = {}
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for name in archive.namelist():
                if name.lower().endswith(".json"):
                    try:
                        combined[name] = json.loads(archive.read(name).decode("utf-8-sig"))
                    except ValueError:
                        continue
        if not combined:
            raise ValueError("no JSON files in the zip")
        return json.dumps(combined)
    text = data.decode("utf-8-sig", errors="replace")
    if name and name.lower().endswith(".json"):
        try:
            return json.dumps({name: json.loads(text)})
        except ValueError:
            pass
    return text


# -- merging into the store -------------------------------------------------------------

def _better(old, new):
    if new is None:
        return old
    if old is None:
        return new
    return new if _RANK[new] > _RANK[old] else old


def _resume(kind, tmdb, season, episode, rec, now):
    return (kind, tmdb, season, episode, rec["position"], rec.get("duration") or 0,
            rec.get("updated_at") or rec.get("watched_at") or now)


def _label(rec):
    title, year = rec.get("title"), rec.get("year")
    return "{} ({})".format(title, year) if title and year else title or rec.get("imdb") or rec.get("tvdb") or "?"


def apply(store, records, resolve=None, structure=None, episode=None, missed=None, now=None):
    """Merge records into the store; returns counts of what was read and added.

    ``resolve(kind, imdb, tvdb, title, year)`` gives the TMDb id of a record that has none
    (kind "movie" or "tv"); its other "titles" are tried when its title isn't found.
    ``structure(tmdb)`` gives a show's ([[season, count], ...], last aired (season, episode)),
    so a show or season marked completed without its episodes gets every aired episode as a
    play. ``episode(tmdb, season or None, name)`` gives the (season, episode) of an episode
    known by its name only (match_episode). ``missed(label)`` is told of each title with no
    TMDb match and each episode whose name isn't found. Any may be None.
    """
    now = now or time.time()
    counts = {"rows": 0, "skipped": 0, "unmatched": 0}
    episodes = {}
    titles = {}
    plays = []
    progress = []
    completed = []  # (tmdb, season or None, when) of shows/seasons completed as a whole
    lookups = {}

    def find_title(rec):
        title_kind = "movie" if rec["kind"] == "movie" else "tv"
        names = [rec.get("title")] + [t for t in rec.get("titles") or [] if t]
        key = (title_kind, rec.get("imdb"), rec.get("tvdb"), tuple(names), rec.get("year"))
        if key not in lookups:
            lookups[key] = ""
            for i, name in enumerate(names):
                lookups[key] = resolve(title_kind, rec.get("imdb") if i == 0 else "",
                                       rec.get("tvdb") if i == 0 else "", name, rec.get("year")) or ""
                if lookups[key]:
                    break
        return lookups[key]

    def identify(rec, report=True):
        """(rec, its TMDb id): with the episode's number found by its name, or the record's
        "fallback" (fields read another way) when that one is found and it isn't. The id is ""
        when the title isn't found; the episode number None when its name isn't."""
        tmdb = rec.get("tmdb") or (find_title(rec) if resolve else "")
        found = bool(tmdb)
        if tmdb and (rec["kind"] == "episode" and rec.get("episode") is None and rec.get("episode_title")
                     and episode):
            key = (tmdb, rec.get("season"), rec["episode_title"])
            if key not in episodes:
                episodes[key] = episode(*key)
            if episodes[key]:
                rec = dict(rec, season=episodes[key][0], episode=episodes[key][1])
            else:
                found = False
        if not found and rec.get("fallback"):
            other, other_tmdb = identify(dict(rec, fallback=None, **rec["fallback"]), report=False)
            if other_tmdb and (other["kind"] != "episode" or other.get("episode") is not None):
                return other, other_tmdb
        if not found and missed and report:
            missed(rec.get("label") if rec.get("fallback") else (_label(rec) if not tmdb else "{}{}: {}".format(
                rec.get("title") or "TMDb {}".format(tmdb),
                "" if rec.get("season") is None else " S{:02d}".format(rec["season"]), rec["episode_title"])))
        return rec, tmdb

    for rec in records:
        counts["rows"] += 1
        rec, tmdb = identify(rec)
        if not tmdb:
            counts["unmatched"] += 1
            continue
        title_kind = "movie" if rec["kind"] == "movie" else "tv"
        status = TALLY_STATUSES.get(rec.get("status"))
        meta = {k: rec.get(k) for k in ("imdb", "tvdb", "title", "year", "poster")}
        if rec["kind"] in ("season", "episode") and not rec.get("show_details"):
            meta = {}  # these rows' titles and art are the episode's or season's, not the show's
        title = titles.setdefault((title_kind, tmdb), {
            "kind": title_kind, "tmdb": tmdb, "meta": {}, "status": None,
            "added_at": rec.get("added_at") or now, "activity_at": 0})
        for k, v in meta.items():
            if not _empty(v) and _empty(title["meta"].get(k)):
                title["meta"][k] = v
        if rec.get("added_at"):
            title["added_at"] = min(title["added_at"], rec["added_at"])
        when = rec.get("watched_at") or rec.get("updated_at") or rec.get("added_at")

        if rec["kind"] == "movie":
            title["status"] = _better(title["status"], status)
            if status == model.STATUS_COMPLETED:
                plays.append(("movie", tmdb, None, None, when))
            elif rec.get("position"):
                progress.append(_resume("movie", tmdb, None, None, rec, now))
        elif rec["kind"] == "tv":
            title["status"] = _better(title["status"], status)
            if status == model.STATUS_COMPLETED:
                completed.append((tmdb, None, when))
        elif rec["kind"] == "season":
            if status == model.STATUS_COMPLETED and rec.get("season") is not None:
                completed.append((tmdb, rec["season"], when))
            elif status is not None:
                title["status"] = _better(title["status"], model.STATUS_IN_PROGRESS)
        else:
            if rec.get("season") is None or rec.get("episode") is None:
                counts["skipped"] += 1
                continue
            # An episode row is a play when it says completed, or says nothing but has a date.
            if status == model.STATUS_COMPLETED or (status is None and rec.get("watched_at")
                                                    and not rec.get("position")):
                plays.append(("episode", tmdb, rec["season"], rec["episode"], when))
            elif rec.get("position"):
                progress.append(_resume("episode", tmdb, rec["season"], rec["episode"], rec, now))
            else:
                counts["skipped"] += 1
                continue
            title["status"] = _better(title["status"], model.STATUS_IN_PROGRESS)
        if when:
            title["activity_at"] = max(title["activity_at"], when)

    # A show or season completed as a whole, with no episode plays imported for it: every aired one.
    if structure and completed:
        episode_plays = {(p[1], p[2]) for p in plays if p[0] == "episode"}
        episode_plays |= {(p[1], None) for p in plays if p[0] == "episode"}
        shapes = {}
        for tmdb, season, when in completed:
            if (tmdb, season) in episode_plays:
                continue
            if tmdb not in shapes:
                shapes[tmdb] = structure(tmdb)
            if not shapes[tmdb]:
                continue
            seasons, last_aired = shapes[tmdb]
            for s, e in model.aired_episodes(seasons, last_aired):
                if season is None or s == season:
                    plays.append(("episode", tmdb, s, e, when))

    added = store.import_history(list(titles.values()), plays, progress, now=now)
    counts.update(added)
    counts["titles"] = len(titles)
    return counts


# -- trying an import first ---------------------------------------------------------------

STATUS_NAMES = {model.STATUS_PLANNING: "watchlist", model.STATUS_IN_PROGRESS: "in progress",
                model.STATUS_COMPLETED: "watched"}


def _state(store):
    titles = {(k, r["tmdb"]): r["status"] for k in ("movie", "tv") for r in store.titles(k, limit=1000000)}
    plays = {(k, r["tmdb"], r["season"], r["episode"]): r["plays"]
             for k in ("movie", "episode") for r in store.play_counts(k)}
    resume = {(r["kind"], r["tmdb"], r["season"], r["episode"]): (r["position"], r["duration"])
              for r in store.resume_list(limit=1000000)}
    return titles, plays, resume


def preview(store, records, resolve=None, structure=None, episode=None, now=None):
    """What importing records would do, worked out on a copy of the store (store.copy): the
    store itself is not changed. Returns (counts, as apply's, and details): details are lists
    of what would change, each sorted by its label:
        titles  [(label, "watchlist" / "in progress" / "watched", was or None)]
        plays   [(label, plays added)]           movies and episodes ("Show S01E02")
        resume  [(label, position, duration)]
        unmatched [label]                       entries with no TMDb id that couldn't be matched,
                                                and episodes whose name wasn't found
    """
    copy = store.copy()
    try:
        before = _state(copy)
        unmatched = []
        counts = apply(copy, records, resolve=resolve or (lambda *args: ""), structure=structure,
                       episode=episode, missed=unmatched.append, now=now)
        after = _state(copy)
        names = copy.names()
    finally:
        copy.close()

    def label(kind, tmdb, season=-1, episode=-1):
        title_kind = "movie" if kind == "movie" else "tv"
        name = names.get((title_kind, tmdb)) or "TMDb {}".format(tmdb)
        return name if kind in ("movie", "tv") else "{} S{:02d}E{:02d}".format(name, season, episode)

    titles = [(label(kind, tmdb), STATUS_NAMES.get(status, "?"), STATUS_NAMES.get(before[0].get((kind, tmdb))))
              for (kind, tmdb), status in after[0].items() if before[0].get((kind, tmdb)) != status]
    plays = [(label(*key), count - before[1].get(key, 0)) for key, count in after[1].items()
             if count > before[1].get(key, 0)]
    resume = [(label(*key), position, duration) for key, (position, duration) in after[2].items()
              if before[2].get(key) != (position, duration)]
    details = {"titles": sorted(titles), "plays": sorted(plays), "resume": sorted(resume),
               "unmatched": sorted(set(unmatched))}
    return counts, details
