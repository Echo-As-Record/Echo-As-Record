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
  [Storage SDK guide](../../modules/core/storage/ai-docs/interface.md) for leases and replay.
- **Models:** `ctx.models` is `None` unless `gateway_url` is provided. Use only a trusted gateway
  URL: the Gateway protocol uses the explicitly supplied `storage_token` for caller auth.
  `ctx.models.complete(call)` takes a call with `module=ctx.module_id`. For recoverable calls,
  persist `call_id` before sending and use `reconcile(call_id)` on an unknown outcome, not a
  fresh model call. See the [gateway guide](../../modules/core/llm_gateway/README.md).

The SDK does not look for endpoints or credentials in the environment or the manifest. A trusted collector that only
submits materials can omit the Storage URL and token; it uses its operator-provisioned
local inbox binding and has no Storage or model access. Optional
clients indicate configuration, not service health. The context manager (or `close()`) closes the
owned HTTP clients, not the independent module process or any durable queue.

## Optional worker readiness heartbeat

Pass `runtime_directory=Path("/run/ear/modules/my_module")` to `ModuleContext.connect()`
if the worker should report readiness. The operator must provision the directory: use an
existing absolute, canonical path whose final component matches the authenticated module ID.
Symlinks are not allowed in the path. Give only that module's worker write access and give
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
[materials guide](../../modules/core/materials/README.md).

## Registration boundary

The third-party package-directory manifest is presentation only (`api_version: 1`, with metadata
and optional settings/frontend declarations). It supplies no credentials, storage grants,
material routes, or Python entry points for the Web API to execute. A Storage administrator
still approves identity, owned types, reads, and subscriptions through the
[existing administrative flow](../../docs/design/plugins-mvp.md).
