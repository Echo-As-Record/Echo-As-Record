---
audience: ai
doc-type: guide
based-on: recognition_decode.py, recording_intake.py, recording_worker.py, native_pipeline.py, native_worker_cli.py, and the approved audio/GPS separation
---

# RecordingIntake audio preprocessing

This is an opt-in Linux worker for verified audio jobs in one private local
`RecordingIntake` spool. Arm and configure the worker explicitly.
Keep the spool, destination and adapter profile stable across restarts.
`ear-native-worker` is the canonical installed command. The repository script
`python tools/ear_recording_preprocess.py` is a compatibility alias with the same
flags, runtime, exit codes and dedicated credential requirement.

## First use and operation

1. A trusted local operator runs
   `uv run ear-native-worker --arm-new-uploads /absolute/spool`
   against the private spool used by the upload producer. This invokes
   `RecordingIntake.arm_new_uploads()` as a local SQLite-only operation.
   The cutoff is the highest committed SQLite job sequence under the same write
   lock as intake acceptance. Already accepted uploads remain untouched, even
   when resubmitted. An upload durably accepted after cutover is eligible regardless
   of its capture timestamp. Re-arming preserves the original cutoff. Use the intake API
   as the sole writer of the upload history; keep manual imports, deletions and merges out of the spool.
2. Run `uv run ear-native-worker --config /absolute/private.json --once`.
   `--once` (default) handles at most one eligible job. `--watch` polls until
   SIGTERM/SIGINT, completing the in-flight job before stopping. `processed`
   reports a handled claim; check its intake status for the publication result.

Required config keys (regular single-link owner-only `0600` file):

| Key | Value |
|---|---|
| `spool_root`, `scratch_dir` | Absolute, existing, trusted owner-only `0700` directories |
| `adapter_version` | Fixed `ear-native/0.1.0+<profile>`; use a new profile for normalization/model changes |
| `launcher_argv` | Explicit trusted executable and arguments, including any required sandbox launcher |
| `ffmpeg_path`, `ffprobe_path` | Absolute trusted `fd:`-capable executables for M4A |
| `offline_isolated` | `true`; operator attestation that OS isolation is in place |
| `storage_url`, `storage_token` | Explicit HTTPS origin or literal loopback HTTP origin and [dedicated recording-publish credential](../../../core/storage/ai-docs/interface.md#dedicated-recordingintake-publisher-opt-in) |

The only optional keys are `module_state_dir` (absolute policy directory) and
`offline_sockets` (`{"decode": "/...", "recognize": "/..."}`, matching the installed
shims). If configured, both sockets must pass the same-UID listener preflight before
claiming work. Only `--watch` with both sockets configured advertises processing
readiness after the startup Storage identity and socket checks. The lease is withdrawn
on pause or shutdown.
Check listener health over time and validate model/GPU operation separately.

Provision OS-enforced no-egress/isolation for provider processes and decoder,
read-only trusted model assets, private scratch, hard resource limits and whole-job
teardown before any real use. Provision the recognizer explicitly and use fixed launcher
arguments free of source paths, timestamps and credentials.
The built-in chunked bridge supports canonical 16 kHz mono PCM16 WAV and validated
single-track AAC-LC/ALAC M4A/MP4 up to 31 minutes. The worker rejects the entire
job if the input is unsupported or decoding is incomplete. The decoded sample count sets UTC
`event_end`; a supplied end time must be within 1 ms, temporarily 200 ms for
`audio/mp4` on a `phone:` channel. Two supplied ends must still match exactly.

For iPhone 16 kHz mono AAC-LC, both decoder paths accept a 2112-sample
start only when the first packet signals that exact skip and a single Apple
`iTunSMPB` item agrees with the complete packet timeline. FFmpeg removes
the priming samples. Trim only the declared final padding (less than one
AAC frame), leaving the original M4A untouched. Missing or contradictory
timing fails closed. See [synthetic cases](../tests/test_apple_m4a.py).
Deploy with a new recognition profile. Previously failed jobs are not replayed.

## Managed single pass

The installed `ear.builtin.v1` adapter `recording_upload` is trusted bundled code, not a user plugin. [module_runtime.py](../src/ear_adapter/module_runtime.py) imports no inference stack during discovery. `provision(root, fresh=...)` only prepares or verifies the spool; `readiness(root)` observes a live watch lease or the brief verified execution window of a portable pass; it cannot assert persistent idle availability. Never run the legacy dispatcher or standalone worker against a managed lane: those compatibility paths have their own, potentially earlier cutover.

**Self-contained release.** The [complete build](../README.md#自足录音发行包) also installs a release-side grant. Only a locked built-in can bind the runtime directory. [Bundle](../src/ear_adapter/bundled.py) verifies its inventory, uses private static FFmpeg tools and preflights all three models before admission. It requires no external listeners. Each isolated process uses a fresh temporary directory and the [Linux launcher](../runtime/isolate.c) with Landlock, seccomp, resource limits, private stdio and parent-death handling. No shared writable model cache. Runtime status reports a recent successful pass, not permanently resident models. An explicit operator policy overrides the packaged grant. The separate socket-based path below is for deployments with an external provider.

**Automatic processing.** With `auto_process=false` the managed adapter still activates and receives, but returns before model preflight, worker recovery, claim or publication. It reports a paused lane, not a disabled upload endpoint. Existing snapshots default to true. Re-enabling does not move cutovers or replay failed or ambiguous submissions. Already admitted work drains normally.

**Bundled window policy.** The trusted per-task system snapshot defaults to `resident=true` and `split_threshold=1` (seconds, inclusive range 1–30). [Session transport](../src/ear_adapter/recognition_session.py) sends only a UTC pair, length and canonical WAV via inherited pipes. Up to two windows are in flight: MOSS runs on the reader thread while the preceding ECAPA/PaNNs stage flushes its ordered JSON reply on a single feature thread. No state crosses recordings. Turning residency off restores staged one-shot loading, not the old failure policy. External shims retain the original protocol and fail-closed behavior.

**Generation budget.** The bundled launcher receives a final private `dynamic:rate:cap` argument (default `1:32:2048`; see [settings](../README.md#自足录音发行包)). Both modes budget new tokens from the actual 16 kHz PCM frame count, not metadata. When configured, one-shot and session replies include a validated `generation` object. An exhausted budget without EOS returns `partial`, never truncated text. Ordered `LongRecognitionReport.attempts` includes replaced parents, frames, split depth, budget, generated count (including EOS, excluding prompt), generation milliseconds (not load or feature time), reason and split intent. Timeout counts and generation times are unknown. The in-memory trace contains no token IDs or text and does not enter the Storage batch. No changes to external shims.

[Window scheduling](../src/ear_adapter/recognition_long.py) tries every original window before queued subdivisions. Incomplete ASR, a reported inference failure or a per-window timeout splits the failed interval at its integer frame midpoint if its length is at least the threshold. On a complete semantic failure reply (`partial` or `failed`), parallel resident sessions still close stdin cleanly before splitting so the pooled broker returns warmed workers to `idle` rather than retiring them; a timeout discards the process group and resends any unconfirmed lookahead in a fresh session. Cooperative stop requests interrupt in-flight recognition before commit and return the claimed job or processor stage to `queued` without consuming a retry attempt. Leaves may be as short as 0.5 s. The overall deadline, byte/record caps, malformed replies, initialization and normalization failures remain fatal. No verified leaf means no publication. Only the managed spool can accept explicit gaps: it validates successful rows against nonoverlapping ranges, orders them by frame and freezes a single atomic batch. The original `audio_ref` display text states the missing duration. The private result retains UTC pairs; the authorized initial result view exposes optional `recognition_gaps` only after confirmed publication. No new Storage payload field, partial model output, or per-window commits. The spool does not resume unfinished inference across worker restarts. When an anchor has already succeeded in split-processor mode, resubmitting the same audio under a new source identity re-queues only pre-commit failed processor stages authorized by the new delivery (retaining the new `Inbox` receipt as a processing input without altering the published anchor's `file_ref.path`).

**Portable adapter with external services.** Use the trusted SDK `ModuleContext`. `validate(options)` accepts exactly `offline_isolated: true`, `adapter_version`, `launcher_argv` (either the standard `/opt/ear-c32/offline/recognize` alone or an absolute trusted shim followed by `--ear-task-settings`), `ffmpeg_path`, `ffprobe_path`, and `offline_sockets` with distinct `decode` and `recognize` sockets in private directories. No lane, policy, credentials or Storage overrides. Activation and intake require host lifecycle authorization: `activate(context, inbox=None)` pins or verifies the cutovers described below and `receive(context, inbox)` handles at most one eligible material. Do not pass an inbox into `run(context)`. This last call runs on a dedicated host scheduling thread, not the Web request path; no signal/logging configuration, extra CLI process or TCP fallback. The trusted host binds a private per-account Storage transport and origin. The module binds the settings snapshot, verifies publisher identity and probes both same-UID listeners, checks stop intent and calls `context.admit()` once before claiming. The returned string uses the console statuses below. Stop requests prevent a new claim and drain an existing job. No idle heartbeat is implied.

**Private console alternative.**

1. Under the trusted host's account lifecycle fence, check authorization and project the current v3 policy. At explicit activation only, call `arm(root, subject=subject, inbox=inbox)`; omit `inbox` to start with Web uploads and call again on first device authorization. `root` is the private `<subject>/spool` directory. Pass only the account's verified `Inbox` (including device generation and source checks), never a request path. The host must keep store identities stable during each operation. Linux `user.*` xattrs must be supported and retained: `user.ear-recording-v1` binds the lane to each store's device, inode and random generation and pins separate last committed sequences. Registration never advances either mark. Missing generations, replaced files or partial activation require explicit operator review; never clear tags or automatically re-arm on failure.
2. Start the installed `ear-recording-module --once` with clean environment and private pipes. Write one strict UTF-8 JSON line (≤32 KiB including newline): `version` (1), `subject` (internal lane name), `settings` (the native config above, with required `<subject>/worker-policy`, `<subject>/spool` and `<subject>/scratch`), `global_settings` (three device preferences), `global_revision` and `account_revision` (nonnegative safe integers). Use the trusted per-account Storage binding and a validated offline launcher; never derive credentials, commands or paths from preferences. The module binds placement and verifies publisher identity and configured sockets before requesting authorization.
3. On `{"status":"awaiting_admission"}`, recheck lifecycle, permissions and stop intent. While fenced the trusted adapter may call `dispatch(root, subject=subject, inbox=inbox)` once to durably enqueue one eligible `speech` / `recording_audio` v1 material; check authorization again before sending `grant` plus newline. EOF refuses. No material root or catalog is supplied to the subprocess. The grant permits **at most one** post-cutover job (possibly an earlier Web upload); dispatch and publication are not the same acknowledgment. No transaction or exclusive spool database lock spans the grant wait.
4. The final line contains only `status`. Exit 0: `published`, `claimed` (inspect intake for actual outcome), `idle`, `disabled`, `refused`, `stopped`; exit 1: `cutover_required`, `busy`, `unavailable`, `commit_unknown`; exit 2: `invalid_config`. SIGTERM/SIGINT before grant stops without claiming; after claim drain the current job, never force-kill a publication. Lost or ambiguous replies after grant require reconciliation, not blind replay. Preserve the existing blocked-commit fence and per-account data isolation. A synthetic shim and in-memory Storage test the protocol, not real model weights, GPU support or deployed service health.

## Storage and joined view

Both worker entry points verify the dedicated Storage publish identity before
claiming work and reject startup with a generic `adapter` token. The server must
pin the worker's exact logical version for the credential. The existing general
Storage identity and permissions for other adapters (such as GPS), the explicit single-capture `tools/ear_native_once.py` tool, and the
API's separately authorized result reads continue to use their own paths and
permissions. Use only upgraded worker binaries with this spool.

- `RecordingIntake.published_audio_ref_id(job_id) -> str | None` is a **trusted
  internal lookup** for confirmed publication. Verify intake ownership before
  using the lookup, then fetch the returned `audio_ref` via authorized Storage
  reads. The public intake status has no paths, embeddings, or transcript text.
- `audio_ref.payload.upstream.capture_id == job_id`; each record carries the verified `collection_channel_id`,
  recording preprocessor ID/version and plain `display_text`. `source_system` in the payload is `ear-native`; the spool label is not a channel.
  `file_ref.path` is relative to the configured **spool root** and describes the
  original uploaded bytes with `sha256` and `size`.
- Query `transcript_segment`, `local_speaker`, `voiceprint`, and `ambient_sound`
  with `Query(type, where={"audio_ref_id": audio_ref.id})`, paging normally.
  Transcripts link `local_speaker_id` and nullable `voiceprint_id`; a voiceprint
  links its `local_speaker_id` and the `transcript_segment_ids` used to make it.
  See [payloads](payloads.md). A speaker label is local to its diarization scope.
  Person/location joins are downstream; use `voiceprint_id` for person attribution
  and the UTC event interval for any independently defined GPS matching. A
  physical-device join requires an independently obtained device identity.
- The worker freezes one audio-only `AppendRaw` batch before the durable
  `committing` fence. The Storage request ID is `job_id`. On an ambiguous remote
  write or incomplete acknowledgement, check the [scoped receipt proof](../../../core/storage/ai-docs/interface.md)
  once without sending the batch again. Only a matching proof confirms success.
  If not confirmed (including an unavailable or older server), preserve
  `blocked/commit_unknown`. A crash at the fence still requires manual review.
- For an explicitly selected blocked job, the trusted operator must hold the
  active account execution lease, verify the lane, policy and cutover, and use
  that account's dedicated publisher and private Storage transport. Inside
  `intake.worker(after=after, recover=False)`, call
  `worker.reconcile_publication(job_id, NativeRecordingPublication(storage).confirm)`.
  This checks the saved batch against the job and authoritative receipt, then
  conditionally changes only that same blocked attempt to `succeeded`. No claim,
  model invocation, blob rewrite, batch submission or slot release is involved.
  False or an exception is not permission to retry. A claimed job before the
  `committing` fence can recover and reuse its saved batch without rerunning recognition.

When the worker's protected config includes `module_state_dir`, it reads the existing
`recording_upload` policy before opening the worker/transport and before every claim.
Missing or unsafe policy fails closed. A paused lane takes no new work; an already
claimed unit can settle without starting another. Arming the spool and starting
recognition are separate
operator actions.
