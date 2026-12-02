#!/usr/bin/env bash
set -euo pipefail
if [[ ${1:-} != --cleanup ]]; then
  : "${EMAIL:?set EMAIL to the inbox that will confirm the subscription}"
fi
: "${SMOKE_LEDGER_DIR:?set SMOKE_LEDGER_DIR to persistent storage}"
: "${TMPDIR:?}"
# The project role's session credentials, from the environment (a profile is not used: see below).
for name in AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN; do
  if [[ -z ${!name:-} ]]; then
    echo "Missing $name: export the project role's session credentials (AWS_ACCESS_KEY_ID," \
      "AWS_SECRET_ACCESS_KEY, AWS_SESSION_TOKEN). See docs/maintainers/smoke-test.md." >&2
    exit 2
  fi
done
unset AWS_PROFILE AWS_DEFAULT_PROFILE
export AWS_PAGER='' AWS_EC2_METADATA_DISABLED=true
root=$(cd "$(dirname "$0")/.." && pwd)
exec uv run --project "$root" python "$root/smoke/live.py" "$@"
