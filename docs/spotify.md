# Spotify

How Segue connects to Spotify, and how to set it up. It works with a **free** account: no
Premium and no developer app.

## How Segue signs in

Like [SongMirror](https://github.com/ahnafnafee/songmirror), Segue uses your **web player
session**: the `sp_dc` cookie that open.spotify.com keeps after you sign in. With it, Segue
talks to Spotify the way the web player does.

- **Login token:** Spotify's web player trades the cookie for a short-lived token at
  `open.spotify.com/api/token`, with a one-time code made from a secret in the web player.
  Spotify rotates those secrets. When it retires the ones Segue knows, Segue reads the current
  ones from the web player and remembers them.
- **Reading and most changes** go through the web player's own API ("pathfinder"):
  your playlists (yours, collaborative and followed, including what's in followed ones),
  their tracks and Liked Songs; adding, removing and moving tracks; liking; deleting.
  Its requests carry codes ("query hashes") that also change with web player releases;
  Segue re-reads them when Spotify says one is unknown.
- **Creating and renaming** playlists use the web player's playlist service.
- Every playlist entry has its own ID (`uid`), so Segue removes exactly the copy you removed
  and moves tracks instead of re-adding them; they keep their date added.

**What to know before you use it:**

- **It's unofficial.** Spotify's developer terms don't allow it. The risk is to your Spotify
  account; for personal use it's what SongMirror does too.
- **It can break** when Spotify changes its web player. `segue spotify probe` (or
  Services → Test in the interface) tells you quickly.
- **The cookie is a login.** It stays valid for about a year, or until you sign out of
  open.spotify.com. Segue keeps it in `~/.segue/spotify_web.json`, readable only by you, and
  never sends it anywhere but Spotify.
- **Not yet verified on a real account:** moving tracks and deleting playlists. SongMirror has
  verified the other calls; the probe checks all of them on yours.

## Setting it up

1. Open **[open.spotify.com](https://open.spotify.com)** in your browser and sign in.
2. Open the developer tools: `Cmd+Option+I` on a Mac (in Safari, first turn on
   **Settings → Advanced → Show features for web developers**).
3. Find the cookies:
   - **Zen, Firefox:** **Storage** tab → **Cookies** → `https://open.spotify.com`
   - **Chrome, Edge, Brave:** **Application** tab → **Cookies** → `https://open.spotify.com`
   - **Safari:** **Storage** tab → **Cookies** → `open.spotify.com`
4. Find the cookie named **`sp_dc`**, double-click its value, and copy it.
5. In Segue: **Services → Connect Spotify**, paste, and click Connect. Or from a terminal:

   ```bash
   uv run segue spotify connect
   ```

6. Check what works on your account: **Services → Test changes**, or `uv run segue spotify probe`.
   It reads first, then tests changes on a temporary playlist, "Segue test (safe to delete)",
   which it always deletes again.
7. **Read my library**, or `uv run segue pull spotify`. Your Liked Songs come in as
   "Spotify Liked Songs".

## Credits

The web player endpoints, query hashes and their refresh come from
[SongMirror](https://github.com/ahnafnafee/songmirror) (MIT). The one-time-code scheme and its
seed secrets come from [SpotifyScraper](https://github.com/AliAkhtari78/SpotifyScraper) (MIT).
Segue's code is its own.

## Background: the official API for developer apps

Segue doesn't use this route, because it needs the app's owner to have Premium. These notes
explain why.

### What a development-mode app can do (October 2026)

Segue uses your own Spotify developer app in **development mode**: free, for up to 5 users,
and enough for personal use. Spotify changed what these apps may do on
[11 February 2026](https://developer.spotify.com/documentation/web-api/tutorials/february-2026-migration-guide)
(existing apps followed on 9 March 2026). The old playlist endpoints were removed for them and
replaced by new ones. That is most likely why other tools, SongMirror among them, saw `403`
errors when reading or changing playlist tracks: they still called the old endpoints.

| What | Possible? | Endpoint |
|---|---|---|
| List your playlists (created and followed) | Yes | `GET /me/playlists` |
| Read the tracks of playlists you **own or collaborate on** | Yes, including ISRC and date added | `GET /playlists/{id}/items` |
| Read the tracks of playlists you only **follow** | **No**: Spotify returns `403` | — |
| Read Liked Songs | Yes | `GET /me/tracks` |
| Like and unlike tracks | Yes | `PUT` / `DELETE /me/library` |
| Create a playlist | Yes | `POST /me/playlists` |
| Add, remove and reorder tracks | Yes | `POST` / `DELETE` / `PUT /playlists/{id}/items` |
| Rename, change the description | Yes | `PUT /playlists/{id}` |
| Delete (unfollow) a playlist | Yes | `DELETE /me/library` with the playlist's URI |
| Look up many tracks at once | No (removed); not needed, because playlist reads include ISRCs | — |
| Search | Yes, at most 10 results per request | `GET /search` |

**Not documented, so `segue spotify probe` checks them on your account:**

- Whether removing a track removes **every copy** of it. Spotify historically did this, and the
  current documentation doesn't say. If so, removing one copy of a duplicate means removing
  them all and adding one back, and that copy then gets a new "date added".
- Whether **reordering** keeps each track's "date added". Spotify historically did; replacing
  a playlist's tracks wholesale doesn't.

#### What this meant for Segue

- **Followed playlists** show up in Segue with their names, but without their tracks. Segue can
  unfollow them, but it can't read or copy their contents.
- **Commits edit playlists in place** (remove, add at a position, move) instead of replacing
  them, so each playlist keeps its link, followers and the "date added" of every track that
  stays. Tracks Segue has to add back are the exception.
- **ISRCs come with every playlist read.** That's the most reliable way to match tracks across
  services later.
- A playlist deleted from Spotify can usually be recovered for a while from your account page
  (**Recover playlists**), in addition to Segue's own backups.

The developer-app login code (`connectors/spotify.py`) is still in the repository for
Premium users and for reading ISRCs later, but Segue's commands don't use it.
