"""Turn `aws ecs describe-task-definition --query taskDefinition` output into input
for `aws ecs register-task-definition`, with one container's image replaced.

    python3 ci/render_task_definition.py current.json firstresponder "$IMAGE" > new.json

Used by the GitLab ECS deploy jobs. Standard library only.
"""

from __future__ import annotations

import json
import sys

# Fields describe-task-definition returns that register-task-definition refuses.
READ_ONLY = ("taskDefinitionArn", "revision", "status", "requiresAttributes", "compatibilities",
             "registeredAt", "registeredBy", "deregisteredAt")


def render(task_def: dict, container: str, image: str) -> dict:
    out = {k: v for k, v in task_def.items() if k not in READ_ONLY}
    names = [c.get("name") for c in out.get("containerDefinitions", [])]
    if container not in names:
        raise SystemExit(f"No container named {container!r} in the task definition (found {names}).")
    out["containerDefinitions"] = [dict(c, image=image) if c.get("name") == container else c
                                   for c in out["containerDefinitions"]]
    return out


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        raise SystemExit(__doc__)
    with open(argv[1], encoding="utf-8") as fh:
        current = json.load(fh)
    current = current.get("taskDefinition", current)
    json.dump(render(current, argv[2], argv[3]), sys.stdout, indent=2)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
