#!/usr/bin/env python3
"""Write semantic-release version into manifest.json + package.json."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: prepare_release.py <semver>", file=sys.stderr)
        return 2
    ver = sys.argv[1].lstrip("v")

    manifest_path = ROOT / "custom_components" / "ycbt_ring" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["version"] = ver
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    pkg_path = ROOT / "package.json"
    if pkg_path.is_file():
        pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
        pkg["version"] = ver
        pkg_path.write_text(json.dumps(pkg, indent=2) + "\n", encoding="utf-8")

    print(f"OK manifest+package version={ver}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
