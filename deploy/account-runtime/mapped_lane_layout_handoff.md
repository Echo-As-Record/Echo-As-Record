---
audience: human
doc-type: guide
---

# C32 mapped layout and publication handoff

[`mapped_lane_layout.py`](mapped_lane_layout.py) implements one-shot fresh dynamic
lane preparation, verification and publication. The concrete
[`octopus_mapped_runtime.py`](octopus_mapped_runtime.py) assembly connects it through
[`octopus_mapped_backend.py`](octopus_mapped_backend.py) and the fixed
[`octopus_mapped_launcher.py`](octopus_mapped_launcher.py), not an HTTP endpoint.
Runtime attests the running API's config, process, UID/GID maps and directory
inodes; the launcher establishes the verified view at UID/GID `10001` (host
`110000`), no supplementary groups/capabilities and `no-new-privileges`.
**This is implemented wiring, not a deployment or existing-household migration.**
Use its same protected multiuser config; do not give the tool a copy of the
account directory or file-bind its JSON. Keep these root mounts stable.

`DynamicAccounts` rejects nested mounts under its resource root. Mount the
**dedicated mapped resource root** as one root into the API view (not the host
lane parent). Give the recording and Gateway processes only their exact spool or
profile subdirectory binds as appropriate. The host owns the plan, services,
owner lock, and durable slot in a separate tree. Never mount those objects or
any Docker socket or credentials into the API view. See
[mapped UID handoff](mapped_uid_handoff.md) for startup, security constraints and
the minimum remaining production work.

Use a pinned interpreter and script with a clean environment (for example,
`python -I -B /opt/ear-c32/mapped_lane_layout.py prepare /ear-c32/api-config/api.json`).
Pass exactly two arguments after the script name: `prepare`, `verify`, or
`publish`, followed by the fixed absolute path to the API config. Send one
strict JSON object (at most 1024 bytes, then EOF) on the launcher's private
stdin pipe. `prepare`/`verify` take `version: 1`, `subject`, and `claim` from
one existing host plan. `publish` additionally takes that plan's integer
`storage_port`, its never-issued `binding_token`, and the verified ordinary
`storage_token`. Do not put credentials in argv, shell traces, environment
variables or a logged/container-attached stdin stream. The tool returns only
a status on stdout. No frame may originate from a client.

1. Hold the existing host owner serialization. For an active pending subject,
   call `prepare`. Only a fresh subject directory can be initialized. The tool
   creates a stock SQLite intake and arms it once, leaves `profile.json`
   absent, and writes a receipt binding the plan claim to the directory/DB
   inodes and exact cutover. Exact replay verifies; it does not create or arm
   again. `verify` reads stock SQLite in `mode=ro` and expects its existing
   `DELETE` journal mode; it never changes modes or provisions. Neither
   `prepared` nor `verified` attests current lifecycle or service readiness.
2. The backend rechecks lifecycle and prepares host Storage/relay, identities and
   NATS under the same plan. `octopus_mapped_worker.py` initializes/verifies the
   mapped recording/extraction/writer configs and receipts, without re-arming intake.
   Fixed lane specs bind the exact worker/Gateway directories. Gateway is separate:
   before publication verify its private post-recovery proof, live process tree and
   mapped journal inode/receipt, not only HTTP readiness. Do not dispatch recording
   before `active` **and** `ready`; the durable slot remains host-only.
3. Only after host verification, call `publish`. It rechecks the layout and
   uses the actual account-directory exclusive flock, then the registry lock.
   It fsyncs the exact API descriptor before the pending-to-ready CAS. Do not
   issue a separate CAS from the host. The two files are **not** one filesystem
   transaction: descriptor-only state is fail-closed in stock API/dispatch.
4. For a lost/failed response, read back using the same plan; exact `publish`
   replay is safe after host revalidation. A ready account requires its exact
   existing descriptor; the tool never recreates a missing ready descriptor,
   retracts one, or overwrites a mismatch. A missing layout receipt, changed
   inode/cutover, or unknown pre-existing spool requires operator recovery;
   do not delete, adopt, or re-arm it. Backend resume verifies existing configuration,
   rule/consumer progress and Gateway start fences; it does not use the old
   UID-1000 private-file flow or grant journal initialization again.

## Existing households and release boundary

The assembly requires the **two static API accounts to remain**, while this helper
explicitly rejects every static binding subject. Layout refuses unknown existing
spools; the Gateway path likewise refuses journals without its exact receipts.
Moving/importing or adopting these resources is unsupported. The identity
migration tool does not fill that gap. New dynamic lane initialization/resume is
implemented; both existing households' complete in-place module upgrade is not.
Keep their original data, identities, policy, cutover and progress; do not route them
through fresh `prepare` or remove them merely to satisfy dynamic publication.

Resolve existing-lane bindings and static/dynamic dispatch ownership before release:
static accounts without verified existing selectors remain UNKNOWN, never fresh plans.
Accept the implemented private Gateway stop/drain ACK on target, complete immutable
release packaging and target-shaped two-old-plus-one-new acceptance as listed in the mapped UID handoff. PR #50 remains draft;
required review is expected and must not be bypassed.

Local verification: the new tests use real SQLite, `AccountDirectory`, and
stock ASGI with fake Storage. They simulate a lost reply at each publication write and
check the ASGI authorization and default-off recording policy. The CLI test
mocks only its mapped identity gate for the success path; the separate
`EAR_C32_TEST_UID_MAP=1` kernel probe in the mapped UID handoff tests real
UID/DAC and bind mechanics. Neither starts target services or calls a model.

Reported **1020 passed / 12 skipped** is a synthetic regression baseline; the
separate **41-pass local offline kernel** result is narrower than target-stack
acceptance. Neither establishes a production switch or full two-household upgrade.
