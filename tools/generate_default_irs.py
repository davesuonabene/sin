"""CLI utility to seed GAIA's default Impulse Response (IR) pack in `.gaia/irs/defaults/`.

Usage:
    python tools/generate_default_irs.py
    python tools/generate_default_irs.py --force
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.ir_library import ensure_default_irs


def main() -> int:
    parser = argparse.ArgumentParser(description="Seed GAIA default Impulse Responses.")
    parser.add_argument("--force", action="store_true", help="Overwrite existing default IR WAV files.")
    args = parser.parse_args()

    result = ensure_default_irs(force=args.force)
    print(f"Defaults dir: {result['defaults_dir']}")
    print(f"User dir:     {result['user_dir']}")
    print(f"Created: {len(result['created'])} | Existing skipped: {len(result['skipped'])} | Total: {result['total_defaults']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
