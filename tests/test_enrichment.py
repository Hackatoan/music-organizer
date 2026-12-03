"""Offline tests (no Tidal/Gemini): python -m unittest discover -s tests"""
import os, sys, tempfile, unittest
from types import SimpleNamespace as NS
os.environ["DATA_DIR"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import organizer as o


def cfg():
    o.CONFIG_FILE = o.Path(tempfile.mkdtemp()) / "none.yaml"
    return o.load_config()


class Norm(unittest.TestCase):
    def test_canon_key(self):
        self.assertEqual(o.canon_key("Hip-Hop"), o.canon_key("hip hop"))
        self.assertEqual(o.canon_key("R&B"), o.canon_key("R and B"))

    def test_reuses_existing_spelling_and_aliases(self):
        c = cfg(); tax = o.build_taxonomy(c, {"Genre · Hip Hop", "Sub · Trip Hop"})
        self.assertEqual(o.targets_for(c, {"genre": "Rap", "subgenre": "trip-hop",
                                          "activities": ["gym", "Chill"]}, tax),
                         ["Genre · Hip Hop", "Sub · Trip Hop", "Activity · Workout", "Activity · Chill"])

    def test_sub_equal_genre_dropped_and_unknown_activity_dropped(self):
        c = cfg(); tax = o.build_taxonomy(c, set())
        self.assertEqual(o.targets_for(c, {"genre": "Jazz", "subgenre": "jazz",
                                          "activities": ["Underwater Basket Weaving"]}, tax),
                         ["Genre · Jazz"])

    def test_unknown_goes_fallback(self):
        c = cfg()
        self.assertEqual(o.targets_for(c, {"genre": "Unknown", "subgenre": "x", "activities": []}), ["Unsorted"])
        self.assertEqual(o.targets_for(c, None), ["Unsorted"])

    def test_parse_playlist_name(self):
        c = cfg()
        self.assertEqual(o.parse_playlist_name(c, "Sub · Trip Hop"), ("subgenre", "Trip Hop"))
        self.assertIsNone(o.parse_playlist_name(c, "Hi-Res"))


class Rich(unittest.TestCase):
    def test_clean_text(self):
        t = o.clean_text('Hi [wimpLink artistId="1"]Bob[/wimpLink]   there ' + "x " * 50, 30)
        self.assertNotIn("wimpLink", t); self.assertLessEqual(len(t), 31)

    def test_rich_meta_and_cache_and_hint(self):
        c = cfg(); calls = []
        art = NS(id=1, name="Glass Animals", get_bio=lambda: calls.append("bio") or "synth pop [wimpLink x=1]band[/wimpLink]",
                 get_similar=lambda: [NS(name="MGMT")])
        alb = NS(id=2, name="ZABA", year=2014, review=lambda: (_ for _ in ()).throw(RuntimeError("404")))
        t = NS(id=9, name="Gooey", artist=art, artists=[art], album=alb, version=None, bpm=90, explicit=False)
        st = {"artist_profile": {"glass animals": {"genre": "Indie Pop", "sub": "Synth Pop"}}}
        cache = {}
        m = o.rich_meta(c, st, t, cache); o.rich_meta(c, st, t, cache)
        self.assertEqual(calls, ["bio"])                       # cached
        self.assertEqual(m["similar_artists"], ["MGMT"]); self.assertEqual(m["year"], 2014)
        self.assertIsNone(m["album_review"]); self.assertEqual(m["prior_filing"]["genre"], "Indie Pop")
        self.assertNotIn("wimpLink", m["artist_bio"])

    def test_record_filing_updates_profile(self):
        c = cfg(); st = {"artist_profile": {}}; tax = o.build_taxonomy(c, set())
        r = o.record_filing(st, {"artist": "Nas"}, {"genre": "rap", "subgenre": "Boom Bap", "activities": []}, c, tax)
        self.assertEqual(r["genre"], "Hip Hop"); self.assertEqual(st["artist_profile"]["nas"]["sub"], "Boom Bap")

    def test_taxonomy_report_flags_dupes(self):
        c = cfg(); st = {"playlists": {"Genre · Hip Hop": 1, "Genre · Hip-Hop": 2, "Sub · Jazz": 3, "Genre · Jazz": 4,
                                       "Activity · Napping": 5}, "artist_profile": {}}
        r = o.taxonomy_report(c, st)
        self.assertEqual(len(r["near_duplicates"]), 1); self.assertEqual(r["genre_and_subgenre"], ["Jazz"])
        self.assertEqual(r["activities_outside_vocab"], ["Napping"])
    def test_artists_report_filter_and_counts(self):
        st = {"artist_profile": {"nas": {"genre": "Hip Hop", "sub": "Boom Bap"},
                                 "nas-ty": {"genre": "Hip Hop", "sub": None},
                                 "radiohead": {"genre": "Rock", "sub": "Art Rock"}}}
        r = o.artists_report(st)
        self.assertEqual([x["artist"] for x in r["artists"]], ["nas", "nas-ty", "radiohead"])
        self.assertEqual(r["per_genre"], [("Hip Hop", 2), ("Rock", 1)])
        self.assertEqual([x["artist"] for x in o.artists_report(st, "RADIO")["artists"]], ["radiohead"])
        self.assertEqual(o.artists_report(st, "zzz"), {"artists": [], "per_genre": []})

if __name__ == "__main__":
    unittest.main()
