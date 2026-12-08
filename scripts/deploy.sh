#!/bin/sh
# deploy.sh <target> <branch|commit> [options] — deploy one commit to one target.
#
# The work is scripts/deploy.py; this is its `run`, under the name a person types.
# A shell script that a checkout replaces while it runs is read on from the new
# file, so nothing lives here: python3 has read deploy.py whole before the first step.
set -eu
exec python3 "$(dirname "$0")/deploy.py" run "$@"
