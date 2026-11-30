"""Trusted Docker exec probe. Run this only in the disposable evidence stack."""

import argparse
import concurrent.futures
import http.client
import json
import os
from pathlib import Path
import platform
import select
import signal
import sys
import threading
import time
import uuid

CGROUP = Path("/sys/fs/cgroup")
API = "/internal/judge"


def emit(row):
    print(json.dumps(row, sort_keys=True), flush=True)


def read_cgroup(name):
    path = CGROUP / name
    if not path.exists():
        raise RuntimeError(f"cgroup v2 metric unavailable: {name}")
    text = path.read_text().strip()
    if "\n" in text or " " in text:
        return {key: int(value) for key, value in (line.split() for line in text.splitlines())}
    return int(text) if text.isdigit() else text


def process_snapshot():
    processes = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fields = dict(line.split(":", 1) for line in (entry / "status").read_text().splitlines() if ":" in line)
        except (FileNotFoundError, ProcessLookupError):
            continue
        name = fields["Name"].strip()
        process = {
            "pid": int(entry.name),
            "name": name,
            "uid": int(fields["Uid"].split()[1]),
            "ppid": int(fields["PPid"]),
            "pgid": int(fields["NSpgid"].split()[-1]),
            "state": fields["State"].split()[0],
            "rss_kib": int(fields.get("VmRSS", "0 kB").split()[0]),
        }
        processes.append(process)
    return sorted(processes, key=lambda process: process["pid"])


def snapshot():
    processes = process_snapshot()
    return {
        "unix_ns": time.time_ns(),
        "processes": processes,
        "service_rss_bytes": sum(
            process["rss_kib"] * 1024 for process in processes
            if process["name"].startswith("codeos-codelab") or process["uid"] == 10002
        ),
        "cgroup_anon_bytes": read_cgroup("memory.stat")["anon"],
        "cgroup_memory_current": read_cgroup("memory.current"),
        "cgroup_memory_peak": read_cgroup("memory.peak"),
        "memory_events": read_cgroup("memory.events"),
        "pids_current": read_cgroup("pids.current"),
        "pids_events": read_cgroup("pids.events"),
    }


def monitor(interval):
    while True:
        emit(snapshot())
        readable, _, _ = select.select([sys.stdin], [], [], interval)
        if readable:
            return


def signal_service():
    services = [p["pid"] for p in process_snapshot() if p["name"].startswith("codeos-codelab")]
    if len(services) != 1:
        raise RuntimeError(f"Expected one runtime service process, got {services}")
    os.kill(services[0], signal.SIGUSR1)


def request(path, payload=None):
    connection = http.client.HTTPConnection("127.0.0.1", 8003, timeout=60)
    started = time.perf_counter_ns()
    try:
        headers = {}
        body = None
        if payload is not None:
            headers = {
                "Authorization": "Bearer " + os.environ["CODELAB_JUDGE_TOKEN"],
                "Content-Type": "application/json",
                "Idempotency-Key": uuid.uuid4().hex,
            }
            body = json.dumps(payload).encode()
        connection.request("POST" if body else "GET", API + path, body=body, headers=headers)
        response = connection.getresponse()
        data = json.loads(response.read())
        return {"status": response.status, "body": data, "ms": (time.perf_counter_ns() - started) / 1e6}
    finally:
        connection.close()


def load(concurrency, waves, payload):
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        emit({"event": "started", "unix_ns": time.time_ns()})
        for index in range(waves):
            gate = threading.Barrier(concurrency + 1)

            def call():
                gate.wait()
                try:
                    row = request("/runs", payload)
                except (OSError, ValueError, http.client.HTTPException) as error:
                    return {"status": None, "error": str(error)}
                return {
                    "status": row["status"],
                    "ok": row["body"].get("result", {}).get("ok"),
                    "code": row["body"].get("detail"),
                    "ms": row["ms"],
                }

            calls = [pool.submit(call) for _ in range(concurrency)]
            started = time.perf_counter_ns()
            gate.wait()
            rows = [call.result() for call in calls]
            emit({"event": "wave", "index": index, "seconds": (time.perf_counter_ns() - started) / 1e9, "requests": rows})
        emit({"event": "finished", "unix_ns": time.time_ns()})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["monitor", "signal", "request", "load", "environment"])
    parser.add_argument("args", nargs="*")
    options = parser.parse_args()
    if options.action == "monitor":
        monitor(float(options.args[0]))
    elif options.action == "signal":
        signal_service()
    elif options.action == "request":
        path, *payload = options.args
        emit(request(path, json.loads(payload[0]) if payload else None))
    elif options.action == "load":
        load(int(options.args[0]), int(options.args[1]), json.loads(options.args[2]))
    elif options.action == "environment":
        emit({
            "platform": platform.platform(),
            "python": platform.python_version(),
            "arch": platform.machine(),
            "cpu_max": (CGROUP / "cpu.max").read_text().strip(),
            "pids_max": read_cgroup("pids.max"),
            "memory_max": read_cgroup("memory.max"),
        })


if __name__ == "__main__":
    main()
