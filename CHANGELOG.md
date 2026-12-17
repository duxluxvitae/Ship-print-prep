# Ship Print Prep - changelog

## 0.12.1 (17 Dec 2026)
- Export and step 11 panel tidy-ups. No change to how models are built.

## 0.12.0 (17 Dec 2026) - changes since 0.11.21

### Landing gear and doors
- Gear up: gear legs are stowed per leg with the best clip/frame. A clip that also moves big parts of the ship (wings, hull legs) is not used as a stow pose.
- Gear pieces that the stow animation does not move are left out, so no loose pistons hang below the hull.
- Stowed gear that ends up shut in behind closed gear doors is left out of the print. The doors stay.
- Gear doors that a gear clip moves go with the stow pose only when the pose closes them. If the pose swings a door down (open), the door stays as imported (fixes open belly bays on the Gladius and Eclipse).
- Gear-bay door parts (names with door/hatch/cover/flap) are never sorted into "Bay interiors".

### Per-ship settings (step 4, saved in the .blend)
- Leave out (names): parts to leave out (for example the Talon winglets and the F7A Mk2 pilot seat).
- Gear to leave out (names): extra gear parts to leave out.
- Always keep (names): parts always kept, even if they look like interior (for example the Valkyrie doors, step plates and Ramp_outer).
- Part moves (part_transforms, no panel field yet; set it from Python): hand-placed world matrices for named parts (for example the Gladiator wing feet, the Ion/Inferno centre hatches and the Arrow gear doors). Step 4 reports how many parts were moved.

### Decals, damage, overlays
- Decal faces are found from the game material data (MeshDecal/DECAL). Damage-internal and glow materials are never kept. Decal-tagged hull faces are kept only where nothing lies within 3 mm under them (fixes the F7A Mk2 hull losing its skin).
- Built-in damage faces are removed in step 5.

### Step 7 (original geometry)
- Loose pieces: specks under 1 mm are dropped, small game pieces up to 0.3 mm away are snapped onto the hull, fill-only and invisible pieces are dropped, and bigger floating pieces are reported.
- Auto-tune:
  - It has a time limit (default 20 min) and keeps the safest values found so far when it is hit.
  - When seal and resolution are still moving after 3 rounds, it keeps the finer resolution and the wider seal of the last two rounds. This fixes the Gladius ending at a coarse res 300.
  - The resolution search compares against a reference core of up to 1000 (1500 before), which is much faster on big ships.
  - Long ships (over 75 m) keep a core of at most 250 mm at ship scale (for example at least res 700 on the Polaris), so panel edges stay sharp.
- "Fill joints and narrow gaps (mm)" option: off by default, per-ship opt-in.
- The progress line now names each step of the last stage (joining the parts, merging sliver edges, joining loose pieces, removing sealed-in parts, moving touching corners apart, finding thin spots, thickening thin spots round 1-3) and gives an honest time left when a stage runs slow. Before, it said "about 0:03 left" for half an hour on big ships; the slow part turned out to be the thin-spot thickening, not the join.

### Memory
- Before step 7 the add-on shows a typical and a "can reach" memory figure, and warns when that is more than is free. Both were refitted on the December test runs: typical = 3 GB + 9 GB per million source triangles up to 2 million, plus 4 GB per million above that; "can reach" = typical + 8 GB.

### Slicer check (step 11)
- Supports-only layers no longer count as unprinted.
- "Check My Bambu Slice" reads your own .gcode.3mf and marks unprinted (pink) and mid-air starts (red).

### Maker's mark (Bambu projects)
- "Export Bambu Project" now adds a small hidden maker's mark on a flat face of the ship's own underside: two side-by-side squares (6 mm each by default, shrinking to fit) where the bottom lines run at 45 and 135 degrees, so it shows as a tiny herringbone patch in the sheen.
- The mark is flush and prints in the same filament. It is only a slicer setting on two modifier volumes, so the ship's mesh is unchanged.
- It is never placed on top: if the ship is printed upside down, or the underside has no flat face big enough, the mark is left out and the export says so.
- Plain STL exports have no mark.

## Tested ships
Tested on 21 ships during December 2026. The final checks of this release were on the Polaris, Guardian, Razor and Sabre: 0 bad edges, no crashes, and the same mesh as the previous build on the Guardian, Razor and Sabre.

## Known issues and parked ships
- Starlifter C2, M2 and A2 (parked): the game's item records for the main, aux and VTOL thrusters point at the Freelancer thruster models, so StarBreaker exports Freelancer engines that stick out too far. The real models are in Data.p4k under Objects\Spaceships\Thrusters\CRUS\CRUS_Starlifter_Thrusters (Main_Large, Main_Medium, Main_Small, VTOL_L, VTOL_R, VTOL_Side), but they can't be converted for Blender yet. Fixing this will need a per-ship model swap. The C2's rear ramp bay also still needs a look.
- Hull A (parked): the imported gear and cargo animations are broken, so the cargo mode can't be posed correctly yet.
- Talon: a 1.1 mm wedge on the left lower leg panel is reported as borderline floating (0.05 mm). It isn't loose: the add-on moved it onto the panel, and 2 of its corners sit 0.2 mm inside, so the slicer prints it as part of the panel. The floating check measures only corners and misses pieces that cross into the hull. This is a false alarm. Kept as is (17 Dec 2026); a possible later change is raising the speck limit from 1.0 to 1.5 mm so slivers like this are deleted. The Talon's gear clips also move the whole ship (wings and hull legs), so its gear stow is parked with the Hull A.
- Polaris and other very long ships: at a 200 mm print length, about 42% of the surface is thinner than one 0.42 mm line, even with the new resolution floor. Print these longer (the add-on suggests about 620 mm for the Polaris) or accept the thin details.
- The "visible unprinted" figure from the slicer check varies by about ±0.2% between runs on the same model. Small changes in it are noise.
