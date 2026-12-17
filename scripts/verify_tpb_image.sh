#!/usr/bin/env bash
# Run from the checkout root. All databases live on disposable Docker volumes.
set -euo pipefail
image=${1:?Specify the local image to verify}
isolation=(--network none --cap-drop ALL --security-opt no-new-privileges)
container=
legacy=$(docker volume create)
cleanup() {
    if [[ $? != 0 && -n "$container" ]]; then
        docker logs --tail 100 "$container" >&2 || true
    fi
    if [[ -n "$container" ]]; then
        docker rm --force --volumes "$container" >/dev/null
    fi
    docker volume rm "$legacy" >/dev/null
}
trap cleanup EXIT

# Read the tracked files on the host and compare them from inside the image as its
# configured user. The test does not mount the checkout over the packaged scripts.
manifest=$(git ls-files -z -- alembic/ | xargs -0 sha256sum)
docker run --rm -i "${isolation[@]}" -v "$legacy:/data" --entrypoint python \
    "$image" - prepare "$manifest" "${TPB_BASE:-public}" < scripts/verify_tpb_runtime.py

for stage in initial restart upgrade; do
    if [[ "$stage" == restart ]]; then
        docker restart --time 30 "$container" >/dev/null
    else
        mounts=()
        if [[ "$stage" == upgrade ]]; then
            docker rm --force --volumes "$container" >/dev/null
            container=
            mounts=(-v "$legacy:/data")
        fi
        container=$(docker run --detach "${isolation[@]}" "${mounts[@]}" \
            --health-interval 4s --health-start-period 60s \
            -e PULLBOX_STARTUP_UPDATE_CHECK_ENABLED=false -e PULLBOX_LOG_LEVEL=WARNING "$image")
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
