#!/usr/bin/env sh
#
# Fail if anything that must not reach the public GitHub mirror is present.
#
# GitLab mirrors this repo to GitHub as is, so the tracked files and every
# commit message are public. This check looks for:
#
#   1. Blocked words (client names, internal hostnames...) in tracked files.
#   2. Blocked words in commit messages and author/committer names and emails
#      for a range of commits.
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
    # Join non-comment lines into one alternation: a|b|c
    PATTERN="$(grep -v -E '^[[:space:]]*(#|$)' .public-denylist | paste -s -d '|' -)"
fi
if [ -z "$PATTERN" ]; then
    echo "ERROR: no blocked-words list. Set PUBLIC_DENYLIST or create .public-denylist." >&2
    exit 2
fi

# --- 1. Tracked files ----------------------------------------------------------
echo "Checking tracked files for blocked words..."
# git grep searches only what is committed or staged; -I skips binary files.
if git grep -n -I -i -E "$PATTERN" -- . ':!uv.lock'; then
    echo "FAIL: blocked words in tracked files (above)." >&2
    FAILED=1
fi

# --- 2. Commit messages and authors ---------------------------------------------
if [ -n "$RANGE" ]; then
    echo "Checking commits in $RANGE for blocked words..."
    HITS="$(git log --format='%h %an <%ae> / %cn <%ce>%n%B' "$RANGE" \
        | grep -i -E "$PATTERN" || true)"
    if [ -n "$HITS" ]; then
        # Show which commit each hit belongs to.
        git log --format='%h' "$RANGE" | while read -r sha; do
            if git log -1 --format='%an <%ae> / %cn <%ce>%n%B' "$sha" | grep -q -i -E "$PATTERN"; then
                echo "  $sha $(git log -1 --format='%s' "$sha")"
            fi
        done
        echo "FAIL: blocked words in commit messages or authors (commits above)." >&2
        FAILED=1
    fi
fi

# --- 3. Secrets ------------------------------------------------------------------
if command -v gitleaks > /dev/null 2>&1; then
    # Scan an export of HEAD, not the working folder: locally that also holds
    # the git-ignored secrets/ and .venv, which never get published.
    echo "Running gitleaks on the tracked files at HEAD..."
    EXPORT="$(mktemp -d)"
    trap 'rm -rf "$EXPORT"' EXIT
    git archive HEAD | tar -x -C "$EXPORT"
    gitleaks dir "$EXPORT" --redact --no-banner || FAILED=1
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
