"""
Runs the stand-in for S3, with the pool's bucket, and has the AWS SDK of the host call it.

The toolkit's commands get their environment from the toolkit, so what they need to find the stand-in, and the
credentials that a host gets from its role, are in the files of root's home directory.
"""

import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, "/world")

from fake_s3 import FakeS3  # pylint: disable=import-error,wrong-import-position


def main() -> None:
    """Run it, and keep the list of the bucket's keys where the tests read it."""
    with FakeS3("example-pool-runnerd") as s3:
        aws = Path("/root/.aws")
        aws.mkdir(exist_ok=True)
        aws.joinpath("config").write_text(f"[default]\nendpoint_url = {s3.environment['AWS_ENDPOINT_URL_S3']}\n")
        aws.joinpath("credentials").write_text("[default]\naws_access_key_id = fake\naws_secret_access_key = fake\n")
        subprocess.run(["/usr/bin/systemd-notify", "--ready"], check=True)
        while True:
            Path("/world/bucket.new").write_text("".join(f"{key}\n" for key in s3.keys("")))
            Path("/world/bucket.new").rename("/world/bucket")
            time.sleep(0.2)


if __name__ == "__main__":
    main()
