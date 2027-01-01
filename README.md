# immich-rename

A web page to rename files in Immich: search, pick one, type the new name, see if
there would be problems, and rename.

- **Runs on:** the Immich Docker host, as its own compose project on Immich's network.
- **Checked against:** the Immich 4.0.1 source.

## What a rename does

Immich's API has no rename, so this takes two steps:

1. Changes the file name in Immich's database (`asset.originalFileName`, nothing else).
2. Asks Immich to refresh that file's metadata, the same as in Immich's own menu. Immich
   then applies its storage template, which moves the file on disk, with its sidecar and
   the video half of a live photo.

The script never touches a media file, so contents and checksums stay the same. If step 2
can't be started, the old name is put back.

**Without a storage template**, files on disk are named by ID. Then only step 1 happens:
the new name shows in Immich and is used for downloads.

## Checks

These stop a rename: characters or names that Immich would drop, names that are too long,
a file with that name in the same folder, and files that are in the trash, offline, in an
external library or someone else's. The extension can't be changed.

Immich itself never overwrites a file. If a clash gets past the check, it adds `+1`.

## Setup

Back up Immich's database first. Writing to it directly isn't supported by Immich.

1. Clone this repo on the Docker host and make the limited database login. From the clone, with Immich's own container and user names:

   ```bash
   docker exec -i immich_postgres psql -U postgres -d immich -v ON_ERROR_STOP=1 < setup.sql
   docker exec -it immich_postgres psql -U postgres -d immich -c '\password immich_rename'
   ```

2. Make an API key in Immich with `asset.read`, `asset.view`, `asset.update`, `job.create`
   and `user.read`. Only that user's files can be renamed.

3. `cp example.env .env`, fill it in, and start it:

   ```bash
   docker compose up -d
   ```

Open `http://<host>:8082`. Any user name works, with the password from `.env`.
On QNAP, put `sudo` before the docker commands.

| Variable | Meaning |
|---|---|
| `IMMICH_NETWORK` | Immich's Docker network |
| `RENAME_PORT` | port for the page [`8082`] |
| `IMMICH_URL`, `IMMICH_API_KEY` | Immich as seen from the container, and the key from step 2 |
| `APP_PASSWORD` | login for the page (required) |
| `PGHOST`, `PGDATABASE`, `PGUSER`, `PGPASSWORD` | the database, and the login from step 1 |

## Log

Every rename is written to `renames.jsonl` in the `data` volume before it happens: time,
asset ID, old and new name, old path and Immich's SHA-1. To undo one, rename it back.

```bash
docker compose exec rename cat /data/renames.jsonl
```

## Limitations

- Immich writes `&`, `'`, `=` and `` ` `` as HTML codes on disk (`Tom &amp; Ann.jpg`).
  The page warns about it. The name in Immich is right.
- The folder check knows only files Immich knows, in the folder the file is in now.
- A live photo's video half keeps its old name in the database. On disk it follows the photo.
- After a big Immich update, try one file first: the database can change without notice.
- The page uses plain HTTP. Keep it on your own network or behind a proxy with HTTPS.

## Test

Starts a throwaway PostgreSQL (needs the server installed) and a stand-in Immich:

```bash
uv run test_immich_rename.py
```
