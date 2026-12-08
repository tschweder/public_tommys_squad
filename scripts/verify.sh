#!/bin/sh
# scripts/verify.sh — check an Evidence Package with Docker and nothing else.
#
#   scripts/verify.sh <package> [--repo <path|url>] [--root <hex>]
#                     [--public-key <pem>] [--no-rerun] [--json]
#
# The check itself is `python3 -m agentctl.verify` (read it: agentctl/verify.py).
# This wrapper runs it in the application image, so the machine needs no Python
# and no git of its own — only Docker, which the check also uses to run the
# Acceptance Command again in the image the package names. It starts no model,
# reaches no database and no panel, and mounts the package, the repository and
# the key read-only.
#
# The image is TOMSQUAD_APP_IMAGE (default tomsquad-app:latest); build it from
# this repository with `docker build -f docker/app/Dockerfile -t tomsquad-app .`.
#
# Exit status: 0 confirmed, 1 refuted, 2 not confirmed (something was not checked).
set -eu

if [ "$#" -lt 1 ] || [ ! -d "$1" ]; then
    sed -n '2,5p' "$0" >&2
    exit 64
fi

image="${TOMSQUAD_APP_IMAGE:-tomsquad-app:latest}"
package="$(cd "$1" && pwd)"
shift

# A repository or a key that is a local path is mounted read-only and named by
# its place in the container; a URL and every other argument is passed on as is.
repo=""
key=""
count=$#
while [ "$count" -gt 0 ]; do
    argument="$1"
    shift
    count=$((count - 1))
    case "$argument" in
        --repo)
            if [ -e "$1" ]; then
                repo="$(cd "$1" && pwd)"
                set -- "$@" --repo /repository
            else
                set -- "$@" --repo "$1"
            fi
            shift
            count=$((count - 1))
            ;;
        --public-key)
            key="$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"
            set -- "$@" --public-key /public-key.pem
            shift
            count=$((count - 1))
            ;;
        *)
            set -- "$@" "$argument"
            ;;
    esac
done

exec docker run --rm \
    -v /var/run/docker.sock:/var/run/docker.sock \
    -v "$package:/package:ro" \
    ${repo:+-v} ${repo:+"$repo:/repository:ro"} \
    ${key:+-v} ${key:+"$key:/public-key.pem:ro"} \
    "$image" python3 -m agentctl.verify /package "$@"
