"""WB-11 reference problems. Units are mm, N, Mg, s and MPa throughout."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from math import cos, isfinite, pi, sin, sqrt
from pathlib import Path

import numpy as np

from caelab.solvers.calculix import parse_frd


@dataclass(frozen=True)
class Check:
    name: str
    actual: float
    reference: float
    tolerance: float
    scale: float | None = None  # physical normalization for a zero target

    @property
    def error(self) -> float:
        denominator = abs(self.reference) if self.scale is None else self.scale
        if not isfinite(denominator) or denominator <= 0:
            raise ValueError(f"{self.name} requires a positive finite scale")
        return abs(self.actual - self.reference) / denominator

    @property
    def passed(self) -> bool:
        return isfinite(self.actual) and self.error <= self.tolerance


E = 200_000.
NU = 0.3
RHO = 8e-9
LENGTH, WIDTH, HEIGHT, FORCE = 300., 15., 10., 10.
INERTIA = WIDTH * HEIGHT**3 / 12
PLATE_A, PLATE_B, THICKNESS = 200., 150., 2.
INNER, OUTER, PRESSURE = 10., 20., 30.
BEAM_NX, CYLINDER_NX = 60, 20
KIRSCH_MESHES = {8: .10, 16: .03, 32: .01}


def kirsch_ratio(theta: float) -> float:
    """Hoop stress at the circular bore divided by remote uniaxial tension."""
    return 1 - 2 * cos(2 * theta)


def lame(radius: float) -> tuple[float, float, float]:
    """Plane strain, internal pressure only. Return radial/hoop stress and u_r."""
    a = PRESSURE * INNER**2 / (OUTER**2 - INNER**2)
    b = a * OUTER**2
    displacement = (1 + NU) * ((1 - 2*NU)*a*radius + b/radius) / E
    return a - b/radius**2, a + b/radius**2, displacement


def cantilever() -> tuple[float, float]:
    return -FORCE * LENGTH**3 / (3 * E * INERTIA), FORCE * LENGTH * HEIGHT / (2 * INERTIA)


def plate_frequency() -> float:
    rigidity = E * THICKNESS**3 / (12 * (1-NU**2))
    return pi/2 * sqrt(rigidity / (RHO * THICKNESS)) * (PLATE_A**-2 + PLATE_B**-2)


def euler_load() -> float:
    return pi**2 * E * INERTIA / (2 * LENGTH)**2  # fixed-free, weak axis


def _node(i, j, nx):
    return 1 + i + (2*nx + 1)*j


def _mesh(kind, nx, ny, xy):
    """Shared quadratic grid. Odd/odd locations are absent from 8-node quads."""
    lines = ["*NODE"]
    for j in range(2*ny+1):
        for i in range(2*nx+1):
            if i % 2 and j % 2:
                continue
            x, y = xy(i/(2*nx), j/(2*ny))
            lines.append(f"{_node(i, j, nx)},{x:.12g},{y:.12g},0")
    lines.append(f"*ELEMENT,TYPE={kind},ELSET=ALL")
    offsets = [(0, 0), (2, 0), (2, 2), (0, 2), (1, 0), (2, 1), (1, 2), (0, 1)]
    for j in range(ny):
        for i in range(nx):
            nodes = [_node(2*i+u, 2*j+v, nx) for u, v in offsets]
            lines.append(",".join(map(str, [j*nx+i+1, *nodes])))
    return lines


def _material(section="SOLID", thickness=1., nu=NU):
    return ["*MATERIAL,NAME=MAT", "*ELASTIC", f"{E},{nu}", "*DENSITY", str(RHO),
            f"*{section} SECTION,ELSET=ALL,MATERIAL=MAT", str(thickness)]


def _static(lines):
    return "\n".join([*lines, "*NODE FILE,OUTPUT=2D", "U", "*EL FILE", "S", "*END STEP", ""])


def kirsch_deck(n: int) -> str:
    """Quarter plate, radius 1, half-width 50, geometric refinement at the bore."""
    if n < 2 or n % 2:
        raise ValueError("An even element count must place a corner at 45 degrees")

    def xy(u, v):
        angle = v*pi/2
        x, y = cos(angle), sin(angle)
        radius = (50 / max(x, y))**u
        return radius*x, radius*y

    lines = _mesh("CPE8R", n, n, xy) + _material() + ["*BOUNDARY"]
    for i in range(2*n+1):
        lines.extend([f"{_node(i, 0, n)},2,2", f"{_node(i, 2*n, n)},1,1"])
    lines.extend(["*STEP", "*STATIC", "*DLOAD"])
    lines.extend(f"{j*n+n},P2,-1." for j in range(n//2))  # gross tension 1 MPa
    return _static(lines)


def cylinder_deck() -> str:
    n = CYLINDER_NX
    lines = _mesh("CAX8R", n, 1, lambda u, v: (INNER+(OUTER-INNER)*u, v)) + _material()
    lines.append("*BOUNDARY")
    lines.extend(f"{_node(i, j, n)},2,2" for j in (0, 2) for i in range(2*n+1))
    return _static(lines + ["*STEP", "*STATIC", "*DLOAD", f"1,P4,{PRESSURE}"])


def beam_deck() -> str:
    n = BEAM_NX
    lines = _mesh("CPS8R", n, 2, lambda u, v: (LENGTH*u, HEIGHT*v))
    lines += _material(thickness=WIDTH, nu=0.) + ["*BOUNDARY"]
    lines.extend(f"{_node(0, j, n)},1,2" for j in range(5))
    return _static(lines + ["*STEP", "*STATIC", "*CLOAD", f"{_node(2*n, 2, n)},2,{-FORCE}"])


def plate_deck() -> str:
    nx, ny = 12, 9
    lines = _mesh("S8R", nx, ny, lambda u, v: (PLATE_A*u, PLATE_B*v))
    lines += _material("SHELL", THICKNESS) + ["*BOUNDARY", "1,1,2", f"{2*nx+1},2,2"]
    for j in range(2*ny+1):
        for i in (range(2*nx+1) if j in (0, 2*ny) else (0, 2*nx)):
            lines.append(f"{_node(i, j, nx)},3,3")
    return "\n".join(lines + ["*STEP", "*FREQUENCY", "3", "*END STEP", ""])


def column_deck() -> str:
    lines = ["*NODE", *(f"{i+1},{i*LENGTH/40},0,0" for i in range(41)),
             "*ELEMENT,TYPE=B32R,ELSET=ALL",
             *(f"{i+1},{2*i+1},{2*i+2},{2*i+3}" for i in range(20)),
             "*MATERIAL,NAME=MAT", "*ELASTIC", f"{E},{NU}",
             "*BEAM SECTION,ELSET=ALL,MATERIAL=MAT,SECTION=RECT",
             f"{WIDTH},{HEIGHT}", "0,1,0", "*BOUNDARY", "1,1,6",
             "*STEP", "*BUCKLE", "2,1.e-6", "*CLOAD", "41,1,-1.", "*END STEP", ""]
    return "\n".join(lines)


def _fields(path):
    result = parse_frd(path)
    if not result.success or not result.stresses:
        raise ValueError(f"Missing or invalid FRD fields in {path}: {result.validation_issues}")
    return result


def kirsch_check(path: Path, n: int) -> Check:
    # At the y-axis pole the tangent is parallel to x. Remote stress is 1 MPa.
    stress = _fields(path).stresses[_node(0, 2*n, n)][0]
    return Check(f"Kt ({n}x{n})", stress, kirsch_ratio(pi/2), KIRSCH_MESHES[n])


def cylinder_checks(path: Path) -> list[Check]:
    result = _fields(path)
    checks = []
    for i in (0, CYLINDER_NX, 2*CYLINDER_NX):
        node = _node(i, 0, CYLINDER_NX)
        radius = INNER + (OUTER-INNER)*i/(2*CYLINDER_NX)
        radial, hoop, displacement = lame(radius)
        # CAX8R uses x for radius, y for the axis and z for the hoop direction.
        sx, _, sz = result.stresses[node][:3]
        checks.extend([
            Check(f"sr({radius:g})", sx, radial, .005, PRESSURE if radial == 0 else None),
            Check(f"st({radius:g})", sz, hoop, .005),
            Check(f"ur({radius:g})", result.displacements[node][0], displacement, .001),
        ])
    return checks


def beam_checks(path: Path) -> list[Check]:
    result = _fields(path)
    tip, stress = cantilever()
    return [
        Check("tip Uy", result.displacements[_node(2*BEAM_NX, 2, BEAM_NX)][1], tip, .005),
        Check("root top Sxx", result.stresses[_node(0, 4, BEAM_NX)][0], stress, .01),
        Check("root bottom Sxx", result.stresses[1][0], -stress, .01),
    ]


def first_mode(path: Path, *, buckling: bool) -> Check:
    """Read only mode 1 of the requested DAT table, never participation factors."""
    title = "BUCKLINGFACTOROUTPUT" if buckling else "EIGENVALUEOUTPUT"
    lines = iter(path.read_text(encoding="ascii").splitlines())
    for line in lines:
        if "".join(line.split()) == title:
            break
    headers = []
    for line in lines:
        row = line.split()
        if not row or not row[0].isdigit():
            headers.append(line)
            continue
        if row[0] != "1":
            break
        if buckling and len(row) == 2 and "FACTOR" in "".join(headers):
            return Check("Pcr", float(row[1]), euler_load(), .01)  # unit load in N
        if len(row) == 5 and not buckling and "CYCLES/TIME" in "".join(headers):
            if float(row[4]) == 0 and float(row[1]) > 0:
                return Check("f11", float(row[3]), plate_frequency(), .01)
        break
    raise ValueError(f"Missing or invalid first mode in {path} ({title})")


BAR_LENGTH, SPEED, GAP = 200., 5000., .01
TRANSIT = BAR_LENGTH / sqrt(E / RHO)
IMPACT = GAP / SPEED


def impact_decks() -> tuple[str, str]:
    """A 1 mm² bar approaching a fixed, frictionless x=0 plane from +x."""
    def ids(*numbers):
        return "".join(f"{n:10d}" for n in numbers)

    def reals(*numbers):
        return "".join(f"{v:20g}" for v in numbers)

    count = 200
    units = f"{'Mg':>20}{'mm':>20}{'s':>20}"
    rows = ["#RADIOSS STARTER", "/BEGIN", "bar", ids(2024), units, units,
            "/MAT/LAW1/1", "Elastic", reals(RHO), reals(E, 0),
            "/PROP/SOLID/1", "Reduced integration", ids(1, 4, 0, 0, 0, 0, 1000, 1) + reals(0),
            reals(1.1, .05, .1, 0, 0), reals(0, 0, 0, 0, 0),
            "/PART/1", "Bar", ids(1, 1, 0), "/NODE"]
    for i in range(count + 1):
        for j, (y, z) in enumerate(((0, 0), (1, 0), (1, 1), (0, 1)), 1):
            rows.append(ids(4*i + j) + reals(GAP + BAR_LENGTH*i/count, y, z))
    rows.append("/BRICK/1")
    rows.extend(ids(i+1, *range(4*i+1, 4*i+9)) for i in range(count))
    rows.extend(["/GRNOD/NODE/1", "All nodes"])
    rows.extend(ids(*range(i, i+4)) for i in range(1, 4*(count+1), 4))
    rows.extend(["/INIVEL/TRA/1", "Approach", reals(-SPEED, 0, 0) + ids(1, 0),
                 "/RWALL/PLANE/1", "Wall", ids(0, 0, 1, 0), reals(0, 0, 0, 0) + ids(0),
                 reals(0, 0, 0), reals(1, 0, 0),
                 "/TH/RWALL/1", "Reaction", "FNX", ids(1), "/END", ""])
    engine = ["/RUN/bar/1", f"{IMPACT + 2.5*TRANSIT:g}", "/PRINT/-100",
              "/TFILE/4", "1e-8", "/TH/TITLE", "/END", ""]
    return "\n".join(rows), "\n".join(engine)


def _impact_history(path: Path) -> np.ndarray:
    """Only the bar's /TFILE/4 layout. Native RWALL FNX is cumulative impulse."""
    data = path.read_bytes()
    records = []
    offset = 0
    while offset < len(data):
        size, = struct.unpack_from(">I", data, offset)
        end = offset + 4 + size
        if struct.unpack_from(">I", data, end) != (size,):
            raise ValueError("Damaged T01 record")
        records.append(data[offset+4:end])
        offset = end + 4
    # Verify the global variable order, group 1 (RWALL=102), wall 1 and FNX=1.
    if (len(records) < 16 or (len(records)-13) % 3
            or struct.unpack(">23i", records[3]) != tuple(range(1, 24))
            or struct.unpack_from(">5i", records[10]) != (1, 102, 0, 1, 1)
            or struct.unpack_from(">i", records[11]) != (1,)
            or struct.unpack(">i", records[12]) != (1,)):
        raise ValueError("Unexpected global or /TH/RWALL channels in T01")
    samples = []
    for i in range(13, len(records), 3):
        clock, globals_record, wall = records[i:i+3]
        samples.append((struct.unpack(">f", clock)[0], *struct.unpack(">23f", globals_record),
                        struct.unpack(">f", wall)[0]))
    return np.array(samples)


def impact_checks(path: Path) -> list[Check]:
    history = _impact_history(path)
    time, internal, kinetic, px = history.T[:4]
    mass, work, contact, hourglass, added, wall = history.T[[6, 9, 11, 12, 17, 24]]
    if (not np.isfinite(history).all() or time[0] != 0 or time[-1] < IMPACT + 2.4*TRANSIT
            or np.any(np.diff(time) <= 0) or np.any(np.diff(time) > TRANSIT/100)
            or np.any(added != 0) or np.any(wall[time < IMPACT/2] != 0)):
        raise ValueError("Invalid initial state, mass scaling or incomplete impact history")
    m = RHO * BAR_LENGTH  # area = 1 mm²
    energy, momentum = .5*m*SPEED**2, m*SPEED
    total = kinetic + internal
    worst = np.argmax(abs(total-energy))
    impulse = wall[0] - wall[-1]  # reaction on bar, opposite to wall
    return [
        Check("mass deviation", max(abs(mass-m)), 0., 1e-6, m),
        Check("initial Px", px[0], -momentum, 1e-6),
        Check("initial KE", kinetic[0], energy, 1e-6),
        Check("worst KE+IE", total[worst], energy, .01),
        Check("peak IE", max(internal), energy, .05),
        Check("time of peak IE", time[np.argmax(internal)], IMPACT+TRANSIT, .05),
        Check("hourglass share", max(abs(hourglass))/energy, 0., .005, 1.),
        Check("contact share", max(abs(contact))/energy, 0., .005, 1.),
        Check("external work share", max(abs(work))/energy, 0., .005, 1.),
        Check("rebound Px", px[-1], momentum, .03),
        Check("bar impulse", impulse, 2*momentum, .02),
        Check("impulse residual", impulse - (px[-1]-px[0]), 0., 1e-4, 2*momentum),
    ]
