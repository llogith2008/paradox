---
name: engineering-reference
description: Quick reference guides for Power Electronics, Mechanical Processes, Thermodynamics/Fluid Mechanics, Linux/Python, and Electric Vehicles.
---
# Engineering & Developer Reference Guides

## 1. Power Electronics
| Parameter | SCR (Thyristor) | MOSFET | IGBT | TRIAC |
| :--- | :--- | :--- | :--- | :--- |
| Control Type | Current-controlled (Latching) | Voltage-controlled (Gate) | Voltage-controlled (Gate) | Bidirectional Current-controlled |
| Switching Speed | Slow (10–50 kHz max) | Very Fast (100 kHz – 1 MHz+) | Medium (20–100 kHz) | Low (50–400 Hz) |
| Power / Voltage | Very High (kV, kA) | Low–Medium Voltage, High Current | High Voltage & Current | Medium AC Mains |
| Turn-off Method | Commutation required | Remove Gate Voltage | Remove Gate Voltage | Natural AC Zero-Crossing |

- **Commutation:** Natural (Class F: AC polarity reversal) vs. Forced (Classes A–E: LC resonant or auxiliary SCR).
- **Protection:** RC Snubber (limits `dv/dt`), Series Inductor (limits `di/dt`), Gate Driver (isolated high-current pulses).

## 2. Mechanical & Manufacturing Processes
- **Gear Hobbing (Hob):** Mass production of spur and helical gears via continuous generating motion.
- **Broaching (Progressive broach):** High-precision internal keyways, splines, and complex profiles in a single pass.
- **Milling (Rotating multi-point cutter):** Flat surfaces, slots, pockets, 3D contours (Up vs. Down milling).
- **Shaper / Planer (Single-point tool):** Shaper = reciprocating tool (small jobs); Planer = reciprocating table (large castings).
- **Grinding (Abrasive wheel):** Ultra-fine surface finish and tight tolerances on hardened parts.
- **Casting Essentials:** Pattern allowances (shrinkage, draft, machining, distortion), Gating system (pouring basin, sprue, runner, ingate), and Riser (molten metal reservoir for liquid-to-solid shrinkage).

## 3. Thermodynamics & Fluid Mechanics
- **Steady Flow Energy Equation (SFEE):** `h1 + (V1^2 / 2) + g*z1 + q = h2 + (V2^2 / 2) + g*z2 + w`
  - Nozzle/Diffuser: `w = 0, q = 0` | Turbine/Compressor: `q ≈ 0` (adiabatic), `ΔKE ≈ 0, ΔPE ≈ 0` | Throttle: `h1 = h2` (isenthalpic).
- **Bernoulli's Equation (Incompressible, Inviscid, Steady):** `(P / ρg) + (V^2 / 2g) + z = Constant`
- **Continuity Equation:** `A1 * V1 = A2 * V2`
- **Reynolds Number (`Re`):** `(ρ * V * D) / μ` — Laminar if `Re < 2000`, Turbulent if `Re > 4000`.

## 4. Linux & Python Developer Cheatsheet
- `sudo apt update && sudo apt upgrade` — Update & upgrade packages (Debian/Ubuntu).
- `ls -la` — List all files including hidden with permissions/sizes.
- `grep -rn "text" /path` — Recursive string search across files.
- `chmod +x script.sh` — Make a shell script executable.
- `ps aux | grep python` — Find running Python processes.
- **Python & LLM APIs:** Use `.env` / environment variables for API keys, `.venv` isolation, and JSON schemas / Pydantic for structured LLM outputs.

## 5. Electric Vehicle & Automobile Reference
- **Battery Capacity (kWh):** Total energy storage; directly governs real-world riding range.
- **Peak vs. Continuous Power (kW):** Peak = quick acceleration; Continuous = sustained top speed & hill climbing.
- **Regenerative Braking:** Recovers kinetic energy during deceleration; multi-level regen improves city range.
- **Onboard vs. Standard Charger:** Onboard chargers plug directly into standard wall sockets without an external brick.
- **Selection:** City commute -> lightweight chassis, low-end torque, multi-mode regen; Highway touring -> `>= 7–10 kWh`, fast charging, ABS, traction control.
