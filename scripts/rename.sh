#!/usr/bin/env bash
# Rename igm -> stss across the repo, keeping case (IGM->STSS, Igm->Stss,
# igm->stss), in tracked file contents and in file and folder names.
#
#   scripts/rename.sh
#
# Run from anywhere inside the repo; it works on the repo root. Changes are
# staged (git mv) but not committed. Skips this script, whose patterns would
# otherwise be rewritten too.
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"
self="scripts/rename.sh"

# BSD (macOS) sed needs an explicit empty backup suffix; GNU sed does not.
if sed --version >/dev/null 2>&1; then
    sed_i=(sed -i)
else
    sed_i=(sed -i '')
fi

subst='s/IGM/STSS/g; s/Igm/Stss/g; s/igm/stss/g'

# 1. File contents (text files only).
git grep -I -l -i -z igm -- . ":!${self}" | xargs -0 -r "${sed_i[@]}" -e "$subst"

# 2. File and folder names.
git ls-files -z | grep -z -i igm | while IFS= read -r -d '' f; do
    new=$(printf '%s' "$f" | sed -e "$subst")
    mkdir -p "$(dirname "$new")"
    git mv "$f" "$new"
done

# 3. Folders left empty by the moves, including empty subfolders inside them.
find . -type d -iname '*igm*' -not -path './.git/*' -prune -print0 |
    while IFS= read -r -d '' d; do
        find "$d" -depth -type d -empty -delete
    done

echo "rename: done; review with 'git status' and commit when ready."
