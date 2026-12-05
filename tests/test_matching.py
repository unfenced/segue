import pytest

from segue import changes, edits, matching, remote
from segue.model import Playlist, PlaylistEntry, ServiceRef, Track
from segue.web.server import App

from .conftest import make_track


def t(title, artist="Artist", ms=200000, isrc=None, **kw):
    return Track(title=title, artists=[artist], duration_ms=ms, isrc=isrc, **kw)


@pytest.mark.parametrize("a, b, at_least, below", [
    (t("Hey Jude"), t("Hey Jude - Remastered 2015"), 0.85, 2),
    (t("Hey Jude"), t("Hey Jude (Live)"), 0, 0.85),
    (t("Hey Jude"), t("Hey Jude", artist="Someone Else"), 0, 0.6),
    (t("Hey Jude"), t("Hey Jude", ms=320000), 0.6, 0.85),
    (t("A", isrc="X"), t("B", isrc="X"), 1.0, 2),
])
def test_score(a, b, at_least, below):
    assert at_least <= matching.score(a, b) < below


def spotify_track(n, title, isrc=None):
    return make_track(title, refs=[ServiceRef("spotify", f"s{n}", f"https://open.spotify.com/track/s{n}")],
                      duration_ms=200000 + n)


def qobuz_track(n, title, isrc=None):
    return make_track(title, isrc=isrc, refs=[ServiceRef("qobuz", f"q{n}", f"https://open.qobuz.com/track/q{n}")],
                      duration_ms=200000 + n)


class FakeSpotify:
    name = "spotify"

    def __init__(self, isrcs):
        self.isrcs = isrcs
        self.asked = []

    def isrc(self, track_id):
        self.asked.append(track_id)
        return self.isrcs.get(track_id)


class FakeQobuz:
    name = "qobuz"

    def __init__(self, catalog):
        self.catalog = catalog
        self.searches = []

    def search(self, query, limit=10):
        self.searches.append(query)
        q = query.lower()
        return [c for c in self.catalog if (c.isrc or "").lower() == q or c.title.lower().split(" (")[0] in q][:limit]


def library(store):
    # A Spotify playlist and a Qobuz playlist with the same songs, stored as separate tracks.
    store.save_playlist(Playlist("Spot", [PlaylistEntry(spotify_track(1, "One")), PlaylistEntry(spotify_track(2, "Two")),
                                          PlaylistEntry(spotify_track(3, "Three")), PlaylistEntry(spotify_track(4, "Four"))],
                                 source=ServiceRef("spotify", "sp")))
    store.save_playlist(Playlist("Qob", [PlaylistEntry(qobuz_track(1, "One (Remastered)", isrc="ISRC1"))],
                                 source=ServiceRef("qobuz", "qp")))


def test_run_merges_links_suggests_and_skips(store):
    library(store)
    assert store.track_count() == 5
    spotify = FakeSpotify({"s1": "ISRC1", "s2": "ISRC2"})
    catalog = [
        Track("Two", ["Artist"], duration_ms=200002, isrc="ISRC2", refs=[ServiceRef("qobuz", "q2")]),
        Track("Three", ["Artist"], duration_ms=260000, refs=[ServiceRef("qobuz", "q3")]),  # too long: unsure
    ]
    report = matching.run(store, {"spotify": spotify, "qobuz": FakeQobuz(catalog)})
    assert (report.isrcs_found, report.merged) == (2, 1)  # One is the same recording as the Qobuz track
    assert (report.linked, report.suggested, report.not_found) == (1, 1, 1)  # Two linked, Three unsure, Four none
    assert store.track_count() == 4
    one = store.find_playlists("Spot")[0].tracks[0]
    assert {r.service for r in one.refs} == {"spotify", "qobuz"}
    two = store.find_playlists("Spot")[0].tracks[1]
    assert two.ref("qobuz").id == "q2"

    # A second run looks nothing up again.
    spotify.asked.clear()
    again = FakeQobuz(catalog)
    matching.run(store, {"spotify": spotify, "qobuz": again})
    assert spotify.asked == [] and again.searches == []

    [suggestion] = matching.suggestions(store)
    assert suggestion["title"] == "Three" and suggestion["candidate"]["id"] == "q3"
    matching.decide(store, suggestion["track_id"], "qobuz", accept=True)
    three = store.find_playlists("Spot")[0].tracks[2]
    assert three.ref("qobuz").id == "q3"
    assert matching.suggestions(store) == []


def test_merging_keeps_undo_working(store):
    library(store)
    spot = store.find_playlists("Spot")[0].id
    changes.submit(store, *edits.plan_remove(store, spot, [1]))  # staged, with snapshots naming track ids
    matching.run(store, {"spotify": FakeSpotify({"s1": "ISRC1"})})
    changes.undo(store)
    assert [t.title for t in store.get_playlist(spot).tracks][0] in ("One", "One (Remastered)")
    assert len(store.get_playlist(spot).tracks) == 4


def test_merging_keeps_commits_lined_up(store):
    from .fake_qobuz import FakeQobuz as FakeQobuzApi
    from segue.connectors import qobuz

    api = FakeQobuzApi()
    pid = api.add_playlist("Mix", [1, 2])
    service = qobuz.QobuzService(qobuz.QobuzClient({"app_id": api.app_id, "user_auth_token": api.token}, api,
                                                   sleep=lambda s: None))
    remote.pull(store, service)
    mix = store.find_playlists("Mix")[0].id
    local, _ = store.save_playlist(Playlist("From Spotify", [PlaylistEntry(spotify_track(9, "Song 1"))]))
    matching.run(store, {"spotify": FakeSpotify({"s9": "QZ0000000001"})})  # same recording as Qobuz track 1
    assert remote.pending_pushes(store, {"qobuz": service}) == []
    assert store.get_playlist(local).tracks[0].ref("qobuz").id == "1"


def test_spotify_isrc_lookup_through_the_web_player():
    from segue.connectors import spotify_web
    from .fake_spotify_web import COOKIE, FakeSpotifyWeb

    fake = FakeSpotifyWeb()
    fake.isrcs["4uLU6hMCjMI75M1A2tKUQC"] = "GBARL9300135"
    client = spotify_web.SpotifyWebClient({"sp_dc": COOKIE}, fake, sleep=lambda s: None, clock=lambda: fake.now)
    assert client.isrc("4uLU6hMCjMI75M1A2tKUQC") == "GBARL9300135"
    assert client.isrc("0aym2LBJBk9DAYuHHutrIl") is None


def test_songs_api_and_background_job(tmp_path):
    import time

    app = App(tmp_path / "segue.db", services=lambda: {"spotify": FakeSpotify({"s1": "ISRC1"}), "qobuz": FakeQobuz([])})
    with app.store() as store:
        library(store)
    status, job = app.handle("POST", "/api/match", {}, {})
    assert status == 200
    for _ in range(100):
        if app.handle("GET", "/api/job", {}, {})[1]["finished"]:
            break
        time.sleep(0.05)
    result = app.handle("GET", "/api/job", {}, {})[1]
    assert result["error"] is None and result["result"]["merged"] == 1
    songs = app.handle("GET", "/api/songs", {}, {})[1]
    one = next(s for s in songs if s["title"].startswith("One"))
    assert set(one["services"]) == {"spotify", "qobuz"}
