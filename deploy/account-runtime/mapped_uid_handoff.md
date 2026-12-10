---
audience: human
doc-type: guide
---

# C32 mapped UID: recording gate and remaining production wiring

The mapped runtime is implemented, but **not deployed or accepted as a complete
two-household in-place upgrade**. The assembly retains two static API accounts;
the concrete provisioning path creates and resumes dynamic lanes, not those
static accounts' existing resources. See the [existing runtime handoff](provision_handoff.md)
and [cutover gates](production-cutover.md). PR #50 remains draft with required
review; synthetic passes and inherited metadata are not approval or a bypass.

## Implemented capabilities and startup interface

- [`octopus_mapped_runtime.py`](octopus_mapped_runtime.py) composes the directory,
  layout and backend clients; attests the running API's image/process, full UID/GID
  maps, config digest and bind inodes; owns dispatch and the existing shared GPU lock.
- [`octopus_mapped_backend.py`](octopus_mapped_backend.py) provisions/resumes host
  control receipts, PostgreSQL identities and rootless NATS; builds exact per-lane
  launch specs, independently supervises Storage/relay and Gateway, and verifies
  live Gateway ownership before publication, readiness and extraction admission.
- [`octopus_mapped_launcher.py`](octopus_mapped_launcher.py) implements the fixed
  host-launched mapped process: private user/mount/PID namespaces, chroot, fresh
  read-only procfs, exact directory binds, privilege drop and synchronous descendant drain.
- [`octopus_mapped_worker.py`](octopus_mapped_worker.py) prepares/verifies private
  runtime configs and inode receipts in the mapped view. The
  [layout helper](mapped_lane_layout_handoff.md) publishes the descriptor and ready CAS.
- [`octopus_mapped_recording.py`](octopus_mapped_recording.py) wraps the existing
  recording gate with split-UID peer checks; [`mapped_extraction.py`](mapped_extraction.py)
  runs stock synchronous extraction with a veto at every admission phase, no scheduler.
- [`octopus_mapped_services.py`](octopus_mapped_services.py) supplies split services
  and pre-listen Gateway recovery. [`octopus_mapped_offline.py`](octopus_mapped_offline.py)
  supplies the fixed wrappers; [offline packaging and limits](../../ai-docs/octopus-mapped-offline.md)
  describe installation into an unpublished release bundle, not live socket roots.

Trusted host entrypoint, **only after release preparation and separate authorization**:

```bash
.venv/bin/python -E -s -B deploy/account-runtime/octopus_mapped_runtime.py \
  --config "$HOST_CONFIG" --assembly "$ASSEMBLY" --binding "$BINDING" \
  --slot-directory "$SLOT_DIRECTORY" --mapped --once
```

Use `--serve` instead of `--once` for the supervisor. The three JSON inputs are
protected host-1000-owned `0600` files; use fixed absolute paths and the interpreter
bound in the assembly. `HostConfig` supplies inventory; `AssemblyConfig` pins the
immutable bundle, host network and fixed selectors; `BindingConfig` pins the live
API and existing smoke-lock inode. The slot must already exist beside the host
control root. There is no migration, slot initialization, discovery or fallback.
`managed_runtime.py --mapped` alone cannot build this assembly.

The internal launcher CLI is `python -I -B octopus_mapped_launcher.py --assembly
PROTECTED_JSON OP [SUBJECT] [EXTRA...]`; every selector must exactly match a
registered `LaunchSpec`. Global specs cover directory, layout prepare/verify/publish
and service prepare/verify; backend-generated lane specs cover recording,
`service_verify SUBJECT extraction`, and Gateway normal/initial start. These are
trusted private-pipe interfaces, never HTTP/user-selected commands or mounts.

## Bind private directories, not SQLite or profile files

Use exact directories owned by the mapped UID (container `10001:10001`; the
fixed Octopus host UID/GID is `110000`; verify both maps against the running API
from the host: `0 1000 1; 1 100000 65536`). Keep private roots `0700` and protected
documents `0600` with no ACL exceptions. Provision only fresh roots from a trusted namespace that owns
the mapped IDs. Keep host metadata and the mapped roots under separate protected
parents. The host service at UID 1000 does not read across this boundary. Its
records can name roots and record device/inode and ownership without granting it
access to their contents. Neither API nor a lane selects mount sources.

The table describes consumer roles, not isolation inside the API's resource tree:
the API mounts the whole dedicated dynamic resource root RW, so unused descendants
are not inaccessible to that trusted same-UID process.

| Exact source | API | Mapped recording process | Mapped Gateway process |
| --- | --- | --- | --- |
| Account directory, including initialization marker | RW | RO at `/ear-c32/directory` | None |
| Authoritative module settings | RW | RO at `/ear-c32/policy` | None |
| One lane's native config dir | None | RO at `/ear-c32/config` | None |
| One lane's spool | RW | RW at `/ear-c32/spool` | None |
| One lane's scratch and projected policy dirs | None | RW at `/ear-c32/scratch` and `/ear-c32/worker-policy` | None |
| One lane's profile dir | RW | None | RO (contains `profile.json`) |
| One lane's Gateway journal and writer config dirs | None | None | Journal RW, writer config RO |
| Durable slot, owner lock, plans, DB admin and broker receipts | None | None | None; host-only |

Extraction receives only directory/config RO and extraction-state RW. Recording
also receives the two fixed offline socket directories RO; see the offline guide.

Workers/Gateway must not mount a whole lane parent, the Docker socket, or an
individual mutable file. Use nonrecursive, private binds; a directory inode check must
match between the writer and reader. SQLite needs the parent for its WAL/SHM;
`os.replace` of a profile must be visible without restarting Gateway. A
read-only mount of the *directory* still shares its lifecycle flock. These are
trusted processes of the same DAC identity, not a sandbox against a hostile API
or trusted host operator. In a host-namespace variant, other mapped roots must
also be hidden behind a host-owned `0700` ancestor.

## Recording: the grant stays next to the lock

[`mapped_recording.py`](mapped_recording.py) keeps the lifecycle-locked grant;
the concrete Octopus entrypoint is `octopus_mapped_recording.py SUBJECT`, selected
by the backend, not the generic example runner. Bundle the fixed scripts, installed
API/recording/extraction/Gateway packages, stock worker tools and offline wrappers
as trusted read-only code. Use no TTY or transcription logging. `accounts.json`
and `config/recording.json` must match the actual API view and reviewed plan.

1. The trusted host owns the existing durable `FairSlot`. A binding calls
   `call_lane(fixed_launcher, permit=…)` synchronously inside `lease.run()`.
   Host discovery/status projections are only eligibility checks. It still
   vetoes on stop and on failed sibling revalidation; no HTTP caller can invoke
   this launcher.
2. The mapped process refreshes the stock v3 policy, starts stock
   `ear-native-worker --scheduled-once`, and waits for its preflight. Only then
   does it ask the host if it may continue. EOF, expiry of the Octopus gate
   reply budget (600 seconds; the generic gate uses five), or anything other than
   the fixed `continue` frame denies. The host never sends a grant.
3. The mapped process refreshes selected policy again and enters the stock
   `AccountDirectory.runtime_admission(subject)` on the actual directory inode.
   Under that shared lock, `_worker` writes and flushes `grant\n` directly to
   the local child pipe. No network call, host handshake, or child wait under
   the lifecycle lock. A prior disable denies; a later disable does not cancel
   admitted work. The stop-veto boundary at the host is sending `continue`;
   after that, drain. This launcher does not forward stop signals to the worker;
   never kill admitted work to clear a slot.
4. The Octopus wrapper converts stock `claimed` to `unknown`: failed prepare or
   lost inner offline transport cannot prove remote execution drained. Hold **both**
   the durable `FairSlot` and the existing `fresh/.offline-gpu-smoke.lock` through
   selection, grant, execution and reply; retain both on `unknown`/`commit_unknown`.
   On exit the runtime parks until proof-based external slot resolution, ignoring
   TERM/INT/HUP while parked. Never auto-clear, recreate or replace either lock.
   SIGKILL/host death loses kernel flocks: independently exclude the legacy service
   before recovery, prove native and remote work stopped, then reconcile publication.

## Gateway and transport choice

Storage/relay remain host services; NATS uses the pinned rootless daemon. Gateway
runs separately in the mapped view with profile RO, writer config RO and journal
RW. Its host unit always enters `octopus_mapped_backend.py --gateway HOST_LANE_ROOT`;
the wrapper selects `octopus_mapped_services.py gateway SUBJECT [--initialize]`.
It persists first-start intent and spends the start fence **before** Popen. Normal
restart never reinitializes, even after a lost ready reply. Keep `gateway.lock`,
`journal.receipt.json`, `journal.sqlite3` and sidecars; missing/mismatched evidence
is unknown, not permission to adopt an old journal or create `gateway.sqlite3`.

Gateway exclusively binds the port before replay, drains `recover_batch(limit=100)`
until `processed == 0` (including all-quarantined batches), then listens and emits
one private ready proof. Recovery failure does not listen. The backend ties that
proof to systemd MainPID, wrapper/launcher/Gateway PID+startticks and mapped journal
receipt/actual DB inode; HTTP 200 alone is insufficient. **Every extraction phase**
rechecks that same live owner and journal before host permission, then the mapped
worker checks lifecycle under the actual directory lock. Changed/missing/restarted
Gateway denies the next phase, without cancelling previously admitted work.

Helper drain scopes preserve the supervisor's stop Event, including nested
handlers. Gateway shutdown now uses the private stdin `stop` frame, not signal
forwarding to namespace PID 1 or admitted work. The actual Gateway closes admission,
drains accepted requests, closes writer/journal/socket and then sends its private
stopped ACK. The host requires both that ACK and joining the launcher/reaper.
EOF, malformed/lost proof or nonzero exit stays UNKNOWN, not successful drain.
Preserve `KillMode=process`, `TimeoutStopSec=infinity`, `SendSIGKILL=no`; do not kill
PID 1 or stop Storage beneath a live writer. Target retained-journal integration
and ordered service shutdown still need acceptance. The host mapping wrapper must
allow newuidmap/newgidmap privilege; apply NNP/no capabilities/no supplementary
groups after mapping, not NNP to that host wrapper before mapping.

The launcher retains the real host network so fixed loopback Storage/Gateway
origins work. API Storage uses the guarded UDS bridge; stock native/Gateway clients
still use the lane's fixed loopback HTTP endpoint. Do not publish Storage or treat
rootless `--network=host` as proof of host reachability. Exact nonrecursive private
binds hide host homes/daemon sockets. OS controls must exclude **all** Docker TCP
endpoints and unauthorized egress; checking ports 2375/2376 is not that policy.
The rootfs top-inode pin is not a recursive content digest. The release must remain
immutable, complete and non-writable to mapped IDs, with no ACL exceptions.
These are trusted same-DAC processes, not a hostile-code sandbox.

## Existing binding / admission slice (synthetic verification only)

[`existing_accounts.py`](existing_accounts.py) now loads an explicit protected
`version: 1` manifest containing exactly two `kind: "existing"` bindings. This is
not a fresh `Plan`, a descriptor, a ready flag or an executable launch recipe.
`ExistingAccounts(path, static_settings).load()` revalidates both households and
fails closed on missing, changed, aliased or ambiguous evidence. It preserves
literal Storage/Gateway URLs, extraction state paths, consumer and journal namespace;
it never rewrites them to fresh-lane conventions.

- Each binding pins the static API settings (excluding replaced frontend bearers),
  the unchanged Storage/recording/extraction config digests, spool and intake DB,
  extraction directory/identity/runtime lock, Gateway journal and profile directory.
  Pins include path, kind, device/inode, UID/GID and existing private mode. The loader
  reads protected config/identity JSON only, not DB or spool payloads, and never
  creates, migrates, re-arms, repairs permissions or changes Publisher/rules/switches.
  The stock extraction identity must match the retained consumer/namespace/URL.
- `migrate_accounts.py --existing-bindings PROTECTED_JSON` validates before staging
  and revalidates before publishing the candidate config. Only this proof seeds
  directory initialization as `ready`. Without it, identity-only migration remains
  `uninitialized`. Static HTTP GET **and POST** return the directory fact and never
  queue a static subject for fresh provisioning. `ready` remains initialization,
  **not** live Storage/Gateway health or permission to dispatch.
- `MappedRuntime(existing=ExistingRuntime(accounts, verify_ready), ...)` resolves
  existing subjects separately from fresh plans, then uses the same FairSlot and
  admission path. The trusted verifier must prove live Storage/Publisher identity,
  Gateway owner/journal, lifecycle/policy view and exclusion of legacy triggers,
  returning synchronous `MappedWork`; JSON cannot supply this proof or commands.
  Recording probes and every extraction permit revalidate the retained binding.
  Missing proof stays UNKNOWN, and endpoint conflicts block both owners. A static
  pending request is never sent to the fresh provisioner.
- Octopus's attested API metadata now supplies the two static subjects. Without an
  installed existing resolver, active static subjects (even uninitialized ones)
  remain UNKNOWN blockers; they are not silently omitted or treated as fresh.

The manifest is an operator-reviewed trust root, not automatic discovery. Storage
is mandatory; other modules can be explicitly pending and prepared incrementally.
Missing resources never imply disabled. `assemble()` installs the existing resolver
only with all seven exact RO selectors: catalog and verify/recording/extraction for
each of the two static subjects. No selector means active static subjects remain
UNKNOWN. The mapped helper reads the protected resources; host UID 1000 never
bypasses DAC to inspect their contents.

Catalog v2 sends no resource paths/configs: full binding fingerprints plus per-role
and optional-identity hashes preserve equality and monotonic-extension checks;
listener origins preserve existing/fresh endpoint collision detection. Both accounts
remain mandatory, including disabled/pending accounts. The shared 8192-byte budget
includes the trailing newline, matches the unchanged backend helper limit, and is
checked at manifest load, incremental acceptance, migration's existing pre-stage /
pre-publication loads, and transport. Over-budget candidates do not advance the
previous snapshot or publish a migration config. Validate a separate candidate before
replacing the protected manifest: directly overwriting it with invalid evidence still
fails closed, never falls back to stale evidence. Full two-account resource capacity
fits without shipping the old full `model_dump()` over the pipe.

[`test_existing_accounts.py`](test_existing_accounts.py) covers retained synthetic
files, actual directory/HTTP behavior and shared-slot dispatch; fresh services there
are doubles. [`test_octopus_existing_runtime.py`](test_octopus_existing_runtime.py)
also executes the real stock recording CLI on a queued synthetic WAV with loopback
Storage and a recognition subprocess. It preserves cutoff/Publisher/history and
checks vetoes and uncertain outcomes. **Nonempty execution is local only**, not
mapped target acceptance or real audio/model/GPU evidence. Target selectors remain
ALL-RO: exact original-path RW spool, scratch and worker-policy directories, offline
service mounts and old-queue exclusive execution handoff are not installed. Do not
copy/chown resources or rewrite configs to fit launcher restrictions. Original
extraction refuses enabled work; enabled retained extraction/Gateway execution has
not been accepted. File pins do not prove live ownership or legacy-worker exclusion.
No production manifest was created or inspected; nothing was deployed.

[`build_mapped_bundle.py`](build_mapped_bundle.py) includes both existing scripts in
the source hash, copy plan and sealed output manifest, with the same bounded build.
Tests check source changes, copied hashes, budget refusal and real-bundle inclusion
in the opt-in release test. Local installed-CPython build verification is separately
reported in the [verification record](../../ai-docs/verification.md#c32-隔离验收证据);
a synthetic copy test is not target rootfs exec acceptance.

## Precisely what remains

The old UID-1000-only backend/owner/DTO blockers are implemented in the mapped
path; do not replace the legacy flows merely because they still exist. The
**minimum mainline work before production cutover** is:

1. **Complete the two existing households' in-place upgrade path (code + tests).**
   `ApiView` requires two static accounts, but `mapped_lane_layout.run()` rejects
   their subjects; `prepare` only creates fresh roots. `migrate_accounts.py` stages
   identity/policy changes and now accepts verified existing binding evidence. Finish
   the concrete existing-lane launch/upgrade path, retaining both households' original DBs,
   Storage identities, spool/cutover, profiles/journals, consumer progress and module paths;
   never reset, copy/reimport history, re-arm or silently turn them into fresh lanes.
   Include recording, extraction/Gateway, policy/device application and retained
   GPS/application bindings as applicable, not just login access. Preserve historical data without reactivating retired collectors.
2. **Resolve static/dynamic dispatch ownership (code + regression).** The current
   existing/fresh resolution now has synthetic three-household coverage and does
   not require a fresh plan for a verified existing binding. Without an installed
   existing verifier, recording still sees UNKNOWN and `freeze_on_unknown=True`
   blocks selection, including a new lane. Prove the same coexistence with actual
   retained workers, without duplicate ownership or weakened vetoes.
   Retaining two static entries alone proves neither complete wiring nor dispatch.
3. **Accept the implemented Gateway shutdown/restart contract on target.** Exercise
   private stop/drain ACK plus launcher join with the retained journal/writer and
   ordered Storage shutdown. Test recovery, lost proof, restart and in-flight stop;
   no group kill, EOF-as-success or timeout-based unlock.
4. **Prepare and attest the exact release (packaging + target verification).** Build
   the immutable rootfs (including `tools.mvp_worker`) and offline wrappers,
   protected host/assembly/binding inputs,
   canonical API view, split roots, endpoint owners, external split-UID allowlists,
   OS egress policy and existing lock pins. Check the extraction per-phase veto path
   fits its 30-second budget; helper timeouts alone do not bound the entire proof.
5. **Run target-shaped acceptance, then review and authorize release.** On disposable
   Octopus resources prove queued stock execution as well as empty-spool idle,
   disable-at-preflight, transport-loss
   dual-lock retention, API/worker SQLite identity, atomic profile replacement,
   same-journal recovery/restart and cross-lane denial, using synthetic inputs.
   Include both preserved households' full module paths, new-account initialization,
   legacy-trigger exclusion and proof-based rollback/reconciliation. Preserve PR #50
   draft/required review until normal review completes; production switch, real audio,
   model calls and external writes still require separate authorization.

Local verification, from the repository root:

```bash
EAR_C32_TEST_UID_MAP=1 .venv/bin/pytest -q \
  deploy/account-runtime/test_mapped_uid_boundary.py \
  deploy/account-runtime/test_mapped_recording.py
```

The opt-in probe requires the vm-remote UID/GID/subordinate ranges and
`unshare`/`setpriv`. It uses only temporary fixtures. The two independent
namespaces share WAL writes, atomic profile replacement and the real directory
flock while host uid 1000 cannot traverse the private roots. The recording test
runs the stock worker against a synthetic publisher with an empty spool; it
also checks exclusive-lock conflict *during the actual grant write and flush*.
Neither is an Octopus deployment or a model/GPU test.

Historical regression counts are not current-worktree acceptance. The handoff's
6937-pass default run preceded the later nonempty stock tests (194 targeted passes);
see the verification record for this change's actual commands/results and exclusions.
Neither local nor kernel-only evidence establishes two-household upgrade or release
acceptance.
