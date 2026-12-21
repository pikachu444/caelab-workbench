# WB-11 · Real-solver accuracy benchmarks

All six problems passed locally on 2026-12-21. The tests generate every node,
element and load in a temporary directory. They compare native results with
analytical solutions for these particular models. They do not qualify a material,
an arbitrary mesh or a production design.

## Measured results

The table uses N, mm, MPa, Mg and seconds. **CCX** denotes CalculiX under WSL
and **OC** denotes the Windows double-precision OpenCourant Starter and Engine.
Errors are `100 × abs(actual − reference) / abs(reference)`. For a zero target,
the formula or a footnote gives the physical scale. All tolerances are inclusive
regression limits chosen for these discretizations. The sources below supply the
analytical solutions.

| Case ID | Problem | Literature Source | Governing Formula | Analytical Reference Value | Actual Solver Value | Relative Error | Tolerance | Solver/Version | Mesh Size | Pass/Fail |
|---|---|---|---|---:|---:|---:|---:|---|---|---|
| A1 | Kirsch hole, coarse | TG §32 | Kt = σxx(0,a)/σ∞ | 3 | 2.77177 | 7.607667% | 10% | CCX 2.21 | 8×8 CPE8R | Pass |
| A2 | Kirsch hole, medium | TG §32 | Kt = σxx(0,a)/σ∞ | 3 | 2.92285 | 2.571667% | 3% | CCX 2.21 | 16×16 CPE8R | Pass |
| A3 | Kirsch hole, fine | TG §32 | Kt = σxx(0,a)/σ∞ | 3 | 2.97907 | 0.697667% | 1% | CCX 2.21 | 32×32 CPE8R | Pass |
| B1 | Lamé σr(10), MPa | TG §26 | A − B/r² | −30 | −29.9443 | 0.185667% | 0.5% | CCX 2.21 | 20×1 CAX8R | Pass |
| B2 | Lamé σθ(10), MPa | TG §26 | A + B/r² | 50 | 49.9435 | 0.113000% | 0.5% | CCX 2.21 | 20×1 CAX8R | Pass |
| B3 | Lamé ur(10), mm | TG §29 | (1+ν)[(1−2ν)Ar+B/r]/E | 0.00286 | 0.00285985 | 0.005245% | 0.1% | CCX 2.21 | 20×1 CAX8R | Pass |
| B4 | Lamé σr(15), MPa | TG §26 | A − B/r² | −70/9 | −7.76396 | 0.177657% | 0.5% | CCX 2.21 | 20×1 CAX8R | Pass |
| B5 | Lamé σθ(15), MPa | TG §26 | A + B/r² | 250/9 | 27.7632 | 0.052480% | 0.5% | CCX 2.21 | 20×1 CAX8R | Pass |
| B6 | Lamé ur(15), mm | TG §29 | (1+ν)[(1−2ν)Ar+B/r]/E | 0.00212333333333 | 0.00212323 | 0.004867% | 0.1% | CCX 2.21 | 20×1 CAX8R | Pass |
| B7 | Lamé σr(20), MPa | TG §26 | A − B/r², scaled by p | 0 | 0.00528433 | 0.017614% | 0.5% | CCX 2.21 | 20×1 CAX8R | Pass |
| B8 | Lamé σθ(20), MPa | TG §26 | A + B/r² | 20 | 19.9939 | 0.030500% | 0.5% | CCX 2.21 | 20×1 CAX8R | Pass |
| B9 | Lamé ur(20), mm | TG §29 | (1+ν)[(1−2ν)Ar+B/r]/E | 0.00182 | 0.00181991 | 0.004945% | 0.1% | CCX 2.21 | 20×1 CAX8R | Pass |
| C1 | Cantilever tip Uy, mm | Roylance | −FL³/(3EI) | −0.36 | −0.36024 | 0.066667% | 0.5% | CCX 2.21 | 60×2 CPS8R | Pass |
| C2 | Root top σxx, MPa | Roylance | FLh/(2I) | 12 | 12.01 | 0.083333% | 1% | CCX 2.21 | 60×2 CPS8R | Pass |
| C3 | Root bottom σxx, MPa | Roylance | −FLh/(2I) | −12 | −12.01 | 0.083333% | 1% | CCX 2.21 | 60×2 CPS8R | Pass |
| D | Simply supported plate f₁₁, Hz | Leissa §4.1 | (π/2)√[D/(ρh)]·(a⁻²+b⁻²) | 330.1004115247545 | 328.4945 | 0.486492% | 1% | CCX 2.21 | 12×9 S8R | Pass |
| E | Euler column Pcr, N | MIT 1.050 | π²EI/(KL)² | 6853.891945200942 | 6882.583 | 0.418610% | 1% | CCX 2.21 | 20 B32R | Pass |
| F1 | Maximum mass deviation, Mg | DEP §3.1 | max abs(M−m), scaled by m | 0 | 1.869775573757335e−14 | 0.000001169% | 0.0001% | OC 20261011 | 200 BRICK | Pass |
| F2 | Incoming Px, N·s | DEP §3.1 | −mv | −0.008 | −0.00800000037997961 | 0.000004750% | 0.0001% | OC 20261011 | 200 BRICK | Pass |
| F3 | Initial KE, N·mm | DEP §3.1 | E₀ = mv²/2 | 20 | 20 | 0% | 0.0001% | OC 20261011 | 200 BRICK | Pass |
| F4 | KE + IE at worst deviation, N·mm | DEP §3.1 | KE(t)+IE(t) = E₀ | 20 | 19.94823729991913 | 0.258813500% | 1% | OC 20261011 | 200 BRICK | Pass |
| F5 | Peak IE, N·mm | DEP §3.1 | max IE = E₀ | 20 | 19.95009994506836 | 0.249500275% | 5% | OC 20261011 | 200 BRICK | Pass |
| F6 | Time of peak IE, µs | DEP §3.1 | g/v + L/c | 42 | 41.90942127024755 | 0.215663642% | 5% | OC 20261011 | 200 BRICK | Pass |
| F7 | Hourglass share | Energy audit | max abs(HG)/E₀ | 0 | 0.0004692220129072666 | 0.046922201% | 0.5% | OC 20261011 | 200 BRICK | Pass |
| F8 | Contact share | Energy audit | max abs(CE)/E₀ | 0 | 0 | 0% | 0.5% | OC 20261011 | 200 BRICK | Pass |
| F9 | External work share | Energy audit | max abs(W)/E₀ | 0 | 0.002500000037252903 | 0.250000004% | 0.5% | OC 20261011 | 200 BRICK | Pass |
| F10 | Rebound Px, N·s | DEP §3.1 | +mv | 0.008 | 0.00788113847374916 | 1.485769078% | 3% | OC 20261011 | 200 BRICK | Pass |
| F11 | Impulse on bar, N·s | DEP §3.1 | J = 2mv | 0.016 | 0.015881137922406197 | 0.742887985% | 2% | OC 20261011 | 200 BRICK | Pass |
| F12 | Signed residual, N·s | DEP §3.1, RWALL | J − ΔPx, scaled by 2mv | 0 | −9.313225746154785e−10 | 0.000005821% | 0.01% | OC 20261011 | 200 BRICK | Pass |

## Models and extraction

The material has E = 200,000 MPa, ρ = 8×10⁻⁹ Mg/mm³ and ν = 0.3 except where
specified. Static cases use the Workbench FRD reader with `OUTPUT=2D`. The
stresses are extrapolated nodal components. They are sampled at defined points,
so a peak elsewhere in the mesh cannot satisfy a check.

- **A.** Quarter of a square plate in plane strain, hole radius a = 1 mm,
  half-width 50a. Symmetry on both axes, free bore and top, 1 MPa tension on
  the right edge. At the bore, σθθ/σ∞ = 1 − 2 cos(2θ), hence 3 at θ = π/2.
  The infinite-domain target leaves a small finite-boundary bias. The radial
  grid is geometrically graded. Each refinement must reduce the absolute error
  as well as meet its own limit. The fine-grid limit includes boundary and
  stress-extrapolation errors.
- **B.** Axisymmetric annulus with inner and outer radii a = 10 and b = 20 mm,
  pressure p = 30 MPa inside and zero outside. Axial motion is restrained on
  both end planes of the 1 mm slice to impose plane strain. A = pa²/(b²−a²)
  and B = Ab². The radial, axial and hoop directions correspond to x, y and z.
  Check Sxx, Szz and Ux at all three radii. The free-surface radial stress is
  normalized by 30 MPa. Displacements have a tighter limit than recovered stresses.
- **C.** Plane stress, L = 300 mm, width 15 mm, height h = 10 mm, I = 1250 mm⁴.
  The left edge is clamped. A 10 N downward load acts at the tip midpoint.
  Setting ν = 0 suppresses Poisson restraint at the clamp. The slenderness
  L/h = 30 keeps shear compliance small relative to the Euler–Bernoulli solution.
  Compare both signed outer-fiber stresses at x = 0.
- **D.** Thin plate a × b × h = 200 × 150 × 2 mm, D = Eh³/[12(1−ν²)].
  Set transverse displacement to zero along all four edges, leave rotations
  free and constrain three in-plane rigid motions. Read mode 1 from the
  `*FREQUENCY` DAT table in cycles/s. The limit allows for finite thickness
  and shell discretization relative to Kirchhoff–Navier theory.
- **E.** Fixed-free column, K = 2, same dimensions and weak-axis I as C.
  Multiply the first `*BUCKLE` DAT factor by the applied 1 N axial compression.
  The 1% limit covers the difference between the discretized beam and the
  ideal slender-column solution.
- **F.** A 200 × 1 × 1 mm bar with ν = 0 moves at −5000 mm/s toward a stationary
  frictionless plane across a 0.01 mm gap. The mass m = 1.6×10⁻⁶ Mg and wave
  speed c = √(E/ρ) = 5×10⁶ mm/s give contact at 2 µs and ideal release at 82 µs.
  The pulse compresses the bar before the reflected wave produces rebound.
  The 5% limits allow for a dispersed wavefront. The signed balance is much
  tighter because it compares two independently recorded quantities.

### Impact energy audit

The 597 native T01 samples extend to 101.97061783401296 µs. The reader checks
the global field IDs and the wall group, entity, variable and record widths
before using the single-precision values. It rejects mass scaling, non-finite
data, non-increasing time, coarse sampling and histories ending before rebound.
The raw `/TH/RWALL` FNX channel is cumulative impulse **on the wall**.
Its change was −0.015881137922406197 N·s. Reversing its sign gives the bar
impulse, compared with the independent global ΔPx = 0.01588113885372877 N·s.
No force integration or CSV header matching is needed.

The worst energy deviation occurred at the last sample, where KE was
19.49374771118164 N·mm and IE was 0.4544895887374878 N·mm. The three shares
F7–F9 use the initial energy as their denominator and report the absolute
fraction as a percentage. They are separate diagnostics and are never added
back to hide drift. The kinematic wall gave zero global contact energy and
−0.05000000074505806 N·mm of external work. Peak internal energy and the signed
rebound prevent a free-flight history from passing the balance checks alone.

## Reproduce

From the repository root with development dependencies installed, run

```shell
python -m pytest -q -m "not real_solver" tests/test_wb11_accuracy_benchmarks.py
python -m pytest -q -s -ra -m real_solver tests/test_wb11_accuracy_benchmarks.py
```

The tests use `CAELAB_CCX` or `ccx` on PATH, then the default WSL distribution
on Windows. The measured executable was `/usr/bin/ccx` 2.21. Set
`CAELAB_OPENCOURANT` to the installation root containing `exec/` or to the
Starter executable. The Windows test also finds the pinned archive unpacked in
`.tools/opencourant-20261011/win64/OpenCourant` beside the checkout. Both
Windows binaries matched the archive whose SHA-256 is pinned in the
[installer manifest](../../caelab/solvers/installer/manifest.json).
The existing [product workflow](../../.github/workflows/product-tests.yml)
runs each solver's tests on Linux. These table values are local measurements.

See the [generators and checks](../../caelab/verification/accuracy_benchmarks.py)
and [pytest entry points](../../tests/test_wb11_accuracy_benchmarks.py).

## Sources

- **TG** — S. Timoshenko and J. N. Goodier, *Theory of Elasticity*, 2nd ed.,
  McGraw-Hill, 1951. Chapter 4, §32, “The Effect of Circular Holes on Stress
  Distributions in Plates”, p. 78 ff., gives the Kirsch solution. See §26,
  pp. 58–61, for the pressurized cylinder and §29, pp. 66–69, for displacements.
- **Roylance** — D. Roylance, MIT, [Beam Displacements](https://ocw.mit.edu/courses/3-91-mechanical-behavior-of-plastics-spring-2007/db3dd94238ceb7a9796bf5c7773afa0e_14_bdisp.pdf)
  and [Stresses in Beams](https://ocw.mit.edu/courses/3-11-mechanics-of-materials-fall-1999/96d839b02e4a6c63cf8031800e89cccd_MIT3_11F99_bstress.pdf).
- **Leissa** — A. W. Leissa, [*Vibration of Plates*, NASA SP-160 (1969), §4.1](https://ntrs.nasa.gov/api/citations/19700009156/downloads/19700009156.pdf#page=51).
- **MIT 1.050** — [Engineering Mechanics I, lecture 34, Euler buckling and effective length](https://ocw.mit.edu/courses/1-050-engineering-mechanics-i-fall-2007/ec501d2b0af7374520084ee3f20a79bb_lec34.pdf).
- **DEP** — D. Doyen, A. Ern and S. Piperno, [“Time-Integration Schemes for the Finite Element Dynamic Signorini Problem”, §3.1](https://cermics.enpc.fr/~ern/PDFs/11_DEP_SISC.pdf#page=6), *SIAM Journal on Scientific Computing* 33 (2011), pp. 228–229 for the elastic impact.
- **Native output** — [CalculiX 2.21 manual](https://www.dhondt.de/ccx_2.21.pdf)
  (`*NODE FILE`, `*EL FILE`, `*FREQUENCY`, `*BUCKLE`), Altair [rigid wall](https://help.altair.com/2024/hwsolvers/rad/topics/solvers/rad/rwall_starter_r.htm)
  and [RWALL history, comment 2](https://help.altair.com/hwsolvers/rad/topics/solvers/rad/th_rwall_starter_r.htm).
  The hourglass, contact and work limits are local energy audit criteria for
  the conservative DEP solution.
