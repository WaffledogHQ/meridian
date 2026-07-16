#!/usr/bin/env bash
#
# Create GitHub Releases from CHANGELOG.md sections.
#
# Git tags and GitHub Releases are different things: this script layers a
# Release (title + notes body, Latest flag) on top of each existing tag,
# using the matching "## [X.Y.Z]" block from CHANGELOG.md as the body.
#
# Existing releases are skipped by default to preserve any manual edits made
# on GitHub. Pass --force to overwrite them instead.
#
# Usage:
#   scripts/create-github-releases.sh [--dry-run] [--force]
#
#   --dry-run   Print each release + its notes body; touch nothing, call no gh.
#   --force     Overwrite existing releases (discards any manual edits on GitHub).
#
# Requires: gh (authenticated with push access to the repo), run from a clean
# checkout that has the tags locally.

set -euo pipefail

REPO="WaffledogHQ/meridian"
TAG_GLOB="v*"
DRY_RUN=0
FORCE=0
for arg in "$@"; do
    [[ "$arg" == "--dry-run" ]] && DRY_RUN=1
    [[ "$arg" == "--force" ]]   && FORCE=1
done

ROOT="$(git rev-parse --show-toplevel)"
CHANGELOG="$ROOT/CHANGELOG.md"

# Print the notes block for a version: everything between "## [X.Y.Z]" and the
# next "## [" header, with leading/trailing blank lines trimmed. Empty output
# means the version has no dedicated CHANGELOG section.
extract_notes() {
    local version="$1"
    [[ -f "$CHANGELOG" ]] || { echo ""; return; }
    awk -v ver="$version" '
        $0 ~ ("^## \\[" ver "\\]")            { grab=1; next }
        grab && /^## \[/                      { exit }
        grab && /^\[[^]]+\]:[[:space:]]/      { exit }
        grab                                  { print }
    ' "$CHANGELOG" \
        | sed -e '/./,$!d' \
        | awk 'BEGIN{blank=0} {for(;blank>0;blank--) print ""; if($0==""){blank++} else print}'
}

# Portable (bash 3.2 / macOS): no mapfile, no negative array indices.
TAGS="$(git tag -l "$TAG_GLOB" | sort -V)"
[[ -n "$TAGS" ]] || { echo "No $TAG_GLOB tags found locally." >&2; exit 0; }
LATEST_TAG="$(printf '%s\n' "$TAGS" | tail -1)"

for tag in $TAGS; do
    version="${tag#v}"   # X.Y.Z

    notes="$(extract_notes "$version")"
    if [[ -z "$notes" ]]; then
        echo "WARN: no CHANGELOG section for $version — using fallback note." >&2
        notes="Release $tag."
    fi

    if [[ "$tag" == "$LATEST_TAG" ]]; then latest_flag="--latest"; else latest_flag="--latest=false"; fi

    release_exists=0
    gh release view "$tag" --repo "$REPO" >/dev/null 2>&1 && release_exists=1

    if [[ "$DRY_RUN" -eq 1 ]]; then
        if [[ "$release_exists" -eq 1 && "$FORCE" -eq 0 ]]; then
            echo "===== [DRY RUN] $REPO  $tag  — SKIP (already exists; use --force to overwrite) ====="
        else
            echo "===== [DRY RUN] $REPO  $tag  ($latest_flag) ====="
            printf '%s\n' "$notes" | sed 's/^/    | /'
        fi
        echo
        continue
    fi

    if [[ "$release_exists" -eq 1 ]]; then
        if [[ "$FORCE" -eq 0 ]]; then
            echo "==> Skipping $tag — release already exists (use --force to overwrite)."
            continue
        fi
        echo "==> Updating existing release $tag on $REPO ..."
        printf '%s' "$notes" | gh release edit "$tag" --repo "$REPO" \
            --title "$tag" --notes-file - $latest_flag
    else
        echo "==> Creating release $tag on $REPO ..."
        printf '%s' "$notes" | gh release create "$tag" --repo "$REPO" \
            --title "$tag" --notes-file - --verify-tag $latest_flag
    fi
done

echo "==> Done."
