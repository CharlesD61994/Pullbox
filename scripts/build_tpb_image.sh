#!/usr/bin/env bash
# Run at the checkout root. This builds and tests a local image, without pushing it.
set -euo pipefail

case "${TPB_BASE:-public}" in
    public) dockerfile=docker/Dockerfile.public ;;
    dhi) dockerfile=docker/Dockerfile ;;
    *) echo 'TPB_BASE must be public or dhi' >&2; exit 1 ;;
esac

sha=$(git rev-parse HEAD)
if [[ -n ${GITHUB_SHA:-} && "$sha" != "$GITHUB_SHA" ]]; then
    echo "Unexpected checkout revision" >&2
    exit 1
fi
version=$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' src/pullbox/__init__.py)
[[ "$version" =~ ^[0-9][0-9A-Za-z.-]*$ ]] || { echo "Invalid version" >&2; exit 1; }
tag="tpb-$version-${TPB_BASE:-public}-${sha:0:12}"
if [[ -n ${GITHUB_RUN_ID:-} ]]; then
    tag="$tag-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
fi
if [[ ${TPB_METADATA_ONLY:-0} == 1 ]]; then
    : "${GITHUB_OUTPUT:?Metadata mode requires GITHUB_OUTPUT}"
    {
        echo "tag=$tag"
        echo "build_date=$(date -u +%FT%TZ)"
        # Refresh package layers at least weekly. No private DHI cache export.
        echo "cache_scope=pullbox-tpb-public-amd64-v1-$(date -u +%G-W%V)"
    } >> "$GITHUB_OUTPUT"
    exit 0
fi
extra=()
if [[ -n ${BUILD_CA_FILE:-} ]]; then
    [[ "$dockerfile" == docker/Dockerfile.public ]] || exit 1
    extra+=(--secret "id=build_ca,src=$BUILD_CA_FILE")
fi
docker build --pull -f "$dockerfile" -t "pullbox:$tag" \
    --label "org.opencontainers.image.source=https://github.com/CharlesD61994/Pullbox" \
    --build-arg "BUILD_DATE=$(date -u +%FT%TZ)" --build-arg "GIT_SHA=$sha" \
    --build-arg GIT_BRANCH=feature/tpb-assembly --build-arg "VERSION=$tag" \
    "${extra[@]}" .
bash scripts/verify_tpb_image.sh "pullbox:$tag"
echo "Verified pullbox:$tag"
if [[ -n ${GITHUB_OUTPUT:-} ]]; then
    echo "tag=$tag" >> "$GITHUB_OUTPUT"
fi
