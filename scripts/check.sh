#!/usr/bin/env bash
if (( BASH_VERSINFO[0] < 4 || (BASH_VERSINFO[0] == 4 && BASH_VERSINFO[1] < 4) )); then
    echo 'scripts/check.sh requires Bash 4.4 or newer. On macOS install a newer Bash and add it to PATH.' >&2
    exit 2
fi
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
mode=full
tf_cmd='test'
pytest_args=()
case "$#:${1-}" in
    0:) ;;
    1:--fast) mode=fast; tf_cmd=validate; pytest_args=(-m 'not emulator') ;;
    1:--terraform) mode=terraform ;;
    *) echo 'Usage: scripts/check.sh [--fast|--terraform]' >&2; exit 2 ;;
esac
checkout=false
dirty=''
if [[ -e .git ]]; then
    checkout=true
    tree=$(git rev-parse --verify 'HEAD^{tree}' 2>/dev/null) || {
        echo 'Cannot identify committed tree. Check that the checkout has a commit.' >&2
        exit 1
    }
    changes=$(git status --porcelain) || exit 1
    if [[ -n $changes ]]; then dirty=' (dirty)'; fi
else
    tree=$(find . \( -name .terraform -o -name .venv -o -name __pycache__ -o -name .mypy_cache -o -name .pytest_cache \) -prune -o -type f -print0 |
        LC_ALL=C sort -z | xargs -0 sha256sum | sha256sum) || exit 1
    tree=${tree%% *}
fi
prefix=${TMPDIR:-/tmp}/check-$tree-$mode
log=$(mktemp "$prefix.XXXXXX.log" 2>/dev/null) || {
    printf 'Cannot create check log under %s. Check the directory and its permissions.\n' "${TMPDIR:-/tmp}" >&2
    exit 1
}
ln -sfn "${log##*/}" "$prefix.latest.log" || exit 1
exec 3>&1
trap 'printf "Log: %s\n" "$log" >&3' EXIT
printf 'Log: %s%s\n' "$log" "$dirty" | tee "$log" || exit 1
# Keep installation hints visible while suite output goes to the log.
require_tool() {
    if command -v "$1" >/dev/null; then return 0; fi
    printf 'Missing %s. %s\n' "$1" "$2"
    printf 'Missing %s. %s\n' "$1" "$2" >&3
    return 1
}
need_uv() { require_tool uv 'Install uv from https://docs.astral.sh/uv/getting-started/installation/'; }
python_tests() {
    need_uv || return 1
    if [[ $mode == full ]]; then
        require_tool "${ALERTX_EMULATOR_BIN:-aws-emulator}" 'Install aws-emulator from https://docs.aws.amazon.com/emulator/latest/userguide/ and set ALERTX_EMULATOR_BIN or PATH.' || return 1
    fi
    uv run pytest "${pytest_args[@]}" 3>&-
}
type_check() { need_uv && uv run mypy 3>&-; }
smoke_tests() { need_uv && smoke/tests/run.sh 3>&-; }
overall=PASS
start=$SECONDS
queue_start=''
interrupt() {
    trap '' INT TERM
    local end=${queue_start:-$SECONDS}
    if [[ -n ${suite_name:-} ]]; then
        printf '%s INTERRUPTED %ds\n' "$suite_name" "$((end - suite_start))" | tee -a "$log" >&3
    fi
    printf 'overall INTERRUPTED %ds\n' "$((end - start))" | tee -a "$log" >&3
    exit 130
}
trap interrupt INT TERM
run() {
    # The interrupt trap can read these locals while this suite is running.
    local suite_name=$1 suite_start=$SECONDS
    shift
    local result=PASS
    if ! "$@" >>"$log" 2>&1; then result=FAIL; overall=FAIL; fi
    printf '%s %s %ds\n' "$suite_name" "$result" "$((SECONDS - suite_start))" | tee -a "$log"
}
pre_hook() {
    [[ -n ${CHECK_PRE_HOOK:-} ]] || return 0
    local began=$SECONDS result=PASS elapsed
    queue_start=$began
    echo 'pre-hook: waiting…' >&2
    bash -c "$CHECK_PRE_HOOK" >>"$log" 3>&- || result=FAIL
    elapsed=$((SECONDS - began))
    start=$((start + elapsed))
    queue_start=
    printf 'pre-hook %s %ds (queue, not in overall)\n' "$result" "$elapsed" | tee -a "$log"
    if [[ $result == FAIL ]]; then
        printf 'overall FAIL %ds\n' "$((SECONDS - start))" | tee -a "$log"
        exit 1
    fi
}
if [[ $mode != terraform ]]; then run mypy type_check; fi
terraform_suite() (
    require_tool terraform 'Install Terraform from https://developer.hashicorp.com/terraform/install' || exit 1
    exec 3>&-
    cd "$1" && terraform init -backend=false -input=false && terraform "$tf_cmd"
)
test_files() {
    if "$checkout"; then
        git ls-files -z '*.tftest.hcl'
    else
        find . -name .terraform -prune -o -type f -name '*.tftest.hcl' -print0
    fi
}
declare -A seen=()
exec {files_fd}< <(test_files)
discovery_pid=$!
while IFS= read -r -d '' -u "$files_fd" file; do
    file=${file#./}
    root=$(dirname "$file")
    if [[ ${root##*/} == tests ]]; then root=$(dirname "$root"); fi
    if [[ ! ${seen[$root]+found} ]]; then
        seen[$root]=1
        run "terraform $root" terraform_suite "$root"
    fi
done
exec {files_fd}<&-
if ! wait "$discovery_pid"; then run "terraform discovery" false; fi
if [[ $mode != terraform ]]; then
    pre_hook
    run pytest python_tests
fi
if [[ $mode == full ]]; then
    pre_hook
    run smoke smoke_tests
fi
printf 'overall %s %ds\n' "$overall" "$((SECONDS - start))" | tee -a "$log"
[[ $overall == PASS ]]
