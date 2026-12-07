#!/usr/bin/env bash
# Used by action.yml: checks the folders in $TASKS and adds the report to the job's summary page.
set -uo pipefail
shopt -s nullglob

folders=()
for path in $TASKS; do
  # A pattern such as tasks/* also matches files like tasks/README.md
  [ -f "$path" ] || folders+=("$path")
done
if [ ${#folders[@]} -eq 0 ]; then
  echo "::error::taskvet found no task folders in: ${TASKS//$'\n'/ }"
  exit 2
fi

report=$(mktemp)
python -m taskvet.cli check --runs "$RUNS" --mutants "$MUTANTS" -- "${folders[@]}" 2>&1 | tee "$report"
status=${PIPESTATUS[0]}

{
  echo "## taskvet"
  echo "~~~~~~~~text"
  cat "$report"
  echo "~~~~~~~~"
} >> "$GITHUB_STEP_SUMMARY"
rm -f "$report"
exit "$status"
