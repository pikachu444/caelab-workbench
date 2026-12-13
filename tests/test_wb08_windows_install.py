import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from timeout_helpers import scaled_timeout

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "scripts" / "install_and_run_windows.ps1"


@pytest.mark.skipif(sys.platform != "win32", reason="Requires Windows PowerShell 5.1")
def test_windows_source_launcher_prep_install_and_health_stamp(tmp_path):
    project = tmp_path / "pyproject.toml"
    project.write_text("[project]\nname = 'caelab-workbench'\n", encoding="utf-8")
    prep = tmp_path / "caelab-prep"
    prep.mkdir()
    prep_project = prep / "pyproject.toml"

    # Keep the real launcher health probe but isolate its Python imports.
    (tmp_path / "sitecustomize.py").write_text(
        """
import os
import sys
from types import ModuleType

for name in (
    "PySide6", "vtk", "scipy", "pyvisco", "pypdf", "pymoo", "SALib", "sklearn",
    "caelab", "apps", "apps.workbench_qt", "caelab_prep", "caelab_prep.ui",
    "caelab_prep.ui.widgets",
):
    sys.modules[name] = ModuleType(name)

if os.environ.get("WB08_GMSH_INSTALLED"):
    gmsh_mod = ModuleType("gmsh")
    if "WB08_GMSH_VERSION" in os.environ:
        gmsh_mod.__version__ = os.environ["WB08_GMSH_VERSION"]
    sys.modules["gmsh"] = gmsh_mod
else:
    sys.modules["gmsh"] = None
""",
        encoding="utf-8",
    )
    command = r"""
$ErrorActionPreference = 'Stop'
# Same guard as the launcher's first lines; the probe loads only its functions.
Import-Module (Join-Path $PSHOME 'Modules\Microsoft.PowerShell.Utility\Microsoft.PowerShell.Utility.psd1')
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$tokens = $null
$parseErrors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile(
    $env:WB08_LAUNCHER, [ref]$tokens, [ref]$parseErrors
)
if ($parseErrors.Count) { throw ($parseErrors -join [Environment]::NewLine) }

# Load the actual dependency functions and editable specs without running the
# launcher against the test machine's venv or install registry.
$definitions = $ast.FindAll({
    param($node)
    ($node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
        $node.Name -in 'Get-UsablePython', 'Test-Environment', 'Get-TextHash', 'Get-EnvironmentStamp') -or
    ($node -is [System.Management.Automation.Language.AssignmentStatementAst] -and
        $node.Left.Extent.Text -eq '$prepExtras')
}, $true)
foreach ($definition in $definitions) { . ([scriptblock]::Create($definition.Extent.Text)) }
$editableStatements = $ast.FindAll({
    param($node)
    $node -is [System.Management.Automation.Language.AssignmentStatementAst] -and
        $node.Left.Extent.Text -eq '$editable'
}, $true)

$utf8 = [System.Text.UTF8Encoding]::new($false)
$projectFile = Join-Path $env:WB08_TMP 'pyproject.toml'
$prepRoot = Join-Path $env:WB08_TMP 'caelab-prep'
$prepProject = Join-Path $prepRoot 'pyproject.toml'
$venvPython = $env:WB08_PYTHON
$uv = 'uv.exe'

$hasPrep = Test-Path -LiteralPath $prepProject -PathType Leaf
$withoutPrep = Get-EnvironmentStamp
$workbenchHealthy = Test-Environment $uv
[IO.File]::WriteAllText($prepProject, 'prep dependency declaration', $utf8)

$hasPrep = Test-Path -LiteralPath $prepProject -PathType Leaf
$withPrep = Get-EnvironmentStamp
$missingGmshHealthy = Test-Environment $uv
$env:WB08_GMSH_INSTALLED = '1'
$unversionedGmshHealthy = Test-Environment $uv
$env:WB08_GMSH_VERSION = '4.14.0'
$wrongVersionGmshHealthy = Test-Environment $uv
$env:WB08_GMSH_VERSION = '4.15.2'
$withGmshHealthy = Test-Environment $uv
foreach ($statement in $editableStatements) { . ([scriptblock]::Create($statement.Extent.Text)) }
[IO.File]::AppendAllText($prepProject, ' changed', $utf8)

@{
    parseErrors = $parseErrors.Count
    editable = $editable
    withoutPrep = $withoutPrep
    withPrep = $withPrep
    changedPrep = Get-EnvironmentStamp
    workbenchHealthy = $workbenchHealthy
    missingGmshHealthy = $missingGmshHealthy
    unversionedGmshHealthy = $unversionedGmshHealthy
    wrongVersionGmshHealthy = $wrongVersionGmshHealthy
    withGmshHealthy = $withGmshHealthy
} | ConvertTo-Json -Compress
"""
    env = {
        **os.environ,
        "PYTHONPATH": str(tmp_path),
        "WB08_LAUNCHER": str(LAUNCHER),
        "WB08_TMP": str(tmp_path),
        "WB08_PYTHON": sys.executable,
    }
    env.pop("WB08_GMSH_INSTALLED", None)
    env.pop("WB08_GMSH_VERSION", None)
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run(
        [str(powershell), "-NoProfile", "-NonInteractive", "-Command", command],
        cwd=ROOT,
        env=env,
        capture_output=True,
        timeout=scaled_timeout(30),
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    probe = json.loads(result.stdout)
    assert probe["parseErrors"] == 0
    assert probe["editable"] == ["-e", ".[gui,rag,mdo]", "-e", f"{prep}[gui,cad]"]
    assert probe["workbenchHealthy"] is True
    assert probe["missingGmshHealthy"] is False
    assert probe["unversionedGmshHealthy"] is False
    assert probe["wrongVersionGmshHealthy"] is False
    assert probe["withGmshHealthy"] is True

    def sha256(data):
        return hashlib.sha256(data).hexdigest().upper()

    workbench_hash = sha256(project.read_bytes())
    prep_hash = sha256(b"prep dependency declaration")
    changed_prep_hash = sha256(prep_project.read_bytes())
    assert probe["withoutPrep"] == sha256(workbench_hash.encode())
    assert probe["withPrep"] == sha256(f"{workbench_hash}:caelab-prep[gui,cad]:{prep_hash}".encode())
    assert probe["changedPrep"] == sha256(
        f"{workbench_hash}:caelab-prep[gui,cad]:{changed_prep_hash}".encode()
    )
