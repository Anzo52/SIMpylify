#!/bin/sh
set -eu

root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
pysim_dir=${PYSIM_DIR:-"$root/../pysim"}
revision=eefd288693c4f64a9804105214192306e2fe64fb

if [ ! -e "$pysim_dir" ]; then
    git clone https://github.com/osmocom/pysim.git "$pysim_dir"
    git -C "$pysim_dir" checkout --detach "$revision"
else
    if [ ! -d "$pysim_dir/.git" ] && [ ! -f "$pysim_dir/.git" ]; then
        echo "Existing pySim path is not a git checkout: $pysim_dir" >&2
        exit 1
    fi
    if [ -n "$(git -C "$pysim_dir" status --porcelain)" ]; then
        echo "Existing pySim checkout has local changes; preserve them before setup." >&2
        exit 1
    fi
    if [ "$(git -C "$pysim_dir" rev-parse HEAD)" != "$revision" ]; then
        echo "Existing pySim checkout is not at the tested revision $revision." >&2
        exit 1
    fi
fi

python -m pip install -e "$pysim_dir" -e "$root[test]"
