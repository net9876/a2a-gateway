"""``modelgw`` command line. For now: check a registry directory."""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, date, datetime
from pathlib import Path

from modelgw.registry.eligibility import warnings
from modelgw.registry.manifests import ManifestError, load_registry


def _validate(root: Path, allow_fixtures: bool, today: date) -> int:
    try:
        reg = load_registry(root, allow_fixtures=allow_fixtures)
    except ManifestError as e:
        print(f"invalid: {e}", file=sys.stderr)
        return 1
    print(
        f"ok: {len(reg.models)} models, {len(reg.deployments)} deployments, "
        f"{len(reg.profiles)} profiles, {len(reg.callers)} callers"
    )
    for line in warnings(reg, today):
        print(f"warning: {line}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="modelgw")
    sub = parser.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("validate", help="validate registry manifests")
    v.add_argument("--registry", type=Path, default=Path("model-registry"))
    v.add_argument("--allow-fixtures", action="store_true", help="accept made-up models")
    v.add_argument("--today", type=date.fromisoformat, default=None, help="YYYY-MM-DD")
    args = parser.parse_args(argv)
    return _validate(args.registry, args.allow_fixtures, args.today or datetime.now(UTC).date())


if __name__ == "__main__":
    sys.exit(main())
