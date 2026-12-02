"""A warm spare's starter (tests/spares.py), in a process of its own so that no botocore client,
session or patch is shared with the test running meanwhile: wait until the emulator whose HOME is
argv[1] serves, create the stack argv[2]'s tables in it unless argv[2] is empty, and print its
endpoint."""

import configparser
import sys
from pathlib import Path
from time import monotonic

import boto3.session

from emulator import REGION, config_dir, retry_tls_alerts, wait_until_serving
from harness import create_tables

TIMEOUT_S = 60
"""As ``Emulator.start``'s: the worker stops waiting first if the emulator exits."""


def main(home: Path, stack: str) -> None:
    endpoint = wait_until_serving(home, monotonic() + TIMEOUT_S, lambda: False)
    if stack:
        run = config_dir(home, int(endpoint.rsplit(":", 1)[1]))
        credentials = configparser.ConfigParser()
        credentials.read(run / "emulator_credentials")
        keys = credentials["default"]
        session = boto3.session.Session(aws_access_key_id=keys["aws_access_key_id"],
                                        aws_secret_access_key=keys["aws_secret_access_key"], region_name=REGION)
        retry_tls_alerts(session)
        create_tables(session.client("dynamodb", endpoint_url=endpoint, verify=str(run / "ca.pem")), stack)
    print(endpoint)


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2])
