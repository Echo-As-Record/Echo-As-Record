---
audience: ai
doc-type: guide
based-on: recording_intake.py, recording_worker.py, native_pipeline.py, native_worker_cli.py, and the approved audio/GPS separation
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
job if the input is unsupported or partial. The decoded sample count sets UTC
`event_end`; a supplied end time is checked against it with a 1 ms tolerance.

## Storage and joined view

Both worker entry points verify the dedicated Storage publish identity before
claiming work and reject startup with a generic `adapter` token. The server must
pin the worker's exact logical version for the credential. The existing general
Storage identity and permissions for legacy Evidence import and other adapters
(such as GPS), the explicit single-capture `tools/ear_native_once.py` tool, and the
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
  `committing` fence. The Storage request ID is `job_id`. A lost/unverifiable
  receipt becomes `blocked/commit_unknown`, remains available for trusted
  reconciliation and requires manual review. For blocked jobs with no join ID,
  verify the rows in authoritative Storage. A claimed job before the `committing`
  fence can recover and reuse its saved batch without rerunning recognition.

When the worker's protected config includes `module_state_dir`, it reads the existing
`recording_upload` policy before opening the worker/transport and before every claim.
Missing or unsafe policy fails closed. A paused lane takes no new work; an already
claimed unit can settle without starting another. The current vm-octopus deployment
remains receive-only. Arming the spool and starting recognition are separate
operator actions.
