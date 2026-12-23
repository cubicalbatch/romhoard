# Docker Deployment

This guide covers deploying RomHoard using Docker.

## Quick Start

```bash
mkdir roms
docker compose up -d
```

Access the web interface at http://localhost:6766

That's it! A secure secret key is automatically generated on first run and persisted in the data volume.

Back up `/app/data/.secret_key` together with the database and metadata. This key
also protects saved credentials. Existing keys are preserved during upgrades;
changing the key requires re-entering encrypted credentials and signing in again.
Startup stops if the key file is empty, cannot be read or created, or cannot be
handed to the `romhoard` user (see [Permissions](#permissions)). Restore the
original key, fix the data volume permissions, or supply `DJANGO_SECRET_KEY`.

Older images could include a key generated during the image build. Upgrading
prevents this for new installations but preserves an existing installation's key.
If yours came from an older image, plan a new private key and credential reset.

## Environment Variables

All environment variables have sensible defaults. You only need to set them if you want to customize behavior.

### Optional Variables

Override these in your `.env` file or docker-compose to customize behavior:

#### Security

| Variable | Default | Description |
|----------|---------|-------------|
| `DJANGO_SECRET_KEY` | *(auto-generated)* | Django secret key. Auto-generated and persisted on first run. Set this to use your own key. |
| `ALLOWED_HOSTS` | `*` | Comma-separated list of allowed hostnames (e.g., `romhoard.example.com,localhost`). |
| `CSRF_TRUSTED_ORIGINS` | *(empty)* | Comma-separated list of trusted origins for CSRF protection when served behind HTTPS reverse proxies (e.g., `https://romhoard.example.com`). If scheme is omitted, `https://` and `http://` are added automatically. |

#### Web Server

| Variable | Default | Description |
|----------|---------|-------------|
| `GUNICORN_WORKERS` | `2` | Number of Gunicorn worker processes |
| `GUNICORN_THREADS` | `4` | Number of threads per worker |

#### Background Workers

The default container runs three workers, one per queue group:

| Variable | Default | Description |
|----------|---------|-------------|
| `WORKER_USER_CONCURRENCY` | `2` | Concurrent jobs on the `user_actions` queue (downloads, sends, uploads, exports) |
| `WORKER_BG_CONCURRENCY` | `8` | Concurrent jobs on the `background` and `metadata` queues (scans, metadata) |
| `WORKER_IDENT_CONCURRENCY` | `1` | Concurrent jobs on the `identification` queue (Hasheous lookups) |

A container started with the `worker` command runs a single worker instead:

| Variable | Default | Description |
|----------|---------|-------------|
| `WORKER_QUEUES` | `user_actions,background,metadata,identification` | Comma-separated list of queues to process |
| `WORKER_CONCURRENCY` | `4` | Number of concurrent jobs |

#### ScreenScraper Integration

| Variable | Default | Description |
|----------|---------|-------------|
| `SCREENSCRAPER_USER` | *(empty)* | ScreenScraper username (can also be set via UI) |
| `SCREENSCRAPER_PASSWORD` | *(empty)* | ScreenScraper password (can also be set via UI) |

#### Database

These are pre-configured for the docker-compose setup. Only override if using an external database:

| Variable | Default | Description |
|----------|---------|-------------|
| `POSTGRES_DB` | `romhoard` | Database name |
| `POSTGRES_USER` | `romhoard` | Database user |
| `POSTGRES_PASSWORD` | `romhoard_password` | Database password |
| `POSTGRES_HOST` | `db` | Database host |
| `POSTGRES_PORT` | `5432` | Database port |

#### Application Paths

These are pre-configured in the Docker image:

| Variable | Default | Description |
|----------|---------|-------------|
| `ROM_LIBRARY_ROOT` | `/roms` | Path to ROM library inside container |
| `IMAGE_STORAGE_PATH` | `/app/data/metadata` | Path to metadata storage inside container |
| `DEBUG` | `false` | Enable Django debug mode (never in production) |

## Custom Docker Compose

For advanced setups, create a `docker-compose.override.yml`:

```yaml
services:
  romhoard:
    ports:
      - "9000:6766"  # Change external port
    volumes:
      - /mnt/storage/roms:/roms
    environment:
      GUNICORN_WORKERS: 4
      GUNICORN_THREADS: 8
      SCREENSCRAPER_USER: myuser
      SCREENSCRAPER_PASSWORD: mypassword
```

Then run with:

```bash
docker compose up -d
```

## Volume Mounts

| Container Path | Purpose |
|----------------|---------|
| `/roms` | Your ROM library. Must be writable by `romhoard` if you use uploads; may be read-only otherwise |
| `/app/data` | Application data: secret key, metadata (`/app/data/metadata`), exports and collection covers. Must be writable by `romhoard` |

## Permissions

The container starts as root to prepare the data volume, then runs migrations,
the web server, the workers and the `shell` command as the unprivileged
`romhoard` user (UID 1000, GID 1000).

**ROM library**: uploaded ROMs are saved in the library root (`/roms` by default)
under one folder per system, so with uploads the mount must be writable by
UID 1000, for example:

```bash
sudo chown -R 1000:1000 roms
```

Without uploads, mount it read-only (`./roms:/roms:ro`). RomHoard never changes
ownership of anything in the ROM library.

**Data volume**: older images ran the app as root, so files they wrote may be
root-owned. On startup RomHoard gives the data directory itself (`/app/data`,
not its contents) and the key file to `romhoard`, then repairs the paths the
app writes to, where they exist:

- the metadata storage, `IMAGE_STORAGE_PATH` (`/app/data/metadata`), with the
  collection covers and exports inside it (with `IMAGE_STORAGE_PATH` unset the
  app keeps them in `images` and `exports` folders of the ROM library, which
  are not repaired)
- `LOG_FILE`, when set (created first if missing)
- its temporary folders `romhoard_uploads`, `romhoard_downloads` and
  `romhoard_cover_uploads` in the system temp directory (`/tmp`)

The rest of the data volume is never walked, since a scan path may live there.
Each of these paths gets one full walk, after which it is recorded in
`/app/data/.ownership_repaired` together with a repair version. Later starts
only check the path and the entries up to two levels below it, and walk it
again when one of those belongs to someone else, so normal starts stay fast.
A release that bumps the repair version gives every path one more full walk;
on a data volume where the record cannot be written, every start walks again.
The repair never follows symlinks, never enters other mounts and never touches
the ROM library (`ROM_LIBRARY_ROOT`), paths inside it included.

Two kinds of paths are never repaired, because this runs before the database
is up: a metadata path chosen under **Settings → Metadata → Metadata Storage
Path** instead of `IMAGE_STORAGE_PATH`, and scan paths. Give those to UID 1000
yourself if older images wrote to them. A path that cannot be repaired is
logged and startup continues.

If the data volume refuses ownership changes (for example NFS with
`root_squash`):

- With `DJANGO_SECRET_KEY` set, no key file is needed: the problem is logged and
  startup continues.
- Without it, startup stops, because the key file must be handed to
  `romhoard`. A read-only data volume that already holds its key is used as is.

## Scaling Workers

For large libraries, raise the concurrency of the built-in workers (see
[Background Workers](#background-workers)), or add a worker container that
shares the data volume and ROM library:

```yaml
# docker-compose.override.yml
services:
  worker:
    image: ghcr.io/cubicalbatch/romhoard:beta
    command: worker
    restart: unless-stopped
    volumes:
      - romhoard_data:/app/data
      - ./roms:/roms
    environment:
      POSTGRES_PASSWORD: romhoard_password
      WORKER_QUEUES: background,metadata
      WORKER_CONCURRENCY: 4
    depends_on:
      db:
        condition: service_healthy
```

## Health Checks

The database container includes a health check. The RomHoard container waits for the database to be healthy before starting.

To check container health:

```bash
docker compose ps
```

## Logs

View logs for all services:

```bash
docker compose logs -f
```

View logs for a specific service:

```bash
docker compose logs -f romhoard
```

## Updating

To update to a new version:

```bash
docker compose pull
docker compose up -d
```

## Backup

### Database

```bash
docker compose exec db pg_dump -U romhoard romhoard > backup.sql
```

### Restore

```bash
docker compose exec -T db psql -U romhoard romhoard < backup.sql
```
