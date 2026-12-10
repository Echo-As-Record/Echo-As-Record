---
audience: human
doc-type: guide
---

# Ear module SDK (`ear-module-sdk`)

A single Python 3.12+ connection for trusted Ear server modules running in their own process
on POSIX. Install from the Ear workspace (`uv sync --locked`). A standalone installation needs
this SDK and its Ear dependency distributions from a compatible release. The SDK does not
install, start, or stop modules or register callbacks with the Ear Web API.

```python
from ear_module_sdk import ModuleContext
from ear_storage_client import Query

with ModuleContext.connect(
    "my_module", storage_url=storage_url, storage_token=operator_token
) as ctx:
    page = ctx.storage.query(Query(data_type="my_module_record"))
```

## Connections and data permissions

- **Storage and events:** `ctx.storage` is the authenticated `RemoteStorageClient`. At connection,
  the SDK checks the ID returned by Storage's `GET /v1/identity` against `module_id`. An identity
  match is not a grant; Storage checks current permissions on every operation. Use `query()`
  or other Storage reads, and `write(ops, context, request_id=...)` for atomic batch writes.
  On `CommitUnknown`, replay the same request ID, operations, and context; do not replan.
- **Durable processing:** use `ctx.storage.subscribe(consumer, handler, event_types=...)`, then
  explicitly call `poll_once(consumer)` or `run_until_idle(max_deliveries=...)`. The handler runs
  in the module process. Commit business effects and `MarkProcessed` in the same batch, and
  call `WriteResult.check()` before returning. Delivery is at least once; keep the same consumer
  across restarts. Historical reprocessing requires the existing admin flow. See the
  [Storage SDK guide](../../storage/ai-docs/interface.md) for leases and replay.
- **Models:** `ctx.models` is `None` unless `gateway_url` is provided. Use only a trusted gateway
  URL: the Gateway protocol uses the explicitly supplied `storage_token` for caller auth.
  `ctx.models.complete(call)` takes a call with `module=ctx.module_id`. For recoverable calls,
  persist `call_id` before sending and use `reconcile(call_id)` on an unknown outcome, not a
  fresh model call. See the [gateway guide](../../llm_gateway/README.md).

The SDK does not look for endpoints or credentials in the environment or the manifest. A trusted collector that only
submits materials can omit the Storage URL and token; it uses its operator-provisioned
local inbox binding and has no Storage or model access. Optional
clients indicate configuration, not service health. The context manager (or `close()`) closes the
owned HTTP clients, not the independent module process or any durable queue.

## Optional module readiness heartbeat

Pass `runtime_directory=Path("/run/ear/modules/my_module")` to `ModuleContext.connect()`
if the module should report readiness. The operator must provision the directory: use an
existing absolute, canonical path whose final component matches the authenticated module ID.
Symlinks are not allowed in the path. Give only that module write access and give
the API enough access to read the marker through the deployment's directory permissions/ACLs.
The SDK neither derives the path nor creates the directory.

Once the work loop is healthy, have it call `ctx.report_ready()` and repeat while it stays
healthy (for example, every 15 seconds). Connecting does not report readiness or start a thread.
`report_ready()` atomically replaces `ready` with an empty `0644` regular file. Its modification
time is the only signal. The Web API reads it independently: a timestamp expires after 60 seconds,
and a timestamp more than 5 seconds in the future is invalid. Closing the context leaves the
marker alone; if reports stop, readiness returns to unknown on expiry. Calling `report_ready()`
without a configured directory raises `RuntimeError`; filesystem errors are surfaced to the caller.

## Embedded material intake and consumption

Both capabilities default to `None` and can be enabled independently. The operator must
explicitly provide an existing private inbox `material_root` (`Path`, canonical and mode `0700`).

- **Send:** set `material_source` and `material_policy` together. Supply routing policy from
  trusted deployment configuration, e.g. `Policy.from_file(path)` from `ear_materials`.
  `ctx.material_sender.accept(material, stream)` calls `Inbox.accept` with that fixed source
  and policy, not identifiers or route choices from the payload. The receipt confirms inbox
  persistence, not completion of downstream work.
- **Consume:** set `material_target` to the operator-assigned inbox route target.
  `ctx.material_consumer.deliver_once(handle)` calls `Inbox.deliver_once` for that target only.
  The local handler receives `(delivery, stream)` and returns only once it has durably and
  idempotently accepted the material; the stream is valid only during the call.

This path is for trusted co-located processes only. Access to the inbox filesystem is itself
privileged; the SDK binding is not an isolation mechanism for untrusted plugins. Device/client
uploads use the existing intake protocol, not this SDK. See the
[materials guide](../../materials/README.md).

## Durable module interactions

For trusted co-located processes, use `ModuleInteractions(directory)` on the parent API side
and pass `interaction_directory=directory` to the module's `ModuleContext.connect()`.
For an isolated module, use the HTTP handoff below instead of mounting the interaction store.
This local capability works without Storage or the model gateway. The operator provisions one
existing, absolute, canonical `0700` directory per account and module. Bind it from trusted configuration, not
from a request path or a claimed identity. The SDK does not receive an account ID or choose a
binding. The parent and module must both run with the directory owner's effective UID and
share a filesystem that honors POSIX `flock`, SQLite file locks and `fsync`. Do not replace,
remount, or restore the directory while it is in use. Only these trusted processes should
access it; this is not a sandbox or a substitute for API authorization.

The API validates manifest declarations, defaults and setting values. Call
`initialize(defaults)` before use (`{}` for task-only bindings); repeated initialization
requires the same defaults and never resets saved settings or jobs. Connecting only binds the
configured directory. Initial settings are `{"revision": 1, "values": defaults}`.
`update_settings(expected_revision, values)` replaces the complete values object using
compare-and-swap. A stale revision conflicts even if the values match; an exact no-op at the
current revision keeps that revision. There is no SDK migration for changed defaults.

```python
from pathlib import Path
from ear_module_sdk import ModuleContext


def handle(request_id: str, payload: dict, settings: dict) -> dict:
    # The settings snapshot is taken when the task is claimed, not when submitted.
    return {"accepted": True, "settings_revision": settings["revision"]}


with ModuleContext.connect("my_module", interaction_directory=Path(configured_directory)) as ctx:
    assert ctx.interactions is not None
    ctx.interactions.initialize({"enabled": True})  # Same validated defaults as the API.
    ctx.interactions.run_once(handle)  # Call repeatedly from your own module loop.
```

- `submit(request_id, payload)` accepts a lowercase canonical UUIDv4 or UUIDv7. Resubmitting
  the same ID with the same canonical JSON returns the existing job; a different payload
  conflicts. `job(request_id)` reads one job. Both return `request_id` and `state`, plus a
  `result` object only for `succeeded`. Treat results as caller-visible: do not return secrets
  or echo internal inputs. `jobs()` returns at most 100 summaries (newest submissions first)
  with only `request_id` and `state`; payloads and settings never appear in job responses.
- `run_once(handler)` runs one queued job, oldest first, after durably changing its state to
  `processing`. It returns the job or `None` if idle or another process holds the binding's
  execution lock. A handler exception or invalid result changes the job to `blocked` without
  exposing internal details. If a process dies, the next process to acquire the lock changes
  the abandoned `processing` job to `blocked` before claiming another job. A blocked ID is
  never executed again: reconcile any uncertain external effects before submitting fresh work
  under a new ID. This mechanism does not grant permission to perform external actions.
- Defaults and settings values are limited to 64 KiB per object; payloads and results to
  16 KiB per object, using canonical UTF-8 JSON. Each binding allows 128 outstanding
  (`queued`/`processing`) jobs and retains up to 4,096 IDs. It does not evict old records to
  make space: an evicted ID could be interpreted as new work. Retain or back up the private
  database as required for idempotency; reconcile affected work before replacing it.

| Exception | Suggested HTTP status | Stable `.code` values |
| --- | --- | --- |
| `InteractionConflict` | 409 | `defaults_mismatch`, `revision_mismatch`, `request_id_conflict` |
| `InteractionUnavailable` | 503 | `store_unavailable` |
| `InteractionNotFound` | 404 | `job_not_found` |
| `InteractionCapacity` | 409 | `queue_full`, `history_full`, `revision_exhausted`, `json_too_large` |
| `ValueError` | 422 | Invalid UUID, revision or JSON input |

## Remote module tasks over HTTP

Configure all three values from trusted deployment configuration: `interaction_caller_url`
(the isolated API origin, without a route), `interaction_caller_token` (the dedicated module
caller bearer), and `interaction_caller_host` (the API's expected public `Host`, including its
port if configured, without a scheme). The connection goes to the URL, not the `Host` header.
Use plain HTTP only on an isolated network; HTTPS verifies the URL's host. The client sends the
configured `Host` as-is, does not use proxy or credential settings from the environment, and
never follows redirects. Connecting does not make a request.

```python
from ear_module_sdk import ModuleContext


def handle(request_id: str, payload: dict, settings: dict) -> dict:
    return {"accepted": True, "settings_revision": settings["revision"]}


with ModuleContext.connect(
    "my_module",
    interaction_caller_url=task_api_origin,
    interaction_caller_token=caller_token,
    interaction_caller_host=expected_public_host,
) as ctx:
    assert ctx.tasks is not None
    job = ctx.tasks.run_once(handle)  # Call from your module loop; back off when idle.
```

`ctx.tasks` is a `ModuleTaskClient` (also importable from `ear_module_sdk.tasks`).
It uses `POST /v1/module-tasks/claim` and `POST /v1/module-tasks/complete`, never opens the
interaction store, and sends no account or module selector. The API binds the bearer to one
account and one module. The deployment grants access through `interaction_callers` or
`managed_module_callers`; the SDK does not configure these grants. A managed caller can use
`task_settings()` (`GET /v1/module-tasks/settings`) once at the start of a task to obtain a
`TaskSettings` snapshot. Do not refresh a claim's settings during execution. There is no
settings-write, submission or job-query API. You do not need `interaction_directory`, Storage
credentials or shared files. `ctx.interactions` remains the separate, local-only capability.

For a managed material delivery, use `ManagedMaterialConsumer(origin, caller_token, module_id)`
from `ear_module_sdk.managed_materials` with the assigned one-use ticket. The material client
uses the same claim and complete routes; pass the ticket through unchanged.

`run_once` calls the handler only for a validated claim and passes the request ID, payload,
and claim-time settings snapshot (`revision` and `values`). It returns `None` for idle or busy,
or the confirmed `succeeded`/`blocked` job. Handler exceptions, invalid results, and results
containing the current caller token or claim ID are sent as `result: null` to block the job.
Return only caller-visible data. Payloads and results are limited to 16 KiB each, and settings
values to 64 KiB, measured as compact UTF-8 JSON. Requests have explicit timeouts and bounded
response bodies.

A failed claim raises `ModuleTaskError` without running the handler. If the handler ran but the
completion was not confirmed, `run_once` raises `ModuleTaskCompletionUnknown` with the
`request_id` for reconciliation. Neither exception includes response bodies, credentials, or
claim IDs. The SDK makes one attempt per HTTP call. Do not rerun the handler or submit a new
job to retry an uncertain completion; the protocol only permits replaying the same claim and
result while the lease is valid, and this client does not replay. A lost or expired claim is
blocked by the API on a later poll, not requeued. Lease expiry does not undo external effects.

## Registration boundary

The third-party package-directory manifest is presentation only (`api_version: 1`, with metadata
and optional settings/frontend declarations). It supplies no credentials, storage grants,
material routes, or Python entry points for the Web API to execute. A Storage administrator
still approves identity, owned types, reads, and subscriptions through the
[existing administrative flow](../../../../docs/design/plugins-mvp.md).
