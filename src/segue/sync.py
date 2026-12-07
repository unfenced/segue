"""Linked playlists across services, kept in step by syncing.

A **link** says: copy what changes in playlist A (say Spotify *Gym*) into playlist B (Qobuz
*Gym*). By default only one way, into your **main service**, the one that should hold your
full playlists. A link can also go both ways. Playlists without a link are left alone, so a
playlist you make on Qobuz stays on Qobuz unless you link it.

A sync compares each playlist with what it held after the previous sync (the **baseline**):

- A song added to A since then is added to B, at the end, unless B already has it (or a
  duplicate of it, by your duplicate setting). Songs B can't play stay in B's copy in Segue,
  greyed out, like any unmatched song.
- A song removed from A since then is removed from B. Songs that are simply missing from A,
  or that you removed from B yourself, are never touched.
- The first sync of a link only adds: B gets A's songs that it doesn't have.
- If B doesn't exist yet, it's created (a copy of A, for transfers).

Safety, following SongMirror's guards: a link whose sync would remove many songs, or whose
playlist suddenly reads far shorter than last time (a failed read must never look like a
deletion), or that would delete a playlist, is **held** until you include it explicitly.

A sync is written right away, as one change that can be undone like a recent auto-mode
change. Undoing it also makes the next sync compare with the baseline from before it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from . import changes, dupes, remote
from .model import EntryState, PlaylistState
from .ops import AddEntries, CreatePlaylist, DeletePlaylist, Operation, RemovePositions
from .select import name_key
from .store import Store

EDITABLE = ("created", "collaborative", "liked")
REMOVE_CAP = 10          # more removals than this (and than a quarter of the playlist) are held
COLLAPSE_MIN = 10        # a playlist this big at the last sync…
COLLAPSE_FACTOR = 0.5    # …that now reads less than half that size is held


class SyncError(ValueError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# Links

@dataclass
class Link:
    id: int
    from_id: int
    from_service: str
    to_id: int | None
    to_service: str
    both: bool
    created_at: str


def links(store: Store) -> list[Link]:
    rows = store.db.execute("SELECT id, from_id, from_service, to_id, to_service, both_ways, created_at"
                            " FROM sync_links ORDER BY id")
    return [Link(r[0], r[1], r[2], r[3], r[4], bool(r[5]), r[6]) for r in rows]


def get_link(store: Store, link_id: int) -> Link:
    found = [l for l in links(store) if l.id == link_id]
    if not found:
        raise SyncError(f"no link {link_id}")
    return found[0]


def service_of(store: Store, playlist_id: int) -> str | None:
    state = store.playlist_state(playlist_id)
    if state is not None and state.source is not None:
        return state.source.service
    linked = [svc for _, svc, _, _ in store.remote_links(playlist_id)]
    return linked[0] if linked else None


def main_service(store: Store) -> str:
    """The service that should hold your full playlists: where links point by default."""
    value = store.get_setting("sync_main")
    if value:
        return value
    dest = remote.destinations(store)
    return "qobuz" if "qobuz" in dest or not dest else dest[0]


def set_main_service(store: Store, service: str, known: tuple[str, ...]) -> None:
    if service not in known:
        raise SyncError(f"unknown service {service!r}; choose from {', '.join(known)}")
    store.set_setting("sync_main", service)


def add_link(store: Store, from_id: int, to_id: int | None = None, to_service: str | None = None,
             both: bool = False) -> int:
    """Link two playlists; ``to_id=None`` creates the second one on ``to_service`` at the next sync."""
    source = store.playlist_state(from_id)
    if source is None:
        raise SyncError(f"no playlist {from_id}")
    from_service = service_of(store, from_id)
    if from_service is None:
        raise SyncError(f"{source.name!r} isn't on a service; only playlists from a service can be linked")
    if to_id is not None:
        target = store.playlist_state(to_id)
        if target is None:
            raise SyncError(f"no playlist {to_id}")
        to_service = service_of(store, to_id)
        if to_service is None:
            raise SyncError(f"{target.name!r} isn't on a service yet; commit it first")
        if to_service == from_service:
            raise SyncError("both playlists are on the same service; link playlists on different services")
        if target.kind not in EDITABLE:
            raise SyncError(f"{target.name!r} is someone else's playlist; Segue can't add songs to it")
        if (source.kind == "liked") != (target.kind == "liked"):
            raise SyncError("liked songs can only be linked to liked songs (favorites) on the other service")
        if both and source.kind not in EDITABLE:
            raise SyncError(f"{source.name!r} is someone else's playlist, so it can only be copied one way")
    elif to_service is None:
        to_service = main_service(store)
    elif source.kind == "liked":
        raise SyncError("liked songs can only be linked to the liked songs on the other service")
    if to_service == from_service:
        raise SyncError("both playlists are on the same service; link playlists on different services")
    for link in links(store):
        if link.from_id == from_id and link.to_service == to_service:
            raise SyncError(f"{source.name!r} is already linked to a playlist on {to_service.capitalize()}")
        if to_id is not None and {link.from_id, link.to_id} == {from_id, to_id}:
            raise SyncError("these playlists are already linked")
    with store.transaction():
        cur = store.db.execute(
            "INSERT INTO sync_links (from_id, from_service, to_id, to_service, both_ways, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)", (from_id, from_service, to_id, to_service, int(both), _now()))
    return cur.lastrowid


def remove_link(store: Store, link_id: int) -> None:
    get_link(store, link_id)
    with store.transaction():
        store.db.execute("DELETE FROM sync_baselines WHERE link_id = ?", (link_id,))
        store.db.execute("DELETE FROM sync_links WHERE id = ?", (link_id,))


def set_both_ways(store: Store, link_id: int, both: bool) -> None:
    link = get_link(store, link_id)
    source = store.playlist_state(link.from_id)
    if both and source is not None and source.kind not in EDITABLE:
        raise SyncError(f"{source.name!r} is someone else's playlist, so it can only be copied one way")
    with store.transaction():
        store.db.execute("UPDATE sync_links SET both_ways = ? WHERE id = ?", (int(both), link_id))


def link_targets(store: Store) -> dict[int, str]:
    """``{playlist_id: service}`` for playlists a link created: they go only to that service."""
    return dict(store.db.execute("SELECT to_id, to_service FROM sync_links WHERE to_id IS NOT NULL").fetchall())


# Suggestions

def suggest(store: Store, main: str | None = None) -> dict:
    """Playlists on other services that could be linked into the main service.

    Each is paired with the main-service playlist of the same name (ignoring case, emoji and
    copy markers), or with nothing (a new copy would be made). Liked songs pair with liked songs.
    """
    main = main or main_service(store)
    summaries = store.playlist_summaries()
    service = {s.id: (s.source.service if s.source else None) for s in summaries}
    linked = {(l.from_id, l.to_service) for l in links(store)}
    targets = [s for s in summaries if service[s.id] == main and s.kind in ("created", "collaborative")]
    liked = next((s for s in summaries if service[s.id] == main and s.kind == "liked"), None)
    by_name: dict[str, object] = {}
    for t in sorted(targets, key=lambda t: -t.track_count):
        by_name.setdefault(name_key(t.name), t)
    out = []
    for s in summaries:
        if service[s.id] in (None, main) or (s.id, main) in linked:
            continue
        if s.kind == "liked":
            to, reason = liked, "liked"
            if to is None:
                continue
        else:
            to = by_name.get(name_key(s.name))
            reason = "same name" if to else "only here"
        out.append({"from": {"id": s.id, "name": s.name, "tracks": s.track_count, "kind": s.kind,
                             "service": service[s.id]},
                    "to": {"id": to.id, "name": to.name, "tracks": to.track_count} if to else None,
                    "reason": reason})
    out.sort(key=lambda x: ({"liked": 0, "same name": 1, "only here": 2}[x["reason"]], x["from"]["name"].lower()))
    return {"main": main, "suggestions": out,
            "targets": [{"id": t.id, "name": t.name, "tracks": t.track_count} for t in targets]}


# Baselines

def _pack(ids) -> str:
    return "," + ",".join(str(i) for i in sorted(set(ids))) + ","


def _unpack(text: str) -> set[int]:
    return {int(i) for i in text.strip(",").split(",") if i}


def baseline(store: Store, link_id: int) -> tuple[set[int], set[int]] | None:
    """What both playlists held after the last sync that still counts (not undone)."""
    row = store.db.execute(
        "SELECT s.from_ids, s.to_ids FROM sync_baselines s LEFT JOIN batches b ON b.id = s.batch_id"
        " WHERE s.link_id = ? AND (s.batch_id IS NULL OR b.status = 'committed') ORDER BY s.id DESC LIMIT 1",
        (link_id,)).fetchone()
    return (_unpack(row[0]), _unpack(row[1])) if row else None


def last_synced(store: Store, link_id: int) -> str | None:
    row = store.db.execute(
        "SELECT s.synced_at FROM sync_baselines s LEFT JOIN batches b ON b.id = s.batch_id"
        " WHERE s.link_id = ? AND (s.batch_id IS NULL OR b.status = 'committed') ORDER BY s.id DESC LIMIT 1",
        (link_id,)).fetchone()
    return row[0] if row else None


def _record_baseline(store: Store, link: Link, batch_id: int | None) -> None:
    source = store.playlist_state(link.from_id)
    target = store.playlist_state(link.to_id) if link.to_id else None
    if source is None or target is None:
        return
    if batch_id is None:
        # Nothing changed, so this baseline rests on the sync that last did: undoing that one
        # must take this one with it.
        row = store.db.execute(
            "SELECT s.batch_id FROM sync_baselines s LEFT JOIN batches b ON b.id = s.batch_id"
            " WHERE s.link_id = ? AND (s.batch_id IS NULL OR b.status = 'committed') ORDER BY s.id DESC LIMIT 1",
            (link.id,)).fetchone()
        batch_id = row[0] if row else None
    with store.transaction():
        store.db.execute(
            "INSERT INTO sync_baselines (link_id, batch_id, from_ids, to_ids, synced_at) VALUES (?, ?, ?, ?, ?)",
            (link.id, batch_id, _pack(source.track_ids), _pack(target.track_ids), _now()))
        store.db.execute(  # keep the last 20 per link: enough to undo through
            "DELETE FROM sync_baselines WHERE link_id = ? AND id NOT IN"
            " (SELECT id FROM sync_baselines WHERE link_id = ? ORDER BY id DESC LIMIT 20)", (link.id, link.id))


# Planning

@dataclass
class Step:
    """Changes to one playlist of a link."""

    playlist_id: int
    service: str
    name: str
    add: list[int] = field(default_factory=list)
    remove_positions: list[int] = field(default_factory=list)
    unmatched: int = 0       # songs added that the service has no ID for (greyed out there)
    already: int = 0         # songs skipped because a duplicate of them is already there


@dataclass
class LinkPlan:
    link: Link
    from_name: str
    to_name: str
    steps: list[Step] = field(default_factory=list)
    create: list[int] | None = None   # songs for a new playlist on the target service
    create_unmatched: int = 0
    delete: int | None = None         # a playlist to delete (deletion copied over, two-way links)
    ends: str | None = None           # the link ends, and why
    held: str | None = None           # needs explicit inclusion, and why
    waiting: str | None = None        # can't sync now (a service isn't connected)

    @property
    def changes(self) -> bool:
        return bool(self.create is not None or self.delete is not None
                    or any(s.add or s.remove_positions for s in self.steps))


def plan(store: Store, connected: set[str] | None = None) -> list[LinkPlan]:
    """What a sync would do now, from Segue's copy of each library (read them first)."""
    level = dupes.level(store)
    key = dupes.key_function(store, "recording" if level == "exact" else level)
    plans = []
    for link in links(store):
        source = store.playlist_state(link.from_id)
        target = store.playlist_state(link.to_id) if link.to_id else None
        from_label = _label(link.from_service)
        to_label = _label(link.to_service)
        p = LinkPlan(link, source.name if source else "(deleted)",
                     target.name if target else (source.name if source and not link.to_id else "(deleted)"))
        plans.append(p)
        missing = [s for s in (link.from_service, link.to_service) if connected is not None and s not in connected]
        if missing:
            p.waiting = f"connect {_label(missing[0])} to sync this"
            continue
        base = baseline(store, link.id)
        if source is None:
            if link.both and target is not None and base is not None:
                p.delete = link.to_id
                p.held = f"{p.from_name!r} was deleted on {from_label}; this deletes {p.to_name!r} on {to_label} too"
                p.from_name = p.to_name
            else:
                p.ends = f"the {from_label} playlist was deleted, so the link ends; the {to_label} one is kept"
            continue
        if target is None:
            if link.to_id is None or base is None:
                p.create = list(dict.fromkeys(source.track_ids))
                p.create_unmatched = _unmatched(store, p.create, link.to_service)
            elif link.both:
                p.delete = link.from_id
                p.held = f"{source.name!r} was deleted on {to_label}; this deletes it on {from_label} too"
            else:
                p.ends = f"the {to_label} copy was deleted, so the link ends; the {from_label} one is kept"
            continue
        if target.kind not in EDITABLE:
            p.ends = f"{target.name!r} on {to_label} can't be changed by you any more"
            continue
        if link.both and source.kind not in EDITABLE:
            p.ends = f"{source.name!r} on {from_label} can't be changed by you any more"
            continue
        from_now, to_now = set(source.track_ids), set(target.track_ids)
        if base is None:
            common = from_now & to_now
            base = (common, common)
        for state, then, label in ((source, base[0], from_label), (target, base[1], to_label)):
            now = len(set(state.track_ids))
            if len(then) >= COLLAPSE_MIN and now < len(then) * COLLAPSE_FACTOR:
                p.held = (f"{state.name!r} on {label} has {now} songs, but had {len(then)} at the last sync. "
                          "If that's right, include it; if not, read the library again first")
        p.steps.append(_step(store, source, target, base[0], base[1], link.to_id, link.to_service, key))
        if link.both:
            p.steps.append(_step(store, target, source, base[1], base[0], link.from_id, link.from_service, key))
        for step in p.steps:
            n = len(step.remove_positions)
            size = len(store.playlist_state(step.playlist_id).entries)
            if n > REMOVE_CAP and n > size // 4 and not p.held:
                p.held = f"this removes {n} songs from {step.name!r} on {_label(step.service)}"
    return plans


def _step(store: Store, source: PlaylistState, target: PlaylistState, source_then: set[int],
          target_then: set[int], target_id: int, service: str, key) -> Step:
    step = Step(target_id, service, target.name)
    target_ids = set(target.track_ids)
    keys = {key(e) for e in target.entries}
    for track_id in dict.fromkeys(source.track_ids):
        if track_id in source_then or track_id in target_ids:
            continue
        k = key(EntryState(track_id))
        if k in keys:
            step.already += 1
            continue
        keys.add(k)
        step.add.append(track_id)
    removed = source_then - set(source.track_ids)
    readded = target_ids - target_then  # added to the target since: keep it
    step.remove_positions = [i for i, e in enumerate(target.entries) if e.track_id in removed and e.track_id not in readded]
    step.unmatched = _unmatched(store, step.add, service)
    return step


def _unmatched(store: Store, track_ids: list[int], service: str) -> int:
    return sum(1 for t in track_ids if store.get_track(t).ref(service) is None)


def _label(service: str) -> str:
    return {"qobuz": "Qobuz", "spotify": "Spotify"}.get(service, service.capitalize())


def describe(store: Store, p: LinkPlan) -> list[str]:
    label = changes.track_label(store)
    lines = []
    if p.waiting:
        return [p.waiting]
    if p.ends:
        return [p.ends[0].upper() + p.ends[1:] + "."]
    if p.delete is not None:
        state = store.playlist_state(p.delete)
        lines.append(f"Delete {state.name!r} on {_label(service_of(store, p.delete) or '')}")
    if p.create is not None:
        extra = f"; {p.create_unmatched} of them aren't on {_label(p.link.to_service)}" if p.create_unmatched else ""
        lines.append(f"Create {p.from_name!r} on {_label(p.link.to_service)} with {_songs(len(p.create))}{extra}")
    for s in p.steps:
        where = _label(s.service)
        if s.add:
            titles = ", ".join(label(t) for t in s.add[:3]) + (f" and {len(s.add) - 3} more" if len(s.add) > 3 else "")
            extra = f" ({s.unmatched} not on {where}, kept greyed out)" if s.unmatched else ""
            lines.append(f"Add {_songs(len(s.add))} to {s.name!r} on {where}{extra}: {titles}")
        if s.remove_positions:
            state = store.playlist_state(s.playlist_id)
            removed = [state.entries[i].track_id for i in s.remove_positions]
            titles = ", ".join(label(t) for t in removed[:3]) + (f" and {len(removed) - 3} more" if len(removed) > 3 else "")
            lines.append(f"Remove {_songs(len(removed))} from {s.name!r} on {where}: {titles}")
        if s.already:
            lines.append(f"Skip {_songs(s.already)} that {s.name!r} on {where} already has in another version")
    return lines


def _songs(n: int) -> str:
    return f"{n} song" if n == 1 else f"{n} songs"


def to_dict(store: Store, p: LinkPlan) -> dict:
    return {"link": p.link.id, "from": p.from_name, "to": p.to_name, "from_service": p.link.from_service,
            "to_service": p.link.to_service, "both": p.link.both, "lines": describe(store, p),
            "changes": p.changes, "held": p.held, "ends": p.ends, "waiting": p.waiting,
            "adds": sum(len(s.add) for s in p.steps) + len(p.create or []),
            "removes": sum(len(s.remove_positions) for s in p.steps)}


# Applying

@dataclass
class SyncResult:
    batch_id: int | None = None
    synced: int = 0
    ended: list[str] = field(default_factory=list)
    held: list[str] = field(default_factory=list)
    push: remote.PushReport | None = None


def chosen(plans: list[LinkPlan], include: set[int] = frozenset()) -> list[LinkPlan]:
    """The plans a sync carries out: everything that can run, minus what's held (unless included)."""
    return [p for p in plans if not p.waiting and (not p.held or p.link.id in include)]


def _entry(store: Store, track_id: int, service: str) -> EntryState:
    """A new entry, carrying the track's ID on the service it's for (as a read from there would)."""
    ref = store.get_track(track_id).ref(service)
    return EntryState(track_id, ref_service=service, ref_id=ref.id) if ref else EntryState(track_id)


def apply(store: Store, services: dict, include: set[int] = frozenset()) -> SyncResult:
    """Sync every link now, from Segue's copy of the libraries, and write the result to the services."""
    if changes.staged_changes(store):
        raise SyncError("you have staged changes; commit or discard them before syncing")
    plans = plan(store, set(services))
    todo = chosen(plans, include)
    result = SyncResult(held=[f"{p.from_name}: {p.held}" for p in plans if p.held and p.link.id not in include])
    ops: list[Operation] = []
    creates: list[tuple[Link, int]] = []
    for p in todo:
        if p.ends:
            continue
        if p.delete is not None:
            ops.append(DeletePlaylist(p.delete))
        if p.create is not None:
            source = store.playlist_state(p.link.from_id)
            creates.append((p.link, len(ops)))
            ops.append(CreatePlaylist(source.name, source.description,
                                      tuple(_entry(store, t, p.link.to_service) for t in p.create)))
        for s in p.steps:
            if s.remove_positions:
                ops.append(RemovePositions(s.playlist_id, tuple(s.remove_positions)))
            if s.add:
                ops.append(AddEntries(s.playlist_id, tuple(_entry(store, t, s.service) for t in s.add)))
    if ops:
        names = [p.from_name for p in todo if p.changes]
        what = repr(names[0]) if len(names) == 1 else f"{len(names)} playlists"
        result.batch_id, _ = changes.submit(store, f"sync {what}", ops, mode="auto")
        with store.transaction():
            for link, seq in creates:
                row = store.db.execute("SELECT playlist_id FROM operations WHERE batch_id = ? AND seq = ?",
                                       (result.batch_id, seq)).fetchone()
                store.db.execute("UPDATE sync_links SET to_id = ? WHERE id = ?", (row[0], link.id))
                link.to_id = row[0]
        result.push = remote.push(store, services)
    for p in todo:
        if p.ends or p.delete is not None:
            result.ended.append(f"{p.from_name}: {p.ends or 'deleted on both services'}")
            remove_link(store, p.link.id)
        elif result.push is None or result.push.ok:
            _record_baseline(store, p.link, result.batch_id if p.changes else None)
            result.synced += 1
    return result
