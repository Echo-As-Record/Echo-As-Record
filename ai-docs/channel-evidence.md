---
audience: ai
doc-type: guide
based-on: integration/channel-extension at 83f62e1 and the channel extension implementation request
---

# Explicit recording source evidence

This adapter accepts explicitly selected, normalized native recording rows (`SequentialRecord` or `NewSequentialRecord`). It does not start recognition. Under `uploaded_recording`, it submits nonempty `transcript_segment.text` as text and `ambient_sound.label` as context, retaining their UTC event bounds. Other record types are skipped. Existing evidence from retired channels is not rewritten or resubmitted.

## Run explicitly

```sh
python tools/ear_channel.py manifest
python tools/ear_channel.py submit uploaded_recording --from-file /private/selected.ndjson
```

Use `EAR_CHANNEL_UPLOADED_RECORDING_` with suffixes `INTAKE_URL`, `INTAKE_TOKEN`, `CHECKPOINT_DIR` (required), `ATTEMPTS` (default 3, range 1–5) and `TIMEOUT_SECONDS` (default 10, range 0.1–60 per HTTP operation).
Use a private absolute checkpoint directory (0700) and the **storage** service origin (HTTPS or
loopback HTTP) with a Bearer for that exact module. Provision and allowlist each principal separately
on the receiving side. The request body contains only the shared `EvidenceSubmission` fields.
Storage authenticates the Bearer and rejects a mismatch with the expected identity asserted in
`X-Ear-Source-Channel`. Supply one unique Bearer per channel through its credential configuration;
duplicate environment token values are rejected. Keep Bearers out of CLI arguments, output and
checkpoint files.
Use the same module identity when rotating its credential.

For Python callers, the `tools.channel_evidence` package exposes `run_records(config, rows)`, `run_file(config, path)` and the `uploaded_recording` projector. Settings
integration can register `module_setting_declarations(channel)` with its module-bound settings store;
`manifest` exposes the same declarations and env prefixes. The environment-only path remains available for isolated runs; the opt-in central path is below.

### Central settings (opt-in)

Run `python tools/ear_channel.py register-settings --settings-file /private/settings/modules.json`
using the trusted host identity and the same owner-private file configured in the API. Modules start
with `enabled=false`. An administrator sets this channel's intake URL, private checkpoint directory,
and its own `env:<channel prefix>INTAKE_TOKEN` reference via the module settings API. Use
`--settings-file /private/settings/modules.json` on `submit` to read and apply those settings instead
of the plain environment mode. The host still injects each credential separately. A disabled lane
skips opening the input file. Settings apply to that channel alone. A successful pass (or honoring a
disable) acknowledges the applied revision; launch or restart workers explicitly.

## Progress and limits

- The exact upstream identity (module, source account/device/channel, input type, producer version,
  and upstream key) is hashed into `source_id`; revision is separate. Audio uses the producer's raw
  dedup key and defaults to revision 1; deliberate producer-version changes are new batches.
   Deduplication uses the exact upstream identity and revision within the channel.
- Each module uses its own `<channel>.sqlite3` ledger, tied to its intake origin. The ledger contains
  only a source ID, revision, and wire digest per acknowledged row. After a restore or reset, verify
  current server contents independently and use a fresh checkpoint directory for any deliberate
  resubmission.
- Input is streamed one record per line (2 MiB per line; no whole-file transaction). The adapter stops
  on a malformed row, exhausted retry, local changed-content conflict or permanent intake rejection.
  Previous acknowledgements remain recorded. Repeat the selected file to resume. The shared transport
  retries the same bytes on transport failures, HTTP 408/429/5xx, and unknown 2xx receipts, with
  bounded backoff. It checkpoints only on a valid intake `200 deduplicated` / `201 written` receipt.
  An acknowledgement lost after commit can cause a repeated POST; storage provides durable dedup.
  HTTP requests go directly to the configured origin with redirects and environment proxies disabled.
  Run one submitting process per channel/checkpoint; locks and failure state are channel-local.
