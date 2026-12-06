"""Tests for the Netflix viewing history importer (no Kodi or TMDb needed).

python -m unittest discover tests
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from resources.lib import importers, store  # noqa: E402
from resources.lib.store import Store  # noqa: E402

DEFINITIONS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "resources", "importers")


def netflix_csv(*rows):
    return "﻿Title,Date\n" + "".join('"{}","{}"\n'.format(title, date) for title, date in rows)


HISTORY = netflix_csv(
    ("Sahara", "11/28/26"),
    ("Seal Team: Season 2: Never Say Die", "11/26/26"),
    ("Seal Team: Season 2: Fracture", "10/21/26"),
    ("Masterpiece Classic: Downton Abbey: Series 6: The Finale", "1/2/25"),
    ("Stranger Things: Stranger Things 5: Chapter Four: Sorcerer", "1/3/25"),
    ("I Will Find You: Limited Series: Episode 8", "1/4/25"),
    ("Wellmania: The Cleanse", "2/1/25"),
    ("Wellmania: Count to 10", "2/2/25"),
    ("Psych: Season 1: Spellingg Bee", "3/1/25"),
    ("Psych: Pilot: Part 2", "3/2/25"),
    ("Ricky Gervais: SuperNature", "4/1/25"),
    ("Ricky Gervais: Humanity", "4/2/25"),
    ("Top Gun: Maverick", "5/1/25"),
    ("Detectorists: Episode 1", "5/2/25"),
    (": Episode 9", "5/3/25"))

SHOWS = {"Seal Team": "71789", "Downton Abbey": "33907", "Stranger Things": "66732",
         "I Will Find You": "250000", "Wellmania": "200000", "Psych": "1447", "Detectorists": "61852"}
MOVIES = {"Sahara": "7364", "Top Gun: Maverick": "361743", "Ricky Gervais: SuperNature": "880000"}
EPISODES = {"71789": {2: {1: "Never Say Die", 5: "Fracture"}},
            "33907": {6: {9: "The Finale"}},
            "66732": {5: {4: "Chapter Four: Sorcerer"}},
            "250000": {1: {8: "Episode 8"}},
            "200000": {1: {1: "The Cleanse", 2: "Count to Ten"}},
            "1447": {1: {1: "Pilot", 3: "Spellingg Bee"}},
            "61852": {1: {1: "Episode 1"}}}


def resolve(kind, imdb, tvdb, title, year):
    return (MOVIES if kind == "movie" else SHOWS).get(title, "")


def episode(tmdb, season, name):
    seasons = EPISODES.get(tmdb, {})
    order = ([season] if season in seasons else []) + [s for s in sorted(seasons) if s != season]
    return importers.match_episode(
        name, ((s, {n: {"title": t} for n, t in seasons[s].items()}) for s in order))


class RecordTest(unittest.TestCase):
    def setUp(self):
        self.found = importers.definitions(DEFINITIONS)
        self.importer = importers.create(self.found["netflix"])

    def test_detected_only_as_netflix(self):
        detected = [key for key, d in self.found.items() if importers.create(d).detects(HISTORY)]
        self.assertEqual(detected, ["netflix"])

    def test_titles_read(self):
        recs = {r["label"]: r for r in self.importer.records(HISTORY)}
        self.assertNotIn(": Episode 9", recs)

        def read(label):
            r = recs[label]
            return r["kind"], r["title"], r.get("season"), r.get("episode_title")
        self.assertEqual(read("Sahara"), ("movie", "Sahara", None, None))
        self.assertEqual(recs["Sahara"]["status"], "completed")
        self.assertEqual(read("Seal Team: Season 2: Fracture"), ("episode", "Seal Team", 2, "Fracture"))
        self.assertEqual(read("Masterpiece Classic: Downton Abbey: Series 6: The Finale"),
                         ("episode", "Masterpiece Classic: Downton Abbey", 6, "The Finale"))
        self.assertEqual(recs["Masterpiece Classic: Downton Abbey: Series 6: The Finale"]["titles"],
                         ["Downton Abbey"])
        self.assertEqual(read("Stranger Things: Stranger Things 5: Chapter Four: Sorcerer"),
                         ("episode", "Stranger Things", 5, "Chapter Four: Sorcerer"))
        self.assertEqual(read("I Will Find You: Limited Series: Episode 8"),
                         ("episode", "I Will Find You", 1, "Episode 8"))
        self.assertEqual(read("Wellmania: The Cleanse"), ("episode", "Wellmania", None, "The Cleanse"))
        self.assertEqual(read("Psych: Pilot: Part 2"), ("episode", "Psych", None, "Pilot: Part 2"))
        self.assertEqual(read("Ricky Gervais: Humanity"), ("episode", "Ricky Gervais", None, "Humanity"))
        self.assertEqual(recs["Ricky Gervais: Humanity"]["fallback"]["kind"], "movie")
        self.assertEqual(read("Top Gun: Maverick"), ("movie", "Top Gun: Maverick", None, None))
        self.assertEqual(recs["Detectorists: Episode 1"]["fallback"]["title"], "Detectorists")
        self.assertEqual(recs["Sahara"]["watched_at"], 1795867200)  # 2026-11-28 12:00 UTC

    def test_day_first_dates(self):
        recs = list(self.importer.records(netflix_csv(("A", "28/11/26"), ("B", "3/4/26"))))
        self.assertEqual([r["watched_at"] for r in recs], [1795867200, 1775217600])  # 3 April

    def test_episode_names(self):
        seasons = [(1, {1: {"title": "Pilot"}, 2: {"title": "Cut the Circuit"}})]
        self.assertEqual(importers.match_episode("Part Two: Cut The Circuit", seasons), (1, 2))
        self.assertEqual(importers.match_episode("pilot", seasons), (1, 1))
        self.assertEqual(importers.match_episode("Chapter Two", seasons), (1, 2))
        self.assertIsNone(importers.match_episode("Nowhere", seasons))


class ApplyTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.db = Store(os.path.join(self.dir.name, "tally.db"))
        self.importer = importers.create(importers.definitions(DEFINITIONS)["netflix"])

    def tearDown(self):
        self.db.close()
        self.dir.cleanup()

    def test_import(self):
        missed = []
        counts = importers.apply(self.db, self.importer.records(HISTORY), resolve=resolve, episode=episode,
                                 missed=missed.append)
        self.assertEqual(self.db.playcount("movie", "7364"), 1)
        self.assertEqual(self.db.playcount("movie", "361743"), 1)
        self.assertEqual(self.db.playcount("movie", "880000"), 1)  # a special, not a show's episode
        self.assertEqual(self.db.episode_playcounts("71789"), {(2, 1): 1, (2, 5): 1})
        self.assertEqual(self.db.episode_playcounts("33907"), {(6, 9): 1})  # found as "Downton Abbey"
        self.assertEqual(self.db.episode_playcounts("66732"), {(5, 4): 1})
        self.assertEqual(self.db.episode_playcounts("250000"), {(1, 8): 1})
        self.assertEqual(self.db.episode_playcounts("200000"), {(1, 1): 1})  # "Count to 10" isn't found
        self.assertEqual(self.db.episode_playcounts("1447"), {(1, 3): 1})
        self.assertEqual(self.db.episode_playcounts("61852"), {(1, 1): 1})  # from the movie's fallback
        self.assertEqual(self.db.get("tv", "71789")["title"], "Seal Team")
        self.assertEqual(sorted(missed), ["Psych: Pilot: Part 2", "Ricky Gervais: Humanity",
                                          "Wellmania: Count to 10"])
        self.assertEqual(counts["unmatched"], 1)  # Ricky Gervais: Humanity, neither show nor movie
        self.assertEqual(counts["skipped"], 2)    # episodes of found shows, names not found
        again = importers.apply(self.db, self.importer.records(HISTORY), resolve=resolve, episode=episode)
        self.assertEqual(again["plays_added"], 0)

    def test_preview_lists_what_isnt_found(self):
        counts, details = importers.preview(self.db, list(self.importer.records(HISTORY)),
                                            resolve=resolve, episode=episode)
        self.assertIn("Wellmania: Count to 10", details["unmatched"])
        self.assertIn(("Seal Team S02E05", 1), details["plays"])
        self.assertEqual(self.db.playcount("movie", "7364"), 0)
        self.assertEqual(self.db.get("tv", "71789"), None)


if __name__ == "__main__":
    unittest.main()
