"""A fake post-build command for tests: appends its arguments, working directory and the `EDEPLOY_*`, `BOARDSPEC_*`
and `BOOT_*` variables it sees to `$FAKE_POST_BUILD_LOG`, prints a line, and exits `$FAKE_POST_BUILD_EXIT` (default
0)."""

from __future__ import annotations

import json
import os
import sys

PREFIXES = ("EDEPLOY_", "BOARDSPEC_", "BOOT_")


def main() -> int:
    env = {k: v for k, v in os.environ.items() if k.startswith(PREFIXES)}
    with open(os.environ["FAKE_POST_BUILD_LOG"], "a") as log:
        log.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "env": env}) + "\n")
    print("post-build ran")
    return int(os.environ.get("FAKE_POST_BUILD_EXIT", "0"))


if __name__ == "__main__":
    sys.exit(main())
