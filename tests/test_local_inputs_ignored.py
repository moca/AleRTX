"""The files that hold a maintainer's sandbox values are gitignored, and their tracked examples are not.

Seam: ``git check-ignore`` over the paths a maintainer may create. Catches an ignore rule that misses
a form Terraform or the smoke loads automatically. Misses a values file under a name nothing loads.
"""

from checkout import ignored

LOCAL = [
    "smoke/local.env",
    "deploy/sandbox/backend.hcl",
    "deploy/sandbox/sandbox.auto.tfvars",
    "deploy/sandbox/sandbox.auto.tfvars.json",
    "deploy/sandbox/terraform.tfvars",
    "deploy/sandbox/terraform.tfvars.json",
    "deploy/sandbox/other.tfvars",
    "deploy/default/terraform.tfvars",
]
EXAMPLES = [
    "smoke/local.env.example",
    "deploy/sandbox/backend.hcl.example",
    "deploy/sandbox/sandbox.auto.tfvars.example",
    "deploy/default/terraform.tfvars.example",
]


def test_every_local_values_file_is_ignored() -> None:
    assert set(LOCAL) - ignored(*LOCAL) == set()


def test_the_tracked_examples_are_not_ignored() -> None:
    assert ignored(*EXAMPLES) == set()
