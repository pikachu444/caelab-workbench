#!/usr/bin/env python3
"""Read and validate the single compatibility-pins.json manifest for CI and packaging."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PINS_PATH = REPO_ROOT / "compatibility-pins.json"
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def load_compatibility_pins(path: Path = DEFAULT_PINS_PATH) -> dict:
    """Load and strictly validate compatibility-pins.json."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ValueError("compatibility-pins.json must be an object with schema_version == 1")

    components = data.get("components")
    if not isinstance(components, dict):
        raise ValueError("compatibility-pins.json missing 'components' object")
    for name in ("caelab-prep", "caelab-mesher"):
        entry = components.get(name)
        if not isinstance(entry, dict):
            raise ValueError(f"compatibility-pins.json missing component '{name}'")
        repo = entry.get("repository")
        ref = entry.get("ref")
        if not isinstance(repo, str) or not _REPO_RE.match(repo):
            raise ValueError(f"Invalid repository for '{name}': {repo!r}")
        if not isinstance(ref, str) or not _HEX40_RE.match(ref):
            raise ValueError(f"Pin ref for '{name}' must be a 40-char lowercase hex SHA: {ref!r}")

    third_party = data.get("third_party")
    if not isinstance(third_party, dict):
        raise ValueError("compatibility-pins.json missing 'third_party' object")
    gmsh = third_party.get("gmsh")
    if not isinstance(gmsh, dict):
        raise ValueError("compatibility-pins.json missing third_party.gmsh object")
    version = gmsh.get("version")
    source_url = gmsh.get("source_url")
    source_sha256 = gmsh.get("source_sha256")
    if not isinstance(version, str) or not version.strip():
        raise ValueError(f"Invalid gmsh version: {version!r}")
    if not isinstance(source_url, str) or not source_url.startswith("https://"):
        raise ValueError(f"Invalid gmsh source_url: {source_url!r}")
    if not isinstance(source_sha256, str) or not _HEX64_RE.match(source_sha256):
        raise ValueError(f"Invalid gmsh source_sha256: {source_sha256!r}")

    return data


def flatten_github_outputs(data: dict) -> dict[str, str]:
    """Flatten validated compatibility pins into CI output keys."""
    prep = data["components"]["caelab-prep"]
    mesher = data["components"]["caelab-mesher"]
    gmsh = data["third_party"]["gmsh"]
    return {
        "prep_repo": prep["repository"],
        "prep_ref": prep["ref"],
        "mesher_repo": mesher["repository"],
        "mesher_ref": mesher["ref"],
        "gmsh_version": gmsh["version"],
        "gmsh_source_url": gmsh["source_url"],
        "gmsh_source_sha256": gmsh["source_sha256"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read CAELab compatibility pins.")
    parser.add_argument("--pins", type=Path, default=DEFAULT_PINS_PATH)
    parser.add_argument("--github-output", type=Path, default=None)
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    data = load_compatibility_pins(args.pins)
    if args.as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    lines = [f"{k}={v}" for k, v in flatten_github_outputs(data).items()]
    if args.github_output is not None:
        args.github_output.parent.mkdir(parents=True, exist_ok=True)
        with args.github_output.open("a", encoding="utf-8", newline="\n") as out:
            out.write("\n".join(lines) + "\n")
    else:
        print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
