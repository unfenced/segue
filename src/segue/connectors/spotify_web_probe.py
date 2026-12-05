"""`segue spotify probe`: find out what Segue can do with your Spotify web-player session.

Reads first: your profile, your playlists, one of your own and one you follow, and Liked
Songs. Then, if allowed, it tests changes on a temporary private playlist, which it deletes
again at the end, even when a step fails: add tracks (one twice), remove just one copy,
move a track to the front (and check it keeps its date added), rename, and delete.
"""

from __future__ import annotations

from collections.abc import Callable

from .common import Check
from .spotify_web import SpotifyWebClient, SpotifyWebError, _track_uri

TEST_NAME = "Segue test (safe to delete)"


def _ids(items: list[dict]) -> list[str]:
    return [_track_uri(i).rsplit(":", 1)[1] for i in items]


def probe(client: SpotifyWebClient, write: bool, report: Callable[[Check], None] = lambda c: None) -> list[Check]:
    checks: list[Check] = []

    def note(name: str, result: str, detail: str) -> None:
        check = Check(name, result, detail)
        checks.append(check)
        report(check)

    try:
        me = client.me()
        note("Connect", "ok", f"signed in as {me.get('name') or me['username']}")
    except SpotifyWebError as e:
        note("Connect", "error", str(e))
        return checks

    try:
        playlists = client.playlists()
    except SpotifyWebError as e:
        note("List playlists", "error", str(e))
        return checks
    mine = [p for p in playlists if p["owner"] == me["username"]]
    followed = [p for p in playlists if p["owner"] != me["username"] and not p["editable"]]
    note("List playlists", "ok", f"{len(playlists)} playlists: {len(mine)} yours, "
                                 f"{len(playlists) - len(mine) - len(followed)} collaborative, {len(followed)} followed")

    sample: list[str] = []
    for label, group in (("Read your playlist", mine), ("Read a followed playlist", followed)):
        if not group:
            note(label, "skipped", "no such playlists")
            continue
        try:
            _, items = client.playlist_items(group[0]["id"])
            with_uid = sum(1 for i in items if i.get("uid"))
            note(label, "ok", f"{len(items)} tracks from {group[0]['name']!r}, {with_uid} with their own entry ID")
            sample += _ids(items)
        except SpotifyWebError as e:
            note(label, "error", str(e))

    try:
        liked = client.liked()
        note("Read Liked Songs", "ok", f"{len(liked)} liked songs")
        sample = _ids(liked) + sample
    except SpotifyWebError as e:
        note("Read Liked Songs", "error", str(e))

    if not write:
        note("Change playlists", "skipped", "read-only probe")
        return checks
    unique = list(dict.fromkeys(sample))
    if len(unique) < 3:
        note("Change playlists", "skipped", "need at least three tracks from your library to test with")
        return checks

    a, b, c = unique[:3]
    created = None
    deleted = False
    try:
        created = client.create(TEST_NAME)
        note("Create a playlist", "ok", f"made playlist {TEST_NAME!r}")

        client.add(created, [a, b])
        client.add(created, [a])
        items = _read(client, created, 3)
        if _ids(items) != [a, b, a] or len({i.get("uid") for i in items}) != 3:
            note("Add tracks", "error", f"expected 3 entries in order, read back {len(items)}")
            return checks
        note("Add tracks", "ok", "added 3 tracks, one of them twice; each entry has its own ID")

        client.remove(created, [items[2]["uid"]])
        items = _read(client, created, 2)
        note("Remove one copy", "ok" if _ids(items) == [a, b] else "error",
             "removed just one copy of the duplicated track" if _ids(items) == [a, b]
             else f"expected 2 tracks left, read back {len(items)}")

        client.add(created, [c])
        items = _read(client, created, 3)
        added = (items[-1].get("addedAt") or {}).get("isoString")
        client.move(created, [items[-1]["uid"]], before_uid=items[0]["uid"])
        items = _read(client, created, 3, lambda its: _ids(its)[:1] == [c])
        if _ids(items) != [c, a, b]:
            note("Move a track", "error", "the order after moving wasn't what was asked for")
        elif (items[0].get("addedAt") or {}).get("isoString") == added:
            note("Move a track", "ok", "moved a track to the front; its date added stayed the same")
        else:
            note("Move a track", "no", "moving worked, but the track got a new date added")

        client.update(created, name=f"{TEST_NAME} (renamed)", description="Made by segue spotify probe")
        details, _ = client.playlist_items(created)
        renamed = details.get("name") == f"{TEST_NAME} (renamed)"
        note("Rename", "ok" if renamed else "error", "renamed the playlist" if renamed else "the name didn't change")

        client.remove_from_library([f"spotify:playlist:{created}"])
        deleted = True
        still = any(p["id"] == created for p in client.playlists())
        note("Delete", "error" if still else "ok", "the test playlist is still in your library" if still
             else "deleted the test playlist")
    except SpotifyWebError as e:
        note("Change playlists", "error", str(e))
    finally:
        if created and not deleted:
            try:
                client.remove_from_library([f"spotify:playlist:{created}"])
                note("Clean up", "ok", "deleted the test playlist")
            except SpotifyWebError as e:
                note("Clean up", "error", f"couldn't delete {TEST_NAME!r}; please delete it yourself ({e})")
    return checks


def _read(client: SpotifyWebClient, playlist_id: str, count: int, done=None, tries: int = 4) -> list[dict]:
    _, items = client.playlist_items(playlist_id)
    for _ in range(tries - 1):
        if len(items) == count and (done is None or done(items)):
            break
        client.sleep(1.5)
        _, items = client.playlist_items(playlist_id)
    return items


def summary(checks: list[Check]) -> str:
    errors = [c for c in checks if c.result == "error"]
    if errors:
        return "Some checks failed: " + "; ".join(c.name for c in errors) + ". See above."
    if any(c.name == "Delete" and c.result == "ok" for c in checks):
        return "Everything Segue needs works with this Spotify session."
    return "Reading works. Run without --read-only to test changes too."
