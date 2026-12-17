#!/usr/bin/env bash
# Used by action.yml: checks the folders in $TASKS, adds the report to the job's summary page
# and, on pull requests, posts the results as one comment.
set -uo pipefail
shopt -s nullglob

here=$(cd "$(dirname "$0")" && pwd)

folders=()
for path in $TASKS; do
  # A pattern such as tasks/* also matches files like tasks/README.md
  [ -f "$path" ] || folders+=("$path")
done
if [ ${#folders[@]} -eq 0 ]; then
  echo "::error::taskvet found no task folders in: ${TASKS//$'\n'/ }"
  exit 2
fi

# On pull requests, optionally keep only the task folders the pull request changes
base=""
if [ -n "${GITHUB_EVENT_PATH:-}" ] && [ -f "${GITHUB_EVENT_PATH:-}" ]; then
  base=$(python -c 'import json, os; print(json.load(open(os.environ["GITHUB_EVENT_PATH"])).get("pull_request", {}).get("base", {}).get("sha", ""))' 2>/dev/null || true)
fi
if [ "${CHANGED_ONLY:-false}" = "true" ] && [ -n "$base" ]; then
  git fetch --no-tags --quiet --depth=1 origin "$base" 2>/dev/null || true
  if changed=$(git diff --name-only "$base" HEAD 2>/dev/null); then
    kept=()
    for folder in "${folders[@]}"; do
      dir="${folder%/}"
      dir="${dir#./}"
      while IFS= read -r file; do
        case "$file" in "$dir"/*) kept+=("$folder"); break ;; esac
      done <<< "$changed"
    done
    if [ ${#kept[@]} -eq 0 ]; then
      echo "::notice::taskvet: this pull request changes no task folders, so there is nothing to check"
      { echo "## taskvet"; echo "This pull request changes no task folders."; } >> "$GITHUB_STEP_SUMMARY"
      exit 0
    fi
    folders=("${kept[@]}")
  else
    echo "::notice::taskvet couldn't tell which tasks changed, so it checks all of them"
  fi
fi

report=$(mktemp)
options=(--runs "$RUNS" --mutants "$MUTANTS")
if [[ -n "${METRIC:-}" ]]; then options+=(--metric "$METRIC"); fi
python -m taskvet.cli check "${options[@]}" -- "${folders[@]}" 2>&1 | tee "$report"
status=${PIPESTATUS[0]}

{
  echo "## taskvet"
  echo "~~~~~~~~text"
  cat "$report"
  echo "~~~~~~~~"
} >> "$GITHUB_STEP_SUMMARY"

if [ "${COMMENT:-false}" = "true" ] && [ -n "$base" ]; then
  python "$here/action_comment.py" "$report" || true
fi
rm -f "$report"
exit "$status"
