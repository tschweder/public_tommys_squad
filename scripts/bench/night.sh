#!/bin/sh
# scripts/bench/night.sh — the night trial's hard end and its report (docs/NIGHT.md).
#
#   scripts/bench/night.sh soft     stop the work: the benchmark, the builder, the
#                                   model and the trial's Sandboxes; then write the report
#   scripts/bench/night.sh hard     stop every container of the trial
#   scripts/bench/night.sh report   write the report (bench-results/night-<run>/)
#
# Run on the trial's host, from its checkout, with:
#   NIGHT_ROOT     the target's root (holds compose.json and the checkout)
#   NIGHT_PROJECT  its Compose project, e.g. tomsquad-localpoc
#   NIGHT_SLICE    its systemd slice, e.g. tomsquad-localpoc.slice
#   NIGHT_BENCH    the benchmark project, default bench-shop
#   NIGHT_WINDOW   the context window the model server serves, default 32768
#
# It stops and never removes: no volume, no image, no other project is touched.
# A container is stopped only when it is the trial's — in its slice and not
# named for another project — so nothing beside it on a shared host is.
set -u

: "${NIGHT_ROOT:?}" "${NIGHT_PROJECT:?}" "${NIGHT_SLICE:?}"
BENCH="${NIGHT_BENCH:-bench-shop}"
WINDOW="${NIGHT_WINDOW:-32768}"
CHECKOUT="$NIGHT_ROOT/public_tommys_squad"
COMPOSE="docker compose -f $NIGHT_ROOT/compose.json -p $NIGHT_PROJECT --project-directory $CHECKOUT"

in_slice() {
    # Every running container in the trial's slice, with its name.
    for id in $(docker ps -q); do
        [ "$(docker inspect -f '{{.HostConfig.CgroupParent}}' "$id")" = "$NIGHT_SLICE" ] || continue
        echo "$id $(docker inspect -f '{{.Name}}' "$id")"
    done
}

work() {
    # The Sandboxes (not Compose's) and the benchmark's own one-off run.
    in_slice | while read -r id name; do
        case "$name" in
            "/$NIGHT_PROJECT-check-run-"*) echo "$id" ;;
            "/$NIGHT_PROJECT"-*) ;;
            *) echo "$id" ;;
        esac
    done
}

report() {
    mkdir -p "$CHECKOUT/bench-results"
    docker logs "$NIGHT_PROJECT-model-1" > "$CHECKOUT/bench-results/model.log" 2>&1
    $COMPOSE run --rm -e DOCKER_PRUNE=0 \
        -v "$NIGHT_PROJECT-builder-data:/var/lib/tomsquad:ro" \
        check "python3 -m scripts.bench.night --project $BENCH \
            --model-log bench-results/model.log --window $WINDOW"
}

date -u +%Y-%m-%dT%H:%M:%SZ
case "${1:-}" in
    soft)
        pkill -f "scripts[.]bench run"
        for id in $(work); do docker stop -t 10 "$id"; done
        $COMPOSE stop builder model
        report
        ;;
    hard)
        pkill -f "scripts[.]bench (run|setup)"
        in_slice | while read -r id name; do docker stop -t 10 "$id"; done
        $COMPOSE stop
        ;;
    report)
        report
        ;;
    *)
        sed -n '2,7p' "$0" >&2
        exit 64
        ;;
esac
