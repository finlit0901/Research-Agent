"""Run today's issuers by default. Explicit commands retain the service CLI semantics."""

import runpy
import sys

if __name__ == "__main__":
    if len(sys.argv) == 1:
        sys.argv.append("daily")
    runpy.run_module("scripts.service", run_name="__main__")
