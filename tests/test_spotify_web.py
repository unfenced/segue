import pytest

from segue import changes, edits, remote
from segue.connectors import spotify_web, spotify_web_probe
from segue.connectors.common import SecretFile

from .fake_spotify_web import COOKIE, FakeSpotifyWeb


@pytest.fixture
def fake():
    return FakeSpotifyWeb()


def client(fake, session=None):
    return spotify_web.SpotifyWebClient(session or {"sp_dc": COOKIE}, fake, sleep=lambda s: None,
                                        clock=lambda: fake.now)


@pytest.fixture
def service(fake):
    return spotify_web.SpotifyWebService(client(fake))


# Signing in

@pytest.mark.parametrize("raw", [
    COOKIE, f"sp_dc={COOKIE}", f"sp_key=abc; sp_dc={COOKIE}; sp_t=xyz",
    f"curl 'https://open.spotify.com/' -H 'cookie: sp_dc={COOKIE}; other=1'",
])
def test_parse_cookie(raw):
    assert spotify_web.parse_cookie(raw) == COOKIE


def test_parse_cookie_explains():
    with pytest.raises(ValueError, match="sp_dc"):
        spotify_web.parse_cookie("hello")


def test_totp_is_a_six_digit_code_that_changes_every_30_seconds():
    a = spotify_web.totp("secret", 1_800_000_000)
    assert len(a) == 6 and a.isdigit()
    assert spotify_web.totp("secret", 1_800_000_029) == spotify_web.totp("secret", 1_800_000_010)
    assert spotify_web.totp("secret", 1_800_000_031) != spotify_web.totp("secret", 1_800_000_029)


def test_token_and_profile(fake):
    assert client(fake).me()["username"] == "me"


def test_rejected_cookie(fake):
    with pytest.raises(spotify_web.SpotifyWebError, match="didn't accept the sp_dc cookie"):
        client(fake, {"sp_dc": "x" * 60}).me()


def test_rotated_codes_are_read_from_the_web_player(fake, tmp_path):
    fake.secrets = {62: "a new secret"}  # Spotify retired every version Segue knows
    fake.bundle_secrets = {62: "a new secret"}
    session = SecretFile(tmp_path / "spotify_web.json")
    session.save({"sp_dc": COOKIE})
    assert client(fake, session).me()["username"] == "me"
    assert [62, "a new secret"] in session.load()["totp_secrets"]  # remembered for next time


def test_rotated_query_hashes_are_read_from_the_web_player(fake, tmp_path):
    fake.hashes["profile"] = "f" * 64
    session = SecretFile(tmp_path / "spotify_web.json")
    session.save({"sp_dc": COOKIE})
    assert client(fake, session).me()["username"] == "me"
    assert session.load()["hashes"]["profile"] == "f" * 64


def test_expired_token_is_renewed(fake):
    c = client(fake)
    c.me()
    fake.tokens.clear()
    assert c.me()["username"] == "me"


# Reading

def test_read_library(fake, service):
    mine = fake.add_playlist("Mine", [1, 2, 1])
    fake.add_playlist("Shared", [3], owner="friend", editable=True)
    fake.add_playlist("Theirs", [4], owner="friend")
    fake.like([5, 6])
    library = {p.name: p for p in service.read_library()}
    assert {n: p.kind for n, p in library.items()} == {
        "Mine": "created", "Shared": "collaborative", "Theirs": "followed", "Spotify Liked Songs": "liked"}
    entries = library["Mine"].entries
    assert [e.track.title for e in entries] == ["Song 1", "Song 2", "Song 1"]
    assert len({e.handle for e in entries}) == 3
    assert entries[0].track.release_date == "1991-01-01" and entries[0].track.refs[0].id == "t1"
    assert library["Mine"].source.id == mine
    assert [t.title for t in library["Spotify Liked Songs"].tracks] == ["Song 6", "Song 5"]


# Changing, through pull and commit

def pulled(store, service):
    remote.pull(store, service)
    return {s.name: s.id for s in store.playlist_summaries()}


def push(store, service):
    report = remote.push(store, {"spotify": service})
    assert report.ok, report
    return report


def test_dedupe_sort_rename(store, fake, service):
    mix = fake.add_playlist("Mix", [3, 1, 3, 2])
    first_uid = fake.playlists[mix]["items"][0]["uid"]
    ids = pulled(store, service)
    changes.submit(store, *edits.plan_dedupe(store, [ids["Mix"]], level="recording"))
    changes.submit(store, *edits.plan_sort(store, ids["Mix"], ["title"]))
    changes.submit(store, *edits.plan_rename(store, ids["Mix"], "Mix 🎧"))
    push(store, service)
    assert fake.tracks_of(mix) == ["1", "2", "3"]
    assert first_uid in [i["uid"] for i in fake.playlists[mix]["items"]]  # moved, not re-added
    assert fake.playlists[mix]["name"] == "Mix 🎧"
    assert remote.pending_pushes(store, {"spotify": service}) == []


def test_merge_into_new_and_delete_sources(store, fake, service):
    a = fake.add_playlist("A", [1, 2])
    b = fake.add_playlist("B", [2, 3])
    ids = pulled(store, service)
    changes.submit(store, *edits.plan_merge(store, [ids["A"], ids["B"]], into_name="Both", delete_sources=True))
    push(store, service)
    [new] = [pid for pid, pl in fake.playlists.items() if pl["name"] == "Both"]
    assert fake.tracks_of(new) == ["1", "2", "3"] and new in fake.library
    assert a not in fake.library and b not in fake.library


def test_liked_songs_and_unfollow(store, fake, service):
    theirs = fake.add_playlist("Theirs", [4], owner="friend")
    fake.add_playlist("Mix", [7])
    fake.like([5])
    ids = pulled(store, service)
    changes.submit(store, *edits.plan_merge(store, [ids["Mix"]], into_id=ids["Spotify Liked Songs"]))
    changes.submit(store, *edits.plan_delete(store, [ids["Theirs"]]))
    push(store, service)
    assert sorted(i["uri"] for i in fake.liked) == ["spotify:track:t5", "spotify:track:t7"]
    assert theirs not in fake.library


# The probe

def test_probe_reports_what_works(fake):
    fake.add_playlist("Mine", [1, 2, 3])
    fake.add_playlist("Theirs", [4], owner="friend")
    fake.like([5])
    checks = {c.name: c for c in spotify_web_probe.probe(client(fake), write=True)}
    assert checks["List playlists"].detail == "2 playlists: 1 yours, 0 collaborative, 1 followed"
    assert checks["Read a followed playlist"].result == "ok"
    for name in ("Add tracks", "Remove one copy", "Move a track", "Rename", "Delete"):
        assert checks[name].result == "ok", checks[name]
    assert spotify_web_probe.summary(list(checks.values())) == "Everything Segue needs works with this Spotify session."
    assert [fake.playlists[p]["name"] for p in fake.library] == ["Mine", "Theirs"]


def test_probe_cleans_up_when_a_step_fails(fake):
    fake.add_playlist("Mine", [1, 2, 3])
    fake.fail_ops.add("moveItemsInPlaylist")
    checks = spotify_web_probe.probe(client(fake), write=True)
    assert checks[-1].name == "Clean up" and checks[-1].result == "ok"
    assert [fake.playlists[p]["name"] for p in fake.library] == ["Mine"]


def test_read_only_probe_changes_nothing(fake):
    fake.add_playlist("Mine", [1, 2, 3])
    spotify_web_probe.probe(client(fake), write=False)
    assert not any("spclient" in host for _, host in fake.calls)
