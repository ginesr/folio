#!/usr/bin/env bash
set -euo pipefail

usage() {
    echo "Usage: $0 [--check] [--force] [--allow-dirty] PATH/TO/folio" >&2
    exit 2
}

check_only=0
force=0
allow_dirty=0
target=""

while (( $# > 0 )); do
    case "$1" in
        --check) check_only=1 ;;
        --force) force=1 ;;
        --allow-dirty) allow_dirty=1 ;;
        -h|--help) usage ;;
        -*) usage ;;
        *)
            if [[ -n "$target" ]]; then
                usage
            fi
            target=$1
            ;;
    esac
    shift
done

target=${target%/}
if [[ -z "$target" || ${target##*/} != folio ]]; then
    usage
fi
if (( check_only && force )); then
    echo "Cannot combine --check with --force." >&2
    exit 2
fi

unset CDPATH
root=$(cd -P -- "$(dirname -- "$0")/.." && pwd)
source_dir="$root/src/folio"
parent_arg=$(dirname -- "$target")
if [[ ! -d "$parent_arg" ]]; then
    echo "Parent directory does not exist: $parent_arg" >&2
    exit 1
fi
parent=$(cd -P -- "$parent_arg" && pwd)
dest="$parent/folio"
marker=FOLIO_REVISION

if [[ ! -f "$source_dir/__init__.py" || "$dest" == "$source_dir" || "$dest" == "$source_dir/"* ]]; then
    echo "Expected a Folio source tree and a destination outside src/folio." >&2
    exit 1
fi

if [[ -L "$dest" || -L "$dest/$marker" ]]; then
    echo "Refusing to vendor through a symlink at $dest." >&2
    exit 1
fi

revision=unknown
dirty=0
has_git=0
if [[ -e "$root/.git" ]] && command -v git >/dev/null; then
    has_git=1
    revision=$(git -C "$root" rev-parse HEAD)
    changes=$(git -C "$root" status --porcelain -- src/folio)
    if [[ -n "$changes" ]]; then
        dirty=1
        revision+=-dirty
    fi
fi

if (( dirty && ! allow_dirty )); then
    echo "Refusing to vendor uncommitted changes in src/folio; commit first or pass --allow-dirty." >&2
    exit 1
fi

diff_dirs() {
    diff -rq -x "$marker" -x '__pycache__' -x '*.pyc' -x '*.pyo' "$1" "$2" || true
}

if (( check_only )); then
    if [[ ! -d "$dest" || ! -f "$dest/$marker" ]]; then
        echo "Vendored Folio not found at $dest (missing $marker)." >&2
        exit 1
    fi
    recorded=$(tr -d '[:space:]' < "$dest/$marker")
    if [[ "$recorded" != "$revision" ]]; then
        echo "Folio revision mismatch at $dest: expected $revision, found ${recorded:-empty}." >&2
        exit 1
    fi
    drift=$(diff_dirs "$source_dir" "$dest")
    if [[ -n "$drift" ]]; then
        echo "Vendored Folio at $dest differs from $source_dir:" >&2
        printf '%s\n' "$drift" >&2
        exit 1
    fi
    echo "Folio in $dest is up to date ($revision)"
    exit 0
fi

# Only mirror into an empty directory or a previous copy made by this script.
mkdir -p -- "$dest"
shopt -s nullglob dotglob
entries=("$dest"/*)
if (( ${#entries[@]} )) && [[ ! -f "$dest/$marker" ]]; then
    echo "Refusing to overwrite $dest without $marker." >&2
    exit 1
fi

# Refuse to silently overwrite local edits in an existing vendored copy unless --force.
if (( ! force && has_git )) && [[ -f "$dest/$marker" ]]; then
    prev_rev=$(tr -d '[:space:]' < "$dest/$marker")
    if [[ "$prev_rev" =~ ^[0-9a-f]{40}$ ]] && git -C "$root" cat-file -e "${prev_rev}^{commit}" 2>/dev/null; then
        tmp_base=$(mktemp -d)
        trap 'rm -rf -- "$tmp_base"' EXIT
        git -C "$root" archive "$prev_rev" src/folio | tar -x -C "$tmp_base"
        local_edits=$(diff_dirs "$tmp_base/src/folio" "$dest")
        if [[ -n "$local_edits" ]]; then
            echo "Refusing to overwrite local edits in $dest (relative to $prev_rev); port them upstream or pass --force:" >&2
            printf '%s\n' "$local_edits" >&2
            exit 1
        fi
    fi
fi

rsync -rc --delete --exclude="/$marker" --exclude='__pycache__/' \
    --exclude='*.py[co]' "$source_dir/" "$dest/"
printf '%s\n' "$revision" > "$dest/$marker"
echo "Vendored Folio ($revision) into $dest"
