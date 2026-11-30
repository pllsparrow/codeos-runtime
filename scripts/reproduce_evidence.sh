#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ $# -lt 2 || $# -gt 3 || ( "$1" != before && "$1" != after ) ]]; then
  printf 'Usage: %s {before|after} OUTPUT_DIRECTORY [SOURCE_GIT_REF]\n' "$0" >&2
  exit 2
fi
umask 077
export PYTHONDONTWRITEBYTECODE=1
phase=$1
mkdir -p "$2"
output="$(cd "$2" && pwd)"
context="$PWD"
scratch="$(mktemp -d)"
project="codeos-evidence-${phase}-$$"
export CODEOS_EVIDENCE_IMAGE="codeos-runtime:${project}"
export CODELAB_JUDGE_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
export CODEOS_RUNTIME_PORT=0
base="codeos-runtime:${project}-base"

compose=(docker compose -p "$project" -f compose.yml -f examples/compose.evidence.yml)
started=0
cleanup() {
  if [[ $started == 1 ]]; then
    "${compose[@]}" logs --no-color > "$output/$phase-compose.log" 2>&1 || true
    "${compose[@]}" down -v > "$output/$phase-compose-down.log" 2>&1 || true
  fi
  rm -f "$scratch/source.tar"
  if [[ -d "$scratch/source" ]]; then
    rm -r "$scratch/source"
  fi
  rmdir "$scratch"
}
trap cleanup EXIT

if [[ $# == 3 ]]; then
  git archive -o "$scratch/source.tar" "$3"
  mkdir "$scratch/source"
  tar -xf "$scratch/source.tar" -C "$scratch/source"
  context="$scratch/source"
  mkdir -p "$context/examples" "$context/cmd/evidence-client"
  cp examples/Dockerfile.evidence "$context/examples/"
  cp cmd/runner/evidence.go "$context/cmd/runner/"
  cp cmd/evidence-client/main.go "$context/cmd/evidence-client/"
fi

git rev-parse "${3:-HEAD}" > "$output/$phase-source-ref.txt"
(
  cd "$context"
  shasum -a 256 *.go cmd/runner/{main,evidence}.go cmd/evidence-client/main.go compose.yml Dockerfile go.mod go.sum
) > "$output/$phase-source-sha256.txt"
shasum -a 256 examples/{Dockerfile.evidence,compose.evidence.yml,evidence_common.py,linux_probe.py,smoke.py,verify_timeout_cleanup.py,verify_isolation.py} \
  scripts/{bench_concurrency.py,reproduce_evidence.sh} > "$output/$phase-harness-sha256.txt"

docker info --format '{{json .ServerVersion}} {{json .OSType}} {{json .Architecture}} {{json .KernelVersion}} {{json .NCPU}} {{json .MemTotal}} {{json .CgroupVersion}}' > "$output/$phase-docker-info.txt"
docker compose version > "$output/$phase-compose-version.txt"
uname -srm > "$output/$phase-host.txt"
if [[ "$(uname -s)" == Darwin ]]; then
  sysctl machdep.cpu.brand_string hw.logicalcpu hw.memsize >> "$output/$phase-host.txt"
fi

docker build -t "$base" "$context" 2>&1 | tee "$output/$phase-runtime-image-build.log"
docker build -f "$context/examples/Dockerfile.evidence" --build-arg "RUNTIME_BASE=$base" -t "$CODEOS_EVIDENCE_IMAGE" "$context" 2>&1 | tee "$output/$phase-evidence-image-build.log"

started=1
"${compose[@]}" up -d --no-build 2>&1 | tee "$output/$phase-compose-up.log"
port=$("${compose[@]}" port runner 8003 | sed 's/.*://')
export CODEOS_RUNTIME_PORT="$port"
for ((attempt=1; attempt<=60; attempt++)); do
  if curl --noproxy '*' --fail --silent "http://127.0.0.1:$port/internal/judge/ready" > "$output/$phase-ready.json"; then
    break
  fi
  sleep .25
done
test -s "$output/$phase-ready.json"
"${compose[@]}" exec -T runner /usr/local/go/bin/go version > "$output/$phase-go-version.txt"
"${compose[@]}" exec -T worker python -c "$(cat examples/linux_probe.py)" environment > "$output/$phase-worker-environment.json"

status=0
: > "$output/$phase-exits.txt"
for kind in cleanup isolation bench; do
  case $kind in
    cleanup) command=(python3 -u examples/verify_timeout_cleanup.py) ;;
    isolation) command=(python3 -u examples/verify_isolation.py) ;;
    bench) command=(python3 -u -m scripts.bench_concurrency) ;;
  esac
  if "${command[@]}" --phase "$phase" --project "$project" --output "$output" 2>&1 | tee "$output/$phase-$kind.log"; then
    printf '%s exit=0\n' "$kind" | tee -a "$output/$phase-exits.txt"
  else
    status=1
    printf '%s exit=nonzero\n' "$kind" | tee -a "$output/$phase-exits.txt"
  fi
done

"${compose[@]}" exec -T -e CODEOS_RUNTIME_PORT=8003 runner python -c "$(cat examples/smoke.py)" 2>&1 | tee "$output/$phase-smoke.log"
docker build --build-arg "RUNTIME_BASE=$base" --no-cache-filter verify --target verify -f "$context/examples/Dockerfile.evidence" "$context" 2>&1 | tee "$output/$phase-go-checks.log"
exit "$status"
