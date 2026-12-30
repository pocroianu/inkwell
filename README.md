<p align="center"><img src="./frontend/static/img/favicon.svg" alt="" width="120"></p>

# Inkwell

Inkwell builds and manages a comic library: follow a series, find and download
missing issues, and keep the files named, sorted and tagged.

It is a fork of [Kapowarr](https://github.com/Casvt/Kapowarr) by Cas van Tijn and
contributors, based on its `development` branch at `38d7d07` (December 2026).
Kapowarr did most of the work here. Please report problems with Inkwell in this
repository, not to them.

## What is different from Kapowarr

- **Private trackers.** Torznab indexers that give `.torrent` files work, for
  example MyAnonamouse through Prowlarr. A private torrent is never looked up on, or
  announced to, public trackers. A magnet link is therefore only used when the indexer
  marks the torrent as public.
- **Seeding is protected.** With *Keep torrents seeding* (on by default), Inkwell
  only copies from a torrent. It never removes, moves or renames the torrent or its files.
  That includes files that a torrent client from the settings seeds from inside your library:
  Inkwell refuses to rename, move, convert, delete or tag those. If a client can't be reached,
  it goes by the last answer of the client, and refuses files with hardlinks and, when there was
  no answer yet since the start, everything. Disable or remove a client that is gone for good.
- **Careful with indexers.** Minimum time between searches, a pause after a rate
  limit, and no retries on releases that your account can't download.
- **Packs.** From a pack with hundreds of files, only the monitored issues are imported.
- **Reader folder.** Publishes clean single issues for
  [Grimmory](https://github.com/grimmory-tools/grimmory), with the metadata inside
  (`ComicInfo.xml`) and next to (`.metadata.json`) each file, and an optional webhook.
  A CBR file is published as CBZ. The library and torrent files are never changed.
- **Works without a browser open.** Background work can't be stalled by a full event queue.
- **Hardened.** A password is required, secrets are kept out of the logs, downloaded
  archives are treated as hostile, nothing loads from a CDN, and the container runs
  unprivileged on a read-only filesystem. The proprietary `rar` binaries are gone, so
  Inkwell reads RAR and CBR files but can't create them.

## Install

Use [`docker-compose.yml`](docker-compose.yml) as a start. The folders need to
exist and be writable by the user in `user:`. Open port 5656 and choose a password
right away: whoever gets there first can. Then:

1. **Settings → General**: enter a [ComicVine API key](https://comicvine.gamespot.com/api).
2. **Settings → Media Management**: add a root folder, such as `/comics`.
3. **Settings → Indexers** and **Download Clients**: add your indexers and torrent client.
   If the client sees the download folder at another path, add a remote mapping.
   For Prowlarr and other Torznab indexers, use the address that is also in their download links:
   Inkwell only fetches from an internal address if it's the one of the indexer.

| Variable | Purpose |
| --- | --- |
| `INKWELL_TRUSTED_PROXIES` | Comma-separated addresses or networks of your reverse proxy, of which the `X-Forwarded-*` headers are used |
| `INKWELL_ALLOWED_ORIGINS` | Extra origins that may connect to the websocket |
| `INKWELL_FRAME_ANCESTORS` | Sites that may show Inkwell in a frame |
| `INKWELL_ALLOW_NO_AUTH=1` | Run without a password, only for a network you trust completely |

### Coming from Kapowarr

Stop Kapowarr, make a backup, and mount its database folder at `/app/db`. On the first
start Inkwell copies `Kapowarr.db` to `Inkwell.db` and upgrades the copy. The original
file isn't changed, so you can go back. If there was no password you're asked to set one,
which also replaces the API key unless you choose otherwise.

This works up to database version 53 of Kapowarr (shown on its about page). Inkwell refuses to
start on a newer one, and on a database of a newer Inkwell, without changing the file.

## Development

```sh
pip install -r requirements.txt   # Also needs bsdtar (libarchive-tools)
python Inkwell.py -o 127.0.0.1
python -m unittest discover -s ./tests -p '*.py'
```

After changing `requirements.txt`, update the lock file:
`uv pip compile --generate-hashes --python-version 3.13 --python-platform x86_64-manylinux_2_28 --no-header requirements.txt -o requirements.lock`

## License

[GPL-3.0](LICENSE), like Kapowarr. Copyright of the original work stays with its authors.
