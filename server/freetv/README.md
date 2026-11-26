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

`pluto_proxy.py` is the older Pluto-only server; the live container
runs `freetv.py`.
