#!/usr/bin/env bash
# Run from the repository root. Only the new container and its anonymous volume are removed.
set -euo pipefail
image=${1:?Specify the local image to verify}
container=$(docker run --detach --network none --cap-drop ALL --security-opt no-new-privileges \
    --health-interval 4s --health-start-period 60s \
    -e PULLBOX_STARTUP_UPDATE_CHECK_ENABLED=false -e PULLBOX_LOG_LEVEL=WARNING "$image")
cleanup() {
    if [[ $? != 0 ]]; then
        docker logs --tail 100 "$container" >&2 || true
    fi
    docker rm --force --volumes "$container" >/dev/null
}
trap cleanup EXIT

for stage in initial restart; do
    if [[ "$stage" == restart ]]; then
        docker restart --time 30 "$container" >/dev/null
    fi
    for ((i=0; i<60; i++)); do
        status=$(docker inspect -f '{{.State.Status}} {{.State.Health.Status}}' "$container")
        case "$status" in
            "running healthy") break ;;
            "running starting") sleep 2 ;;
            *) echo "Unexpected container state $status" >&2; exit 1 ;;
        esac
    done
    [[ "$status" == "running healthy" ]] || { echo "Health check timed out" >&2; exit 1; }
    docker exec -i "$container" python - < scripts/verify_container_security_runtime.py
    docker exec -i "$container" python - "$stage" < scripts/verify_tpb_runtime.py
done
