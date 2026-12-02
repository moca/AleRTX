import json
import subprocess
import sys
from pathlib import Path

from smoke.inputs import load

# The placeholders of smoke/local.env.example (smoke/tests/conftest.py sets them).
ACCOUNT, BOUNDARY, PATH = "111122223333", "arn:aws:iam::111122223333:policy/ExampleBoundary", "/example/"


def test_policy_for_fixture_admin() -> None:
    smoke = Path(__file__).resolve().parents[1]
    result = subprocess.check_output(
        [sys.executable, smoke / "policy.py", smoke / "tests/fixtures/admin.md", "alertx-smoke-12345678"]
    )
    assert (smoke / "tests/fixtures/admin.md").read_bytes() == (
        smoke.parent / "docs/admin-permissions.md"
    ).read_bytes()
    policies = json.loads(result)
    assert set(policies) == {"stack", "admin"}
    statements = [s for policy in policies.values() for s in policy["Statement"]]
    roles = [s for s in statements if "iam:CreateRole" in s["Action"]]
    assert len(roles) == 1
    assert roles[0]["Resource"] == [
        f"arn:aws:iam::{ACCOUNT}:role{PATH}alertx-smoke-12345678-" + role
        for role in ("cycle", "scheduler", "settings")
    ]
    assert all("iam:DeleteRolePermissionsBoundary" not in s["Action"] for s in statements)
    assert roles[0]["Condition"]["StringEquals"]["iam:PermissionsBoundary"] == BOUNDARY
    assert next(s for s in statements if s["Sid"] == "TeardownOwnReservations")["Condition"][
        "StringEquals"
    ] == {"aws:ResourceTag/alertx:stack": "alertx-smoke-12345678"}


def test_boundary_preserves_conditions_from_the_document(tmp_path: Path) -> None:
    smoke = Path(__file__).resolve().parents[1]
    template = (
        (smoke / "tests/fixtures/admin.md")
        .read_text()
        .replace(
            '"Sid": "StackRoles"',
            '"Sid": "StackRoles","Condition":{"StringEquals":{"aws:RequestTag/Project":"example-alertx"}}',
        )
    )
    doc = tmp_path / "admin.md"
    doc.write_text(template)
    statements = json.loads(
        subprocess.check_output([sys.executable, smoke / "policy.py", doc, "alertx-smoke-12345678"])
    )["admin"]["Statement"]
    assert all(
        s["Condition"]["StringEquals"]["aws:RequestTag/Project"] == "example-alertx"
        for s in statements
        if s["Sid"] in ("StackRoles", "StackRolesInsideTheBoundary")
    )
    assert {s["Sid"] for s in statements if "iam:CreateRole" in s["Action"] or "iam:GetRole" in s["Action"]} == {
        "StackRoles", "StackRolesInsideTheBoundary", "ReadStackRolesByName"
    }


def test_a_path_that_names_the_product_keeps_the_stack_name_after_it() -> None:
    smoke = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(smoke.parent))
    from smoke import policy

    policies = policy.render((smoke / "tests/fixtures/admin.md").read_text(), "demo", path="/alertx/", inputs=load())
    statements = [s for p in policies.values() for s in p["Statement"]]
    (roles,) = [s["Resource"] for s in statements if s["Sid"] == "StackRoles"]
    assert roles == [f"arn:aws:iam::{ACCOUNT}:role/alertx/demo-{r}" for r in ("cycle", "scheduler", "settings")]
    (by_name,) = [s["Resource"] for s in statements if s["Sid"] == "ReadStackRolesByName"]
    assert by_name == [f"arn:aws:iam::{ACCOUNT}:role/demo-{r}" for r in ("cycle", "scheduler", "settings")]


def test_multi_region_home_policy() -> None:
    smoke = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(smoke.parent))
    from smoke import policy

    name = "alertx-smoke-12345678"
    policies = policy.render((smoke.parent / "docs/admin-permissions.md").read_text(), name, "eu-west-1", inputs=load())
    assert set(policies) == {"stack", "admin"}
    statements = {s["Sid"]: s for p in policies.values() for s in p["Statement"]}
    for sid, path in (("ReadStackRolesByName", ""), ("StackRoles", "example/")):
        assert statements[sid]["Resource"] == [
            f"arn:aws:iam::{ACCOUNT}:role/{path}{name}-{role}" for role in ("cycle", "scheduler", "settings")
        ]
    regions = set()
    for p in policies.values():
        compact = json.dumps(p, separators=(",", ":"))
        assert len(compact) <= 6144
        regions.update(s.split(":")[3] for s in compact.split('"') if s.startswith("arn:"))
    assert regions - {"", "*"} == {"eu-west-1"}
