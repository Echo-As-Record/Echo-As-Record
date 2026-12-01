---
audience: human
doc-type: guide
---

# Isolated two-account Ear preview

**Synthetic data only.** Use a new, standalone Compose project, not an overlay on live Ear. The preview runs one new PostgreSQL 17 daemon and one private volume, two databases (`ear_preview_a`, `ear_preview_b`), and one existing `ear-storage serve` process per database. There is no broker, Relay, worker, GPU, model gateway, external action adapter, or live ingestion. Without a Relay, outbox rows are not delivered; use this to preview activities and notes, not to test the production pipeline. Never import a live snapshot or real credentials.

| Identity or service | Scope |
| --- | --- |
| PostgreSQL `postgres` | Separate random privileged credential only in Postgres. Initial role/DB provisioning uses Unix-socket peer auth as `postgres`. |
| `ear_preview_a_owner` / `ear_preview_b_owner` | Separate random passwords; own only their own DB and have no role memberships or elevated attributes. `PUBLIC` loses all privileges on both preview DBs and default/maintenance DBs. |
| `storage-a` / `storage-b` | Only its own owner password; each on its own DB and API-facing account networks. The wrapper invokes the stock Storage CLI and replaces only the stock single-DB DSN loader. |
| Storage bootstrap credentials | `ear-storage migrate → bootstrap → init-identities` per DB. The separate Ear admin and management-worker credentials remain offline. |
| Storage API and seed principals | Existing `AuthOperator` issues per-DB non-admin `api` (read) and `extraction` (fixture write) credentials, with reads of `activity`/`artifact` only and no subscriptions. The existing CLI does not issue arbitrary scoped identities. Seeding uses the Storage SDK over HTTP, not SQL. |
| Parent API | Holds both scoped Storage API credentials and runs on both API-facing account networks. Browser tokens are separate. Only API publishes, to `127.0.0.1:18286` by default. |

These are service and authorization boundaries, not isolation from the shared daemon's superuser, Docker operator, or parent API process. Postgres and Storage have no host port.

## Reproduce on the selected host

Use Linux, Python 3.12+, a local Docker Unix socket, and Compose with support for environment-backed secrets and `uid`/`gid`/`mode` (tested with Compose 5.5.1). API publication requires Engine 28+. On `vm-octopus` select the operator's existing **rootless** daemon; do not fall back to its rootful daemon or change daemon settings.

```sh
# POSIX shell, from this checkout on the target host.
export DOCKER_CONTEXT=rootless   # or the actual local rootless context
unset DOCKER_HOST
docker info --format '{{json .SecurityOptions}}'  # confirm rootless
# vm-remote rehearsal used: export PREVIEW_COMPOSE="$HOME/.local/bin/ear-dev-compose"
docker compose version          # or run the alternate Compose executable

# init creates this directory; choose a new path for each fresh preview.
state="$HOME/.local/state/ear-preview-$(date -u +%Y%m%dT%H%M%SZ)"
ctl() { python3 deploy/multiuser-preview/ctl.py "$state" "$@"; }
ctl init --storage-image ear-storage:cutover-a8c386a03 --pg-image postgres:17-alpine \
  --date "$(date +%F)"
ctl start
ctl verify
```

`init` resolves supplied refs to immutable **local image IDs**, records the selected daemon, and generates a random project name and passwords. The rehearsal used Storage `sha256:80ffaa2792b32573e4088ba464d19f06e47a9138c913148648443bfc6b2a8409` and PostgreSQL 17.11 `sha256:b0f9560a2de083e2cc7382e75f808c7381a32852a7ec49117deedb300e552b24`. Preload approved images (or build missing code on `vm-remote` under a separate preview tag); transfer images and source, **not** rehearsal state. Choose a date visible in the browser: `--date` is the shared UTC fixture date, with A at 18:00 UTC and B at 19:00 UTC. Repeating `start` with the same state and volume verifies the same IDs and payloads without reissuing credentials.

Only the operator's outside-checkout `0700` state tree holds the `0600` secret files: `pg.secret` and `{a,b}/deploy/{bootstrap.secret,seed.json,api-binding.json}`. Bootstrap credentials travel over captured, non-TTY IPC from one-shot containers with Docker logging disabled; Compose transfers environment-backed secrets as files inside containers. The Docker operator and same host UID remain trusted. Never print resolved Compose config, put tokens on shell command lines, or archive private state with source/images. Deliver each synthetic browser token separately through a private channel.

## Parent deployment

See [API handoff](HANDOFF.md). The standalone overlay targets `ear-api serve-multiuser`; adapt its command/config if the parent interface changes. The API image must contain the new command; an existing live API image may not.

```sh
ctl make-api-config --port 18286             # exclusive-create private api-config.json
ctl api --api-image "$approved_preview_api_image"  # add --port if not 18286
```

If `18286` is occupied, leave the listener alone and coordinate a different loopback port. Use that port consistently in the config, API launch, browser origin and SSH forward. Inspect the exact preview project: only API may publish, with no wildcard or IPv6 host bind. To reach the preview from another machine, use `ssh -N -L 127.0.0.1:18286:127.0.0.1:18286 vm-octopus` and open `http://127.0.0.1:18286`; the browser origin must match exactly. Do not add a public proxy or firewall opening.

## Verify and clean up

- `ctl verify` checks real TCP owner logins, absence of `PUBLIC` CONNECT, ordinary owner role flags and no memberships. Each owner must receive an explicit database permission denial for the peer DB, `postgres`, and `template1`; network/authentication failures do not pass.
- The Storage HTTP probe asserts exact own fixture lists and details, correct note linkage, no peer UUIDs, rejection of the peer's API and seed tokens, denied out-of-scope reads, and denied writes by the Storage API principal.
- The parent separately verifies anonymous and wrong browser credentials are denied for business data; A/B tokens map to distinct subjects and see only their own lists/details, including when querying the peer UUID. Also check switching credentials or two independent browser contexts. Do not print tokens.
- `ctl down` removes only this project's containers/networks and retains its PG volume and state. `ctl down --destroy-disposable-volume` also deletes this project's synthetic PG volume; it is **not** recovery. Dispose of state separately. If initialization is interrupted, preserve the state and volume for investigation or explicitly discard both and start a fresh project; do not delete bootstrap markers or reissue identities in a retained DB.

Related: [Storage isolated deployment](../../modules/core/storage/ai-docs/deployment.md) · [API module](../../modules/core/api/README.md) · [Ear verification guide](../../ai-docs/verification.md).
