#!/usr/bin/env bash
# Packaged at the top level, next to preregistration.json and source/.
set -euo pipefail
if [[ $# != 2 || ( $1 != summary && $1 != audit && $1 != full ) ]]; then
    echo "Usage: bash reproduce.sh {summary|audit|full} NEW_OUTPUT_DIRECTORY" >&2
    exit 2
fi
mode=$1
base=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
output=$(realpath -m -- "$2")
source_root=${ROUND3_SOURCE_ROOT:-"$base/source"}
work_guess=$(dirname "$(dirname "$(dirname "$base")")")
if [[ -z ${WOWFS_WORK_ROOT:-} && -d $work_guess/artifacts/rebuttal-round1 ]]; then
    export WOWFS_WORK_ROOT="$work_guess"
fi
: "${WOWFS_WORK_ROOT:?Set WOWFS_WORK_ROOT to a writable directory outside the source snapshot}"
inputs=${ROUND1_ROOT:-"$WOWFS_WORK_ROOT/artifacts/rebuttal-round1/20261120T140218Z"}
if [[ $output == "$base" || $output == "$base/"* ]]; then
    echo "Choose a separate output directory for the replay." >&2
    exit 2
fi
source "$source_root/scripts/env.sh"
deps=${ROUND1_DEPS:-"$inputs/deps"}
if [[ -d $deps ]]; then
    export PYTHONPATH="$deps:$PYTHONPATH"
fi
runner=( "${ROUND3_PYTHON:-python}" -B )
entry="$source_root/scripts/supplement_round3"
expected=$(cut -d' ' -f1 "$base/preregistration.sha256")
if [[ -e $output ]]; then
    [[ -f $output/.round3_replay && $(cat "$output/.round3_replay") == "$mode $expected" ]] ||
        { echo "Existing directory belongs to another replay." >&2; exit 2; }
else
    mkdir -p "$output"
    printf '%s %s\n' "$mode" "$expected" > "$output/.round3_replay"
fi
report="$base"
if [[ $mode == summary ]]; then
    "${runner[@]}" "$entry/r3_collect.py" --report "$report" --audit "$base/audit" --out "$output/summary"
    exit
fi
if [[ $mode == full ]]; then
    report="$output/run"
    if [[ ! -e $report ]]; then
        mkdir "$report"
        cp -a "$base"/{preregistration.json,preregistration.sha256,bank_manifest.json,environment.json,pilot,truth} "$report"
        mkdir "$report/records"
    fi
fi
for bank in Mage Paladin Warrior; do
    if [[ $mode == full ]]; then
        "${runner[@]}" "$entry/r3_run.py" formal --bank "$bank" --inputs "$inputs" --report "$report" --workers "${ROUND3_WORKERS:-16}"
    fi
    if [[ ! -f $output/audit/$bank/audit.json ]]; then
        if [[ -d $output/audit/$bank ]]; then
            archived="$output/incomplete_audits/$bank-$(date -u +%Y%m%dT%H%M%S%N)"
            mkdir -p "$(dirname "$archived")"
            mv "$output/audit/$bank" "$archived"
        fi
        "${runner[@]}" "$entry/r3_audit.py" --bank "$bank" --inputs "$inputs" --report "$report" --out "$output/audit/$bank"
    fi
done
"${runner[@]}" "$entry/r3_collect.py" --report "$report" --audit "$output/audit" --out "$output/summary"
