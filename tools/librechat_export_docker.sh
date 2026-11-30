#!/usr/bin/env bash
# Compatibility CLI; keep all source-side behavior in the collection module.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
exec bash "$ROOT/modules/collection/librechat/scripts/librechat_export_docker.sh" "$@"
