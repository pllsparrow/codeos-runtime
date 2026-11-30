"""Observe timeout and Go context cancellation across HTTP, Unix and Linux process cleanup."""

import json
import subprocess

from evidence_common import Stack, monitors, parser, payload, percentiles, receive_line, residues, uid_processes, verify_health, write_json

GRANDCHILD = """
import signal, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
time.sleep(60)
"""
CHILD = f"""
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", {GRANDCHILD!r}])
time.sleep(60)
"""
TREE = f"""
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", {CHILD!r}])
time.sleep(60)
"""


def has_tree(row):
    processes = uid_processes(row)
    by_pid = {process["pid"]: process for process in processes}
    for grandchild in processes:
        child = by_pid.get(grandchild["ppid"])
        if child and child["ppid"] in by_pid:
            parent = by_pid[child["ppid"]]
            if parent["pid"] == parent["pgid"] == child["pgid"] == grandchild["pgid"]:
                return True
    return False


def observe(stack, monitor, before, kind):
    request = json.dumps(payload(TREE))
    if kind == "context_cancel":
        command = stack.command("runner", "evidence-client", request)
    else:
        command = stack.probe_command("runner", "request", "/runs", request)
    with subprocess.Popen(command, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as client:
        try:
            during = monitor.wait_for(has_tree, after_ns=before["unix_ns"], timeout=4)
            if kind == "context_cancel":
                client.stdin.write("\n")
                client.stdin.flush()
            outcome = receive_line(client, timeout=8)
            if client.wait(timeout=5):
                raise RuntimeError(f"{kind} failed")
        finally:
            if client.poll() is None:
                client.kill()
    after = monitor.wait_for(lambda row: residues(row) == {"zombies": 0, "user_processes": 0}, after_ns=during["unix_ns"])
    recovery = stack.recovered()
    row = {
        "kind": kind,
        "before": before, "during": during, "after": after,
        "residues_before": residues(before), "residues_after": residues(after),
        "outcome": outcome, "recovery": recovery,
    }
    if kind == "context_cancel":
        row["cancel_to_zero_observed_ms"] = (after["unix_ns"] - outcome["cancel_unix_ns"]) / 1e6
        row["passed"] = outcome["context_canceled"] and 0 <= row["cancel_to_zero_observed_ms"] < 1000 and verify_health(recovery)
    else:
        result = outcome["body"].get("result", {})
        row["passed"] = outcome["status"] == 200 and result.get("timed_out") is True and result.get("error", {}).get("type") == "TimeoutError" and verify_health(recovery)
    row["passed"] = row["passed"] and row["residues_before"] == row["residues_after"] == {"zombies": 0, "user_processes": 0}
    return row


def print_snapshot(title, row):
    print(f"{title} PID PPID PGID UID STATE NAME")
    for process in row["processes"]:
        print(*(process[key] for key in ("pid", "ppid", "pgid", "uid", "state", "name")))


def main():
    options = parser(__doc__)
    options.add_argument("--repeats", type=int, default=5)
    args = options.parse_args()
    if args.repeats < 1:
        options.error("--repeats must be positive")
    stack = Stack(args.project)
    rows = []
    with monitors(stack, args.output, f"{args.phase}-cleanup") as active:
        worker = active["worker"]
        for index in range(args.repeats):
            for kind in ("timeout", "context_cancel"):
                previous = rows[-1]["after"]["unix_ns"] if rows else 0
                before = worker.wait_for(lambda row: not uid_processes(row), after_ns=previous)
                row = observe(stack, worker, before, kind)
                rows.append(row)
                write_json(args.output / f"{args.phase}-cleanup.json", {"repeats_per_kind": args.repeats, "trials": rows})
                print(f"{kind} trial {index + 1}, passed={row['passed']}, recovered={row['recovery']['ok']}")
                for name in ("before", "during", "after"):
                    print_snapshot(name, row[name])
    cancellations = [row for row in rows if row["kind"] == "context_cancel"]
    summary = {
        "trials": rows,
        "repeats_per_kind": args.repeats,
        "passed": sum(row["passed"] for row in rows),
        "recovery_success": sum(verify_health(row["recovery"]) for row in rows),
        "cancel_return_ms": percentiles([row["outcome"]["cancel_return_ms"] for row in cancellations]),
        "cancel_to_zero_observed_ms": percentiles([row["cancel_to_zero_observed_ms"] for row in cancellations]),
        "timeout_request_ms": percentiles([row["outcome"]["ms"] for row in rows if row["kind"] == "timeout"]),
    }
    write_json(args.output / f"{args.phase}-cleanup.json", summary)
    print(json.dumps({key: value for key, value in summary.items() if key != "trials"}))
    return 0 if summary["passed"] == len(rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
