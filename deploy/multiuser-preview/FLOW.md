---
audience: human
doc-type: guide
---

# Recording Demo on the designated dual-account preview

This runbook is only for the synthetic preview on `vm-octopus`, rootless project
`ear-preview-5c281890f2eaf711`, published at `127.0.0.1:18286`. It does not apply
to formal Ear. Do not run the older interactions rollback while flow is active.
No image pulls, builds, upload, project-wide operations, or database resets are
part of this rollout. The operator hard-pins the daemon, project, and local images.

## Stage and apply

1. From the existing preview root, make a new `recording-flow-release.XXXXXXXX`
   directory with `mktemp -d`, `umask 077`, and `source/` and `private/` (0700).
   Copy `module-interaction-release.EpUo0Jlv/source/deploy/multiuser-preview/.`
   to `source/`. Add **only** `compose.flow.yaml`, `compose.flow-rollback.yaml`,
   `flow_ctl.py`, `flow_runtime.py`, `flow_provision.py`, `flow_worker.py` and
   `catalog/recording_demo/` from the authorized checkout. Inside the private
   release, make source directories traversable and source files readable by
   the unprivileged container UID (directories 0755, regular files 0644; the
   release parent remains 0700). Keep the old catalog,
   original API config, upgrade marker, receipts and Digest worker files untouched.
2. Run `python3 -B "$release/source/flow_ctl.py" preflight` on vm-octopus. This
   matches the live API config to the prior receipt, checks the pinned images and
   does a read-only additive-provisioning preflight on both preview databases.
3. Use `systemd-run --user` with a unique unit, a bounded deadline (e.g. 900s),
   and `umask 077` to run `python3 -B "$release/source/flow_ctl.py" apply`,
   capturing output in `"$release/private/apply.log"`. Do not interrupt the
   provisioner or start other preview operators while it runs. `flow_ctl.py`
   takes the same lock as `ctl.py`.
4. A successful run writes `private/flow-active.json`; `verify` repeats
   read-only runtime/HTTP topology checks. The apply test is authenticated and
   submits fixtures 1 and 2 using the same request ID in independent queues. It
   requires completed feedback and the persisted synthetic note in each lane,
   with reciprocal feedback/note 404s. It does not publish or test uploads.

The operator stages two network-isolated, token-authenticated JetStream brokers,
and validates both exact streams before waiting on Storage readiness, then
drains finite Digest work. It gracefully stops only the preview API, checks
that the loopback listener is unreachable and rechecks both queues for late writes.
It saves both preview PG baselines privately, stops only preview Storage and Digest
containers and issues the additive credentials once per lane. The PG container and
volume are left in place. The API only mounts its prior queue volumes and the new
read-only catalog. Each Recording Demo worker joins only the matching Storage
namespace, with its unique workbench bearer and private config/spool. All raw
fixture data stays in that spool. Only Storage and the relay receive broker
credentials. Release-local broker/config/receipt/spool volumes are kept for audit
and rollback; do not log, export, or reuse their contents.

## Roll back

Use `python3 -B "$release/source/flow_ctl.py" rollback` on vm-octopus (separate
user unit for a long run, private logging). The operator checks the old project and
live PostgreSQL ID, stops the exposed preview API and only the flow workers/relays,
then brings back the prior API/catalog/browser and Storage bindings and the same
Digest workers. It removes only the flow runtime services and empty broker
networks. When a dedicated adapter publisher remains live, the old Storage API
starts with the `preview-synthetic` publish-only policy (no NATS) from the retained
release. Do not remove this policy unless that publisher is separately revoked via
the sanctioned Storage AuthOperator. No rollback operation rewrites or deletes
registry entries, grants, task histories, baseline or recorded rows, or PostgreSQL
volumes. The new flow marker and rollback receipt are separate from the old Upgrade
marker.

If provisioning is interrupted or a receipt is partial, preserve both the output
volume and all release files and check privately; **never retry issuance**. If the
publisher exists and its verified policy is unavailable, keep the corresponding
Storage stopped. Do not start stock Storage in that state or use the old operator
as a shortcut. Investigate with the Storage operator before resuming.

A prior rollback before acceptance can be resumed **once** with `resume` from
that same release only if both complete receipts, policies and the initialized
active API config were saved and the prior preview was cleanly restored. This
uses the retained credentials and existing DBs, validates the same broker streams,
fences the listener again and never runs issuance or initialization a second time.
Keep the original `flow-rolled-back.json` as attempt history. A failed resume
records `flow-resume-rolled-back.json` and is not automatically retried.

The finite `recheck` action is only for the task-only contract check in this
release after a confirmed resume rollback. It also requires empty Recording Demo
job stores and matches Storage IDs to the original fixtures plus, at most, the
single deterministic per-lane seeded rule. It writes separate attempt receipts;
never use it to retry an issuance, a submitted recording, or an unexplained error.
