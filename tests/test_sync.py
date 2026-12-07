import pytest

from segue import changes, edits, remote, sync
from segue.connectors import qobuz, spotify_web
from segue.model import ServiceRef
from segue.web.server import App

from .fake_qobuz import FakeQobuz
from .fake_spotify_web import COOKIE, FakeSpotifyWeb


@pytest.fixture
def fq():
    return FakeQobuz()


@pytest.fixture
def fs():
    return FakeSpotifyWeb()


@pytest.fixture
def services(fq, fs):
    q = qobuz.QobuzService(qobuz.QobuzClient({"app_id": fq.app_id, "user_auth_token": fq.token}, fq,
                                             sleep=lambda s: None))
    s = spotify_web.SpotifyWebService(spotify_web.SpotifyWebClient({"sp_dc": COOKIE}, fs, sleep=lambda s: None,
                                                                   clock=lambda: fs.now))
    return {"qobuz": q, "spotify": s}


def read(store, services):
    """Pull both services, then match: Spotify song n is Qobuz song n, if Qobuz's catalogue has it."""
    for service in services.values():
        remote.pull(store, service)
    catalog = services["qobuz"].client.transport.catalog
    for track_id, spotify_id in store.db.execute(
            "SELECT track_id, service_id FROM track_refs WHERE service = 'spotify'").fetchall():
        n = spotify_id[1:]
        if n in catalog:
            store.add_ref(track_id, ServiceRef("qobuz", n), "isrc")


def pid(store, service, name):
    return next(s.id for s in store.playlist_summaries() if s.name == name and s.source.service == service)


def qobuz_songs(fq, name):
    playlist = next(p for p in fq.playlists.values() if p["name"] == name)
    return [int(e["track"]["id"]) for e in playlist["entries"]]


def run(store, services, include=()):
    read(store, services)
    result = sync.apply(store, services, set(include))
    assert result.push is None or result.push.ok, result.push
    return result


@pytest.fixture
def gym(store, fq, fs, services):
    """Spotify and Qobuz both have Gym; Qobuz is where the full playlists live."""
    fs.add_playlist("Gym", [1, 2, 3])
    fq.add_playlist("Gym", [1, 2, 9])
    fq.add_playlist("Only on Qobuz", [5])
    read(store, services)
    return sync.add_link(store, pid(store, "spotify", "Gym"), pid(store, "qobuz", "Gym"))


def test_suggest_pairs_same_names_and_liked_songs(store, fq, fs, services):
    fs.add_playlist("Gym 💪", [1])
    fs.add_playlist("Road trip", [2])
    fs.add_playlist("Someone's mix", [3], owner="other")
    fq.add_playlist("gym", [1])
    fs.like([4])
    fq.like([4])
    read(store, services)
    found = sync.suggest(store)
    assert found["main"] == "qobuz"
    by_name = {s["from"]["name"]: s for s in found["suggestions"]}
    assert by_name["Gym 💪"]["to"]["name"] == "gym" and by_name["Gym 💪"]["reason"] == "same name"
    assert by_name["Road trip"]["to"] is None and by_name["Road trip"]["reason"] == "only here"
    assert by_name["Someone's mix"]["from"]["kind"] == "followed"
    assert by_name[spotify_web.LIKED_NAME]["to"]["name"] == qobuz.LIKED_NAME
    sync.add_link(store, by_name["Gym 💪"]["from"]["id"], by_name["Gym 💪"]["to"]["id"])
    assert "Gym 💪" not in {s["from"]["name"] for s in sync.suggest(store)["suggestions"]}


def test_first_sync_only_adds(store, fq, fs, services, gym):
    result = run(store, services)
    assert result.synced == 1 and result.batch_id
    assert qobuz_songs(fq, "Gym") == [1, 2, 9, 3]  # 9 stays: missing on Spotify isn't a removal
    assert fs.tracks_of(next(p for p in fs.playlists if fs.playlists[p]["name"] == "Gym")) == ["1", "2", "3"]
    assert qobuz_songs(fq, "Only on Qobuz") == [5]  # not linked: left alone


def test_later_syncs_copy_additions_and_removals(store, fq, fs, services, gym):
    run(store, services)
    spotify_gym = next(p for p in fs.playlists if fs.playlists[p]["name"] == "Gym")
    fs._append(spotify_gym, ["spotify:track:t4"])
    fs.playlists[spotify_gym]["items"] = [i for i in fs.playlists[spotify_gym]["items"] if i["uri"] != "spotify:track:t1"]
    run(store, services)
    assert qobuz_songs(fq, "Gym") == [2, 9, 3, 4]
    # Removing a song on Qobuz (the main service) isn't copied back to Spotify: links go one way.
    qobuz_gym = next(p for p in fq.playlists if fq.playlists[p]["name"] == "Gym")
    fq.playlists[qobuz_gym]["entries"] = [e for e in fq.playlists[qobuz_gym]["entries"] if e["track"]["id"] != 2]
    run(store, services)
    assert fs.tracks_of(spotify_gym) == ["2", "3", "4"]
    assert qobuz_songs(fq, "Gym") == [9, 3, 4]  # and 2 doesn't come back


def test_songs_qobuz_lacks_stay_greyed_out(store, fq, fs, services, gym):
    run(store, services)
    spotify_gym = next(p for p in fs.playlists if fs.playlists[p]["name"] == "Gym")
    fs._append(spotify_gym, ["spotify:track:t50"])  # not in Qobuz's catalogue
    read(store, services)
    [p] = sync.plan(store, set(services))
    assert p.steps[0].unmatched == 1
    assert "1 not on Qobuz" in sync.describe(store, p)[0]
    sync.apply(store, services)
    assert qobuz_songs(fq, "Gym") == [1, 2, 9, 3]
    local = store.playlist_state(pid(store, "qobuz", "Gym"))
    assert len(local.entries) == 5  # kept in Segue's copy, greyed out
    run(store, services)
    assert len(store.playlist_state(pid(store, "qobuz", "Gym")).entries) == 5  # and not added twice


def test_copy_to_qobuz_creates_it_there_only(store, fq, fs, services):
    fs.add_playlist("Road trip", [1, 2])
    fq.add_playlist("Other", [3])
    read(store, services)
    remote.set_destinations(store, "qobuz,spotify", ("qobuz", "spotify"))
    link_id = sync.add_link(store, pid(store, "spotify", "Road trip"))
    [p] = sync.plan(store, set(services))
    assert p.create == [p for p in p.create] and len(p.create) == 2
    run(store, services)
    assert qobuz_songs(fq, "Road trip") == [1, 2]
    assert sum(1 for p in fs.playlists.values() if p["name"] == "Road trip") == 1  # not copied back to Spotify
    assert sync.get_link(store, link_id).to_id == pid(store, "qobuz", "Road trip")
    [p] = sync.plan(store, set(services))
    assert not p.changes


def test_undoing_a_sync_restores_the_baseline(store, fq, fs, services, gym):
    run(store, services)
    spotify_gym = next(p for p in fs.playlists if fs.playlists[p]["name"] == "Gym")
    fs._append(spotify_gym, ["spotify:track:t4"])
    result = run(store, services)
    assert qobuz_songs(fq, "Gym")[-1] == 4
    changes.undo(store, result.batch_id)
    assert remote.push(store, services).ok
    assert 4 not in qobuz_songs(fq, "Gym")
    read(store, services)
    [p] = sync.plan(store, set(services))
    assert p.steps[0].add  # proposed again: it's still new on Spotify


def test_big_removals_are_held(store, fq, fs, services):
    fs.add_playlist("Big", list(range(1, 31)))
    fq.add_playlist("Big", list(range(1, 31)))
    read(store, services)
    link_id = sync.add_link(store, pid(store, "spotify", "Big"), pid(store, "qobuz", "Big"))
    run(store, services)
    big = next(p for p in fs.playlists if fs.playlists[p]["name"] == "Big")
    fs.playlists[big]["items"] = fs.playlists[big]["items"][:18]
    result = run(store, services)
    assert result.held and "removes 12 songs" in result.held[0]
    assert len(qobuz_songs(fq, "Big")) == 30
    run(store, services, include=[link_id])
    assert len(qobuz_songs(fq, "Big")) == 18


def test_a_playlist_that_suddenly_reads_short_is_held(store, fq, fs, services):
    fs.add_playlist("Big", list(range(1, 21)))
    fq.add_playlist("Big", list(range(1, 21)))
    read(store, services)
    sync.add_link(store, pid(store, "spotify", "Big"), pid(store, "qobuz", "Big"))
    run(store, services)
    big = next(p for p in fs.playlists if fs.playlists[p]["name"] == "Big")
    fs.playlists[big]["items"] = fs.playlists[big]["items"][:2]
    read(store, services)
    [p] = sync.plan(store, set(services))
    assert "had 20 at the last sync" in p.held


def test_both_ways(store, fq, fs, services, gym):
    fs.add_playlist("Other", [9])  # so Segue knows song 9's Spotify ID
    sync.set_both_ways(store, gym, True)
    run(store, services)
    spotify_gym = next(p for p in fs.playlists if fs.playlists[p]["name"] == "Gym")
    assert fs.tracks_of(spotify_gym) == ["1", "2", "3", "9"]
    assert qobuz_songs(fq, "Gym") == [1, 2, 9, 3]


def test_deleting_a_linked_playlist(store, fq, fs, services, gym):
    run(store, services)
    qobuz_gym = next(p for p in fq.playlists if fq.playlists[p]["name"] == "Gym")
    fq.library.remove(qobuz_gym)
    del fq.playlists[qobuz_gym]
    result = run(store, services)
    assert "link ends" in result.ended[0]
    assert sync.links(store) == []
    assert any(p["name"] == "Gym" for p in fs.playlists.values())  # Spotify's is kept


def test_deletion_in_a_two_way_link_is_held(store, fq, fs, services, gym):
    sync.set_both_ways(store, gym, True)
    run(store, services)
    qobuz_gym = next(p for p in fq.playlists if fq.playlists[p]["name"] == "Gym")
    fq.library.remove(qobuz_gym)
    del fq.playlists[qobuz_gym]
    result = run(store, services)
    assert "deletes it on Spotify too" in result.held[0]
    assert any(p["name"] == "Gym" for p in fs.playlists.values())


def test_liked_songs(store, fq, fs, services):
    fs.like([1, 2])
    fq.like([2])
    read(store, services)
    sync.add_link(store, pid(store, "spotify", spotify_web.LIKED_NAME), pid(store, "qobuz", qobuz.LIKED_NAME))
    run(store, services)
    assert sorted(int(f["id"]) for f in fq.favorites) == [1, 2]


def test_duplicates_by_the_duplicate_setting_are_skipped(store, fq, fs, services, gym):
    from segue import dupes
    dupes.set_level(store, "song")
    fq.catalog["61"] = {**fq._track(61), "title": "Song 4", "version": "Remastered 2011",
                        "performer": {"name": "Artist 4"}}
    fq._append(next(p for p in fq.playlists if fq.playlists[p]["name"] == "Gym"), ["61"])
    fs._append(next(p for p in fs.playlists if fs.playlists[p]["name"] == "Gym"), ["spotify:track:t4"])
    read(store, services)
    [p] = sync.plan(store, set(services))
    assert p.steps[0].already == 1  # Qobuz has song 4 already, as a remaster
    assert len(p.steps[0].add) == 1  # only song 3 is added


def test_staged_changes_block_a_sync(store, fq, fs, services, gym):
    changes.submit(store, *edits.plan_rename(store, pid(store, "qobuz", "Only on Qobuz"), "X"), mode="safe")
    with pytest.raises(sync.SyncError, match="staged"):
        sync.apply(store, services)


def test_link_rules(store, fq, fs, services):
    fs.add_playlist("Theirs", [1], owner="other")
    fs.add_playlist("Mine", [1])
    fq.add_playlist("Mine", [1])
    fs.like([1])
    read(store, services)
    with pytest.raises(sync.SyncError, match="same service"):
        sync.add_link(store, pid(store, "spotify", "Mine"), pid(store, "spotify", "Theirs"))
    with pytest.raises(sync.SyncError, match="someone else's"):
        sync.add_link(store, pid(store, "qobuz", "Mine"), pid(store, "spotify", "Theirs"))
    with pytest.raises(sync.SyncError, match="one way"):
        sync.add_link(store, pid(store, "spotify", "Theirs"), pid(store, "qobuz", "Mine"), both=True)
    with pytest.raises(sync.SyncError, match="liked"):
        sync.add_link(store, pid(store, "spotify", spotify_web.LIKED_NAME), pid(store, "qobuz", "Mine"))
    sync.add_link(store, pid(store, "spotify", "Mine"), pid(store, "qobuz", "Mine"))
    with pytest.raises(sync.SyncError, match="already linked"):
        sync.add_link(store, pid(store, "qobuz", "Mine"), pid(store, "spotify", "Mine"))


def test_merging_tracks_updates_baselines(store, fq, fs, services, gym):
    run(store, services)
    link = sync.get_link(store, gym)
    before = sync.baseline(store, link.id)
    keep = max(before[1])
    drop = min(before[0])
    store.merge_tracks(keep, drop)
    after = sync.baseline(store, link.id)
    assert drop not in after[0] and keep in after[0]


def test_web_api(tmp_path, fq, fs, services):
    fs.add_playlist("Gym", [1, 2, 3])
    fq.add_playlist("Gym", [1])
    app = App(tmp_path / "segue.db", services=lambda: services)

    def call(method, path, body=None, **query):
        status, data = app.handle(method, "/api/" + path, query, body or {})
        assert status == 200, data
        return data

    with app.store() as store:
        read(store, services)
    found = call("GET", "sync/suggest")
    gym = next(s for s in found["suggestions"] if s["from"]["name"] == "Gym")
    assert call("POST", "sync/link", {"links": [{"from_id": gym["from"]["id"], "to_id": gym["to"]["id"]}]})["linked"] == 1
    info = call("GET", "sync")
    assert info["main"] == "qobuz" and info["links"][0]["to"]["name"] == "Gym"
    [p] = call("GET", "sync/plan")
    assert p["adds"] == 2 and p["changes"]
    result = call("POST", "sync/apply", {})
    assert result["done"] and result["push"]["ok"]
    assert qobuz_songs(fq, "Gym") == [1, 2, 3]
    assert call("GET", "sync")["links"][0]["last_synced"]
    call("POST", "sync/direction", {"id": info["links"][0]["id"], "both": True})
    call("POST", "sync/unlink", {"id": info["links"][0]["id"]})
    assert call("GET", "sync")["links"] == []


def test_a_quiet_sync_rests_on_the_last_change(store, fq, fs, services, gym):
    result = run(store, services)  # adds song 3 to Qobuz
    assert run(store, services).batch_id is None  # nothing to do
    assert sync.baseline(store, gym) is not None
    changes.undo(store, result.batch_id)
    assert sync.baseline(store, gym) is None  # both baselines went with the undone sync
