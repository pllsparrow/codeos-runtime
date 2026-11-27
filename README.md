# codeos-runtime

A lightweight, network-disabled Go code execution sandbox designed for running untrusted Python and Go snippets safely behind an HTTP control plane and an isolated Linux worker over a Unix domain socket.

- **Public Showcase (Static)**: [pllsparrow.github.io/codeos-runtime](https://pllsparrow.github.io/codeos-runtime/)
- **License**: [MIT](LICENSE) (see [Third-Party Notices](THIRD_PARTY_NOTICES.md))

---

## Architecture

```mermaid
flowchart LR
    Client["Caller / AI Agent"] -->|"HTTP Bearer Auth (loopback)"| Runner["Go Control Runner\n(read-only, cap_drop ALL, non-root)"]
    Runner -->|"Unix Domain Socket\n/run/codeos-runner/worker.sock"| Worker["Isolated Linux Worker\n(network_mode: none, read-only rootfs,\npids_limit: 64, mem_limit: 768m)"]
    Worker -->|"Setpgid + Subreaper\nbounded stdout/stderr + timeout"| Child["Python 3.12 / Go 1.26\nProcess Group"]
```

### Security & Resource Boundaries

- **Two-process privilege split**: The HTTP control `runner` holds the bearer token and serves loopback HTTP; untrusted code runs in a separate `worker` container with `network_mode: none`.
- **Filesystem hardening**: Both containers run with `read_only: true`, `no-new-privileges:true`, and `cap_drop: ["ALL"]`; scratch execution uses bounded `tmpfs`.
- **Process-group timeout cleanup**: Executions run in dedicated process groups (`Setpgid`) with Linux child subreaper support (`subreaper_linux.go`) so timed-out or cancelled runs clean up spawned child processes.
- **Bounded concurrency & output**: Enforces concurrency admission limits, execution timeouts, and stdout/stderr byte caps.
- **Zero external dependencies**: No database, no Redis, and no AI API key required.

---

## Quick Start (Docker)

Requires **Docker (Compose v2)** and **Python 3.10+** (only for running the smoke script).

```bash
git clone https://github.com/pllsparrow/codeos-runtime.git
cd codeos-runtime

export CODELAB_JUDGE_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
docker compose up -d --build
```

Verify readiness and run the synthetic Python + Go smoke test:

```bash
curl -fsS http://127.0.0.1:18033/internal/judge/ready
python3 examples/smoke.py
```

Stop and clean up:

```bash
docker compose down -v
```

---

## Run Unit Tests Locally

Requires **Go 1.26+**:

```bash
go test -race -v ./...
```

---

## Repository Layout

- `cmd/runner/` — Entrypoint for both control `runner` and isolated `worker` modes.
- `runner.go` — HTTP API (`/internal/judge/ready`, `/runs`, `/submissions`), bearer auth, idempotency, and concurrency admission.
- `executor.go`, `go_executor.go` — Process-group execution, timeout/cancellation cleanup, and output truncation for Python and Go.
- `subreaper_linux.go`, `subreaper_other.go` — Linux `PR_SET_CHILD_SUBREAPER` orphan reaping support.
- `compose.yml`, `Dockerfile` — Hardened two-container local Linux sandbox topology.
- `examples/smoke.py` — End-to-end loopback smoke test.
- `docs/` — Static showcase site published via GitHub Pages.
