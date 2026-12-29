"""Contract tests for the single compatibility-pins.json manifest and CI workflows."""

from __future__ import annotations

from pathlib import Path
import re
import yaml

from scripts import read_compatibility_pins as pin_reader
from scripts import windows_bundle_licenses as notices

REPO_ROOT = Path(__file__).resolve().parent.parent
STALE_PINS = ("cab52b4", "bdc1bcb", "c801917")
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")


def test_compatibility_pins_manifest_is_valid() -> None:
    data = pin_reader.load_compatibility_pins()
    assert data["schema_version"] == 1
    assert set(data["components"]) == {"caelab-prep", "caelab-mesher"}
    for name in ("caelab-prep", "caelab-mesher"):
        entry = data["components"][name]
        assert entry["repository"] == f"pikachu444/{name}"
        assert HEX40_RE.match(entry["ref"])


def test_read_compatibility_pins_writes_github_output(tmp_path: Path) -> None:
    out_file = tmp_path / "github_output.txt"
    assert pin_reader.main(["--github-output", str(out_file)]) == 0
    kv = dict(line.split("=", 1) for line in out_file.read_text(encoding="utf-8").splitlines() if line)
    data = pin_reader.load_compatibility_pins()
    assert kv == {
        "prep_repo": data["components"]["caelab-prep"]["repository"],
        "prep_ref": data["components"]["caelab-prep"]["ref"],
        "mesher_repo": data["components"]["caelab-mesher"]["repository"],
        "mesher_ref": data["components"]["caelab-mesher"]["ref"],
        "gmsh_version": data["third_party"]["gmsh"]["version"],
        "gmsh_source_url": data["third_party"]["gmsh"]["source_url"],
        "gmsh_source_sha256": data["third_party"]["gmsh"]["source_sha256"],
    }


def test_gmsh_pin_matches_bundle_licenses_and_third_party_doc() -> None:
    gmsh = pin_reader.load_compatibility_pins()["third_party"]["gmsh"]
    assert gmsh["version"] == notices.GMSH_VERSION
    assert gmsh["source_url"] == notices.GMSH_SOURCE
    assert gmsh["source_sha256"] == notices.GMSH_SOURCE_SHA256
    third_party = (REPO_ROOT / "THIRD_PARTY.md").read_text(encoding="utf-8")
    assert gmsh["source_url"] in third_party
    assert gmsh["source_sha256"] in third_party
    assert "compatibility-pins.json" in third_party


def test_ci_workflows_use_single_resolve_pins_job_without_stale_shas() -> None:
    targets = {
        ".github/workflows/windows-release-package.yml": ("windows-package",),
        ".github/workflows/product-tests.yml": ("calculix", "prep-mesher-e2e"),
    }
    for rel, expected_jobs in targets.items():
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        for stale in STALE_PINS:
            assert stale not in text, f"Stale pin {stale} still present in {rel}"
        workflow = yaml.safe_load(text)
        jobs = workflow["jobs"]
        assert "resolve-pins" in jobs, f"Missing resolve-pins job in {rel}"
        resolve_outputs = jobs["resolve-pins"]["outputs"]
        for key in ("prep_repo", "prep_ref", "mesher_repo", "mesher_ref"):
            assert key in resolve_outputs

        for job_name in expected_jobs:
            job = jobs[job_name]
            needs = job.get("needs")
            needs_list = [needs] if isinstance(needs, str) else list(needs or [])
            assert "resolve-pins" in needs_list, f"{rel}:{job_name} must depend on resolve-pins"

            refs_seen: set[str] = set()
            for step in job["steps"]:
                with_cfg = step.get("with") or {}
                repo = with_cfg.get("repository")
                if repo in {
                    "${{ needs.resolve-pins.outputs.prep_repo }}",
                    "${{ needs.resolve-pins.outputs.mesher_repo }}",
                }:
                    ref = str(with_cfg.get("ref", ""))
                    assert not HEX40_RE.match(ref), f"Hardcoded SHA in {rel}:{job_name}: {ref}"
                    refs_seen.add(ref)
                if isinstance(repo, str) and repo.startswith("pikachu444/caelab-"):
                    raise AssertionError(f"Hardcoded external repository pin in {rel}:{job_name}: {repo}")

            assert "${{ needs.resolve-pins.outputs.prep_ref }}" in refs_seen
            assert "${{ needs.resolve-pins.outputs.mesher_ref }}" in refs_seen
