"""Entrada ``python -m josvision_lab.provider_smoke`` (humo de proveedor LAB01.1)."""
from __future__ import annotations

import argparse
import sys

from .lab01.commands import cmd_provider_smoke


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="josvision_lab.provider_smoke")
    p.add_argument("--image", required=True)
    p.add_argument("--model", required=True)
    p.add_argument("--profile", required=True)
    p.add_argument("--out-json")
    p.add_argument("--review-image")
    a = p.parse_args(argv)
    return cmd_provider_smoke(a)


if __name__ == "__main__":
    sys.exit(main())
