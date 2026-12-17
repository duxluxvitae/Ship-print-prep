# Ship Print Prep

Current version: **0.12.1** (17 December 2026). See [CHANGELOG.md](CHANGELOG.md) for what's new.

**New to the add-on? Start with the [step-by-step guide](GUIDE.md).**

A Blender add-on that turns Star Citizen ships exported with **StarBreaker** into clean, watertight (manifold) models ready for 3D printing, with a Bambu Studio workflow for multi-colour (AMS) prints.

![What the add-on keeps from a raw import](images/pipeline_titan.jpg)

## What it does

The add-on adds a **Ship Prep** tab to the 3D Viewport sidebar with numbered steps. Your original import is never touched: everything works on a copy, and nothing is deleted. Removed objects and faces go into "Removed - ..." collections so you can inspect them and drag anything back.

1. **Working copy + metadata.** Copies the ship and reads StarBreaker's metadata. It can also stow the landing gear using the animations StarBreaker exported.
2. **Clear empties** (transforms are kept).
3. **Remove hidden objects.**
4. **Sort objects** into landing gear, internals, components, damage and optional parts.
5. **Clean geometry.** Removes decal sheets, overlay sheets and the built-in damage faces.
6. **Finalize modifiers.**
7. **Make manifold.** Builds one detailed watertight solid. "Original geometry" keeps the ship's own faces over a hidden core; "Remesh" rebuilds the surface from voxels. **Auto Settings** picks seal, resolution and reduce values for you.
8. **Build printable model** for FDM or resin, solid or hollow, then export an STL at print scale in mm.
9. **Check wall thickness** with a heatmap of thin areas.
10. **Colour model.** Groups the ship's materials into a few filament colours by the colours the game really shows, and exports a coloured OBJ or a Bambu project (.3mf) for the AMS.
11. **Slicer check.** Slices the model with Bambu Studio and marks the parts that won't print (missing skin, details too thin, islands starting in mid-air), so you can fix them in Blender. **Export Bambu Project** writes a ready-to-slice .3mf, with a small hidden maker's mark on a flat face of the ship's underside: a flush herringbone patch in the same filament.

![Colours compared to the game](images/colours_vs_game_A1.jpg)

![Slicer check on the Avenger Titan](images/slicer_check_titan.jpg)

## Requirements

- **Blender 4.2 or newer** (tested on Blender 5.1)
- A ship exported from Star Citizen with **StarBreaker** and imported into Blender
- Optional: **Bambu Studio** (for the slicer check and the .3mf export). The add-on finds it in the usual install folders, or you can set the path in the add-on.
- Optional: the free **manifold3d** library for "Fuse into one solid" in step 7. The add-on has an **Install Manifold Library** button that downloads it (about 1 MB) into Blender's own scripts folder.

## Install

1. Download `ship_print_prep.py` from the [latest release](../../releases/latest), or [download it straight from here](https://github.com/duxluxvitae/ship-print-prep/raw/main/ship_print_prep.py).
2. In Blender, open **Edit > Preferences > Add-ons**.
3. Click the **v** menu at the top right and choose **Install from Disk...** (in Blender 4.1 and older it's the **Install...** button).
4. Pick `ship_print_prep.py` and make sure **Ship Print Prep** is ticked.
5. In the 3D Viewport press **N** and open the **Ship Prep** tab.

To update, install the new file the same way. It replaces the old one.

## Quick start

1. Open the `scene.blend` that StarBreaker exported for your ship (open it in place, so the add-on can find the animations and material data next to it).
2. In the **Ship Prep** tab (Simple mode), set **Source** to the ship's collection.
3. Set the **Print length** and click **Make Printable Model**. It runs steps 1 to 6 and then step 7 with auto-tune.
4. Export the STL, or switch to **Advanced** for colours (step 10), the slicer check and the Bambu project export (step 11).

The [step-by-step guide](GUIDE.md) explains every step and setting, and what to do when something goes wrong.

## Tips

- Built-in damage faces are removed by default. "Fill joints and narrow gaps" is off by default because it can bury fine detail; turn it on if your slicer shows seams between parts.
- Large ships use a lot of memory in step 7. Save your file before running it. The add-on shows a memory estimate before it starts.

## Known issues

The Starlifter C2, M2 and A2 and the Hull A are parked for now, and very long ships such as the Polaris should be printed longer than 200 mm. See [CHANGELOG.md](CHANGELOG.md) for details.

## Licence

GPL-3.0, like Blender itself. See [LICENSE](LICENSE).

Star Citizen and its ships are trademarks of Cloud Imperium Games. This add-on is a fan-made tool and isn't affiliated with or endorsed by Cloud Imperium Games. It doesn't include any game assets: you need to export ships yourself.

**For personal, non-commercial use.** The ship designs belong to Cloud Imperium Games. Print ships for yourself, but don't share or sell the extracted models or the printable files made from them, and don't sell prints. Sharing photos of your prints is fine under CIG's [fan kit](https://robertsspaceindustries.com/fankit) rules.
