"""Deployment composition, defaulting to the source-pinned Octopus HTTP adapter.

Set EAR_GATEWAY_STORAGE_TOKEN and the four EAR_OCTOPUS_* settings documented in
ear_llm_gateway.octopus.create_provider. Custom --provider-factory remains supported.
Account profiles use an explicit private file and trusted HTTPS base allowlist.
No production wire verification, no model fallback, and no body capture by default.
Reevaluation uses the caller-token storage preflight; old storage fails closed.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os

import uvicorn
from ear_storage_client.remote import RemoteStorageClient

from ear_llm_gateway.account_profile import AccountProfileProvider
from ear_llm_gateway.client import endpoint
from ear_llm_gateway.http import create_app
from ear_llm_gateway.journal import Journal
from ear_llm_gateway.models import MAX_PROVIDER_TIMEOUT_SECONDS
from ear_llm_gateway.service import Gateway


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--storage-url", required=True)
    parser.add_argument("--journal", required=True)
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--provider-factory")
    choice.add_argument("--account-model-profile-file")
    parser.add_argument("--approved-model-base-url", action="append", default=[])
    parser.add_argument("--aliases", required=True)
    parser.add_argument("--provider-timeout-seconds", type=int, default=60)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8077)
    args = parser.parse_args()
    writer = journal = None
    try:
        if not 1 <= args.provider_timeout_seconds <= MAX_PROVIDER_TIMEOUT_SECONDS:
            raise ValueError("invalid provider timeout")
        storage_url = str(endpoint(args.storage_url))
        aliases = json.loads(args.aliases)
        if not isinstance(aliases, dict) or any(
            not isinstance(k, str) or not isinstance(v, str) for k, v in aliases.items()
        ):
            raise ValueError
        if args.account_model_profile_file is not None:
            if aliases != {"default": "default"}:
                raise ValueError("invalid account profile aliases")
            provider = AccountProfileProvider(
                profile_file=args.account_model_profile_file,
                approved_base_urls=args.approved_model_base_url,
            )
        else:
            if args.approved_model_base_url:
                raise ValueError("allowlist requires an account profile")
            factory = (
                "ear_llm_gateway.octopus:create_provider"
                if args.provider_factory is None
                else args.provider_factory
            )
            module, name = factory.split(":", 1)
            provider = getattr(importlib.import_module(module), name)()
        writer = RemoteStorageClient(
            os.environ["EAR_GATEWAY_STORAGE_TOKEN"], storage_url, module="llm_gateway"
        )
        journal = Journal(args.journal)
        gateway = Gateway(
            callers=lambda token: RemoteStorageClient(token, storage_url),
            writer=writer,
            provider=provider,
            journal=journal,
            aliases=aliases,
            timeout=args.provider_timeout_seconds,
        )
        # Recover audits before accepting NEW work. A failing ① keeps the
        # deployment unready, rather than quietly accumulating missing records.
        while gateway.recover_batch(limit=100).processed:
            pass
        uvicorn.run(
            create_app(gateway),
            host=args.host,
            port=args.port,
            workers=1,
            access_log=False,
            log_level="warning",
        )
    except Exception:
        # No config/URL/token/import/adapter exception values in stderr.
        parser.exit(
            1, "gateway startup/runtime failed; inspect deployment health without secrets\n"
        )
    finally:
        if writer is not None:
            writer.close()
        if journal is not None:
            journal.close()


if __name__ == "__main__":
    main()
