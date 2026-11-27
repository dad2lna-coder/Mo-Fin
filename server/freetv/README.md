# Free TV server

This is the Free TV (pluto-proxy) server MoFin uses for Live TV: selected
channel playlists, the merged XMLTV guide, stacked feeds, and the LAN
channel picker.

There is no custom Docker image. `run.sh.example` starts a `python:3-alpine`
container, mounts `freetv.py` and `pick.html` read-only, and keeps writable
state in `./data`.

## Deploy

This tree is the source of record. It is deployed **manually** to
CT106 at `/opt/media/pluto-proxy`. Grok must not deploy, restart, or
touch the server. After a change is pushed here, the bot copies the
files to CT106 and recreates the container with the server `run.sh`
(only when James asks).

To run locally or on the server, copy `run.sh.example` to `run.sh`, set
`PUBLIC_BASE` (and `LAN_IP` / peer nets as needed), and execute it.
Do not commit `run.sh`, `data/`, or `*.key`.

## Guide enrichment

If `TMDB_API_KEY` is set, the merged XMLTV guide is filled from TMDB after
the usual slim, and only where the title match is confident: a missing
icon (a small image URL, not the image itself), a missing or very short
description, a category, a year, an episode name, a few actors, and a
star rating. A good title, description, or icon is left alone. Weak or
ambiguous titles are left alone. If the key is missing or empty, the
guide is served exactly as it is today.

James sets the key in the server's `run.sh` (the copy on CT106, not
`run.sh.example`, and not the APK). Deploy is still manual.

## Plex

US Plex channels, guide, and streams come from Plex's public API
(`epg.provider.plex.tv`), not i.mjh.nz. An anonymous token is requested
from `clients.plex.tv`, cached under `DATA_DIR`, and sent only as a
server-side `X-Plex-Token` header. It is not written into the playlist,
the guide, or logs. The guide is fetched only for selected Plex channels
and Plex members of stacks. If Plex is down or returns a thin list, the
last good Plex channels and guide stay in place.

`pluto_proxy.py` is the older Pluto-only server; the live container
runs `freetv.py`.
