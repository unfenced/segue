"""Editing playlists in place on services that give every playlist entry its own ID.

Qobuz (``playlist_track_id``) and Spotify's web player (``uid``) both do. That lets Segue
remove exactly the copy you removed and move entries instead of re-adding them, so every
track that stays keeps its "date added" and the playlist keeps its link and followers.

A service subclasses :class:`EntryService` and implements the small ``_`` hooks; ``write``
does the rest: remove what's gone, append what's new, read back to learn the new entries'
IDs, then move entries into the target order.
"""

from __future__ import annotations

from collections.abc import Callable

from ..model import PlaylistState

TrackLookup = Callable[[int, str | None, str | None], str | None]


class EntryService:
    name = ""
    display = ""
    liked_id = "@liked"

    # Hooks for the service

    def _items(self, remote_id: str) -> tuple[dict, list[tuple[str, str]]]:
        """The playlist's details (at least "name") and its entries as (entry ID, track ID), in order."""
        raise NotImplementedError

    def _create(self, name: str, description: str) -> str:
        raise NotImplementedError

    def _update(self, remote_id: str, name: str, description: str) -> None:
        raise NotImplementedError

    def _delete(self, remote_id: str, kind: str) -> None:
        raise NotImplementedError

    def _remove_entries(self, remote_id: str, handles: list[str]) -> None:
        raise NotImplementedError

    def _append(self, remote_id: str, track_ids: list[str]) -> None:
        raise NotImplementedError

    def _move(self, remote_id: str, handles: list[str], index: int, before: str | None) -> None:
        """Move a run of entries so it starts at ``index``, i.e. just before entry ``before``."""
        raise NotImplementedError

    def _favorite(self, track_ids: list[str]) -> None:
        raise NotImplementedError

    def _unfavorite(self, track_ids: list[str]) -> None:
        raise NotImplementedError

    def _create_name(self, name: str) -> str:
        """The name to create a playlist with (Qobuz drops names with emoji on create)."""
        return name

    def _after_rename(self, remote_id: str, name: str) -> list[str]:
        """Check a rename took; return notes."""
        return []

    def wait(self) -> None:
        """Pause briefly while the service still serves a cached copy of a playlist."""

    # The shared logic

    def write(self, remote_id: str | None, remote: PlaylistState | None, target: PlaylistState | None,
              track_id: TrackLookup) -> tuple[str | None, list[str]]:
        """Make the service's playlist look like ``target``. Returns its (possibly new) ID and notes.

        ``remote`` is what the service had at the last read; ``track_id(track_id, ref_service,
        ref_id)`` gives the service's track ID for a library track, or None if it has no match.
        """
        notes: list[str] = []
        kind = (target or remote).kind
        if target is None:
            if kind != "liked":
                self._delete(remote_id, kind)
            return None, notes
        if kind == "liked":
            return self.liked_id, self._write_liked(remote, target, track_id)

        if remote_id is None:
            created_name = self._create_name(target.name)
            remote_id = self._create(created_name, target.description or "")
            remote = PlaylistState(created_name, target.description, entries=(), kind=target.kind)
        notes += self._write_details(remote_id, remote, target)

        target_handles = {e.handle for e in target.entries if e.handle}
        remote_handles = [e.handle for e in remote.entries if e.handle]
        drop = [h for h in remote_handles if h not in target_handles]
        if drop:
            self._remove_entries(remote_id, drop)
        kept = set(remote_handles) - set(drop)

        to_add: list[int] = []  # target positions of entries the service doesn't have yet
        add_ids: list[str] = []
        unmatched = 0
        for position, entry in enumerate(target.entries):
            if entry.handle in kept:
                continue
            service_id = track_id(entry.track_id, entry.ref_service, entry.ref_id)
            if service_id is None:
                unmatched += 1
                continue
            to_add.append(position)
            add_ids.append(service_id)
        if add_ids:
            self._append(remote_id, add_ids)
        if unmatched:
            notes.append(f"{unmatched} track{'s' if unmatched != 1 else ''} have no match on {self.display} "
                         "yet; they stay in Segue's copy")

        # Read back to learn the new entries' IDs (paired with target positions by track ID,
        # in order), then put everything in the target order.
        items = self._read_settled(remote_id, expected=len(kept) + len(add_ids))
        current = [handle for handle, _ in items]
        fresh: dict[str, list[str]] = {}
        for handle, service_id in items:
            if handle not in kept:
                fresh.setdefault(service_id, []).append(handle)
        assigned = {}
        for position, service_id in zip(to_add, add_ids):
            if fresh.get(service_id):
                assigned[position] = fresh[service_id].pop(0)
        missing = len(add_ids) - len(assigned)
        if missing:
            notes.append(f"{self.display} didn't keep {missing} of the added tracks (it may refuse a track "
                         "that's already in the playlist)")
        desired = []
        for position, entry in enumerate(target.entries):
            if entry.handle in kept:
                desired.append(entry.handle)
            elif position in assigned:
                desired.append(assigned[position])
        moves = self._reorder(remote_id, current, desired)
        if moves:
            notes.append(f"moved {moves} track{'s' if moves != 1 else ''} into place")
        return remote_id, notes

    def _read_settled(self, remote_id: str, expected: int, tries: int = 3) -> list[tuple[str, str]]:
        _, items = self._items(remote_id)
        for _ in range(tries - 1):
            if len(items) == expected:
                break
            self.wait()
            _, items = self._items(remote_id)
        return items

    def _write_details(self, remote_id: str, remote: PlaylistState, target: PlaylistState) -> list[str]:
        if (remote.name, remote.description or "") == (target.name, target.description or ""):
            return []
        self._update(remote_id, target.name, target.description or "")
        return self._after_rename(remote_id, target.name)

    def _reorder(self, remote_id: str, current: list[str], desired: list[str]) -> int:
        """Move entries so ``current`` becomes ``desired``, one run of entries per call.

        Works front to back and only ever moves entries towards the front, so "before the
        entry now at position i" means the same whether or not the service counts the moved
        entries' old places.
        """
        present = set(current)
        desired = [h for h in desired if h in present]
        calls = 0
        for i, handle in enumerate(desired):
            if current[i] == handle:
                continue
            j = current.index(handle)
            run = 1
            while i + run < len(desired) and j + run < len(current) and current[j + run] == desired[i + run]:
                run += 1
            moving = current[j:j + run]
            self._move(remote_id, moving, i, current[i])
            del current[j:j + run]
            current[i:i] = moving
            calls += 1
        return calls

    def _write_liked(self, remote: PlaylistState | None, target: PlaylistState, track_id: TrackLookup) -> list[str]:
        have = {e.ref_id for e in (remote.entries if remote else ()) if e.ref_service == self.name}
        want: list[str] = []
        unmatched = 0
        for entry in target.entries:
            service_id = track_id(entry.track_id, entry.ref_service, entry.ref_id)
            if service_id is None:
                unmatched += 1
            else:
                want.append(service_id)
        add = [s for s in dict.fromkeys(want) if s not in have]
        remove = [s for s in have if s not in set(want)]
        if add:
            self._favorite(add)
        if remove:
            self._unfavorite(remove)
        if unmatched:
            return [f"{unmatched} liked track{'s' if unmatched != 1 else ''} have no match on {self.display} yet"]
        return []
