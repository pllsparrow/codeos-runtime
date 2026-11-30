"""Orchestrate loopback clients and Linux /proc telemetry in the evidence stack."""

import argparse
from contextlib import contextmanager
import json
import math
from pathlib import Path
import selectors
import statistics
import subprocess
import threading
import time

PROBE = Path(__file__).with_name("linux_probe.py").read_text()
SAMPLE_INTERVAL = 0.025
RECOVERY_SOURCE = "print(6 * 7)"


def payload(source, profile="python-3.12"):
    return {"source": source, "stdin": "", "language_profile": profile}


def parser(description):
    options = argparse.ArgumentParser(description=description)
    options.add_argument("--output", type=Path, required=True)
    options.add_argument("--phase", required=True, choices=("before", "after"))
    options.add_argument("--project", required=True, help="Disposable Compose project name")
    return options


def write_json(path, row):
    path.write_text(json.dumps(row, indent=2, sort_keys=True) + "\n")


def percentiles(values):
    sorted_values = sorted(values)
    if not sorted_values:
        return {"n": 0, "p50": None, "p95": None, "p99": None}
    return {
        "n": len(sorted_values),
        "p50": statistics.median(sorted_values),
        "p95": sorted_values[math.ceil(.95 * len(sorted_values)) - 1],
        "p99": sorted_values[math.ceil(.99 * len(sorted_values)) - 1],
    }


def uid_processes(row):
    return [p for p in row["processes"] if p["uid"] == 10002]


def residues(row):
    return {
        "user_processes": len(uid_processes(row)),
        "zombies": sum(p["state"] == "Z" for p in row["processes"]),
    }


class Stack:
    def __init__(self, project):
        self.compose = ["docker", "compose", "-p", project, "-f", "compose.yml", "-f", "examples/compose.evidence.yml"]
        self.containers = {
            service: subprocess.check_output([*self.compose, "ps", "-q", service], text=True).strip()
            for service in ("runner", "worker")
        }
        if not all(self.containers.values()):
            raise RuntimeError("Both evidence containers must be running")

    def command(self, service, *args):
        return [*self.compose, "exec", "-T", service, *args]

    def probe_command(self, service, *args):
        return self.command(service, "python", "-u", "-c", PROBE, *args)

    def probe(self, service, *args, timeout=75):
        result = subprocess.check_output(self.probe_command(service, *args), text=True, timeout=timeout)
        return json.loads(result) if result.strip() else None

    def request(self, path, body=None):
        arguments = [path] + ([json.dumps(body)] if body is not None else [])
        return self.probe("runner", "request", *arguments)

    def ready(self):
        return self.request("/ready")["body"].get("status") == "ready"

    def recovered(self):
        run = self.request("/runs", payload(RECOVERY_SOURCE))
        result = run["body"].get("result", {})
        return {"ready": self.ready(), "run": run, "ok": run["status"] == 200 and result.get("ok") and result.get("stdout") == "42\n"}

    def inspect(self, service):
        record = json.loads(subprocess.check_output(["docker", "inspect", self.containers[service]], text=True))[0]
        host = record["HostConfig"]
        return {
            "image": record["Image"],
            "restart_count": record["RestartCount"],
            "running": record["State"]["Running"],
            "oom_killed": record["State"]["OOMKilled"],
            "network_mode": host["NetworkMode"],
            "readonly_rootfs": host["ReadonlyRootfs"],
            "pids_limit": host["PidsLimit"],
            "memory_limit_bytes": host["Memory"],
            "nano_cpus": host["NanoCpus"],
        }

    def goroutines(self):
        snapshots = {}
        for service, container in self.containers.items():
            def samples():
                log = subprocess.run(["docker", "logs", container], text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=True).stdout
                return [json.loads(line.split("runtime_evidence ", 1)[1]) for line in log.splitlines() if "runtime_evidence " in line]

            previous = samples()
            self.probe(service, "signal")
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                current = samples()
                if len(current) > len(previous):
                    snapshots[service] = current[-1]
                    break
                time.sleep(.025)
            else:
                raise RuntimeError(f"{service} did not log a Go runtime sample")
        return snapshots


class Monitor:
    def __init__(self, stack, service, path):
        self.service = service
        self.rows = []
        self.condition = threading.Condition()
        self.process = subprocess.Popen(
            stack.probe_command(service, "monitor", str(SAMPLE_INTERVAL)),
            text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )
        self.path = path
        self.reader = threading.Thread(target=self.read)
        self.reader.start()

    def read(self):
        with self.path.open("w") as output:
            for line in self.process.stdout:
                output.write(line)
                output.flush()
                row = json.loads(line)
                with self.condition:
                    self.rows.append(row)
                    self.condition.notify_all()

    def wait_for(self, predicate, after_ns=0, timeout=10):
        started = time.monotonic()
        index = 0
        with self.condition:
            while True:
                for row in self.rows[index:]:
                    if row["unix_ns"] > after_ns and predicate(row):
                        return row
                index = len(self.rows)
                remaining = timeout - (time.monotonic() - started)
                if remaining <= 0:
                    raise RuntimeError(f"No matching /proc sample from {self.service}")
                self.condition.wait(remaining)

    def stop(self):
        if self.process.poll() is None:
            self.process.stdin.write("\n")
            self.process.stdin.flush()
        try:
            status = self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
            raise
        finally:
            self.reader.join()
            self.process.stdin.close()
            self.process.stdout.close()
        if status:
            raise RuntimeError(f"{self.service} monitor exited with {status}")


@contextmanager
def monitors(stack, output, name, services=("worker",)):
    active = {}
    try:
        for service in services:
            active[service] = Monitor(stack, service, output / f"{name}-{service}-samples.jsonl")
            active[service].wait_for(lambda row: True)
        yield active
    finally:
        for monitor in active.values():
            monitor.stop()


def verify_health(row):
    return row["ok"] is True and row["ready"] is True


def receive_line(process, timeout=12):
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        if not selector.select(timeout):
            raise TimeoutError(f"Process {process.pid} did not return a receipt")
        line = process.stdout.readline()
        if not line:
            raise RuntimeError(f"Process {process.pid} ended without a receipt")
        return json.loads(line)
