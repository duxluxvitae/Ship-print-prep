# Ship Print Prep: step-by-step guide (v0.12.1)

This guide walks you from a Star Citizen ship exported with StarBreaker to a file you can slice and print. It assumes you know the basics of Blender: moving the view, selecting objects, and finding things in the Outliner. You don't need to know anything about meshes, modifiers or manifolds.

> **Personal use only.** This add-on isn't affiliated with or endorsed by Cloud Imperium Games, and the ship designs are theirs. Print ships for yourself, but don't share or sell the extracted models or the printable files made from them, and don't sell prints.

**Short version:** install the add-on, open the ship's `scene.blend`, pick the ship collection as **Source**, set the **Print length**, click **Make Printable Model**, wait, then export. Everything below explains each part of that and what to do when something goes wrong.

---

## Contents

1. [What you need](#1-what-you-need)
2. [Install the add-on](#2-install-the-add-on)
3. [Get your ship into Blender](#3-get-your-ship-into-blender)
4. [Simple mode: one button](#4-simple-mode-one-button)
5. [Advanced mode: every step](#5-advanced-mode-every-step)
6. [Colours and the Bambu project](#6-colours-and-the-bambu-project)
7. [Common problems](#7-common-problems)
8. [Known issues in 0.12](#8-known-issues-in-012)
9. [Reporting a problem](#9-reporting-a-problem)

---

## 1. What you need

- **Blender 4.2 or newer.**
- **A ship exported with StarBreaker.** The add-on reads the extra files StarBreaker writes next to the model (animations and material data), so a plain OBJ or FBX from elsewhere won't work as well.
- **Memory.** Small ships are fine on 16 GB of RAM. Big ships (Polaris, Terrapin, Guardian) reached 24 GB in testing. See [Memory and time](#memory-and-time).
- **Optional: Bambu Studio**, for the slicer check and the `.3mf` export. The add-on finds it in the normal install folders.
- **Optional: the manifold3d library**, for "Fuse into one solid" in step 7 (on by default). The add-on installs it for you with one button (about 1 MB, needs internet).

## 2. Install the add-on

1. Download `ship_print_prep.py` from the [latest release](../../releases/latest). Don't unzip anything: it's a single `.py` file.
2. If you had an older version installed, open **Edit > Preferences > Add-ons**, find **Ship Print Prep** and untick it (or remove it) first.
3. In **Edit > Preferences > Add-ons**, click the **v** menu at the top right and choose **Install from Disk...** (Blender 4.1 and older: the **Install...** button).
4. Pick `ship_print_prep.py`, then make sure **Ship Print Prep** is ticked.
5. Close Preferences. In the 3D Viewport press **N** to open the sidebar and click the **Ship Prep** tab on its right edge.

**Install the manifold library (recommended).** In Advanced mode, step 7, with **Original geometry** and **Fuse into one solid** on, the panel shows a red "Fusing needs the manifold library" line and an **Install Manifold Library** button if it's missing. Click it once. It installs into Blender's own scripts folder, so you only do this once per Blender version.

## 3. Get your ship into Blender

1. Export the ship with StarBreaker as you normally would. StarBreaker writes a `scene.blend` for each ship (in its `Packages\ship\<ship name>\` folder), with a `Data` folder for the export alongside.
2. **Open that `scene.blend`** in Blender (File > Open). Opening it in place matters: the add-on finds the animations and the game material data by looking next to the open file. If you copy the `.blend` somewhere else, it can't find them.
3. **Save the file** before you start (Ctrl+S). Step 7 can use a lot of memory on big ships, and a saved file means a crash doesn't cost you anything. The add-on also saves for you before long steps (see below).
4. In the Outliner, find the collection that holds the ship. That's what you'll pick as **Source**.

**Your import is never changed.** The add-on copies the ship into a new collection called `SPP Work - <ship>` and works only on that copy. Parts it takes out aren't deleted either: they go into `Removed - ...` collections inside the working copy, where you can look at them and drag anything back.

## 4. Simple mode: one button

The panel opens in **Simple** mode. Use this the first time; you can switch to **Advanced** at any time and nothing is lost.

![Simple mode panel](images/guide_panel_simple.png)

1. **Source:** click the box and pick the ship's collection.
2. **Ship pose** (optional, most ships leave it empty): some ships have more than one mode, for example a cargo spine that extends or wings that fold. The magnifier button lists the ship's own animations to choose from, and the box button picks the cargo deploy animation for you. Empty means "as imported".
3. **Landing gear:**
   - **Up (retracted)**, the default: each gear leg is stowed using the animations StarBreaker exported.
   - **Down (landed)**: each leg is posed fully extended, so the ship stands on its gear.
   - **Leave out**: the landing gear is removed.

   With gear **Up**, **Leave out gear behind closed doors** (on by default) removes gear that ends up shut inside the hull behind closed gear doors. Nobody can see it, and leaving it out keeps the file smaller. The doors stay.
4. **Model:** pick which model to build.
   - **7. Detailed model** (default, recommended): keeps the game's own surface detail and adds a hidden solid core behind it. Best for FDM and resin.
   - **8. Printable model**: rebuilds the ship for your printer and nozzle, solid or hollow, optionally with the weapons as separate pieces. Softer detail, but you control walls directly.
5. **Print length (mm):** the longest side of the finished print. Under it the panel shows a **Recommended print length**, the size at which every part prints at its real shape. If you're below it, it tells you how many parts are too small, and a **Use Recommended Size** button sets it for you. Smaller is fine; it just means the tiniest antennas and barrels may print weakly or not at all.
6. With **7. Detailed model**:
   - Leave **Original geometry** selected. **Remesh** is a fallback that rebuilds the whole surface from small cubes and loses fine detail.
   - Leave **Auto-tune before building** on. It finds the right internal settings for this ship for you.
   - **Auto-tune time limit (min):** 20 by default. When the limit is hit it keeps the safest values it has found so far, so the result is still good.
7. With **8. Printable model**: pick **FDM** or **Resin**, your nozzle (or resin minimum wall), **Solid** or **Hollow**, and **One piece** or **Weapons separate**.
8. Click **Make Printable Model.** It runs steps 1 to 6 (seconds) and then step 7 or 8 (minutes; see below).
9. When it's done, read the **Last report** box at the bottom of the panel. Then export with **Export Step 7 STL (print scale, mm)** (or **Export STL** for step 8). The STL is already at your print length, in millimetres.

Simple mode also has step 10 (colours). For the slicer check and the Bambu project export, switch to **Advanced** after building: your settings and model stay as they are.

### Memory and time

Before step 7 starts, a dialog shows how much memory it will typically need, how much it can reach, and how much is free right now. If it says that's more than is free, close other programs (browsers especially) before you click OK.

The figures come from tests in December 2026: about 3 GB plus 9 GB per million triangles in the ship (up to 2 million), plus 4 GB per million above that. The "can reach" figure is 8 GB higher.

| Ship size | Example | Typical time (auto-tune on) | Peak memory seen |
|---|---|---|---|
| Small fighter | Gladius, Sabre, Reliant | 5 to 30 min | 6 to 12 GB |
| Medium | Freelancer, Star Runner, Vanguard | 15 to 40 min | 10 to 18 GB |
| Large / long | Terrapin, Guardian, Polaris | 30 to 60 min or more | up to 24 GB |

While it runs, **Blender stops responding.** That's normal: don't close it. Progress is shown in the status bar at the bottom of the window, and in more detail in **Window > Toggle System Console** (Windows). The last stage names each step it's on (joining the parts, merging sliver edges, thickening thin spots...) and gives a time left that is honest when a stage runs slow.

The dialog's **Save the file first** option (on by default) saves your `.blend` before the step starts, so an out-of-memory crash doesn't lose work.

## 5. Advanced mode: every step

Click **Advanced** at the top of the panel. Each numbered step has its own button, and a tick box next to it: **Run Ticked Steps** runs every ticked step in order. By default steps 1 to 6 are ticked, so **Run Ticked Steps** does all the cleanup at once and then you run step 7 or 8 yourself.

You can run a step on its own, look at the result, change a setting and run it again. Re-running step 1 starts a fresh working copy.

### Steps 1 to 3: Prepare

![Advanced mode, steps 1 to 6](images/guide_panel_advanced_1-6.png)

- **1. Working Copy + Metadata:** copies the ship into `SPP Work - <ship>` and reads StarBreaker's metadata. The **Ship pose** and **Landing gear** settings (see Simple mode above) apply here, so set them before running step 1.

  How gear **Up** works since 0.12.0: each leg gets the animation clip and frame that tuck it highest into the hull. A clip that also moves big parts of the ship (wings, hull legs) is never used as a stow pose. Gear pieces the animation doesn't move are left out, so no loose pistons hang under the belly. Gear doors go with the stow pose only when the pose closes them.
- **2. Clear Empties (Keep Transforms):** removes StarBreaker's helper empties without moving anything.
- **3. Remove Hidden:** removes objects that were hidden in the import (damaged states, alternate parts).

### Step 4: Sort objects

Sorts every object into the hull, weapons, landing gear, internals, components, damage or optional parts, and moves what won't be printed into `Removed - ...` collections.

- **Remove ladders**, **Remove bay interiors**, **Remove internal components:** on by default. Untick to keep them.
- **Per-ship rules.** Three boxes let you fix one ship by hand. Each takes a *regular expression* matched against object names (case doesn't matter). The simplest use is just part of a name, for example `Thruster_Retro`. Use `|` for "or": `Seat_Pilot|Winglet`.
  - **Leave out (names):** parts the export brings in wrong, which you want gone (for example the Gladius retro thrusters that stick out of the nose: `Gladius_Thruster_Retro`).
  - **Gear to leave out (names):** extra landing gear parts that no stow pose puts away. They go to `Removed - Landing gear`.
  - **Always keep (names):** parts that are always kept even if they look like interior (for example the Valkyrie's outer doors, which come from the interior folder).

  These are saved in your `.blend`, so they stay with that ship. Step 4 also applies hand-placed part positions if a ship has them, and reports how many parts it moved.
- **4. Sorting rules** (folded away): the default rules. You shouldn't need to touch these.

**Tip:** to find an object's exact name, click it in the viewport and read it in the Outliner. To bring a removed part back without rules, drag it from its `Removed - ...` collection into the `Keep` collection.

### Step 5: Geometry cleaning

Removes faces that would spoil the print: decal sheets (logos, numbers, stencils floating just above the hull), small overlay sheets, and the built-in damage faces the game hides inside some parts.

- **Use game material data** (on): reads StarBreaker's `.materials.json` files and lets the game decide what's a decal and what's real hull skin. **Export Data folder** is found automatically when you opened `scene.blend` in place; set it only if the add-on says it can't find it.
- **Remove built-in damage faces** (on): removes the damaged-state structure built into some parts (the Titan's tail fins carry 947 such faces).
- The other boxes are fallbacks used when no game data is found. Leave them at their defaults.

### Step 6: Modifiers

Applies StarBreaker's modifiers (such as its Weld) so the geometry is final.

### Step 7: Make Manifold (detailed)

![Advanced mode, steps 7 and 8](images/guide_panel_advanced_7-8.png)

This is the big step: it turns hundreds of separate game parts into one watertight model a slicer can trust. With **Original geometry** the surface you see is the game's own faces; a hidden solid core behind them fills the inside.

Settings worth knowing (the defaults are what we test with):

- **Fuse into one solid (exact colours)** (on): fuses everything into one solid with the manifold library. Every face keeps the colour of its own game material, which makes step 10 exact. Install the library if the panel asks.
- **Grow thin fins to (mm, printed)** (0.4): fins and trim thinner than this on the print are thickened evenly so the slicer doesn't drop them.
- **Fill joints and narrow gaps (mm, printed)** (0 = off): fills notches and seams narrower than this where parts meet. Off by default because it can bury fine detail. Turn it on (try 0.6) if the slicer shows ragged seams where parts meet, as on the Titan's tail fins.
- **Parts too small to print:** **Keep their size** (default) leaves tiny parts as they are; **Leave out** drops the tiniest ones instead of printing blobs.
- **Clear fill from open gaps**, **Drop hidden parts**, **Reduce faces** (all on): keep these on.
- **Core resolution** and **Seal gaps up to**: leave them to **Auto-tune**. Click **What do these do?** in the panel for a plain explanation.
- **Auto-tune ... before building** (on) and **Auto-tune time limit (min)** (20).

Click **7. Make Manifold (Detailed)**, confirm the memory dialog, and wait. At the end step 7 also cleans up loose pieces: specks under 1 mm are dropped, small game pieces up to 0.3 mm away are snapped onto the hull, and anything bigger that still floats is named in the report so you can check it.

Export with **Export Step 7 STL (print scale, mm)**.

### Step 8: Build Printable Model (optional)

Use this instead of step 7 if you want a model rebuilt for your printer: pick **FDM** (nozzle, line width, minimum wall lines) or **Resin** (minimum wall, pixel size), the **Print length**, **Solid** or **Hollow**, and **One piece** or **Weapons separate**. The line under Print length shows the scale (for example 1:120), the minimum wall and the detail size.

If the result looks like a thin skin with nothing inside, raise **Seal gaps up to (mm)** or click **Find Minimum Seal**, and build again.

Export with **Export STL (print scale, mm)**.

### Step 9: Check Wall Thickness

![Advanced mode, steps 9 to 11](images/guide_panel_advanced_9-11.png)

Paints a heatmap on the model: **red** is thinner than one printed line (won't print), **orange** is thinner than your minimum wall, **yellow** is thin but prints. The panel gives the percentage of each. **Back to Normal Colours** turns the heatmap off. It checks the selected object, or the step 8 models if nothing is selected.

## 6. Colours and the Bambu project

### Step 10: Colour Model

1. **Model:** which model to paint (step 8, step 7, or the selected object).
2. **Filaments:** how many colours you can print (4 for one AMS).
3. **Colours from: Game shaders (paint slots)** (default) groups materials by the colour the game really shows.
4. Click **Find Colour Groups.** You get a list of groups with their share of the ship's surface, and a filament number for each. Change the number to move a group to another filament, and click a filament swatch to change its colour.
5. Click **10. Colour Model**, then **Export Coloured OBJ** if you want an OBJ. For a Bambu printer, use the project export below instead.

### Step 11: Slicer check (Bambu Studio)

The slicer check slices your model in Bambu Studio in the background (no window opens) and shows you, on the model in Blender, what won't print.

1. **Bambu Studio:** leave empty unless the add-on can't find it; then point it at `bambu-studio.exe`.
2. **Printer / Process / Filament:** leave empty to use what's selected in Bambu Studio right now (shown as "now: ..." under each box), or type a preset name.
3. **Print position:** the model's rotation on the plate, using the same numbers as Bambu Studio's **Rotate (absolute)** in World coordinates. **Show Print Position** previews it. **Import from Bambu Project** copies the rotation from a project you already set up.
4. Select the model (or nothing, to check the print models) and click **11. Slicer Check (Bambu Studio).**
5. Click **Show Slicer View.** **Pink** = won't print, **red** = starts in mid-air (needs support). Press **Tab** to go into Edit Mode: those faces are selected, so you can see them up close.

**Check My Bambu Slice** does the same check on a slice you made yourself in Bambu Studio with your own settings: in Bambu Studio use **File > Export > Export plate sliced file** (`.gcode.3mf`), then pick that file. Set the print position above to the slice's Rotate (absolute) values first.

A small "unprinted" percentage is normal; it varies by about ±0.2% between runs on the same model, so don't chase tiny changes.

### Export Bambu Project (.3mf)

**Export Bambu Project (.3mf)** writes a ready-to-slice Bambu Studio project: turned to your print position, centred on the plate, with your presets, Arachne walls (if ticked), and narrow seams closed on every layer (**Close seams narrower than**, 0.4 mm by default) so door edges and panel lines print flush. Open it in Bambu Studio and slice.

**Maker's mark.** The project adds a small hidden mark on a flat face of the ship's underside: two 6 mm squares where the bottom lines run at 45 and 135 degrees, so it shows only as a tiny herringbone patch in the sheen. It's flush, prints in the same filament, and doesn't change the ship's mesh (it's a slicer setting on two invisible modifier volumes).

- It's never put on top. If the ship is printed upside down, or there's no flat face big enough underneath, it's left out and the export tells you.
- Plain STL and OBJ exports never have the mark.

## 7. Common problems

**I can't find the Ship Prep tab.** Press **N** in the 3D Viewport (with the mouse over it). The tab is on the right edge of the sidebar; with many add-ons the tabs can be scrolled. If it's not there, check the add-on is ticked in Preferences.

**"Pick the source collection first".** Set **Source** at the top of the panel to the ship's collection.

**The landing gear stayed down / bay doors are open.** Not every ship's export has animations that put the gear away cleanly (see [Known issues](#8-known-issues-in-012)). Options: set **Landing gear** to **Down** or **Leave out**, or name the stray parts in **Gear to leave out (names)** in step 4 and run again from step 1.

**A part sticks out or floats.** Find its name (click it, read the Outliner) and put it in **Leave out (names)** in step 4. If the step 7 report names floating pieces, look at them before printing.

**A part I want is missing.** Look in the `Removed - ...` collections inside `SPP Work - <ship>`. Drag it into `Keep`, or add its name to **Always keep (names)** so it stays the next time.

**Blender closed during step 7.** It almost certainly ran out of memory. Reopen your file (it was saved before the step), close other programs, and try again. If it still crashes: turn off **Fuse into one solid**, lower the **Auto-tune time limit**, or try a smaller **Print length** (fewer details need thickening).

**Step 7 is taking ages.** Normal for big ships: watch the system console to see it's still moving. Auto-tune stops searching after the time limit; the final build can take another 5 to 30 minutes on big ships.

**The model is a thin skin with nothing inside.** The heatmap (step 9) warns you about this. For step 7, leave **Auto-tune** on; for step 8, raise **Seal gaps up to** or click **Find Minimum Seal**.

**Lots of pink in the slicer check.** At small print sizes, fine detail is thinner than one printed line. Raise the **Print length** towards the recommended length, turn **Arachne walls** on, or accept the thin details.

**Seams or ragged lines where parts meet.** Turn on **Fill joints and narrow gaps** in step 7 (try 0.6 mm), and keep **Close seams narrower than** at 0.4 mm for the Bambu export.

**"Bambu Studio not found".** Set the **Bambu Studio** path in step 11 to `bambu-studio.exe`.

**"Fusing needs the manifold library".** Click **Install Manifold Library** (needs internet), or untick **Fuse into one solid**.

**Something went wrong.** See [Reporting a problem](#9-reporting-a-problem).

## 8. Known issues in 0.12

- **Starlifter C2, M2 and A2 (parked):** the game's own records point these ships' thrusters at the Freelancer's models, so StarBreaker exports Freelancer engines that stick out too far. Fixing it needs a model swap that isn't possible yet. The C2's rear ramp bay also needs a look.
- **Hull A (parked):** the exported gear and cargo animations are broken, so the cargo mode can't be posed correctly yet.
- **Talon:** a 1.1 mm wedge on the left lower leg panel is reported as borderline floating (0.05 mm). It's a false alarm: it overlaps the panel and prints as part of it. The Talon's gear clips also move the whole ship, so its gear stow is parked.
- **Polaris and other very long ships:** at a 200 mm print length, a lot of the surface is thinner than one 0.42 mm line. Print them longer (the add-on suggests about 620 mm for the Polaris) or accept the thin details.
- **Slicer check noise:** the "visible unprinted" figure varies by about ±0.2% between runs on the same model.

## 9. Reporting a problem

If a step fails, a red box appears at the top of the panel: "Something went wrong in the last step".

1. Click **Copy Error Report.** It copies everything needed to reproduce the problem (add-on and Blender versions, your settings, memory, the error).
2. Click **Report on GitHub.** It opens a new issue; paste the report in and say which ship you were working on.

For problems that aren't errors (a part in the wrong place, a bad colour), open an [issue](../../issues/new) with the ship name, the add-on version and a screenshot.
