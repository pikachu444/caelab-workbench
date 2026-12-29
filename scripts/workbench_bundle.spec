from importlib import metadata as importlib_metadata
import os
from pathlib import Path
import json
import sys

from PyInstaller.utils.hooks import collect_submodules, copy_metadata
from PyInstaller.building.utils import format_binaries_and_datas


source = Path(SPECPATH).resolve().parent
sys.path.insert(0, str(source))
from scripts.bundled_optional_metadata import collect_optional_metadata, public_distribution_data
from scripts.windows_bundle_licenses import collect_notices

datas = [
    (str(source / "apps/workbench_qt/icons"), "apps/workbench_qt/icons"),
    (str(source / "caelab/solvers/installer/manifest.json"), "caelab/solvers/installer"),
]
binaries = []
# Materials and MDO record these distributions' versions.
for distribution in ("numpy", "scipy", "scikit-learn", "pymoo", "SALib", "pyvisco"):
    datas += copy_metadata(distribution)

hiddenimports = [
    "apps.workbench_qt.__main__",
    "apps.workbench_qt.native_analysis",
    "apps.workbench_qt.bundle_diagnostics",
    "apps.workbench_qt.expert_window",
    "apps.workbench_qt.material_study",
    "apps.workbench_qt.mdo_studio.__main__",
    "pyvisco",
    "pyvisco.prony",
    "pyvisco.shift",
    "caelab.native.windows_gate",
    "caelab.process_entry",
    # Explicit importlib targets in mdo/surrogate.py and mdo/sensitivity.py.
    "scipy.interpolate",
    "sklearn.gaussian_process",
    "sklearn.gaussian_process.kernels",
    "SALib.sample.sobol",
    "SALib.sample.morris",
    "SALib.analyze.sobol",
    "SALib.analyze.morris",
]

collection_modes = {"pyvisco": "pyz+py"}

try:
    import caelab_prep  # noqa: F401

    _has_prep = True
except ImportError:
    _has_prep = False

datas += collect_notices(Path(workpath) / "notices", _has_prep)
hook_paths = [str(source / "scripts/pyi_hooks")]

if _has_prep:
    import caelab_prep.adapters.mesher_v3.kernel_bridge as _kb
    hiddenimports += collect_submodules("caelab_prep")
    hiddenimports += ["apps.workbench_qt.prep_entry", "gmsh", "runpy"]
    collection_modes["caelab_prep"] = "pyz+py"
    collection_modes["gmsh"] = "pyz+py"
    for _dist in ("gmsh", "caelab-prep"):
        try:
            datas += copy_metadata(_dist)
        except importlib_metadata.PackageNotFoundError:
            pass
    try:
        import caelab_mesher  # noqa: F401
    except ImportError:
        pass
    else:
        hiddenimports += collect_submodules("caelab_mesher")
        collection_modes["caelab_mesher"] = "pyz+py"
        try:
            datas += copy_metadata("caelab-mesher")
        except importlib_metadata.PackageNotFoundError:
            pass
    _v3_dll = Path(_kb.__file__).with_name("caelab_v3_kernel.dll")
    if _v3_dll.is_file():
        binaries.append((str(_v3_dll), "caelab_prep/adapters/mesher_v3"))
    _vcomp_candidates = [Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "vcomp140.dll"]
    _vcomp_candidates += sorted(
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")).glob(
            "Microsoft Visual Studio/*/Community/VC/Redist/MSVC/*/x64/Microsoft.VC143.OpenMP/vcomp140.dll"
        )
    )
    _vcomp = next((p for p in _vcomp_candidates if p.is_file()), None)
    if _vcomp is not None:
        binaries.append((str(_vcomp), "."))
        binaries.append((str(_vcomp), "caelab_prep/adapters/mesher_v3"))
    try:
        import gmsh as _gmsh
        _gmsh_dll = Path(getattr(getattr(_gmsh, "lib", None), "_name", ""))
        if _gmsh_dll.is_file():
            binaries.append((str(_gmsh_dll), "."))
            binaries.append((str(_gmsh_dll), "lib"))
    except Exception:
        pass

analysis = Analysis(
    [str(source / "apps/workbench_qt/desktop_entry.py")],
    pathex=[str(source)],
    hookspath=hook_paths,
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    # Check original pyvisco bytes and __file__-relative DLL paths inside _internal.
    module_collection_mode=collection_modes,
    hooksconfig={"matplotlib": {"backends": ["QtAgg"]}},
    runtime_hooks=[str(source / "scripts/pyi_runtime_hook.py")],
    # The application uses PySide6. Optional dependency hooks must not collect
    # another Qt binding from the build machine's installed packages.
    excludes=["PyQt5", "PyQt6", "PySide2"],
    noarchive=False,
)
provenance = collect_optional_metadata(analysis, copy_metadata=copy_metadata,
                                       expand_datas=format_binaries_and_datas)
(Path(workpath) / 'collected-package-provenance.json').write_text(
    json.dumps(provenance, ensure_ascii=False, indent=2), encoding='utf-8')
pyz = PYZ(analysis.pure)
executable = EXE(
    pyz,
    analysis.scripts,
    [],
    exclude_binaries=True,
    name="CAELabWorkbench",
    console=False,
    debug=False,
    strip=False,
    upx=False,
)

collect_targets = [
    executable,
    analysis.binaries,
]
bundle_datas = analysis.datas

if _has_prep:
    prep_analysis = Analysis(
        [str(source / "apps/workbench_qt/prep_entry.py")],
        pathex=[str(source)],
        hookspath=hook_paths,
        binaries=binaries,
        datas=datas,
        hiddenimports=hiddenimports,
        module_collection_mode=collection_modes,
        hooksconfig={"matplotlib": {"backends": ["QtAgg"]}},
        runtime_hooks=[str(source / "scripts/pyi_runtime_hook.py")],
        excludes=["PyQt5", "PyQt6", "PySide2"],
        noarchive=False,
    )
    prep_pyz = PYZ(prep_analysis.pure)
    prep_executable = EXE(
        prep_pyz,
        prep_analysis.scripts,
        [],
        exclude_binaries=True,
        name="CAELabPrep",
        console=True,
        debug=False,
        strip=False,
        upx=False,
    )
    seen_bins = {item[0].casefold() for item in analysis.binaries}
    seen_datas = {item[0].casefold() for item in analysis.datas}
    extra_bins = [item for item in prep_analysis.binaries if item[0].casefold() not in seen_bins]
    extra_datas = [item for item in prep_analysis.datas if item[0].casefold() not in seen_datas]
    collect_targets = [
        executable,
        prep_executable,
        analysis.binaries,
        extra_bins,
    ]
    bundle_datas = [*analysis.datas, *extra_datas]

bundle = COLLECT(
    *collect_targets,
    public_distribution_data(bundle_datas, Path(workpath) / "public-metadata"),
    strip=False,
    upx=False,
    name="CAELabWorkbench",
)
