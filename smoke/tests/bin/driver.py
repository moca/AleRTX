"""Run the smoke entry point with only the fixture's AWS and Terraform commands."""

import os
import runpy
import shutil
import sys
from pathlib import Path
from typing import Any

BIN = Path(__file__).resolve().parent


def check_executable(event: str, args: tuple[Any, ...]) -> None:
    if event == "subprocess.Popen":
        executable, _, _, env = args
        name = Path(executable).name
        if name in ("aws", "terraform"):
            path = shutil.which(executable, path=(os.environ if env is None else env).get("PATH"))
            if path is None or Path(path).resolve() != (BIN / name).resolve():
                raise RuntimeError(f"refused external binary {executable}")


sys.addaudithook(check_executable)
sys.argv.pop(0)
sys.path[0] = str(Path(sys.argv[0]).resolve().parent)
runpy.run_path(sys.argv[0], run_name="__main__")
