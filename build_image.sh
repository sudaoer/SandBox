#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DOCKERFILE_DIR="${SCRIPT_DIR}/docker"

build_default_image_tag() {
    local date_part existing_tags max_suffix suffix
    date_part="$(date +%y%m%d)"
    max_suffix=0

    while IFS= read -r existing_tags; do
        [[ -z "${existing_tags}" ]] && continue
        suffix="${existing_tags##*.}"
        if [[ "${existing_tags}" =~ ^sandbox:${date_part}\.[0-9]+$ ]] && (( suffix > max_suffix )); then
            max_suffix="${suffix}"
        fi
    done < <(docker images --format '{{.Repository}}:{{.Tag}}' 2>/dev/null || true)

    echo "sandbox:${date_part}.$((max_suffix + 1))"
}

IMAGE_TAG="${1:-$(build_default_image_tag)}"
HTTP_PROXY_ARG="${SANDBOX_HTTP_PROXY:-${SANDBOX_PROXY_URL:-}}"
HTTPS_PROXY_ARG="${SANDBOX_HTTPS_PROXY:-${SANDBOX_PROXY_URL:-${HTTP_PROXY_ARG}}}"
ALL_PROXY_ARG="${SANDBOX_ALL_PROXY:-${SANDBOX_PROXY_URL:-${HTTP_PROXY_ARG}}}"

echo "Building image: ${IMAGE_TAG}"
if [[ -n "${HTTP_PROXY_ARG}" || -n "${HTTPS_PROXY_ARG}" || -n "${ALL_PROXY_ARG}" ]]; then
    echo "Build proxy enabled."
else
    echo "Build proxy disabled."
fi

docker build \
    -t "${IMAGE_TAG}" \
    --build-arg "SANDBOX_HTTP_PROXY=${HTTP_PROXY_ARG}" \
    --build-arg "SANDBOX_HTTPS_PROXY=${HTTPS_PROXY_ARG}" \
    --build-arg "SANDBOX_ALL_PROXY=${ALL_PROXY_ARG}" \
    "${DOCKERFILE_DIR}"
