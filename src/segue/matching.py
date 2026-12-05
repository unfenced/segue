"""Matching songs across services, so the library has each song once.

Three passes, each remembering what it already looked up (``match_checks``), so running
it again only does new work:

1. **ISRCs.** Ask Spotify for the ISRC (the standard recording code) of every Spotify
   track that doesn't have one yet; Qobuz reads include them already.
2. **Same ISRC, same song.** Library tracks with the same ISRC are merged (this happens as
   each ISRC comes in).
3. **Search Qobuz** for songs that only Spotify has: by ISRC first, then by title, artist
   and length. A clear match is linked; a doubtful one becomes a suggestion for the user to
   accept or reject; no match is noted, and the song stays as it is (greyed out on Qobuz).

Searching Spotify's catalogue isn't possible yet (the web player's search isn't wired in),
so songs only on Qobuz get a Spotify link only through a shared ISRC.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from difflib import SequenceMatcher

from .dupes import core_title
from .model import ServiceRef, Track, normalize
from .store import Store

ACCEPT = 0.85  # link without asking
SUGGEST = 0.6  # ask the user

Progress = Callable[[str, int, int], None]  # (stage, done, total)


@dataclass
class MatchReport:
    isrcs_found: int = 0
    merged: int = 0
    linked: int = 0
    suggested: int = 0
    not_found: int = 0
    stopped: bool = False


def score(track: Track, candidate: Track) -> float:
    """How likely ``candidate`` is the same recording as ``track``, from 0 to 1."""
    if track.isrc and candidate.isrc and track.isrc == candidate.isrc:
        return 1.0
    a, b = core_title(track.title), core_title(candidate.title)
    title = 1.0 if a == b else SequenceMatcher(None, a, b).ratio()
    mine = {normalize(x) for x in track.artists}
    theirs = {normalize(x) for x in candidate.artists}
    if mine and theirs:
        artist = 1.0 if mine & theirs else max(
            SequenceMatcher(None, x, y).ratio() for x in mine for y in theirs)
    else:
        artist = 0.5
    if track.duration_ms and candidate.duration_ms:
        gap = abs(track.duration_ms - candidate.duration_ms)
        length = 1.0 if gap <= 3000 else 0.5 if gap <= 10000 else 0.0
    else:
        length = 0.5
    if artist < 0.6:
        return min(0.5, 0.5 * title + 0.3 * artist + 0.2 * length)
    total = 0.5 * title + 0.3 * artist + 0.2 * length
    # Live, remix, acoustic... on only one side: a different recording. Remastered: the same one.
    if _labels(track.title) != _labels(candidate.title):
        total -= 0.3
    return total


_DIFFERENT_RECORDING = ("live", "remix", "mix", "acoustic", "instrumental", "demo", "karaoke", "cover",
                        "orchestral", "unplugged", "session", "rework", "edit")


def _labels(title: str) -> set[str]:
    words = set(normalize(title).replace("(", " ").replace(")", " ").replace("-", " ")
                .replace("[", " ").replace("]", " ").split())
    return {w for w in _DIFFERENT_RECORDING if w in words}


def run(store: Store, services: dict, progress: Progress = lambda *a: None,
        stop: Callable[[], bool] = lambda: False) -> MatchReport:
    report = MatchReport()
    spotify, qobuz = services.get("spotify"), services.get("qobuz")

    if spotify is not None:
        todo = [row[0] for row in store.db.execute(
            "SELECT DISTINCT r.service_id FROM track_refs r JOIN tracks t ON t.id = r.track_id"
            " WHERE r.service = 'spotify' AND t.isrc IS NULL AND NOT EXISTS ("
            "   SELECT 1 FROM match_checks c WHERE c.track_id = t.id AND c.kind = 'isrc')")]
        for done, spotify_id in enumerate(todo, start=1):
            if stop():
                report.stopped = True
                return report
            progress("Getting recording codes (ISRCs) from Spotify", done, len(todo))
            row = store.db.execute("SELECT track_id FROM track_refs WHERE service = 'spotify' AND service_id = ?",
                                   (spotify_id,)).fetchone()
            if row is None:
                continue
            isrc = spotify.isrc(spotify_id)
            track_id = row[0]
            if isrc:
                report.isrcs_found += 1
                before = store.track_count()
                track_id = store.set_isrc(track_id, isrc)
                report.merged += before - store.track_count()
            store.mark_checked(track_id, "isrc", "found" if isrc else "none")

    if qobuz is not None:
        todo = [row[0] for row in store.db.execute(
            "SELECT t.id FROM tracks t WHERE NOT EXISTS ("
            "   SELECT 1 FROM track_refs r WHERE r.track_id = t.id AND r.service = 'qobuz')"
            " AND EXISTS (SELECT 1 FROM track_refs r WHERE r.track_id = t.id)"
            " AND NOT EXISTS (SELECT 1 FROM match_checks c WHERE c.track_id = t.id AND c.kind = 'qobuz')"
            " ORDER BY t.id")]
        for done, track_id in enumerate(todo, start=1):
            if stop():
                report.stopped = True
                return report
            progress("Searching Qobuz for songs only Spotify has", done, len(todo))
            if store.db.execute("SELECT 1 FROM tracks WHERE id = ?", (track_id,)).fetchone() is None:
                continue  # merged away earlier in this run
            _search_one(store, qobuz, store.get_track(track_id), report)
    progress("Done", 1, 1)
    return report


def _search_one(store: Store, service, track: Track, report: MatchReport) -> None:
    candidates: list[Track] = []
    if track.isrc:
        candidates = [c for c in service.search(track.isrc, 10) if c.isrc == track.isrc]
    if not candidates:
        artist = track.artists[0] if track.artists else ""
        candidates = service.search(f"{core_title(track.title)} {artist}".strip(), 10)
    best, best_score = None, 0.0
    for candidate in candidates:
        s = score(track, candidate)
        if s > best_score:
            best, best_score = candidate, s
    if best is not None and best_score >= ACCEPT:
        before = store.track_count()
        matched_by = "isrc" if track.isrc and best.isrc == track.isrc else "search"
        track_id = store.add_ref(track.id, best.refs[0], matched_by, round(best_score, 3))
        report.merged += before - store.track_count()
        report.linked += 1
        store.mark_checked(track_id, service.name, "found")
    elif best is not None and best_score >= SUGGEST:
        with store.transaction():
            store.db.execute(
                "INSERT OR REPLACE INTO match_suggestions (track_id, service, service_id, score, title, artists,"
                " album, duration_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (track.id, service.name, best.refs[0].id, round(best_score, 3), best.title,
                 json.dumps(best.artists), best.album, best.duration_ms))
        report.suggested += 1
        store.mark_checked(track.id, service.name, "review")
    else:
        report.not_found += 1
        store.mark_checked(track.id, service.name, "none")


# Suggestions

def suggestions(store: Store) -> list[dict]:
    rows = store.db.execute("SELECT * FROM match_suggestions ORDER BY score DESC, track_id").fetchall()
    out = []
    for row in rows:
        track = store.get_track(row["track_id"])
        out.append({
            "track_id": row["track_id"], "service": row["service"], "score": row["score"],
            "title": track.title, "artists": track.artists, "album": track.album, "duration_ms": track.duration_ms,
            "candidate": {"id": row["service_id"], "title": row["title"], "artists": json.loads(row["artists"] or "[]"),
                          "album": row["album"], "duration_ms": row["duration_ms"]},
        })
    return out


def decide(store: Store, track_id: int, service: str, accept: bool) -> None:
    row = store.db.execute("SELECT * FROM match_suggestions WHERE track_id = ? AND service = ?",
                           (track_id, service)).fetchone()
    if row is None:
        raise ValueError("that suggestion is gone; run matching again")
    with store.transaction():
        store.db.execute("DELETE FROM match_suggestions WHERE track_id = ? AND service = ?", (track_id, service))
        if accept:
            url = f"https://open.qobuz.com/track/{row['service_id']}" if service == "qobuz" else None
            kept = store.add_ref(track_id, ServiceRef(service, row["service_id"], url), "manual", row["score"])
            store.mark_checked(kept, service, "found")
        else:
            store.mark_checked(track_id, service, "none")
