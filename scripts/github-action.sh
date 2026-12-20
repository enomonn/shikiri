#!/usr/bin/env bash
# Runs a Shikiri command against the ledger kept on its own branch, then
# commits and pushes the result. Every git commit of that branch is an
# external anchor of the ledger head. PR code is never checked out here.
set -euo pipefail

case "$SHIKIRI_COMMAND" in
  register|judge) ;;
  *) echo "::error::command must be register or judge"; exit 1 ;;
esac

server="${GITHUB_SERVER_URL:-https://github.com}"
auth="AUTHORIZATION: basic $(printf 'x-access-token:%s' "$GITHUB_TOKEN" | base64 | tr -d '\n')"
config="$GITHUB_WORKSPACE/$SHIKIRI_CONFIG"
work="$RUNNER_TEMP/shikiri-ledger"

g() { git -c "http.${server}/.extraheader=${auth}" "$@"; }

for attempt in 1 2 3; do
  rm -rf "$work"; mkdir -p "$work"; cd "$work"
  git init -q
  git config user.name "shikiri-judge"
  git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
  git remote add origin "${server}/${GITHUB_REPOSITORY}.git"
  if g fetch -q --depth 1 origin "$SHIKIRI_BRANCH" 2>/dev/null; then
    git checkout -q -b "$SHIKIRI_BRANCH" FETCH_HEAD
  else
    git checkout -q --orphan "$SHIKIRI_BRANCH"
  fi

  run() { PYTHONPATH="$SHIKIRI_HOME" python3 -m shikiri_github \
            --ledger "$work/ledger.jsonl" --config "$config" "$@"; }
  if [ "$SHIKIRI_COMMAND" = register ]; then
    run register
  else
    run judge
    run report --out "$work/SCORECARD.md" >> "$GITHUB_STEP_SUMMARY"
  fi

  # Only the ledger and the scorecard are recorded; lock files are not.
  # Before the first claim neither may exist yet: that is a normal run.
  files=()
  for f in ledger.jsonl SCORECARD.md; do [ -f "$f" ] && files+=("$f"); done
  if [ ${#files[@]} -eq 0 ]; then
    echo "nothing to record yet"; exit 0
  fi
  git add -- "${files[@]}"
  if git diff --cached --quiet; then
    echo "nothing to record"; exit 0
  fi
  git commit -q -m "shikiri: $SHIKIRI_COMMAND (run $GITHUB_RUN_ID)"
  if g push -q origin "HEAD:refs/heads/$SHIKIRI_BRANCH"; then
    exit 0
  fi
  echo "push rejected (another run wrote first); retrying from the new head"
  sleep $((attempt * 5))
done
echo "::error::could not push the ledger after 3 attempts"
exit 1
