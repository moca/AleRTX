"""The CLI works with an `aws login` profile as installed, with no extra package.

Seam: the installed dependencies, as botocore sees them. Catches a dependency without the CRT
extra: botocore's login credential provider then refuses with MissingDependencyException before
any AWS call. Misses the login flow itself (no real AWS).
"""

import importlib


def test_the_crt_that_aws_login_profiles_need_is_installed() -> None:
    importlib.import_module("awscrt")
    from botocore.compat import EC  # what the login provider signs its token refresh with

    assert EC is not None
