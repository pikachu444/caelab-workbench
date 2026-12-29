# Third-Party Licenses and Source Offer

CAELab Workbench and CAELab Prep source code are licensed under the
[Apache License, Version 2.0](LICENSE) (see [NOTICE](NOTICE)). Third-party
components retain their own licenses.

When building the Windows onedir bundles (`scripts/workbench_bundle.spec` and
`scripts/windows_bundle_licenses.py`), a version-specific `_internal/THIRD_PARTY.md`
and the license texts below are staged into `_internal/` and checked by
`verify_notices()` before archiving, installer compilation, and CI install verification.

| Component | License | Bundled Path | Notes |
|---|---|---|---|
| CAELab Workbench | Apache-2.0 | `_internal/LICENSE`, `_internal/NOTICE` | Project license and attribution notice |
| CAELab Prep | Apache-2.0 | `_internal/licenses/Prep/LICENSE`, `_internal/licenses/Prep/NOTICE` | Collected from installed `caelab-prep` dist-info (pinned in `compatibility-pins.json`, containing `LICENSE` and `NOTICE`) |
| CAELab Mesher | Apache-2.0 | Packaged via `caelab-prep` / `caelab_mesher` | Standalone CAD mesher engine (pinned in `compatibility-pins.json`; `Hex-Core` opt-in experimental) |
| Qt / PySide6 / Shiboken | LGPL-3.0-only | `_internal/licenses/LGPL-3.0-only.txt`, `_internal/licenses/GPL-3.0-only.txt` | Distributed as replaceable shared libraries (`onedir` under `_internal/PySide6` and `_internal/shiboken6`). GPLv3-only Qt Virtual Keyboard plugins/QML/DLLs are excluded by `scripts/pyi_hooks/hook-PySide6.QtGui.py` and rejected by `verify_notices()`. |
| VTK | BSD-3-Clause | `_internal/licenses/VTK/LICENSE` | Copyright and redistribution notice collected from installed `vtk` dist-info |
| Gmsh `4.15.2` (`gmsh-4.15.dll`) | GPL-2.0-or-later with exception | `_internal/licenses/Gmsh/LICENSE.txt`, `_internal/licenses/Gmsh/SOURCE_OFFER.txt`, `_internal/licenses/GPL-3.0-only.txt` | Combined with Apache-2.0 CAELab Workbench / Prep code, the combined distributable work incorporating Gmsh is conveyed under GPL-3.0 terms for the Gmsh-combined part. |

## Gmsh Written Source Offer (GPL-3.0 Section 6(b))

For at least three years from the date a unified Windows bundle is distributed,
anyone possessing the binary may obtain the Corresponding Source code (Gmsh
`4.15.2` and the corresponding CAELab Workbench / Prep build and packaging
scripts) either on a durable physical medium for no more than the reasonable cost
of physical conveyance, or at no charge via:

- Gmsh `4.15.2` upstream source archive (direct download verified `HTTP 200`, `18,496,049` bytes on 2026-12-29 for GPL-3.0 Section 6(d) online distribution): https://gmsh.info/src/gmsh-4.15.2-source.tgz
  - SHA-256: `be3f66f225d27ba9fa014f07e83169285da8a051b0e8ab7103d88066b39bdd3e`
- CAELab Workbench source: https://github.com/pikachu444/caelab-workbench
- CAELab Prep source: https://github.com/pikachu444/caelab-prep
- CAELab Mesher source: https://github.com/pikachu444/caelab-mesher
- Requests / issue tracker: https://github.com/pikachu444/caelab-workbench/issues

The exact same written offer is staged into every unified Windows bundle at
`_internal/licenses/Gmsh/SOURCE_OFFER.txt` and attached to the release workflow
output (`GMSH_SOURCE_OFFER.txt` and workflow step summary).

Actions artifact upload in `.github/workflows/windows-release-package.yml` is
enabled on `pull_request` and `workflow_dispatch` so reviewers can download and
inspect the built payload for [Issue #141](https://github.com/pikachu444/caelab-workbench/issues/141).
Public GitHub Release publishing remains gated until that Windows payload
inspection is reviewed and approved.
