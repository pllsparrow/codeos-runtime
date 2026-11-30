"""Record loopback HTTP admission, useful throughput and Linux resource samples."""

import json
import subprocess

from examples.evidence_common import Stack, monitors, parser, payload, percentiles, verify_health, write_json

WORKLOAD = "print(sum(i * i for i in range(120000)))"


def steady_samples(stack):
    # Each sample is driven by SIGUSR1 in the measurement-only Go build.
    return [stack.goroutines() for _ in range(3)]


def measure(stack, output, phase, concurrency, repeats, waves):
    name = f"{phase}-bench-c{concurrency}"
    raw_path = output / f"{name}-requests.jsonl"
    groups = []
    with raw_path.open("w") as raw_file, monitors(stack, output, name, ("runner", "worker")) as active:
        for repeat in range(repeats):
            command = stack.probe_command("runner", "load", str(concurrency), str(waves), json.dumps(payload(WORKLOAD)))
            result = subprocess.check_output(command, text=True, timeout=90)
            records = [json.loads(line) for line in result.splitlines()]
            for row in records:
                raw_file.write(json.dumps({"repeat": repeat + 1, **row}) + "\n")
            raw_file.flush()
            started = records[0]["unix_ns"]
            finished = records[-1]["unix_ns"]
            for monitor in active.values():
                monitor.wait_for(lambda row: True, after_ns=finished)
            resources = {}
            for service, monitor in active.items():
                samples = [s for s in monitor.rows if started <= s["unix_ns"] <= finished]
                if not samples:
                    raise RuntimeError(f"No samples for {service}, concurrency {concurrency}, repeat {repeat + 1}")
                resources[service] = {
                    "samples": len(samples),
                    "peak_process_rss_bytes": max(s["service_rss_bytes"] for s in samples),
                    "peak_cgroup_anon_bytes": max(s["cgroup_anon_bytes"] for s in samples),
                    "peak_cgroup_current_bytes": max(s["cgroup_memory_current"] for s in samples),
                    "oom_kill_delta": samples[-1]["memory_events"]["oom_kill"] - samples[0]["memory_events"]["oom_kill"],
                }
            groups.append({"repeat": repeat + 1, "waves": records[1:-1], "resources": resources})
    requests = [r for group in groups for wave in group["waves"] for r in wave["requests"]]
    success = [r for r in requests if r["status"] == 200 and r["ok"] is True]
    rejected = [r for r in requests if r["status"] == 503 and r.get("code") == "capacity_exceeded"]
    total_seconds = sum(wave["seconds"] for group in groups for wave in group["waves"])
    bad = len(requests) - len(success) - len(rejected)
    summary = {
        "concurrency": concurrency, "repeats": repeats, "waves_per_repeat": waves,
        "n": len(requests), "success": len(success), "capacity_rejected": len(rejected), "unexpected": bad,
        "response_rps": len(requests) / total_seconds, "success_rps": len(success) / total_seconds,
        "rejected_rate": len(rejected) / len(requests),
        "all_ms": percentiles([r["ms"] for r in requests if "ms" in r]),
        "success_ms": percentiles([r["ms"] for r in success]),
        "rejected_ms": percentiles([r["ms"] for r in rejected]),
        "peak_process_rss_bytes": {
            service: max(group["resources"][service]["peak_process_rss_bytes"] for group in groups) for service in active
        },
        "peak_cgroup_anon_bytes": {
            service: max(group["resources"][service]["peak_cgroup_anon_bytes"] for group in groups) for service in active
        },
        "peak_cgroup_current_bytes": {
            service: max(group["resources"][service]["peak_cgroup_current_bytes"] for group in groups) for service in active
        },
        "oom_kill_delta": {
            service: sum(group["resources"][service]["oom_kill_delta"] for group in groups) for service in active
        },
        "resources": [group["resources"] for group in groups],
    }
    print(json.dumps({key: value for key, value in summary.items() if key != "resources"}))
    return summary


def passed_level(level):
    if level["unexpected"] or not level["success"] or any(level["oom_kill_delta"].values()):
        return False
    if level["concurrency"] == 1:
        return level["success"] == level["n"]
    return level["capacity_rejected"] > 0


def main():
    options = parser(__doc__)
    options.add_argument("--concurrency", type=int, nargs="+", default=[1, 4, 10, 20, 50])
    options.add_argument("--repeats", type=int, default=3)
    options.add_argument("--waves", type=int, default=8)
    args = options.parse_args()
    if len(set(args.concurrency)) != len(args.concurrency) or min(*args.concurrency, args.repeats, args.waves) < 1:
        options.error("Use distinct positive concurrency values and positive repeats/waves")
    stack = Stack(args.project)
    witnesses = [stack.recovered() for _ in range(4)]
    if not all(verify_health(row) for row in witnesses):
        raise RuntimeError("Bench warm-up failed")
    inspect_before = {service: stack.inspect(service) for service in stack.containers}
    report = {"idle_before": steady_samples(stack), "warmup": witnesses, "docker_inspect_before": inspect_before, "levels": []}
    path = args.output / f"{args.phase}-benchmark.json"
    for concurrency in args.concurrency:
        report["levels"].append(measure(stack, args.output, args.phase, concurrency, args.repeats, args.waves))
        write_json(path, report)
    report["idle_after"] = steady_samples(stack)
    report["goroutine_delta"] = {
        service: max(row[service]["goroutines"] for row in report["idle_after"]) - max(row[service]["goroutines"] for row in report["idle_before"])
        for service in stack.containers
    }
    report["recovery"] = stack.recovered()
    report["docker_inspect_after"] = {service: stack.inspect(service) for service in stack.containers}
    report["passed"] = (
        verify_health(report["recovery"])
        and all(passed_level(level) for level in report["levels"])
        and all(delta <= 0 for delta in report["goroutine_delta"].values())
        and all(later["running"] and later["restart_count"] == inspect_before[service]["restart_count"] and not later["oom_killed"]
                for service, later in report["docker_inspect_after"].items())
    )
    write_json(path, report)
    print(json.dumps({"goroutine_delta": report["goroutine_delta"], "passed": report["passed"]}))
    return int(not report["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
