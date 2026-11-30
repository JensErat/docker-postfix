#!/bin/sh
# Keep Postfix in the foreground and translate Docker signals into an orderly stop.
set -eu

if [ "$#" -gt 0 ]; then
    exec "$@"
fi

stop_requested=0
master_pid=
master_pid_file=
master_pgid=

process_is_running() {
    process_state_pid=$1
    [ -r "/proc/$process_state_pid/status" ] || return 1

    while read -r process_state_key process_state_value _; do
        if [ "$process_state_key" = State: ]; then
            case "$process_state_value" in
                Z|X) return 1 ;;
                *) return 0 ;;
            esac
        fi
    done < "/proc/$process_state_pid/status"
    return 1
}

read_master_pgid() {
    [ -n "$master_pid_file" ] && [ -r "$master_pid_file" ] || return 1

    master_candidate_pid=
    read -r master_candidate_pid < "$master_pid_file" || return 1
    case "$master_candidate_pid" in
        ''|*[!0-9]*) return 1 ;;
    esac

    # Do not trust a stale, unlocked master.pid whose PID has been reused.
    [ -r "/proc/$master_candidate_pid/comm" ] || return 1
    master_candidate_name=
    read -r master_candidate_name < "/proc/$master_candidate_pid/comm" || return 1
    [ "$master_candidate_name" = master ] || return 1
    [ -r "/proc/$master_candidate_pid/status" ] || return 1

    master_candidate_pgid=
    while read -r master_status_key master_status_value _; do
        if [ "$master_status_key" = NSpgid: ]; then
            master_candidate_pgid=$master_status_value
            break
        fi
    done < "/proc/$master_candidate_pid/status"
    case "$master_candidate_pgid" in
        ''|*[!0-9]*) return 1 ;;
    esac

    master_pgid=$master_candidate_pgid
}

wait_for_master_pgid() {
    while ! read_master_pgid; do
        process_is_running "$master_pid" || return 1
        sleep 0.1
    done
}

wait_for_child() {
    wait_child_pid=$1
    while :; do
        if wait "$wait_child_pid"; then
            wait_child_status=0
        else
            wait_child_status=$?
        fi
        if process_is_running "$wait_child_pid"; then
            continue
        fi
        # Reap a child that exited while its wait was interrupted by a trap.
        wait "$wait_child_pid" 2>/dev/null || true
        return "$wait_child_status"
    done
}

# shellcheck disable=SC2317,SC2329 # Invoked indirectly by the TERM/INT trap.
on_signal() {
    stop_requested=1
    if [ -n "$master_pid" ]; then
        postfix stop || true
    fi
}

# Install handlers before preflight so an early Docker TERM cannot be ignored.
trap on_signal TERM INT

check_status=0
postfix check || check_status=$?
[ "$stop_requested" -eq 0 ] || exit 0
[ "$check_status" -eq 0 ] || exit "$check_status"

queue_directory=$(postconf -h queue_directory)
master_pid_file=$queue_directory/pid/master.pid
[ "$stop_requested" -eq 0 ] || exit 0

postfix start-fg &
master_pid=$!

# Capture the master's separate session/process group before its foreground
# wrapper can exit. A TERM may have arrived between the fork and PID assignment;
# in that case stop as soon as startup has published a real master.
group_ready=0
if wait_for_master_pgid; then
    group_ready=1
fi
if [ "$stop_requested" -ne 0 ] && [ "$group_ready" -eq 1 ]; then
    postfix stop || true
fi

child_status=0
wait_for_child "$master_pid" || child_status=$?

# Workers that outlive the master are reparented to PID 1. Stay active while
# polling the group so the shell reaps those adopted children; a blocking wait
# cannot supervise processes that were not in the shell's original job table.
if [ "$group_ready" -eq 1 ]; then
    while kill -0 "-$master_pgid" 2>/dev/null; do
        sleep 0.1
    done
fi

# The upstream foreground wrapper reports the master's signal termination.
# Docker-requested shutdown is intentional and therefore has a handled status.
if [ "$stop_requested" -ne 0 ]; then
    case "$child_status" in
        130|143) child_status=0 ;;
    esac
fi
exit "$child_status"
