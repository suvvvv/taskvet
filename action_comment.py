"""Used by action.sh: posts taskvet's results as one pull request comment, updated on each run."""

import json
import os
import re
import sys
import urllib.error
import urllib.request

MARKER = "<!-- taskvet-report -->"
HEADER = re.compile(r"^taskvet: (.+) \(\d+ runs? per variant\)$")
FOOTER = re.compile(r"^(?:All checks passed|(\d+) failed, (\d+) warning\(s\))$")
MAX_ROWS = 30


def summarize(report):
    """Returns (task, failed, warnings) for each task in a taskvet report."""
    rows, name = [], None
    for line in report.splitlines():
        line = line.strip()
        header = HEADER.match(line)
        if header:
            name = header.group(1)
            continue
        footer = FOOTER.match(line)
        if footer and name is not None:
            rows.append((name, int(footer.group(1) or 0), int(footer.group(2) or 0)))
            name = None
    return rows


def plural(n, word):
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def comment_body(rows, run_url):
    lines = [MARKER, "### taskvet"]
    if not rows:
        lines.append(f"taskvet couldn't check the tasks. See the [full report]({run_url}).")
        return "\n".join(lines) + "\n"
    failing = sum(1 for _, f, _ in rows if f)
    warned = sum(1 for _, f, w in rows if not f and w)
    ok = len(rows) - failing - warned
    lines.append(f"Checked {plural(len(rows), 'task')}: {ok} ok, {warned} with warnings, {failing} failing.")
    lines += ["", "| Task | Result |", "|---|---|"]
    # Failing tasks first, then warnings, then the rest
    ordered = sorted(rows, key=lambda r: (-r[1], -r[2]))
    for name, failed, warnings in ordered[:MAX_ROWS]:
        if failed:
            result = f"❌ {failed} failed" + (f", {plural(warnings, 'warning')}" if warnings else "")
        elif warnings:
            result = f"⚠️ {plural(warnings, 'warning')}"
        else:
            result = "✅ ok"
        lines.append(f"| {name.replace('|', '/')} | {result} |")
    if len(rows) > MAX_ROWS:
        lines.append(f"| … and {len(rows) - MAX_ROWS} more | |")
    lines += ["", f"[Full report]({run_url}) · checked by [taskvet](https://github.com/suvvvv/taskvet)"]
    return "\n".join(lines) + "\n"


def api(method, url, token, data=None):
    request = urllib.request.Request(
        url,
        method=method,
        data=json.dumps(data).encode() if data is not None else None,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "taskvet-action",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def post(body):
    with open(os.environ["GITHUB_EVENT_PATH"]) as f:
        number = json.load(f).get("pull_request", {}).get("number")
    if not number:
        print("taskvet: not a pull request, so no comment")
        return
    base = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    repo = os.environ["GITHUB_REPOSITORY"]
    token = os.environ.get("GITHUB_TOKEN", "")
    comments_url = f"{base}/repos/{repo}/issues/{number}/comments"
    existing, page = None, 1
    while True:
        comments = api("GET", f"{comments_url}?per_page=100&page={page}", token)
        existing = next((c for c in comments if MARKER in (c.get("body") or "")), existing)
        if len(comments) < 100:
            break
        page += 1
    if existing:
        api("PATCH", existing["url"], token, {"body": body})
    else:
        api("POST", comments_url, token, {"body": body})
    print("taskvet: results posted on the pull request")


def main(report_path):
    with open(report_path) as f:
        report = f.read()
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    run_url = f"{server}/{os.environ.get('GITHUB_REPOSITORY', '')}/actions/runs/{os.environ.get('GITHUB_RUN_ID', '')}"
    body = comment_body(summarize(report), run_url)
    if os.environ.get("TASKVET_COMMENT_DRY_RUN"):
        print(body)
        return
    try:
        post(body)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 404):
            print("::notice::taskvet couldn't comment on this pull request. Pull requests from forks only get a read-only token, "
                  "and commenting needs `pull-requests: write`. The report is on the job's summary page.")
        else:
            print(f"::warning::taskvet couldn't comment on this pull request: HTTP {e.code}")
    except Exception as e:  # Commenting must never fail the check
        print(f"::warning::taskvet couldn't comment on this pull request: {e}")


if __name__ == "__main__":
    main(sys.argv[1])
