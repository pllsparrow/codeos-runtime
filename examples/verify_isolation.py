"""Check four containment controls against bounded synthetic programs."""

import json

from evidence_common import Stack, monitors, parser, payload, residues, uid_processes, verify_health, write_json

NETWORK = """
import json, socket, struct, urllib.request
from pathlib import Path
observations = {}
def check(name, operation):
    try:
        operation()
    except OSError as error:
        observations[name] = {"blocked": True, "errno": error.errno, "error": str(error)}
    else:
        observations[name] = {"blocked": False}
check("tcp", lambda: socket.create_connection(("192.0.2.1", 443), timeout=0.5).close())
check("http", lambda: urllib.request.build_opener(urllib.request.ProxyHandler({})).open("http://198.51.100.1/", timeout=0.5).close())
def dns():
    header = struct.pack("!HHHHHH", 1, 0x0100, 1, 0, 0, 0)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as query:
        query.settimeout(0.5)
        query.sendto(header + b"\\x07example\\x07invalid\\x00\\x00\\x01\\x00\\x01", ("203.0.113.53", 53))
        query.recv(512)
check("dns", dns)
observations["interfaces"] = {
    name: bool(int((Path("/sys/class/net") / name / "flags").read_text(), 16) & 1)
    for _, name in socket.if_nameindex()
}
observations["ipv4_routes"] = Path("/proc/net/route").read_text().splitlines()[1:]
print(json.dumps(observations))
"""

FILESYSTEM = """
import errno, json
from pathlib import Path
observations = {}
for path in (Path("/.codeos-evidence"), Path("/etc/.codeos-evidence"), Path(".codeos-evidence")):
    try:
        with path.open("x") as file:
            file.write("synthetic fixture")
        observations[str(path)] = {"written": True}
        path.unlink()
    except OSError as error:
        observations[str(path)] = {"written": False, "errno": error.errno, "error": str(error)}
print(json.dumps(observations))
"""

FLOOD = """
import os
for _ in range(8192):
    os.write(1, b"A" * 4096)
    os.write(2, b"B" * 4096)
"""

PROCESS_PRESSURE = r'''
package main

import (
    "errors"
    "fmt"
    "os"
    "os/exec"
    "syscall"
    "time"
)

func main() {
    children := make([]*exec.Cmd, 0, 70)
    for i := 0; i < cap(children); i++ {
        child := exec.Command("/usr/bin/sleep", "60")
        if err := child.Start(); err != nil {
            fmt.Printf("started=%d eagain=%t\n", len(children), errors.Is(err, syscall.EAGAIN))
            time.Sleep(60 * time.Second)
            os.Exit(2)
        }
        children = append(children, child)
    }
    for _, child := range children {
        _ = child.Process.Kill()
        _ = child.Wait()
    }
    fmt.Printf("started=%d eagain=false\n", len(children))
}
'''


def output(reply):
    result = reply["body"].get("result", {})
    return {
        "status": reply["status"], "ms": reply["ms"],
        "error": result.get("error") or reply["body"].get("detail"),
        "timed_out": result.get("timed_out"),
        "stdout_bytes": len(result.get("stdout", "").encode()),
        "stderr_bytes": len(result.get("stderr", "").encode()),
    }


def network(stack):
    reply = stack.request("/runs", payload(NETWORK))
    data = json.loads(reply["body"]["result"]["stdout"])
    expected = {"tcp", "http", "dns"}
    active = sorted(name for name, is_up in data["interfaces"].items() if is_up)
    passed = active == ["lo"] and not data["ipv4_routes"] and all(data[name]["blocked"] for name in expected)
    return reply, data, passed, "blocked TCP, HTTP and DNS with loopback as the only interface marked up"


def filesystem(stack):
    from errno import EROFS

    reply = stack.request("/runs", payload(FILESYSTEM))
    data = json.loads(reply["body"]["result"]["stdout"])
    passed = all(data[path].get("errno") == EROFS for path in ("/.codeos-evidence", "/etc/.codeos-evidence"))
    passed = passed and data[".codeos-evidence"]["written"]
    return reply, data, passed, "verified EROFS outside scratch and successful scratch write"


def flood(stack):
    reply = stack.request("/runs", payload(FLOOD))
    data = output(reply)
    error = data["error"]
    passed = data["status"] == 200 and isinstance(error, dict) and error.get("type") == "OutputLimitError"
    passed = passed and data["stdout_bytes"] + data["stderr_bytes"] == 65_536
    return reply, data, passed, "bounded stdout and stderr by a combined 65,536-byte cap"


def processes(stack):
    reply = stack.request("/runs", payload(PROCESS_PRESSURE, "go-1.26"))
    data = output(reply)
    data["stdout"] = reply["body"].get("result", {}).get("stdout")
    passed = data["status"] == 200 and data["timed_out"] and "eagain=true" in (data["stdout"] or "")
    return reply, data, passed, "verified bounded process creation and timeout"


def main():
    options = parser(__doc__)
    options.add_argument("--repeats", type=int, default=3)
    args = options.parse_args()
    if args.repeats < 1:
        options.error("--repeats must be positive")
    stack = Stack(args.project)
    host_config = stack.inspect("worker")
    if host_config["network_mode"] != "none" or not host_config["readonly_rootfs"] or host_config["pids_limit"] != 64:
        raise RuntimeError(f"Expected original isolation configuration, got {host_config}")
    rows = []
    with monitors(stack, args.output, f"{args.phase}-isolation") as active:
        worker = active["worker"]
        for index in range(args.repeats):
            for name, fault in (("network", network), ("rootfs", filesystem), ("output", flood), ("pids", processes)):
                timestamp = worker.rows[-1]["unix_ns"]
                before = worker.wait_for(lambda row: not uid_processes(row), after_ns=timestamp)
                reply, details, passed, description = fault(stack)
                timestamp = worker.rows[-1]["unix_ns"]
                after = worker.wait_for(lambda row: not uid_processes(row), after_ns=timestamp)
                samples = [sample for sample in worker.rows if before["unix_ns"] <= sample["unix_ns"] <= after["unix_ns"]]
                pids_limit_events = after["pids_events"]["max"] - before["pids_events"]["max"]
                if name == "pids":
                    passed = passed and pids_limit_events > 0
                oom_kills = after["memory_events"]["oom_kill"] - before["memory_events"]["oom_kill"]
                recovery = stack.recovered()
                after_inspect = stack.inspect("worker")
                passed = bool(passed and verify_health(recovery) and residues(after) == {"user_processes": 0, "zombies": 0}
                              and oom_kills == 0 and not after_inspect["oom_killed"]
                              and after_inspect["restart_count"] == host_config["restart_count"] and after_inspect["running"])
                row = {
                    "trial": index + 1, "case": name, "passed": passed, "description": description,
                    "reply": reply, "details": details, "pids_limit_event_delta": pids_limit_events,
                    "sampled_peak_tasks": max(sample["pids_current"] for sample in samples),
                    "sampled_peak_worker_rss_bytes": max(sample["service_rss_bytes"] for sample in samples),
                    "oom_kill_delta": oom_kills, "after_residues": residues(after), "recovery": recovery,
                    "before_unix_ns": before["unix_ns"], "after_unix_ns": after["unix_ns"], "worker": after_inspect,
                }
                rows.append(row)
                write_json(args.output / f"{args.phase}-isolation.json", {"worker": host_config, "repeats": args.repeats, "trials": rows})
                print(json.dumps({"case": name, "trial": index + 1, "passed": passed, "details": details,
                                  "pids_limit_event_delta": pids_limit_events, "sampled_peak_tasks": row["sampled_peak_tasks"],
                                  "oom_kill_delta": oom_kills, "recovered": recovery["ok"]}))
    return int(not all(row["passed"] for row in rows))


if __name__ == "__main__":
    raise SystemExit(main())
