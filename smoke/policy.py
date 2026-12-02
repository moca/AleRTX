"""Render the documented administrator policy for one sandbox stack."""

import json
import re
import sys
from pathlib import Path
from typing import Any

if __package__:
    from .inputs import Inputs, load
else:
    from inputs import Inputs, load  # type: ignore[no-redef,import-not-found]

REGION = "us-east-2"


def render(
    document: str, stack: str, region: str = REGION, *, inputs: Inputs, path: str | None = None
) -> dict[str, Any]:
    """The documented policies for ``stack``, in the sandbox account ``inputs.account``, with every
    role created inside ``inputs.boundary_arn``. ``path`` (default ``inputs.iam_path``) is the
    stack's IAM role path."""
    path = inputs.iam_path if path is None else path
    blocks = re.findall(r"^```json\s*\n(.*?)\n```", document, re.S | re.M)
    seen: set[str] = set()
    policies = {
        name: render_block(block, stack, path, seen, region, inputs)
        for name, block in zip(("stack", "admin"), blocks, strict=True)
    }
    if seen != {"iam:CreateRole", "iam:PutRolePermissionsBoundary"}:
        raise ValueError("Documented role creation permissions changed; review the boundary recipe")
    if path != "/":
        # The iam_role_path recipe: a deleted role is read by name, on its path-less ARN.
        (by_name,) = [
            render_block(f'{{"Statement": [{block}]}}', stack, "/", set(), region, inputs)["Statement"][0]
            for block in re.findall(r"^ +```json\s*\n(.*?)\n +```", document, re.S | re.M)
            if '"Sid": "ReadStackRolesByName"' in block
        ]
        next(p for p in policies.values() if any(s["Sid"] == "StackRoles" for s in p["Statement"]))[
            "Statement"
        ].append(by_name)
    return policies


def render_block(
    block: str, stack: str, path: str, seen: set[str], region: str, inputs: Inputs
) -> dict[str, Any]:
    policy: dict[str, Any] = json.loads(block.replace("123456789012", inputs.account).replace("us-east-1", region))
    boundary = inputs.boundary_arn
    guarded = {"iam:CreateRole", "iam:PutRolePermissionsBoundary"}
    for statement in policy["Statement"][:]:
        resource = statement["Resource"]

        def scoped(arn: str) -> str:
            # The stack first, then the path: a path may itself hold "alertx".
            return arn.replace("role/alertx", "role/\0").replace("alertx", stack).replace("role/\0", f"role{path}{stack}")

        statement["Resource"] = (
            [scoped(r) for r in resource] if isinstance(resource, list) else scoped(resource)
        )
        for condition in statement.get("Condition", {}).values():
            for key, value in condition.items():
                if value == "alertx":
                    condition[key] = stack
        actions = statement["Action"]
        actions = [actions] if isinstance(actions, str) else actions
        restricted = guarded.intersection(actions)
        if restricted and statement["Effect"] == "Allow":
            seen.update(restricted)
            remaining = [
                a for a in actions if a not in restricted and a != "iam:DeleteRolePermissionsBoundary"
            ]
            conditions = statement.get("Condition", {})
            equals = conditions.get("StringEquals", {})
            if equals.get("iam:PermissionsBoundary", boundary) != boundary:
                raise ValueError("Documented boundary differs from the sandbox boundary")
            bounded = {
                **statement,
                "Sid": "StackRolesInsideTheBoundary",
                "Action": sorted(restricted),
                "Condition": {**conditions, "StringEquals": {**equals, "iam:PermissionsBoundary": boundary}},
            }
            if remaining:
                statement["Action"] = remaining
            else:
                policy["Statement"].remove(statement)
            policy["Statement"].append(bounded)
    return policy


if __name__ == "__main__":
    print(json.dumps(render(Path(sys.argv[1]).read_text(), sys.argv[2], inputs=load())))
