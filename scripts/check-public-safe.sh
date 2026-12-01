#!/usr/bin/env sh
#
# Fail if anything that must not reach the public GitHub mirror is present.
#
# GitLab mirrors this repo to GitHub as is, so the tracked files and every
# commit message are public. This check looks for:
#
#   1. Blocked words (client names, internal hostnames...) in tracked files.
#   2. Blocked words in commit messages, author/committer names and emails,
#      and lines added, for a range of commits; plus the merge request title
#      and description in MR pipelines.
#   3. Secrets, using gitleaks (skipped with a warning if it isn't installed).
#
# The blocked-words list is NOT in the repo, because the list itself would name
# the clients. It is an extended regex (case-insensitive), read from:
#
#   - the PUBLIC_DENYLIST environment variable (a GitLab CI/CD variable), or
#   - the git-ignored file .public-denylist in the repo root, one regex per
#     line, blank lines and # comments ignored.
#
# Usage:
#   scripts/check-public-safe.sh [<rev-range>]
#
#   <rev-range>  Commits whose messages to check, e.g. origin/main..HEAD.
#                Omit to check only the tracked files.

set -eu

ROOT="$(git rev-parse --show-toplevel)"
cd "$ROOT"
RANGE="${1:-}"
FAILED=0

# --- Load the blocked-words pattern ----------------------------------------
PATTERN="${PUBLIC_DENYLIST:-}"
if [ -z "$PATTERN" ] && [ -f .public-denylist ]; then
    # Join non-comment lines into one alternation: a|b|c. Strip CRs and
    # surrounding whitespace first, so "acme " or "acme\r" still match "acme".
    PATTERN="$(tr -d '\r' < .public-denylist \
        | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' \
        | grep -v -E '^(#|$)' | paste -s -d '|' -)"
fi
if [ -z "$PATTERN" ]; then
    echo "ERROR: no blocked-words list. Set PUBLIC_DENYLIST or create .public-denylist." >&2
    exit 2
fi

# A broken regex makes grep exit 2, which would otherwise read as "no match"
# and let everything through. Fail loudly instead.
rc=0
printf '' | grep -i -E "$PATTERN" > /dev/null 2>&1 || rc=$?
if [ "$rc" -gt 1 ]; then
    echo "ERROR: the blocked-words list is not a valid extended regex." >&2
    exit 2
fi

# Same for the range: a typo or a missing ref (shallow clone, wrong remote
# name) must not silently skip the commit checks.
if [ -n "$RANGE" ] && ! git rev-list "$RANGE" -- > /dev/null 2>&1; then
    echo "ERROR: cannot resolve commit range '$RANGE'." >&2
    exit 2
fi

# --- 1. Tracked files ----------------------------------------------------------
echo "Checking tracked files for blocked words..."
# git grep searches only what is committed or staged; -I skips binary files.
# Exit status: 0 = match, 1 = no match, anything else = git error.
rc=0
git grep -n -I -i -E "$PATTERN" -- . ':!uv.lock' || rc=$?
if [ "$rc" -eq 0 ]; then
    echo "FAIL: blocked words in tracked files (above)." >&2
    FAILED=1
elif [ "$rc" -ne 1 ]; then
    echo "ERROR: git grep failed (exit $rc)." >&2
    exit 2
fi

# --- 2. Commit messages and authors ---------------------------------------------
if [ -n "$RANGE" ]; then
    echo "Checking commits in $RANGE for blocked words..."
    # Capture first: if git log fails, set -e stops the script here.
    LOG="$(git log --format='%h %an <%ae> / %cn <%ce>%n%B' "$RANGE")"
    if printf '%s\n' "$LOG" | grep -q -i -E "$PATTERN"; then
        # Show which commit each hit belongs to.
        git log --format='%h' "$RANGE" | while read -r sha; do
            if git log -1 --format='%an <%ae> / %cn <%ce>%n%B' "$sha" | grep -q -i -E "$PATTERN"; then
                echo "  $sha $(git log -1 --format='%s' "$sha")"
            fi
        done
        echo "FAIL: blocked words in commit messages or authors (commits above)." >&2
        FAILED=1
    fi

    # Every commit in the range is published, not just the final tree, so a
    # word added in one commit and removed in a later one still leaks.
    echo "Checking lines added by commits in $RANGE for blocked words..."
    SHAS="$(git log --format='%h' "$RANGE")"
    CONTENT_HIT=0
    for sha in $SHAS; do
        if git show --format= --no-color -p "$sha" -- . ':!uv.lock' \
                | grep '^+' | grep -q -i -E "$PATTERN"; then
            echo "  $sha $(git log -1 --format='%s' "$sha")"
            CONTENT_HIT=1
        fi
    done
    if [ "$CONTENT_HIT" -ne 0 ]; then
        echo "FAIL: blocked words added by commits (above); rewrite them before merging." >&2
        FAILED=1
    fi
fi

# --- 2b. Merge request title and description -----------------------------------
# GitLab builds the merge (or squash) commit message from these, and that
# commit is mirrored as soon as it lands on main. Set only in MR pipelines.
MR_TEXT="${CI_MERGE_REQUEST_TITLE:-}
${CI_MERGE_REQUEST_DESCRIPTION:-}"
if printf '%s\n' "$MR_TEXT" | grep -q -i -E "$PATTERN"; then
    echo "FAIL: blocked words in the merge request title or description." >&2
    FAILED=1
fi

# --- 3. Secrets ------------------------------------------------------------------
if command -v gitleaks > /dev/null 2>&1; then
    # Scan an export of HEAD, not the working folder: locally that also holds
    # the git-ignored secrets/ and .venv, which never get published.
    echo "Running gitleaks on the tracked files at HEAD..."
    EXPORT="$(mktemp -d)"
    trap 'rm -rf "$EXPORT"' EXIT
    git archive HEAD | tar -x -C "$EXPORT"
    # Scan from inside the export so findings use repo-relative paths
    # (docs/x.md, not /tmp/tmp.XXXX/docs/x.md) and .gitleaksignore
    # fingerprints can match them.
    (cd "$EXPORT" && gitleaks dir . --redact --no-banner) || FAILED=1
    if [ -n "$RANGE" ]; then
        echo "Running gitleaks on commits in $RANGE..."
        gitleaks git --log-opts="$RANGE" --redact --no-banner || FAILED=1
    fi
else
    echo "WARNING: gitleaks not installed; secret scan skipped (brew install gitleaks)." >&2
fi

if [ "$FAILED" -ne 0 ]; then
    echo "Not safe to publish. See docs: AGENTS.md section 9." >&2
    exit 1
fi
echo "OK: safe to publish."
