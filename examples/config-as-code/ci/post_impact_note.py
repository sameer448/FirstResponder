"""Post (or update) FirstResponder's impact comment on a GitLab merge request.

Used by the impact job in .gitlab-ci.yml:
    python ci/post_impact_note.py impact.md

Needs FIRSTRESPONDER_GITLAB_TOKEN: a project access token with the api scope
and the Reporter role (CI_JOB_TOKEN cannot write comments). Without it the
comment is printed to the job log instead. Standard library only.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.parse
import urllib.request

MARKER = "<!-- firstresponder-workflow-impact -->"


def call(method: str, url: str, token: str, data: dict | None = None):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method=method,
                                 headers={"PRIVATE-TOKEN": token, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read() or b"null")


def existing_note(base: str, token: str) -> int | None:
    found = None
    for page in range(1, 21):
        notes = call("GET", f"{base}?per_page=100&page={page}&sort=asc", token)
        if not notes:
            break
        for note in notes:
            if MARKER in (note.get("body") or "") and not note.get("system"):
                found = note["id"]
    return found


def main(argv: list[str], env=os.environ) -> int:
    text = open(argv[1], encoding="utf-8").read()
    if MARKER not in text:
        text = MARKER + "\n" + text
    token = env.get("FIRSTRESPONDER_GITLAB_TOKEN", "")
    iid = env.get("CI_MERGE_REQUEST_IID", "")
    if not token or not iid:
        print("FIRSTRESPONDER_GITLAB_TOKEN is not set (or this is not a merge request); the impact is:\n")
        print(text)
        return 0
    project = urllib.parse.quote(env["CI_PROJECT_ID"], safe="")
    base = f"{env['CI_API_V4_URL']}/projects/{project}/merge_requests/{iid}/notes"
    note = existing_note(base, token)
    if note is None:
        call("POST", base, token, {"body": text})
        print("Posted the impact comment.")
    else:
        call("PUT", f"{base}/{note}", token, {"body": text})
        print(f"Updated the impact comment ({note}).")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
