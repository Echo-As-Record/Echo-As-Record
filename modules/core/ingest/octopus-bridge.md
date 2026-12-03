---
audience: human
doc-type: guide
based-on: Operator-run Octopus bridge task; existing ear-ingest octopus-finalized and OctopusInboxChannel
---

# Octopus finalized export bridge

`ear-ingest octopus-bridge` is an opt-in, one-shot producer for raw uploads finalized in Octopus. It queues a bounded local batch or emits one verified wire frame for a separate receiver. The operator supplies the finalize hook or dedicated export. The durable receipt confirms native intake; recognition and downstream writes have separate result checks.

## Activation prerequisites

1. **Confirm ownership and times with the Octopus operator.** Use a trusted hook after Octopus has durably finalized the raw upload. A hook that already emits the wire format can feed `ear-ingest octopus-finalized` directly; otherwise use a dedicated raw export. The [Brain file reader](../../preprocessing/recording/README.md) provides pinned-file checks. Before activation, independently verify Octopus ownership, durable finalization, and actual segment time bounds. Use only a verified Octopus-owned export; leave legacy Ear mounts and unverified inboxes untouched. Verify the private hook or export and its deployment mount before activation.
2. Provision a **new**, private, flat, Octopus-owned directory for one device and activation. Use a trusted POSIX filesystem or a read-only view preserving ownership and file identity. Root, marker and selected files must have the specified Octopus UID. Grant a designated group at most read/traverse access, and others zero permissions. Use e.g. `0700`/`0600` for one trusted account or `0750`/`0640` for a designated reader group. Use an absolute root path with real directory ancestors and regular single-link files. Protect ancestors and mounts from untrusted changes; verify the selected mount and account independently of the marker and UID checks.
3. Set `EAR_INGEST_OCTOPUS_DEVICE_ID` to the phone device ID and `EAR_INGEST_OCTOPUS_FINALIZED_AFTER` to this activation instant with a known offset (prefer UTC `Z`). Set `EAR_INGEST_NATIVE_ROOT` only where the frame is received or queued, using the same private volume as the native consumer. Leave legacy notification URLs unset. Choose an explicit lookback of 1–1440 minutes and synchronize clocks. Use private scratch space sized for the frame, receiver verification copy and intake spool write. Both CLI commands rely on trusted local execution and filesystem permissions in place of a bearer token.

## What Octopus publishes

- `scope.json` with exactly `format`, `device`, `enabled_after`. Example shape: `{"format":"octopus-raw-finalized-export.v1","device":"test-phone","enabled_after":"2026-11-27T15:00:00Z"}`. Set the actual activation instant. Compare device IDs case-insensitively and compare cutoffs as instants.
- One opaque, random slot of **32 lowercase hex characters** per record, including sidecars. `<slot>.raw` holds the final bytes; `<slot>.json` holds exactly the single LF-terminated UTF-8 line of the [existing `record.finalized.v1` wire format](README.md#octopus-手机上传和独立落地). Supply the actual phone device, case-preserved group and original segment index. The wire frame carries raw bytes, with metadata limited to the declared fields. `size` and `sha256` describe the complete bytes. Media and kind support are those of the native intake.
- The trusted producer supplies `started_at`, `ended_at` and `finalized_at` from authoritative physical segment bounds with known offsets and the actual Octopus finalize instant. Export only records with verified times. The segment end (or permitted point record's start) must be in the inclusive interval from activation to finalization; finalization must be within the lookback through the current time. The stdin receiver independently enforces its cutoff and 24-hour maximum age.
- Stage outside the export directory on the same filesystem. Publish the complete raw file first and JSON last with atomic renames and durability sync; keep the pair immutable until acknowledged. Keep at most **32 slots / 65 entries**, including the marker, with no subdirectories, temp files or unrelated entries. A raw-only or manifest-only slot may be seen mid-publication. The bridge is read-only at the source; Octopus must retain, retire and alert on export entries.

## Run locally

After provisioning a new post-enable export and configuring the environment above:

```sh
ear-ingest octopus-bridge \
  --export-root "$OCTOPUS_FINALIZED_EXPORT" --octopus-uid "$OCTOPUS_EXPORT_UID" \
  --lookback-minutes 30
```

The command enumerates at most one flat directory before delivering anything. Overflow or an unexpected entry name rejects the run. It opens raw bytes only for in-window manifests, verifies length and SHA-256, rechecks file identity and submits the verified snapshot through finalized intake. `EAR_INGEST_NATIVE_MAX_BYTES` bounds the payload (128 MiB default, 512 MiB maximum; media limits can be smaller).

Stdout for a completed enumeration is a JSON `slots` map keyed by opaque slot. Retire only slots marked `accepted` with a durable `record_id`, including after exit 0. Retry `pending` (incomplete pair, size/hash mismatch, change during snapshot or unconfirmed intake) inside the window. Investigate `rejected`; `outside_window` indicates that the raw bytes were left unopened. Exit 1 indicates pending work or an unavailable export; exit 2 indicates a rejection. Partial success is possible. If interrupted or a receipt is lost, replay unchanged bytes within the original window. On expiry, alert and preserve the original times and eligibility rules.

The same device/group/index/kind identity serves direct upload and this bridge. Matching deliveries converge on the same native `record_id`. Choose one producer per record: disagreeing start times or bytes can conflict, and native intake preserves the first accepted metadata.

<a id="cross-host-store-and-forward-proposal-not-deployed"></a>

## Cross-host store and forward (proposal)

On the Octopus host, add `--emit "$SLOT"`. The bridge verifies only that slot and writes one binary frame to stdout; exit 0 confirms emission. Configure the queue on the receiving host, where `ear-ingest octopus-finalized < "$FRAME"` consumes the private frame and returns the intake receipt. Keep frames in private files or the authenticated transport; route only scrubbed diagnostics to terminals and logs.

Retain immutable export pairs as a bounded durable outbox, or write emitted frames to private quota-limited staging and sync/rename only after emission succeeds. Bound count, aggregate bytes, age and concurrency; stop and alert at the limit, keeping pending entries. Use a dedicated authenticated, encrypted channel, e.g. host-key-pinned SSH with a separate least-privilege key. Grant the key only the fixed receiver command with fixed scope and queue settings; disable shell access, PTY, agent and port forwarding, and caller-selected paths. Enforce the configured lookback (or tighter), per-frame byte limit and deadline on the receiver. Deliver credentials through private configuration, with arguments, logs and Git limited to nonsecret values. Use the receiver's local queue and separate host credentials.

Send one frame at a time with bounded backoff within its original window. Treat a timeout, missing or malformed receipt, or nonzero receiver exit as unconfirmed. Retire only after the **receiver** exits 0 and returns its durable receipt for that invocation. Alert on expiry and conflicts; retain the original timestamps and scope. The remote wrapper, listener, credentials and schedule are separate deployment prerequisites for this proposal.

## Synthetic proof

`uv run pytest modules/core/ingest/tests/test_octopus_bridge.py` exercises local queuing and the installed CLI frame producer/receiver using a synthetic raw export and native spool.
