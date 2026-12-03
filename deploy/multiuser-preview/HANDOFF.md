---
audience: human
doc-type: reference
---

# Parent/API handoff

- Run the [operator runbook](README.md) on the selected host. The two private Compose endpoints are `http://storage-a:8000` and `http://storage-b:8000`. Each Storage process owns only its respective DB (`ear_preview_a` / `ear_preview_b`) on the same new, preview-only PostgreSQL daemon. No broker or workers are needed for the baseline.
- Add only the parent API to both `account_a` and `account_b` networks. It must not mount PostgreSQL, Storage admin, or seed credentials. Publish only API on `127.0.0.1:18286` if free. Keep real auth integrations, external actions/models, and ingestion disabled.
- In the operator state tree, `a/deploy/api-binding.json` and `b/deploy/api-binding.json` contain `storage_url` and `storage_token`. These are internal, non-admin credentials, not browser tokens. The optional `make-api-config` command generates distinct synthetic browser credentials and combines the two bindings into the API agent's `accounts` schema. `compose.api.yaml` invokes `ear-api serve-multiuser` using `EAR_API_MULTIUSER_CONFIG`; the parent must select the pinned preview image containing that command.
- A has fixture IDs `019a0000-0000-7000-8000-0000000000a1` (activity) and `019a0000-0000-7000-8000-0000000000a2` (note); B has `019a0000-0000-7000-8000-0000000000b1` and `019a0000-0000-7000-8000-0000000000b2`. Each has its own synthetic title and linked note. Tests can use the same date filter for both accounts, or omit dates when checking exact list/detail and guessed peer IDs.
- `vm-remote` rehearsal: isolated PostgreSQL 17 and both pinned Storage services passed real bidirectional owner/CONNECT, per-token and per-record isolation, permission-scope and repeated fixture checks. The API overlay parsed. On `vm-octopus` the parent must still verify rootless port publication, API authentication, list/detail and UI switching with the actual API image. This source change does not authorize or perform a deployment there.

## Optional synthetic interactions cutover

Follow the [Daily Digest upgrade and rollback runbook](README.md#add-the-synthetic-daily-digest-to-the-existing-preview) on the already-running standalone preview on `127.0.0.1:18286`. The parent must select an approved image built with the matching remote worker API and SDK. Transfer only source/tools and approved image(s), not rehearsal state, tokens, or PostgreSQL data. Keep the original API image locally available and leave official Ear alone.

The overlay attaches the API to a different internal network for each worker. Runtime workers never mount queue state; their unique bearers are separate from the unchanged browser and Storage credentials. The only added workload is synthetic, side-effect-free `daily_digest`. Rollback restores the original preview API and retains PostgreSQL, Storage, and the separate API-owned queue volumes.
