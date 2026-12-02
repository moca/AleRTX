#!/usr/bin/env bash
set -euo pipefail
for name in ${!AWS_@}; do unset "$name"; done
export AWS_ACCESS_KEY_ID=fixture AWS_SECRET_ACCESS_KEY=fake AWS_EC2_METADATA_DISABLED=true
export AWS_ENDPOINT_URL=https://127.0.0.1:9
root=$(cd "$(dirname "$0")/../.." && pwd)
exec uv run --project "$root" pytest -q -n "${SMOKE_WORKERS:-4}" "$root/smoke/tests"
