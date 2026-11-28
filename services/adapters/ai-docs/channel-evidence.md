---
audience: ai
doc-type: guide
based-on: integration/channel-extension at 83f62e1 and the channel extension implementation request
---

# Explicit generic source-evidence adapters

The new path has no scheduler, discovery, credentials fallback, or automatic writes from existing
runners. It consumes only the explicitly selected file or iterable of **already normalized**
`RawRecord`/`NewRawRecord` values. This is not a switch-over or a migration. Running a current legacy
runner, recognition worker, or LibreChat import by itself does not POST to this intake.

| Trusted intake module | Reused normalized producer | Projected fields |
| --- | --- | --- |
| `legacy_ear` | Existing `ear_adapter.runtime.Runner` (`ear-audio/*`) | `transcript_segment.text` → text; `ambient_sound.label` → context |
| `uploaded_recording` | Existing `ear_adapter.native_pipeline.ingest_native` (`ear-native/*`, including profiles) | Same projection, separate identity/state |
| `librechat` | Existing `librechat_adapter` file/import path | User message → text; assistant response and session title → separately labeled context; incomplete/error user messages → context |

Times are the original normalized UTC event bounds, not ingest or update times; LibreChat point
records therefore keep the source creation timestamp on edits. The adapter does not fetch attachment
bytes, reasoning, tool output, recordings, GPS, or voiceprints. Empty text is skipped; an existing
LibreChat truncation flag is marked in the submitted text. Omitted/empty inputs are not retractions.
The CLI reads normalized NDJSON, **not** original audio, legacy Evidence API responses, or the
LibreChat exporter frame stream. Produce/select normalized records separately; no historical scan or
export is bundled here. The synthetic adapter tests exercise the existing producers against memory
storage, then pass those outputs through the file intake path.

## Run explicitly

```sh
python tools/ear_channel.py manifest
python tools/ear_channel.py submit uploaded_recording --from-file /private/selected.ndjson
```

Use one of `EAR_CHANNEL_LEGACY_EAR_`, `EAR_CHANNEL_UPLOADED_RECORDING_`, or
`EAR_CHANNEL_LIBRECHAT_` with suffixes `INTAKE_URL`, `INTAKE_TOKEN`, `CHECKPOINT_DIR` (required),
`ATTEMPTS` (default 3, range 1–5) and `TIMEOUT_SECONDS` (default 10, range 0.1–60 per HTTP operation).
Use a private absolute checkpoint directory (0700) and the **storage** service origin (HTTPS or
loopback HTTP) with a Bearer for that exact module. Provision and allowlist each principal separately
on the receiving side. The client sends only the shared `EvidenceSubmission` fields, never a channel
field. The `X-Ear-Source-Channel` header asserts the expected identity; Storage rejects
mismatches but never uses the header to authenticate. No channel may use another's credentials; duplicate token values in the supplied environment
are rejected. Bearers are never CLI arguments and are not printed or written to checkpoint files.
Use the same module identity when rotating its credential.

For Python callers: `ear_adapter.channel_evidence.run_records(config, rows)`, `run_file(config,
path)`, or the individual projectors `legacy_ear`, `uploaded_recording`, and `librechat`. Settings
integration can register `module_setting_declarations(channel)` with its module-bound settings store;
`manifest` exposes the same declarations and env prefixes. The environment-only path remains available for isolated runs; the opt-in central path is below.

### Central settings (opt-in)

Run `python tools/ear_channel.py register-settings --settings-file /private/settings/modules.json`
using the trusted host identity and the same owner-private file configured in the API. Modules start
with `enabled=false`. An administrator sets this channel's intake URL, private checkpoint directory,
and its own `env:<channel prefix>INTAKE_TOKEN` reference via the module settings API. Use
`--settings-file /private/settings/modules.json` on `submit` to read and apply those settings instead
of the plain environment mode. The host still injects each credential separately. A disabled lane
never opens the input file; changing the lane does not change other modules. A successful pass (or
honoring a disable) acknowledges the applied revision. No worker starts or restarts automatically.

## Progress and limits

- The exact upstream identity (module, source account/device/channel, input type, producer version,
  and upstream key) is hashed into `source_id`; revision is separate. Audio uses the producer's raw
  dedup key and defaults to revision 1; deliberate producer-version changes are new batches.
  LibreChat uses conversation/message IDs and the importer-assigned revision. There is no
  cross-channel or text-similarity dedup. LibreChat input should keep the appropriate revisions
  and account/device from the existing importer; do not fabricate revisions by reimporting each
  export into a fresh empty store.
- Each module uses its own `<channel>.sqlite3` ledger, tied to its intake origin. The ledger contains
  a source ID, revision, and wire digest only per acknowledged row. Checkpoints are local state, not
  cursor positions and not proof of current server contents after a restore/reset. Use a fresh
  checkpoint directory to deliberately resubmit to a restored instance when appropriate.
- Input is streamed one record per line (2 MiB per line; no whole-file transaction). The adapter stops
  on a malformed row, exhausted retry, local changed-content conflict or permanent intake rejection.
  Previous acknowledgements remain recorded. Repeat the selected file to resume. The shared transport
  retries the same bytes on transport failures, HTTP 408/429/5xx, and unknown 2xx receipts, with
  bounded backoff. It checkpoints only on a valid intake `200 deduplicated` / `201 written` receipt.
  An acknowledgement lost after commit can cause a repeated POST; storage provides durable dedup.
  Redirects are not followed and environment proxies are ignored. Run one submitting process per
  channel/checkpoint; different channels do not share locks or failure state.
