#!/usr/bin/env bash
set -euo pipefail

target=${1:-}
target=${target%/}
if [[ $# != 1 || ${target##*/} != folio ]]; then
    echo "Usage: $0 PATH/TO/folio" >&2
    exit 2
fi

unset CDPATH
root=$(cd -P -- "$(dirname -- "$0")/.." && pwd)
source_dir="$root/src/folio"
parent=$(cd -P -- "$(dirname -- "$target")" && pwd)
dest="$parent/folio"
marker=FOLIO_REVISION

if [[ ! -f "$source_dir/__init__.py" || "$dest" == "$source_dir" || "$dest" == "$source_dir/"* ]]; then
    echo "Expected a Folio source tree and a destination outside src/folio." >&2
    exit 1
fi

# Only mirror into an empty directory or a previous copy made by this script.
if [[ -L "$dest" || -L "$dest/$marker" ]]; then
    echo "Refusing to vendor through a symlink at $dest." >&2
    exit 1
fi
mkdir -p -- "$dest"
shopt -s nullglob dotglob
entries=("$dest"/*)
if (( ${#entries[@]} )) && [[ ! -f "$dest/$marker" ]]; then
    echo "Refusing to overwrite $dest without $marker." >&2
    exit 1
fi

revision=unknown
if [[ -e "$root/.git" ]] && command -v git >/dev/null; then
    revision=$(git -C "$root" rev-parse HEAD)
    changes=$(git -C "$root" status --porcelain -- src/folio)
    if [[ -n "$changes" ]]; then
        revision+=-dirty
    fi
fi

rsync -rc --delete --exclude="/$marker" --exclude='__pycache__/' \
    --exclude='*.py[co]' "$source_dir/" "$dest/"
printf '%s\n' "$revision" > "$dest/$marker"
echo "Vendored Folio ($revision) into $dest"
