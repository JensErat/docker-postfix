#!/bin/sh
# Regression proof for the /proc/<pid>/stat parsing embedded in tests/e2e.sh.
# The comm field is parenthesized but not quoted and may contain spaces or
# parentheses, so fixed-field reads misparse those lines. This extracts every
# parse_proc_stat definition from e2e.sh and runs each against synthetic stat
# lines, covering the shipped parser instead of a copy of it.
set -eu

repo=$(
    unset CDPATH
    cd -- "$(dirname -- "$0")/.." && pwd
)
e2e=$repo/tests/e2e.sh
tmp_root=${TMPDIR:-/tmp}
[ -d /tmp/opencode ] && tmp_root=/tmp/opencode
work=$(mktemp -d "$tmp_root/e2e-proc-parse.XXXXXX")
trap 'rm -rf "$work"' EXIT HUP INT TERM

fail() {
    printf '%s\n' "proc stat parse self-test failed: $*" >&2
    exit 1
}

awk -v dir="$work" '
    /^parse_proc_stat\(\) \{$/ { count++; capturing = 1 }
    capturing { print > (dir "/parse-" count ".sh") }
    capturing && /^\}$/ { capturing = 0 }
' "$e2e"

set -- "$work"/parse-*.sh
[ -e "$1" ] || fail "no parse_proc_stat definition found in $e2e"
definitions=$#
[ "$definitions" -ge 2 ] ||
    fail "expected at least 2 parse_proc_stat definitions in $e2e, found $definitions"

first=$1
shift
for definition in "$@"; do
    cmp -s "$first" "$definition" ||
        fail "parse_proc_stat definitions differ: $first vs $definition"
done

# stat_* are assigned by parse_proc_stat, which is sourced from e2e.sh.
# shellcheck disable=SC2154
run_cases() {
    printf '%s\n' '4321 (postfix qmgr (weird)) S 1 42 42 0 -1 4194560' > "$work/stat-space"
    parse_proc_stat "$work/stat-space" || fail "space-containing comm was rejected"
    [ "$stat_pid" = 4321 ] || fail "pid: got '$stat_pid', want 4321"
    [ "$stat_state" = S ] || fail "state: got '$stat_state', want S"
    [ "$stat_ppid" = 1 ] || fail "ppid: got '$stat_ppid', want 1"
    [ "$stat_pgid" = 42 ] || fail "pgid: got '$stat_pgid', want 42"
    [ "$stat_comm" = 'postfix qmgr (weird)' ] ||
        fail "comm: got '$stat_comm', want 'postfix qmgr (weird)'"

    printf '%s\n' '99 (plain) R 2 99 99 0 -1' > "$work/stat-plain"
    parse_proc_stat "$work/stat-plain" || fail "plain stat line was rejected"
    [ "$stat_pid" = 99 ] && [ "$stat_pgid" = 99 ] && [ "$stat_comm" = plain ] ||
        fail "plain parse mismatch: pid=$stat_pid pgid=$stat_pgid comm=$stat_comm"

    printf '%s\n' '7 (kernel thread) S 0 0 0 0 -1' > "$work/stat-kernel"
    parse_proc_stat "$work/stat-kernel" || fail "zero PGID was rejected"
    [ "$stat_pgid" = 0 ] || fail "zero pgid: got '$stat_pgid'"

    printf '%s\n' 'not-a-stat-line' > "$work/stat-bad"
    if parse_proc_stat "$work/stat-bad"; then
        fail "malformed stat line was accepted: pid=$stat_pid pgid=$stat_pgid"
    fi
}

for definition in "$work"/parse-*.sh; do
    (
        # shellcheck source=/dev/null
        . "$definition"
        run_cases
    ) || fail "definition $definition failed"
done

printf '%s\n' "proc stat parse self-test passed ($definitions definitions)"
