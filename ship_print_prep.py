# Ship Print Prep - clean StarBreaker (Star Citizen) ship imports for 3D printing.
#
# v0.4 pipeline:
#   1. Working copy + read StarBreaker metadata (source collection is never touched)
#      Optionally stows the landing gear first, using the animations that
#      StarBreaker exported with the ship, so the gear feet close the hull.
#      Stowed gear is kept by step 4 instead of being removed.
#   2. Clear empties (keep transforms)
#   3. Remove hidden objects
#   4. Sort objects (landing gear / internals / components / damage / optional)
#   5. Clean geometry per face (tagged decals, then overlay sheets)
#   6. Finalize modifiers (drop decal Displace + Weighted Normal, apply Weld)
#   7. Make manifold: one detailed watertight solid at ship scale. Two methods:
#      "Remesh" rebuilds the whole surface from voxels; "Original geometry"
#      keeps the ship's own faces (closed parts as they are, open skins given
#      a back face) over a hidden voxel core, and unions them. It then leaves
#      out parts hidden inside other parts and simplifies every part only as
#      far as its surface stays within half the print's detail size, with
#      colour borders and watertightness kept. From v0.11.1 the hidden core
#      stays clear of every game face (it used to fill engine bays, vents
#      and the gaps between pipes and bury them), plates no longer hang
#      down across wide gaps or jump in depth (curtains and shards), and
#      parts the core no longer glues are joined across thin gaps only.
#      Simplify is off by default: it broke parts that the fuse then lost.
#      v0.11.2: a skin with nothing close behind it (a hull over a hollow
#      interior) gets at least the minimum wall inward, so it prints
#      v0.11.3: outside skins are told from inside ones by how much open sky
#      they see (one ray out hit the MOLE's side pods), and panels modelled
#      as thin closed slabs get their hidden back face moved in to the
#      minimum wall; the front face never moves and no faces are added
#   8. Build printable model (FDM/resin settings, solid or hollow,
#      one piece or weapons separate) and export STL at print scale
#   9. Check wall thickness: measures the print model, reports how much of
#      it is under the minimum wall and paints a heatmap on it
#      Steps 7 and 8 each have a "Find Minimum Seal" button that test-fills
#      the ship and sets 'Seal gaps' to the smallest value that still fills
#      the inside, which keeps the most detail. Step 7 also has "Find
#      Minimum Resolution", which picks the coarsest (fastest) core that
#      still fills, thickens and hides as well as a fine one, and "Find
#      Best Reduce", which picks the largest 'Flat within' angle whose
#      surface change stays too small to show on the print. "Auto" runs
#      all three in turn, repeating seal and resolution until both settle.
#  10. Colours: groups the ship's materials into a few filament colours
#      (from v0.11 by the colour the game's shaders really show and by paint
#      palette slot, not by material name),
#      paints them onto the print model and exports a coloured OBJ that
#      Bambu Studio maps to AMS filaments. Hidden faces just under the
#      outside (inside other parts, in thin gaps under panels, plate backs)
#      take the colour of the outer surface above them, because the slicer
#      colours each layer's skin from them too
#  11. Slicer check: slices the model in Bambu Studio (command line, no
#      window, optionally tilted as it will be printed), reads the G-code
#      back and marks the faces that get no printed line, so they can be
#      seen and fixed in Blender
#
# Nothing is deleted: removed objects and removed faces are moved into
# "Removed - ..." collections inside the working collection so they can be
# inspected, and dragged back to "Keep" to override a decision.

bl_info = {
    "name": "Ship Print Prep",
    "author": "Jack Burton + Claude",
    "version": (0, 12, 1),
    "blender": (4, 2, 0),
    "location": "View3D > Sidebar > Ship Prep",
    "description": "Clean StarBreaker ship imports and prepare them for 3D printing",
    "category": "Object",
}

import json
import os
import re
import time

import bpy
import bmesh
import numpy as np
from mathutils import Matrix, Vector
from mathutils.bvhtree import BVHTree

DECAL_VG = "starbreaker_decal_offset"
SRC_FACE_ATTR = "spp_src_face"
REASON_ATTR = "spp_reason"
REASON_DECAL = 1
REASON_OVERLAY = 2
REASON_DAMAGE = 3
WELD_EPS = 1e-5
WALL_ATTR = "spp_wall_mm"
WALL_COLOR = "Wall thickness"
WALL_TOL = 0.93          # measuring tolerance: a wall built at X measures ~0.97 X
SKIN_FACTOR = 1.5        # "thin skin" = thinner than this x the minimum wall
COL_LINE = (0.80, 0.02, 0.02, 1.0)    # under one line: will not print
COL_WALL = (1.00, 0.25, 0.00, 1.0)    # under the minimum wall
COL_THIN = (0.90, 0.75, 0.05, 1.0)    # printable but thin (under 2 x min wall)
COL_OK = (0.35, 0.40, 0.45, 1.0)

CATS = {
    "STAGE": "Working copy",
    "KEEP": "Keep",
    "WEAPON": "Keep - Weapons",
    "MANIFOLD": "Manifold (detailed)",
    "PRINT": "Print output",
    "HIDDEN": "Removed - Hidden",
    "GEAR": "Removed - Landing gear",
    "DAMAGE": "Removed - Damaged model",
    "INTERNAL": "Removed - Internal geometry",
    "COMPONENT": "Removed - Internal components",
    "LADDER": "Optional - Ladders",
    "BAY": "Optional - Bay interiors",
    "GEOM": "Removed - Geometry (decals and overlays)",
    "NAMED": "Removed - Leave-out names",
}
REMOVED_CATS = ("HIDDEN", "GEAR", "DAMAGE", "INTERNAL", "COMPONENT", "GEOM", "NAMED")


# ---------------------------------------------------------------------------
# Properties
# ---------------------------------------------------------------------------

class SPP_ColorGroup(bpy.types.PropertyGroup):
    """One group of ship materials (the 'name' is the group label)."""
    area_pct: bpy.props.FloatProperty(name="Area %", default=0.0)
    color: bpy.props.FloatVectorProperty(
        name="Game colour", subtype="COLOR", size=3, min=0.0, max=1.0,
        default=(0.5, 0.5, 0.5),
        description="The colour this group shows in the game's shaders")
    filament: bpy.props.IntProperty(
        name="Filament", default=1, min=1, max=16,
        description="Which filament this part of the ship is printed with")


class SPP_Filament(bpy.types.PropertyGroup):
    color: bpy.props.FloatVectorProperty(
        name="Colour", subtype="COLOR", size=3, min=0.0, max=1.0,
        default=(0.8, 0.8, 0.8),
        description="Preview colour, also written to the OBJ so Bambu Studio "
                    "can match it to a filament")


def _print_pos_changed(self, context):
    """Print position or its preview changed: redraw the preview."""
    try:
        update_print_preview(context)
    except Exception as e:      # never block typing a value
        print("Ship Print Prep: print position preview:", e)


_PRINT_POS_DESC = ("Print position: the model's rotation on the plate, the "
                   "same numbers as Bambu Studio's 'Rotate (absolute)' in "
                   "World coordinates. Both turn about the world X axis "
                   "first, then Y, then Z (Blender's XYZ Euler). 0, 0, 0 = "
                   "as it is in Blender (and in the exported STL/OBJ)")


class SPP_Props(bpy.types.PropertyGroup):
    source: bpy.props.PointerProperty(
        name="Source", type=bpy.types.Collection,
        description="Collection holding the untouched StarBreaker import")
    work: bpy.props.PointerProperty(
        name="Working collection", type=bpy.types.Collection)
    ui_mode: bpy.props.EnumProperty(
        name="Mode",
        items=[("SIMPLE", "Simple", "One button runs steps 1-6 and the "
                "model step you pick. Most settings are hidden and keep "
                "their current values"),
               ("ADVANCED", "Advanced", "Every step and setting")],
        default="SIMPLE")
    simple_route: bpy.props.EnumProperty(
        name="Model",
        description="Which model Simple mode builds after steps 1-6",
        items=[("MANIFOLD", "7. Detailed model",
                "Step 7, Manifold: keeps the game surface detail"),
               ("BUILD", "8. Printable model",
                "Step 8, Printable model: rebuilt for your printer and "
                "nozzle, solid or hollow")],
        default="MANIFOLD", update=lambda self, ctx: _simple_route_changed(self))

    do_prepare: bpy.props.BoolProperty(name="", default=True)
    do_empties: bpy.props.BoolProperty(name="", default=True)
    do_hidden: bpy.props.BoolProperty(name="", default=True)
    do_sort: bpy.props.BoolProperty(name="", default=True)
    do_geometry: bpy.props.BoolProperty(name="", default=True)
    do_modifiers: bpy.props.BoolProperty(name="", default=True)

    stow_gear: bpy.props.BoolProperty(
        name="Stow landing gear (feet close the hull)", default=True,
        description="Before copying, pose the landing gear in its stowed "
                    "position using the animations StarBreaker exported with "
                    "the ship, and keep the gear in the print. For ships with "
                    "no gear bay doors, where the gear feet seal the hull. "
                    "Untick to remove the landing gear instead")
    drop_shut_in_gear: bpy.props.BoolProperty(
        name="Leave out gear behind closed doors", default=True,
        description="Landing gear Up: gear parts that end up shut in inside "
                    "the body behind closed gear doors are left out of the "
                    "print (nobody can see them). The doors stay. Gear that "
                    "still shows is kept")
    gear_pose: bpy.props.EnumProperty(
        name="Landing gear",
        description="How the landing gear goes into the print. Each gear leg "
                    "is posed on its own with the StarBreaker animations",
        items=[("UP", "Up (retracted)",
                "Each leg in the exported pose that tucks it highest into the "
                "hull"),
               ("DOWN", "Down (landed)",
                "Each leg in the exported pose that reaches lowest, so the "
                "ship stands on its gear"),
               ("OFF", "Leave out", "Remove the landing gear")],
        default="UP")
    ship_pose_clip: bpy.props.StringProperty(
        name="Ship pose", default="",
        description="A whole-ship animation exported by StarBreaker to "
                    "freeze the ship in before it is copied, for ships with "
                    "more than one mode (Hull A: 'Cargo Deploy', last frame = "
                    "cargo spine extended). Empty = as imported")
    ship_pose_frame: bpy.props.EnumProperty(
        name="Frame",
        items=[("snap_last", "Last frame", "The pose at the end of the clip"),
               ("snap_first", "First frame", "The pose at the start of the clip")],
        default="snap_last")

    remove_ladders: bpy.props.BoolProperty(
        name="Remove ladders", default=True,
        description="Leave 'Optional - Ladders' out of the print. Untick to keep them")
    remove_bays: bpy.props.BoolProperty(
        name="Remove bay interiors", default=True,
        description="Leave 'Optional - Bay interiors' (gear bay liners etc.) out of the print")
    remove_components: bpy.props.BoolProperty(
        name="Remove internal components", default=True,
        description="Power plants, coolers, relays and similar items that sit inside the hull")

    use_decal_group: bpy.props.BoolProperty(
        name="Use StarBreaker decal tag", default=True,
        description="Remove faces whose vertices are all in the 'starbreaker_decal_offset' group")
    use_decal_material: bpy.props.BoolProperty(
        name="Use decal material names", default=True)
    remove_overlays: bpy.props.BoolProperty(
        name="Remove overlay sheets", default=True,
        description="Remove small open sheets that lie flat on another surface")
    overlay_tol_mm: bpy.props.FloatProperty(
        name="Overlay distance (mm)", default=2.5, min=0.1, max=50.0,
        description="An open sheet counts as an overlay when all of it lies within "
                    "this distance of other geometry (ship scale, not print scale)")
    overlay_max_faces: bpy.props.IntProperty(
        name="Overlay max faces", default=150, min=1, max=5000)
    apply_weld: bpy.props.BoolProperty(
        name="Apply StarBreaker Weld", default=True)

    gear_asset_re: bpy.props.StringProperty(
        name="Landing gear asset", default=r"landing.?gear")
    internal_asset_re: bpy.props.StringProperty(
        name="Internal asset", default=r"(/interior/|/seats?/|dashboard|cockpit)")
    internal_mat_re: bpy.props.StringProperty(
        name="Internal material", default=r"interior")
    component_asset_re: bpy.props.StringProperty(
        name="Component asset",
        default=r"(small_component|medium_component|large_component|/relay/"
                r"|power_plants?/|coolers?/|shields?/|jump_modules?/|avionics/"
                r"|life_support/|quantum)")
    damage_name_re: bpy.props.StringProperty(
        name="Damage name", default=r"^(damage[_ ]|dmg_)")
    damage_mat_re: bpy.props.StringProperty(
        name="Damage material", default=r"damage")
    remove_damage_faces: bpy.props.BoolProperty(
        name="Remove built-in damage faces", default=True,
        description="Step 5 also removes the faces of an intact part that "
                    "use a damage material (see 'Damage material'): the "
                    "damaged-state structure the game builds into some parts. "
                    "On the Titan the tail fins carry 947 such faces that "
                    "reach down into the hull and leave a ragged joint")
    ladder_name_re: bpy.props.StringProperty(
        name="Ladder name", default=r"ladder(?!.?door)")
    bay_name_re: bpy.props.StringProperty(
        name="Bay interior name", default=r"(^int_|gear.?bay)")
    leave_out_re: bpy.props.StringProperty(
        name="Leave out (names)", default="",
        description="Objects whose name matches this rule are left out of the "
                    "print, for parts a ship's export brings in wrong (the "
                    "Gladius retro thrusters stick out of the nose: "
                    "Gladius_Thruster_Retro). Empty = none. Saved with the ship")
    keep_re: bpy.props.StringProperty(
        name="Always keep (names)", default="",
        description="Objects whose name matches this rule are always kept, "
                    "whatever their asset path says (Valkyrie outer doors "
                    "come from the interior folder). Empty = none. Saved with the ship")
    gear_out_re: bpy.props.StringProperty(
        name="Gear to leave out (names)", default="",
        description="Objects whose name matches this rule go to 'Removed - "
                    "Landing gear' (gear parts no stow pose puts away: Talon "
                    "struts, F7A Mk2 rear legs). Empty = none. Saved with the ship")
    part_transforms: bpy.props.StringProperty(
        name="Part moves", default="",
        description="JSON {source object name: 4x4 world move, or {\"world\": 4x4} "
                    "for a hand-placed position} applied in step 4, for gear parts the "
                    "animation leaves in the wrong place (Gladiator wing "
                    "feet). Empty = none. Saved with the ship")
    decal_mat_re: bpy.props.StringProperty(
        name="Decal material", default=r"(decal|emblem|rtt_|graphic|stencil)",
        description="Faces with a material whose name matches this rule are "
                    "always removed in step 5")
    decal_check_re: bpy.props.StringProperty(
        name="Decal if on top", default=r"pom",
        description="Faces with a material whose name matches this rule are "
                    "removed only where other surface lies just under them. "
                    "Some ships use these materials for real hull skin (ANVL "
                    "Hornet F7A Mk2: pom_detail), which is kept. Empty = off")
    use_material_data: bpy.props.BoolProperty(
        name="Use game material data", default=True,
        description="Read each material's StarBreaker .materials.json (in "
                    "the export's Data folder) and let the game decide: "
                    "decal shader or DECAL flag = decal, damage-internals "
                    "texture or glow sheet = removed where tagged, anything "
                    "else = real skin, even when tagged as a decal. "
                    "Materials without data use the name rules below")
    sb_data_dir: bpy.props.StringProperty(
        name="Export Data folder", default="", subtype="DIR_PATH",
        description="StarBreaker export 'Data' folder. Empty = found "
                    "automatically next to the Packages folder of the open "
                    "scene.blend")
    decal_nokeep_re: bpy.props.StringProperty(
        name="Never keep as skin", default=r"(intern|flame|glow)",
        description="Checked decal faces (pom or decal-tagged) with a "
                    "material matching this rule are removed even with "
                    "nothing under them: internal cap sheets (MISC Razor "
                    "pom_internal) and engine flame/glow effect sheets. "
                    "Empty = off")
    decal_under_mm: bpy.props.FloatProperty(
        name="On top within (mm)", default=3.0, min=0.1, max=50.0,
        precision=1,
        description="How far under a 'Decal if on top' face other surface may "
                    "lie for the face to count as a decal, at ship scale")

    weapon_asset_re: bpy.props.StringProperty(
        name="Weapon asset",
        default=r"(/weapons/(?!countermeasure)|weapon_mounts/|missile_racks/|/ammo/|/turrets?/)")

    printer_type: bpy.props.EnumProperty(
        name="Printer",
        items=[("FDM", "FDM (filament)", "Wall and detail sizes come from the nozzle"),
               ("RESIN", "Resin", "Wall and detail sizes come from the values below")],
        default="FDM")
    nozzle_mm: bpy.props.FloatProperty(
        name="Nozzle (mm)", default=0.4, min=0.1, max=2.0, precision=2)
    line_width_mm: bpy.props.FloatProperty(
        name="Line width (mm, 0 = auto)", default=0.0, min=0.0, max=3.0, precision=2,
        description="Width of one printed line in the slicer. Auto = 1.05 x "
                    "nozzle, which is the Bambu Studio default (0.42 for a 0.4 nozzle)")
    min_perimeters: bpy.props.IntProperty(
        name="Min wall lines", default=2, min=1, max=8,
        description="Thinnest allowed wall = line width x this many lines")
    resin_min_wall_mm: bpy.props.FloatProperty(
        name="Min wall (mm)", default=0.6, min=0.1, max=5.0, precision=2)
    resin_pixel_mm: bpy.props.FloatProperty(
        name="Pixel size (mm)", default=0.05, min=0.01, max=0.5, precision=3)
    target_length_mm: bpy.props.FloatProperty(
        name="Print length (mm)", default=200.0, min=10.0, max=2000.0,
        description="Longest dimension of the finished print")
    detail_mm: bpy.props.FloatProperty(
        name="Detail size (mm, 0 = auto)", default=0.0, min=0.0, max=2.0, precision=3,
        description="Voxel size at print scale. Auto = half the nozzle (FDM) or "
                    "two pixels (resin). Smaller is sharper but slower and heavier")
    seal_gap_mm: bpy.props.FloatProperty(
        name="Seal gaps up to (mm)", default=1.0, min=0.0, max=20.0, precision=2,
        description="Openings narrower than this (at print scale) are closed "
                    "before the inside is filled. 0 = off")
    thin_only: bpy.props.BoolProperty(
        name="Thicken thin parts only", default=True,
        description="Only parts thinner than the minimum wall are thickened; "
                    "everything else keeps its true surface, which keeps more "
                    "detail. Off = every surface moves outward by half the "
                    "minimum wall (faster)")
    simplify: bpy.props.FloatProperty(
        name="Simplify", default=0.0, min=0.0, max=1.0,
        description="Reduce the face count in flat areas (0 = none)")
    fill_mode: bpy.props.EnumProperty(
        name="Fill",
        items=[("SOLID", "Solid", "Fully solid model; the slicer adds infill"),
               ("HOLLOW", "Hollow", "Hollow shell with a set wall thickness "
                                    "(resin prints also need drain holes)")],
        default="SOLID")
    hollow_wall_mm: bpy.props.FloatProperty(
        name="Hollow wall (mm)", default=1.6, min=0.2, max=20.0, precision=2)
    pieces: bpy.props.EnumProperty(
        name="Pieces",
        items=[("ONE", "One piece", "Ship and weapons fused into one model"),
               ("SEPARATE", "Weapons separate", "Hull and weapons as separate models")],
        default="ONE")

    do_manifold: bpy.props.BoolProperty(name="", default=False)
    do_build: bpy.props.BoolProperty(name="", default=False)
    do_check: bpy.props.BoolProperty(name="", default=False)
    do_colors: bpy.props.BoolProperty(name="", default=False)
    n_filaments: bpy.props.IntProperty(
        name="Filaments", default=4, min=1, max=16,
        description="How many filament colours the print may use (4 for one AMS)")
    color_target: bpy.props.EnumProperty(
        name="Model",
        description="Which model step 10 paints and exports",
        items=[("PRINT", "Step 8 print model", "The step 8 print models"),
               ("MANIFOLD", "Step 7 detailed model", "The step 7 model"),
               ("ACTIVE", "Selected object",
                "The selected active mesh, whatever it is")],
        default="PRINT")
    color_from: bpy.props.EnumProperty(
        name="Colours from",
        description="How Find Colour Groups decides what colour each "
                    "material is",
        items=[("SHADER", "Game shaders (paint slots)",
                "Render the kept parts with their game materials and group "
                "them by paint palette slot (Primary, Secondary, Tertiary) "
                "and by the colour they really show"),
               ("NAMES", "Material names (old)",
                "Guess colours from the material names, as before v0.11")],
        default="SHADER")
    color_groups: bpy.props.CollectionProperty(type=SPP_ColorGroup)
    filaments: bpy.props.CollectionProperty(type=SPP_Filament)
    manifold_res: bpy.props.IntProperty(
        name="Resolution", default=550, min=300, max=4000,
        description="Number of voxels (little cubes) along the ship's longest "
                    "side. Remesh: this IS the detail of the whole model; "
                    "higher is sharper but slower and heavier. Original "
                    "geometry: the surface you see is the game's own faces "
                    "at any value; this only sets how fine the hidden core "
                    "behind them is. Lower is much faster, but too low and "
                    "narrow grooves stay filled and thin parts can no longer "
                    "be thickened. 'Find Minimum Resolution' picks the "
                    "lowest value that still works")
    manifold_seal_mm: bpy.props.FloatProperty(
        name="Seal gaps up to (mm, ship scale)", default=0.0, min=0.0, max=2000.0,
        description="Gaps and openings narrower than this on the real-size "
                    "ship are bridged over, so the inside of the hull can be "
                    "filled solid. Too low: the fill leaks out through a gap "
                    "and the model stays a hollow skin. Too high: grooves, "
                    "vents and panel lines narrower than this get filled too. "
                    "Original geometry: the fill is the hidden core, so it "
                    "only shows at the bottom of those gaps, and 'Clear fill "
                    "from open gaps' removes most of it again. 'Find Minimum "
                    "Seal' picks the smallest value that fills the inside. "
                    "0 = off")
    show_help7: bpy.props.BoolProperty(
        name="What do these do?", default=False,
        description="Show a short explanation of Resolution and Seal gaps")

    manifold_method: bpy.props.EnumProperty(
        name="Method",
        description="How step 7 makes the watertight model",
        items=[("VOXEL", "Remesh",
                "Rebuild the whole surface from voxels. Always works, but "
                "rounds off detail smaller than the voxel size"),
               ("ORIGINAL", "Original geometry",
                "Keep the ship's own faces: closed parts are used as they "
                "are, open skins get a back face, and a hidden voxel core "
                "fills the inside. Sharpest result; the voxels only show at "
                "the bottom of sealed gaps")],
        default="ORIGINAL",
        update=lambda self, ctx: _method_changed(self))
    orig_union: bpy.props.BoolProperty(
        name="Union into one solid (experimental)", default=False,
        description="Off: the model is closed shells that overlap, which "
                    "slicers merge when slicing. On: also fuse them into a "
                    "single solid. Game geometry makes this union very slow "
                    "and memory hungry, and Blender can run out of memory, "
                    "so save the file first")

    auto7_on_build: bpy.props.BoolProperty(
        name="Auto-tune before building", default=True,
        description="When 7. Make Manifold runs, first search for the "
                    "minimum seal and minimum resolution (and the best "
                    "Reduce faces angle when that is used), keep them, then "
                    "build. Adds the search time to every build")
    auto7_max_min: bpy.props.IntProperty(
        name="Auto-tune time limit (min)", default=20, min=0, max=600,
        description="Stop the seal/resolution search after this many "
                    "minutes and keep the safest values found so far (the "
                    "finer resolution and the wider seal). 0 = no limit")
    orig_fuse: bpy.props.BoolProperty(
        name="Fuse into one solid (exact colours)", default=True,
        description="Fuse all the closed parts into one solid with the "
                    "manifold library (install it with the button below). "
                    "Every hidden face inside the ship is removed, and each "
                    "face keeps the colour of its own game material, so "
                    "step 10 no longer guesses colours: no bleed under the "
                    "surface, and both sides match. Takes seconds. The "
                    "model has more triangles because faces are cut where "
                    "parts meet, and 'Reduce faces' is skipped. Off: closed "
                    "shells that overlap, as before")
    orig_min_feature_mm: bpy.props.FloatProperty(
        name="Grow thin fins to (mm, printed)", default=0.4,
        min=0.0, max=2.0,
        description="Fins, vanes and trim that the game models as a shell "
                    "thinner than this are grown evenly on both sides to "
                    "this thickness, so the slicer does not drop them. Each "
                    "side moves at most half the difference, and never into "
                    "a neighbouring part. No faces are added. 0 = off")
    orig_fill_seams_mm: bpy.props.FloatProperty(
        name="Fill joints and narrow gaps (mm, printed)", default=0.0,
        min=0.0, max=1.5, precision=2,
        description="Where two parts meet (tail fins on the hull, door "
                    "rails), and in door edges and panel lines, every gap, "
                    "notch and hollow pocket narrower than this on the print "
                    "is filled flush with the surface around it. The slicer "
                    "otherwise runs its wall into the notch and around the "
                    "pockets on every layer and the joint prints ragged. "
                    "Wider panel lines are kept. Adds a hidden shell the "
                    "slicer merges with the model (about 1/3 more "
                    "triangles). 0 = off (default; turn it on for ships that "
                    "need it, such as the Titan: 0.6)")
    orig_core_depth_mm: bpy.props.FloatProperty(
        name="Fill depth in gaps (mm, ship scale)", default=0.0, min=0.0,
        max=1000.0,
        description="How far below the surface the hidden fill sits. It "
                    "only shows at the bottom of gaps narrower than 'Seal "
                    "gaps'. Deeper = crevices (engine vanes, panel lines) "
                    "read deeper and cleaner. 0 = as shallow as possible "
                    "(1.5 x the detail size)")
    orig_open_gaps: bpy.props.BoolProperty(
        name="Clear fill from open gaps", default=True,
        description="'Seal gaps' closes the hull, but it also fills every "
                    "open gap narrower than itself (engine vanes, intakes, "
                    "panel lines) and that fill shows. On: the fill is "
                    "carved out of gaps that are open to the outside, so "
                    "they look like the game model. The inside of the ship "
                    "stays filled. Gaps narrower than two detail sizes stay "
                    "filled")
    orig_open_depth_mm: bpy.props.FloatProperty(
        name="Clear to depth (mm, ship scale)", default=0.0, min=0.0,
        max=5000.0,
        description="How deep into a gap the fill is carved out. "
                    "Deeper takes longer. 0 = automatic "
                    "(3 x 'Seal gaps')")
    orig_tiny_parts: bpy.props.EnumProperty(
        name="Parts too small to print",
        items=[("CAP", "Keep their size",
                "Parts thinner than 'Grow thin fins to' in every direction "
                "(gun barrels, gimbals and aerials on a big ship printed "
                "small) are not grown past their own thickness, so they keep "
                "their shape. The thinnest may print weakly or not at all"),
               ("DROP", "Leave out",
                "Parts thinner than 'Grow thin fins to' in every direction "
                "and thinner than half of it are left out of the model, "
                "instead of being grown into blobs")],
        default="CAP",
        description="What to do with parts that are too small to print at "
                    "this print size. Thin sheets (fins, panels) are not "
                    "affected: they still grow to print")
    orig_drop_hidden: bpy.props.BoolProperty(
        name="Drop hidden parts", default=True,
        description="Leave out every part that lies completely inside the "
                    "hidden core or inside other parts. They are inside "
                    "solid material, so the print is the same and the file "
                    "is smaller. Parts that are only partly hidden stay, "
                    "because cutting them open would leave holes")
    orig_simplify: bpy.props.BoolProperty(
        name="Simplify within print detail", default=False,
        description="Fewer triangles on curves, greebles and the hidden "
                    "core: every part is simplified only as far as its "
                    "surface stays within 'Simplify tolerance' of the "
                    "original (faces hidden inside other parts: twice "
                    "that). Colour borders stay exactly where they were, "
                    "and a part that would no longer be watertight keeps "
                    "its original faces")
    orig_simplify_mm: bpy.props.FloatProperty(
        name="Simplify tolerance (mm on the print, 0 = auto)", default=0.0,
        min=0.0, max=1.0, precision=3,
        description="How far the surface may move, in mm on the step 8 "
                    "print. 0 = half the step 8 detail size (0.1 mm for a "
                    "0.4 mm nozzle), which does not show on the print")
    orig_reduce: bpy.props.BoolProperty(
        name="Reduce faces (flat areas only)", default=True,
        description="Merge faces that lie in the same plane into big faces. "
                    "No point is moved and edges keep their angle, so detail "
                    "is unchanged; only the triangles inside flat areas go")
    orig_reduce_deg: bpy.props.FloatProperty(
        name="Flat within (degrees)", default=0.5, min=0.01, max=10.0,
        precision=2,
        description="Two faces count as one flat area when the angle between "
                    "them is below this. Higher removes more faces but starts "
                    "to flatten gentle curves")

    manifold_wall_mode: bpy.props.EnumProperty(
        name="Thicken",
        description="How step 7 makes walls reach the step 8 minimum wall "
                    "at the step 8 print length",
        items=[("THIN", "Thin parts only",
                "Only parts thinner than the minimum wall are thickened; "
                "everything else keeps its true surface. Keeps the most "
                "detail on a printable model. Slowest"),
               ("ALL", "Everything",
                "Every surface moves outward by half the minimum wall. "
                "Fast, but softens and fattens all detail"),
               ("NONE", "None",
                "Thinnest possible skin (two voxels). Not printable "
                "with Remesh. Original geometry: the right choice, the "
                "game faces are thickened by 'Grow thin fins to' instead")],
        default="NONE")

    slicer_path: bpy.props.StringProperty(
        name="Bambu Studio", subtype="FILE_PATH", default="",
        description="bambu-studio.exe. Empty = look in the usual places")
    slicer_printer: bpy.props.StringProperty(
        name="Printer", default="",
        description="Bambu Studio printer preset, by name. Empty = the one "
                    "selected in Bambu Studio now")
    slicer_process: bpy.props.StringProperty(
        name="Process", default="",
        description="Bambu Studio process preset (layer height, walls), by "
                    "name. Empty = the one selected in Bambu Studio now")
    slicer_filament: bpy.props.StringProperty(
        name="Filament", default="",
        description="Bambu Studio filament preset, by name. Empty = the first "
                    "one selected in Bambu Studio now")
    slicer_close_seams_mm: bpy.props.FloatProperty(
        name="Close seams narrower than (mm)", default=0.4, min=0.0, max=1.0,
        precision=2,
        description="Exported Bambu projects close every seam and slit "
                    "narrower than this on each layer (Bambu's 'Slice gap "
                    "closing radius' = half of it), so door edges and narrow "
                    "panel lines print flush instead of as ragged, broken "
                    "grooves. Wider panel lines stay. Bambu's own default "
                    "closes only 0.1 mm. The slicer check uses it too. 0 = "
                    "Bambu's default")
    stamp_on: bpy.props.BoolProperty(
        name="Maker's mark", default=True,
        description="Exported Bambu projects get a small hidden mark on a flat "
                    "face of the ship's underside: two squares where the lines "
                    "run another way (a herringbone patch), flush and in the "
                    "same filament, so it shows only as a change in the sheen. "
                    "Left out if the underside has no flat face big enough")
    stamp_size_mm: bpy.props.FloatProperty(
        name="Mark size (mm)", default=6.0, min=3.0, max=20.0, precision=1,
        description="Size of each square of the maker's mark (the mark is "
                    "twice as long). Made smaller (down to half) if there is "
                    "no room")
    tag_on: bpy.props.BoolProperty(
        name="File tag", default=True,
        description="Write 'Ship Print Prep' with the version, ship and date "
                    "into exported files (STL header, 3MF metadata, OBJ comment)")
    fingerprint_on: bpy.props.BoolProperty(
        name="Fingerprint", default=True,
        description="Nudge every point of exported files by under a "
                    "thousandth of a millimetre in a pattern the add-on can "
                    "recognise later. Invisible and harmless to the print")
    slicer_arachne: bpy.props.BoolProperty(
        name="Arachne walls", default=True,
        description="Slice with the Arachne wall generator (prints thinner "
                    "walls than Classic)")
    # print position (v0.11.20: X, Y and Z, any angle; was X/Y within 90)
    slicer_tilt_x: bpy.props.FloatProperty(
        name="X", default=0.0, min=-360.0, max=360.0,
        soft_min=-180.0, soft_max=180.0, precision=2, step=100,
        update=_print_pos_changed, description=_PRINT_POS_DESC)
    slicer_tilt_y: bpy.props.FloatProperty(
        name="Y", default=0.0, min=-360.0, max=360.0,
        soft_min=-180.0, soft_max=180.0, precision=2, step=100,
        update=_print_pos_changed, description=_PRINT_POS_DESC)
    slicer_tilt_z: bpy.props.FloatProperty(
        name="Z", default=0.0, min=-360.0, max=360.0,
        soft_min=-180.0, soft_max=180.0, precision=2, step=100,
        update=_print_pos_changed, description=_PRINT_POS_DESC)
    print_preview: bpy.props.BoolProperty(
        name="Show Print Position", default=False,
        update=_print_pos_changed,
        description="Show a copy of the model (the step 8 print model, or "
                    "the step 7 model before step 8) turned to the print "
                    "position and standing on a Bambu plate outline, next "
                    "to the ship. It follows the X/Y/Z values as you change "
                    "them. The copy shares the model's mesh, is not "
                    "exported and cannot be selected")
    slicer_tol_mm: bpy.props.FloatProperty(
        name="Counts as printed within (mm)", default=0.25, min=0.05,
        max=2.0, precision=2,
        description="A point of the surface prints when a printed line on "
                    "its layer passes within this distance (at least half a "
                    "line width + 0.1 mm, so wider nozzles get more)")

    show_rules: bpy.props.BoolProperty(name="Rules", default=False)
    last_report: bpy.props.StringProperty(name="Last report", default="")
    error_pending: bpy.props.BoolProperty(name="", default=False)
    ask_before_long: bpy.props.BoolProperty(
        name="Ask before long steps", default=True,
        description="Before step 7, step 8, Auto Settings and the one-button "
                    "run: show the memory estimate and offer to save the "
                    "file first")
    save_before_long: bpy.props.BoolProperty(
        name="Save the file first", default=True,
        description="Save the .blend before the step starts, so an out of "
                    "memory crash does not lose your work")


# ---------------------------------------------------------------------------
# Collection helpers
# ---------------------------------------------------------------------------

def cat_collection(work, cat, create=True):
    for c in work.children:
        if c.get("spp_cat") == cat:
            return c
    if not create:
        return None
    c = bpy.data.collections.new(CATS[cat])
    c["spp_cat"] = cat
    work.children.link(c)
    if cat in REMOVED_CATS:
        c.color_tag = "COLOR_01"
    elif cat in ("LADDER", "BAY"):
        c.color_tag = "COLOR_03"
    elif cat in ("KEEP", "WEAPON", "MANIFOLD", "PRINT"):
        c.color_tag = "COLOR_04"
    return c


def move_to(obj, work, cat):
    target = cat_collection(work, cat)
    for c in list(obj.users_collection):
        if c == work or c.get("spp_cat"):
            c.objects.unlink(obj)
    if obj.name not in target.objects:
        target.objects.link(obj)


def cat_meshes(work, cats):
    out = []
    for cat in cats:
        c = cat_collection(work, cat, create=False)
        if c:
            out.extend(o for o in c.objects if o.type == "MESH")
    return out


def active_cats(p):
    cats = ["STAGE", "KEEP", "WEAPON"]
    if not p.remove_ladders:
        cats.append("LADDER")
    if not p.remove_bays:
        cats.append("BAY")
    return cats


def active_meshes(work, p):
    return cat_meshes(work, active_cats(p))


def remove_collection_tree(coll):
    for ch in list(coll.children):
        remove_collection_tree(ch)
    for o in list(coll.objects):
        data = o.data
        bpy.data.objects.remove(o, do_unlink=True)
        if data is not None and data.users == 0 and isinstance(data, bpy.types.Mesh):
            bpy.data.meshes.remove(data)
    bpy.data.collections.remove(coll)


def set_excluded(context, coll, excluded):
    def walk(lc):
        if lc.collection == coll:
            lc.exclude = excluded
            return True
        return any(walk(ch) for ch in lc.children)
    walk(context.view_layer.layer_collection)


def hidden_collections(context, src):
    """Sub-collections of the source that are hidden or excluded. The
    visibility of the source collection itself (and its parents) is ignored,
    so hiding the import in the outliner does not mark everything hidden."""
    hidden = set()

    def find(lc):
        if lc.collection == src:
            return lc
        for ch in lc.children:
            r = find(ch)
            if r:
                return r
        return None

    def walk(lc, parent_hidden):
        h = parent_hidden or lc.exclude or lc.hide_viewport \
            or lc.collection.hide_viewport or lc.collection.hide_render
        if h:
            hidden.add(lc.collection)
        for ch in lc.children:
            walk(ch, h)
    root = find(context.view_layer.layer_collection)
    if root:
        for ch in root.children:
            walk(ch, False)
    return hidden


def used_material_names(me):
    n = len(me.polygons)
    if n == 0:
        return []
    mi = np.empty(n, dtype=np.int32)
    me.polygons.foreach_get("material_index", mi)
    out = []
    for i in np.unique(mi).tolist():
        if i < len(me.materials) and me.materials[i]:
            out.append(me.materials[i].name)
    return out


def need_work(op, context):
    p = context.scene.spp
    if p.work is None or p.work.name not in bpy.data.collections:
        op.report({"ERROR"}, "No working copy yet - run step 1 first")
        return None
    return p.work


# ---------------------------------------------------------------------------
# Step 1 (optional) - stow the landing gear with the StarBreaker animations
# ---------------------------------------------------------------------------
#
# StarBreaker exports the ship's animation clips next to scene.json but does
# not always pose the gear on import, and the clip names cannot be trusted
# (on the C1 the clip called "compress" is really the deploy animation). So
# every landing gear clip is tried at its first and last frame and the pose
# where the gear sits highest in the ship is taken as "stowed".

GEAR_STOWED_PROP = "spp_gear_stowed"
STOW_MIN_GAIN = 0.01     # m: a pose must lift the gear at least this much


def _starbreaker_ops():
    """StarBreaker's animation module, or None when it is not installed."""
    import importlib
    import sys
    for name in ("starbreaker_addon.runtime.package_ops",
                 "bl_ext.user_default.starbreaker_addon.runtime.package_ops"):
        try:
            return importlib.import_module(name)
        except Exception:
            pass
    for name, mod in list(sys.modules.items()):
        if name.endswith("starbreaker_addon.runtime.package_ops") and mod:
            return mod
    return None


def _gear_height(context, gear):
    """Average height of the landing gear meshes (higher = more stowed)."""
    context.view_layer.update()
    tot = 0.0
    for o in gear:
        mw = o.matrix_world
        zs = [(mw @ Vector(c)).z for c in o.bound_box]
        tot += 0.5 * (min(zs) + max(zs))
    return tot / len(gear)


def _drop_unanimated(legs, best, rest, baked):
    """Gear up: remove the loose pieces of a stowed leg that the animation
    leaves where they were while the rest of the leg moves (Gladius: two
    front-gear lamps hung 2 mm under the nose and a rear strut 1 mm under
    its bay; Chris, 28 Nov 2026). Works on the baked meshes; returns how
    many pieces were removed."""
    import bmesh
    n_drop = 0
    for leg, (_h, c) in best.items():
        if c is None:
            continue
        objs = [o for o in legs[leg] if o in baked and o in rest]
        if not objs:
            continue
        posed = {}
        for o in objs:
            me, mw = baked[o]
            co = np.empty(len(me.vertices) * 3)
            me.vertices.foreach_get("co", co)
            M = np.array(mw)
            posed[o] = co.reshape(-1, 3) @ M[:3, :3].T + M[:3, 3]
        allp = np.concatenate([rest[o] for o in objs])
        size = float(np.ptp(allp, axis=0).max()) or 1.0
        moved = max(float(np.linalg.norm(posed[o] - rest[o], axis=1).max())
                    for o in objs if len(posed[o]) == len(rest[o]) and len(posed[o]))
        if moved < 0.05 * size:
            continue                      # this pose barely moves the leg
        # the bottom of the stowed leg: the lowest point that did move
        mv_z = [posed[o][np.linalg.norm(posed[o] - rest[o], axis=1) >= 1e-4 * size, 2]
                for o in objs if len(posed[o]) == len(rest[o])]
        mv_z = np.concatenate([z for z in mv_z if len(z)]) if mv_z else np.zeros(0)
        if not len(mv_z):
            continue
        bottom = float(mv_z.min())
        for o in objs:
            me, _mw = baked[o]
            if len(posed[o]) != len(rest[o]) or not len(me.vertices):
                continue
            still = np.linalg.norm(posed[o] - rest[o], axis=1) < 1e-4 * size
            if not still.any():
                continue
            ev = np.empty(len(me.edges) * 2, np.int64)
            me.edges.foreach_get("vertices", ev)
            lab = _vertex_islands(len(me.vertices), ev.reshape(-1, 2))
            n_isl = int(lab.max()) + 1
            moved_isl = np.bincount(lab, weights=~still, minlength=n_isl) > 0
            # a piece that stays put is left behind only when it hangs below
            # the stowed leg (the Gladius "_Anim" parts, whole objects with
            # no animation); static parts up in the bay (cable mounts) stay
            zlow = np.full(n_isl, np.inf)
            np.minimum.at(zlow, lab, posed[o][:, 2])
            gone = ~moved_isl & (zlow < bottom - 0.01 * size)
            if not gone.any():
                continue
            n_drop += int(gone.sum())
            drop = gone[lab]
            bm = bmesh.new()
            bm.from_mesh(me)
            bm.verts.ensure_lookup_table()
            bmesh.ops.delete(bm, geom=[bm.verts[j] for j in np.flatnonzero(drop)],
                             context="VERTS")
            bm.to_mesh(me)
            bm.free()
    return n_drop


def _mirror_missing_legs(legs, best, rest, baked, mirrored):
    """Gear up: a leg no exported pose moves (the F7A right wing gear is one
    unanimated mesh while the left has 7 animated parts) is replaced by a
    mirror image of its stowed twin (left <-> right in the asset name),
    mirrored across the plane halfway between the two legs as imported
    (Chris, 28 Nov 2026). Fills "mirrored" with (world-space mesh, twin
    object) and empties the stuck leg's baked meshes. Returns
    [(leg, twin leg)]."""
    import bmesh

    def twin_of(leg):
        for a, b in (("left", "right"), ("right", "left")):
            m = re.search(a, leg, re.I)
            if m:
                t = leg[:m.start()] + (b.capitalize() if leg[m.start()].isupper()
                                        else b) + leg[m.end():]
                for k in legs:
                    if k.lower() == t.lower():
                        return k
        return None

    done = []
    for leg, (_h, c) in best.items():
        if c is not None:
            continue
        twin = twin_of(leg)
        if twin is None or best.get(twin, (0, None))[1] is None:
            continue
        objs, tobjs = legs[leg], legs[twin]
        if not all(o in rest for o in objs + tobjs) or not all(o in baked for o in tobjs):
            continue
        cx = np.concatenate([rest[o] for o in objs])[:, 0].mean()
        tx = np.concatenate([rest[o] for o in tobjs])[:, 0].mean()
        if abs(cx - tx) < 1e-6:
            continue
        x0 = 0.5 * (cx + tx)              # the ship's mirror plane
        for o in tobjs:
            me, mw = baked[o]
            m2 = me.copy()
            co = np.empty(len(m2.vertices) * 3)
            m2.vertices.foreach_get("co", co)
            M = np.array(mw)
            P = co.reshape(-1, 3) @ M[:3, :3].T + M[:3, 3]
            P[:, 0] = 2.0 * x0 - P[:, 0]
            m2.vertices.foreach_set("co", P.ravel())
            bm = bmesh.new()
            bm.from_mesh(m2)
            bmesh.ops.reverse_faces(bm, faces=bm.faces[:])   # mirrored: keep normals out
            bm.to_mesh(m2)
            bm.free()
            m2.update()
            mirrored.append((m2, o))
        for o in objs:                    # the stuck leg itself is left out
            me, mw = baked.get(o, (None, o.matrix_world.copy()))
            empty = bpy.data.meshes.new(o.name + "_stuck")
            if me is not None:
                bpy.data.meshes.remove(me)
            baked[o] = (empty, mw)
        done.append((leg, twin))
    return done


def _gear_pose(p):
    """UP / DOWN / OFF; settings saved by older versions only have stow_gear."""
    g = getattr(p, "gear_pose", None)
    if g:
        return g
    return "UP" if getattr(p, "stow_gear", True) else "OFF"


GEAR_POSE_FAR = 0.10    # a gear pose that moves other parts more than this x ship length is not a stow pose
GEAR_POSE_MOVED = 0.01  # m: other parts moved more than this go with the pose (gear doors)


def _bbox_world(context, objs):
    """World bounding-box corners (8 x 3) of each object, as evaluated."""
    context.view_layer.update()
    dg = context.evaluated_depsgraph_get()
    out = {}
    for o in objs:
        ev = o.evaluated_get(dg)
        M = np.array(ev.matrix_world)
        C = np.array([c[:] for c in ev.bound_box])
        out[o] = C @ M[:3, :3].T + M[:3, 3]
    return out


def stow_gear_begin(context, src, p):
    """Pose the source import with its landing gear stowed.

    Returns (state, message). 'state' is None when nothing was changed,
    otherwise it is handed to stow_gear_end() to put the import back the
    way it was once the working copy has been made."""
    po = _starbreaker_ops()
    if po is None:
        return None, "gear not stowed (StarBreaker add-on not found)"
    try:
        rx = re.compile(p.gear_asset_re, re.I)
    except re.error:
        return None, "gear not stowed (bad landing gear rule)"
    objs = list(src.all_objects)
    gear = [o for o in objs if o.type == "MESH" and len(o.data.polygons)
            and rx.search(str(o.get("starbreaker_mesh_asset", "")))]
    if not gear:
        return None, "no landing gear found to stow"
    roots = [o for o in objs if o.get("starbreaker_package_root")]
    if not roots:
        return None, "gear not stowed (no StarBreaker package root in source)"

    applied = []                    # (root, key, mode) in the order applied
    saved = []                      # (root, modes before we touched anything)

    ship_clip = (getattr(p, "ship_pose_clip", "") or "").strip()

    def set_pose(root, keys, chosen):
        for k in keys:
            po.apply_animation_mode_to_package_root(context, root, k, "none")
        if ship_clip:
            # keep the whole-ship pose (Hull A cargo: the rear gear hangs
            # under the tail, which the pose moves 6 m back)
            try:
                po.apply_animation_mode_to_package_root(
                    context, root, ship_clip, p.ship_pose_frame)
            except Exception:   # noqa: BLE001 - clip not on this root
                pass
        for k, m in chosen:
            po.apply_animation_mode_to_package_root(context, root, k, m)

    # Each gear leg (one gear asset: front, left, right...) gets the pose
    # that stows IT highest, and is frozen in that pose. One pose for all
    # legs could not stow the Cutlass: its rear legs fold up in the first
    # frame of "compress" and its front leg in the first frame of "deploy"
    # (v0.11.19).
    legs = {}
    for o in gear:
        legs.setdefault(str(o.get("starbreaker_mesh_asset", "")), []).append(o)
    names = []
    n_with = [0]
    skipped = []
    baked = {}                      # mesh object -> (posed mesh data, world matrix)
    mirrored = []                   # (mirrored mesh in world space, object it copies)
    try:
        for root in roots:
            package = po._load_package_from_root(root)
            keys = [k for k, label in po.available_package_animation_items(package)
                    if "landinggear" in re.sub(r"[^a-z]", "", (k + label).lower())]
            if not keys:
                continue
            saved.append((root, dict(po.package_animation_mode_map(root)), keys))
            cands = [None] + [(k, m) for k in keys for m in ("snap_first", "snap_last")]
            sign = -1.0 if _gear_pose(p) == "DOWN" else 1.0
            best = {}
            # parts that are not gear but that a gear clip moves too: gear
            # doors go with the pose (Razor bay doors), but a clip that
            # swings whole wings or the hull's own legs is not a stow pose
            # (Talon "deploy": wings up to 32 m, lopsided; v0.11.24)
            gear_set = set(gear)
            others = [o for o in src.all_objects if o.type == "MESH"
                      and len(o.data.polygons) and o not in gear_set]
            set_pose(root, keys, [])
            base_bb = _bbox_world(context, others)
            allc = np.concatenate([base_bb[o] for o in others]) if others else np.zeros((1, 3))
            ship_len = float(np.ptp(allc, axis=0).max()) or 1.0
            moves_with = {}
            doors_open = {}
            skipped = []
            for cand in cands:
                set_pose(root, keys, [cand] if cand else [])
                if cand is not None and others:
                    bb = _bbox_world(context, others)
                    mv = {o: float(np.abs(bb[o] - base_bb[o]).max()) for o in others}
                    far = max(mv.values())
                    if far > GEAR_POSE_FAR * ship_len:
                        skipped.append(cand)
                        continue
                    # a door only goes with the pose when the pose doesn't swing it
                    # down (open): Gladius 24m belly doors opened and the shut-in gear
                    # was kept (regression vs 24l)
                    moved_ = [o for o, d in mv.items() if d > GEAR_POSE_MOVED]
                    moves_with[cand] = [o for o in moved_ if bb[o][:, 2].mean() >= base_bb[o][:, 2].mean() - GEAR_POSE_MOVED]
                    doors_open[cand] = [o for o in moved_ if o not in moves_with[cand]]
                for leg, objs in legs.items():
                    h = _gear_height(context, objs)
                    h = h * sign            # gear down: the lowest pose wins
                    if leg not in best or h > best[leg][0] + (STOW_MIN_GAIN if cand else 0.0):
                        best[leg] = (h, cand)
            dg = context.evaluated_depsgraph_get()
            # bake the pose only (armature), not the other modifiers: steps
            # 5-6 still apply or remove those on the copies
            mod_state = []
            door_objs = {o for c_ in moves_with.values() for o in c_}
            for objs in list(legs.values()) + [list(door_objs)]:
                for o in objs:
                    for md in o.modifiers:
                        if md.type != "ARMATURE" and md.show_viewport:
                            mod_state.append(md)
                            md.show_viewport = False
            # every leg's points in the unposed (imported) pose, to find the
            # pieces the stow animation does not move
            set_pose(root, keys, [])
            dg.update()
            rest = {}
            for objs in legs.values():
                for o in objs:
                    ev = o.evaluated_get(dg)
                    m_ = ev.to_mesh()
                    co = np.empty(len(m_.vertices) * 3)
                    m_.vertices.foreach_get("co", co)
                    mw_ = np.array(o.matrix_world)
                    rest[o] = co.reshape(-1, 3) @ mw_[:3, :3].T + mw_[:3, 3]
                    ev.to_mesh_clear()
            for cand in {c for _h, c in best.values()}:
                set_pose(root, keys, [cand] if cand else [])
                dg.update()
                for o in moves_with.get(cand, []) if cand is not None else []:
                    if o in baked:
                        continue
                    me = bpy.data.meshes.new_from_object(
                        o.evaluated_get(dg), preserve_all_data_layers=True,
                        depsgraph=dg)
                    baked[o] = (me, o.matrix_world.copy())
                    n_with[0] += 1
                for leg, (_h, c) in best.items():
                    if c != cand:
                        continue
                    for o in legs[leg]:
                        me = bpy.data.meshes.new_from_object(
                            o.evaluated_get(dg), preserve_all_data_layers=True,
                            depsgraph=dg)
                        baked[o] = (me, o.matrix_world.copy())
                    if c is not None:
                        applied.append((root, c[0], c[1]))
                        nm = (leg.rsplit("/", 1)[-1].replace("_LOD0.blend", "")
                              + ": " + c[0].rsplit(":", 1)[-1] + " "
                              + ("first" if c[1] == "snap_first" else "last") + " frame")
                        names.append(nm)
            for md in mod_state:
                md.show_viewport = True
            set_pose(root, keys, [])
            if skipped:
                names.append(f"{len(skipped)} gear poses not used because they "
                             "also move large parts of the ship")
            if n_with[0]:
                names.append(f"{n_with[0]} other parts (gear doors) posed with the gear")
            n_open = len({o for (_h, c) in best.values() if c is not None for o in doors_open.get(c, [])})
            if n_open:
                names.append(f"{n_open} gear doors left as imported (the pose opens them)")
            if sign > 0:
                left = _drop_unanimated(legs, best, rest, baked)
                if left:
                    names.append(f"{left} gear pieces the animation does not "
                                 "move left out")
                for leg, twin in _mirror_missing_legs(legs, best, rest, baked, mirrored):
                    names.append(f"{leg.rsplit('/', 1)[-1].replace('_LOD0.blend', '')}: "
                                 f"no animation, mirrored from "
                                 f"{twin.rsplit('/', 1)[-1].replace('_LOD0.blend', '')}")
    except Exception as e:                  # never let this break step 1
        for me, _mw in baked.values():
            bpy.data.meshes.remove(me)
        stow_gear_end(context, (po, saved))
        return None, f"gear not stowed (StarBreaker animation error: {e})"
    context.view_layer.update()
    state = (po, saved, baked, mirrored)
    if not applied:
        for me, _mw in baked.values():
            bpy.data.meshes.remove(me)
        stow_gear_end(context, (po, saved))
        if not saved:
            return None, "gear not stowed (no landing gear animation exported)"
        return None, "landing gear left as imported (no pose stows it further)"
    word = "down" if _gear_pose(p) == "DOWN" else "stowed"
    return state, f"landing gear {word} (" + ", ".join(names) + ")"


def stow_gear_end(context, state):
    """Put the source import back in the pose it had before stow_gear_begin."""
    po, saved = state[0], state[1]
    for root, modes, keys in saved:
        try:
            for k in keys:
                po.apply_animation_mode_to_package_root(context, root, k, "none")
            now = dict(po.package_animation_mode_map(root))
            for k, m in modes.items():
                if m in ("snap_first", "snap_last") and now.get(k, "none") != m:
                    po.apply_animation_mode_to_package_root(context, root, k, m)
        except Exception as e:
            print("Ship Print Prep: could not restore the import pose:", e)
    context.view_layer.update()



# ---------------------------------------------------------------------------
# Step 1 (optional) - whole-ship pose (ships with more than one mode)
# ---------------------------------------------------------------------------

_POSE_ITEMS = []        # keeps the enum strings alive for Blender


def ship_pose_items(context, src):
    """(key, label) of the StarBreaker clips of the source ship that are
    not landing gear, seats, cockpit or weapon clips."""
    po = _starbreaker_ops()
    if po is None or src is None:
        return []
    out = []
    for root in [o for o in src.all_objects if o.get("starbreaker_package_root")]:
        try:
            pkg = po._load_package_from_root(root)
            for k, label in po.available_package_animation_items(pkg):
                s = re.sub(r"[^a-z]", "", (k + label).lower())
                if re.search(r"landinggear|seat|cockpit|dashboard|recoil|flare", s):
                    continue
                if (k, label) not in out:
                    out.append((k, label))
        except Exception as e:      # noqa: BLE001
            print("Ship Print Prep: ship poses:", e)
    return out


def ship_pose_begin(context, src, p):
    """Freeze the whole source import in the chosen ship pose (Hull A cargo
    extended). Returns (state, message); state goes to ship_pose_end and
    holds the baked meshes and world matrices of every mesh the pose moves."""
    clip = (p.ship_pose_clip or "").strip()
    if not clip:
        return None, ""
    po = _starbreaker_ops()
    if po is None:
        return None, "ship pose not used (StarBreaker add-on not found)"
    roots = [o for o in src.all_objects if o.get("starbreaker_package_root")]
    meshes = [o for o in src.all_objects if o.type == "MESH" and len(o.data.polygons)]
    saved, baked, used = [], {}, False
    try:
        for root in roots:
            keys = [k for k, _l in po.available_package_animation_items(
                po._load_package_from_root(root))]
            if clip not in keys:
                continue
            saved.append((root, dict(po.package_animation_mode_map(root)), clip))
            po.apply_animation_mode_to_package_root(context, root, clip, "none")
            context.view_layer.update()
            rest = {o: o.matrix_world.copy() for o in meshes}
            po.apply_animation_mode_to_package_root(context, root, clip, p.ship_pose_frame)
            used = True
        if not used:
            return None, f"ship pose '{clip}' not found in this ship's animations"
        context.view_layer.update()
        dg = context.evaluated_depsgraph_get()
        for o in meshes:
            arm = any(md.type == "ARMATURE" for md in o.modifiers)
            mw = o.matrix_world.copy()
            moved = any(abs(a - b) > 1e-6 for ra, rb in zip(mw, rest[o])
                        for a, b in zip(ra, rb))
            if not (arm or moved):
                continue
            me = None
            if arm:
                off = [md for md in o.modifiers
                       if md.type != "ARMATURE" and md.show_viewport]
                for md in off:
                    md.show_viewport = False
                dg.update()
                me = bpy.data.meshes.new_from_object(
                    o.evaluated_get(dg), preserve_all_data_layers=True, depsgraph=dg)
                for md in off:
                    md.show_viewport = True
            baked[o] = (me, mw)
    except Exception as e:      # noqa: BLE001 - never break step 1
        for me, _mw in baked.values():
            if me is not None:
                bpy.data.meshes.remove(me)
        ship_pose_end(context, (po, saved, {}))
        return None, f"ship pose not used (StarBreaker animation error: {e})"
    frame = "last" if p.ship_pose_frame == "snap_last" else "first"
    return (po, saved, baked), (f"ship pose '{clip}' {frame} frame "
                                f"({len(baked)} parts moved)")


def ship_pose_apply(state, mapping):
    """Give the copies the baked ship pose (meshes deformed by bones get the
    posed mesh, moved parts their posed place, unparented)."""
    if state is None:
        return
    for o, (me, mw) in state[2].items():
        c = mapping.get(o)
        if c is None:
            if me is not None:
                bpy.data.meshes.remove(me)
            continue
        if me is not None:
            old = c.data
            c.data = me
            if old.users == 0:
                bpy.data.meshes.remove(old)
            for md in [m for m in c.modifiers if m.type == "ARMATURE"]:
                c.modifiers.remove(md)
        c.parent = None
        c.matrix_world = mw


def ship_pose_end(context, state):
    """Put the import back in the ship pose it had before."""
    po, saved = state[0], state[1]
    for root, modes, clip in saved:
        try:
            po.apply_animation_mode_to_package_root(context, root, clip, "none")
            m = modes.get(clip, "none")
            if m in ("snap_first", "snap_last"):
                po.apply_animation_mode_to_package_root(context, root, clip, m)
        except Exception as e:      # noqa: BLE001
            print("Ship Print Prep: could not restore the ship pose:", e)
    context.view_layer.update()


CARGO_DEPLOY_RE = r"cargo.?deploy(?!ed)"   # Hull A-E: the clip that extends the spine


class SPP_OT_cargo_pose(bpy.types.Operator):
    bl_idname = "spp.cargo_pose"
    bl_label = "Cargo Extended"
    bl_description = ("Hull series and other cargo ships: pick the ship's "
                      "own cargo deploy animation at its last frame (cargo "
                      "spine extended)")

    def execute(self, context):
        p = context.scene.spp
        items = ship_pose_items(context, p.source)
        hit = [k for k, label in items
               if re.search(CARGO_DEPLOY_RE, (k + " " + label).lower())]
        if not hit:
            self.report({"WARNING"}, "This ship has no cargo deploy animation")
            return {"CANCELLED"}
        p.ship_pose_clip = hit[0]
        p.ship_pose_frame = "snap_last"
        self.report({"INFO"}, f"Ship pose: {hit[0]}, last frame")
        return {"FINISHED"}


class SPP_OT_pick_ship_pose(bpy.types.Operator):
    bl_idname = "spp.pick_ship_pose"
    bl_label = "Pick Ship Pose"
    bl_description = ("Pick one of the ship's own animations (not landing "
                      "gear) to freeze the ship in, for ships with more than "
                      "one mode")
    bl_property = "clip"

    def _items(self, context):
        global _POSE_ITEMS
        p = context.scene.spp
        _POSE_ITEMS = [("", "As imported", "No ship pose")] + [
            (k, f"{label} ({k})", k) for k, label in ship_pose_items(context, p.source)]
        return _POSE_ITEMS

    clip: bpy.props.EnumProperty(name="Ship pose", items=_items)

    def invoke(self, context, event):
        if context.scene.spp.source is None:
            self.report({"ERROR"}, "Pick the source collection first")
            return {"CANCELLED"}
        context.window_manager.invoke_search_popup(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        context.scene.spp.ship_pose_clip = self.clip
        return {"FINISHED"}


# ---------------------------------------------------------------------------
# Step 1 - working copy + metadata
# ---------------------------------------------------------------------------

def step_prepare(context):
    p = context.scene.spp
    src = p.source
    name = ("SPP Work - " + src.name)[:60]
    old = bpy.data.collections.get(name)
    if old is not None:
        remove_collection_tree(old)
    work = bpy.data.collections.new(name)
    work["spp_work"] = True
    context.scene.collection.children.link(work)
    p.work = work
    stage = cat_collection(work, "STAGE")

    pose_state, pose_msg = ship_pose_begin(context, src, p)
    stow_state, stow_msg = (stow_gear_begin(context, src, p)
                            if _gear_pose(p) in ("UP", "DOWN") else (None, ""))
    vl = context.view_layer
    hid_colls = hidden_collections(context, src)
    mapping = {}
    for o in list(src.all_objects):
        c = o.copy()
        if o.data is not None:
            c.data = o.data.copy()
        hidden = o.hide_viewport or o.hide_render
        try:
            hidden = hidden or o.hide_get(view_layer=vl)
        except RuntimeError:
            pass
        if not hidden and any(uc in hid_colls for uc in o.users_collection):
            hidden = True
        c["spp_hidden"] = bool(hidden)
        c["spp_src"] = o.name
        if stow_state is not None:
            c[GEAR_STOWED_PROP] = True
        elif GEAR_STOWED_PROP in c:
            del c[GEAR_STOWED_PROP]
        chain = []
        par = o.parent
        while par is not None:
            chain.append(par.name)
            par = par.parent
        c["spp_chain"] = "/".join(chain)
        c.hide_viewport = False
        c.hide_render = False
        stage.objects.link(c)
        mapping[o] = c
    for o, c in mapping.items():
        if o.parent in mapping:
            c.parent = mapping[o.parent]
    ship_pose_apply(pose_state, mapping)
    baked = stow_state[2] if stow_state is not None and len(stow_state) > 2 else {}
    mirrored = stow_state[3] if stow_state is not None and len(stow_state) > 3 else []
    if baked:
        # each gear leg frozen in its own stowed pose (stow_gear_begin)
        vl.update()
        for o, (bme, mw) in baked.items():
            c = mapping.get(o)
            if c is None:
                bpy.data.meshes.remove(bme)
                continue
            old = c.data
            c.data = bme
            if old.users == 0:
                bpy.data.meshes.remove(old)
            for md in [m for m in c.modifiers if m.type == "ARMATURE"]:
                c.modifiers.remove(md)
            c.matrix_world = mw
    for k_, (mme, tmpl) in enumerate(mirrored):
        tc = mapping.get(tmpl)
        if tc is None:
            bpy.data.meshes.remove(mme)
            continue
        c = tc.copy()                     # same tags and modifiers as its twin
        c.data = mme
        for md in [m for m in c.modifiers if m.type == "ARMATURE"]:
            c.modifiers.remove(md)
        c.parent = None
        c.matrix_world = Matrix.Identity(4)
        c["spp_src"] = str(tc.get("spp_src", tc.name)) + "_mirrored"
        stage.objects.link(c)
        mapping[("mirror", k_)] = c
    n_mesh = 0
    for c in mapping.values():
        if c.type != "MESH":
            continue
        n_mesh += 1
        me = c.data
        if SRC_FACE_ATTR not in me.attributes and len(me.polygons):
            a = me.attributes.new(SRC_FACE_ATTR, "INT", "FACE")
            a.data.foreach_set(
                "value", np.arange(len(me.polygons), dtype=np.int32))
    if stow_state is not None:
        # The copies hold the stowed pose; put the import back as it was.
        stow_gear_end(context, stow_state)
    if pose_state is not None:
        ship_pose_end(context, pose_state)
    vl.update()
    msg = f"Working copy: {len(mapping)} objects ({n_mesh} meshes) in '{work.name}'"
    if pose_msg:
        msg += ", " + pose_msg
    return msg + (", " + stow_msg if stow_msg else "")


# ---------------------------------------------------------------------------
# Step 2 - clear empties
# ---------------------------------------------------------------------------

def step_empties(context, work):
    context.view_layer.update()
    objs = list(work.all_objects)
    n_un = 0
    for o in objs:
        if o.type == "MESH" and o.parent is not None:
            mw = o.matrix_world.copy()
            o.parent = None
            o.matrix_world = mw
            n_un += 1
    n_del = 0
    for o in objs:
        if o.type != "MESH":
            bpy.data.objects.remove(o, do_unlink=True)
            n_del += 1
    context.view_layer.update()
    return f"Unparented {n_un} meshes, removed {n_del} empties/non-mesh objects"


# ---------------------------------------------------------------------------
# Step 3 - hidden
# ---------------------------------------------------------------------------

def step_hidden(context, work):
    n = 0
    for o in cat_meshes(work, ["STAGE", "KEEP"]):
        if o.get("spp_hidden"):
            move_to(o, work, "HIDDEN")
            n += 1
    return f"Moved {n} hidden meshes to '{CATS['HIDDEN']}'"


# ---------------------------------------------------------------------------
# Step 4 - sort objects
# ---------------------------------------------------------------------------

def classify_object(o, rx, p):
    """Return (category, reason)."""
    me = o.data
    if o.get("spp_hidden"):
        return "HIDDEN", "hidden in import"
    if len(me.polygons) == 0:
        return "HIDDEN", "no faces"
    asset = str(o.get("starbreaker_mesh_asset", ""))
    sidecar = str(o.get("starbreaker_material_sidecar", ""))
    name = str(o.get("spp_src", o.name))
    mats = used_material_names(me)
    if rx.get("leave_out") is not None and rx["leave_out"].search(name):
        return "NAMED", "leave-out name"
    if rx.get("gear_out") is not None and rx["gear_out"].search(name):
        return "GEAR", "gear leave-out name"
    if rx.get("keep") is not None and rx["keep"].search(name):
        return "KEEP", "always-keep name"
    if rx["gear"].search(asset):
        if o.get(GEAR_STOWED_PROP):
            return "KEEP", "stowed landing gear"
        return "GEAR", "landing gear asset"
    if rx["dmg_name"].search(name):
        return "DAMAGE", "damage name"
    if mats and all(rx["dmg_mat"].search(m) for m in mats):
        return "DAMAGE", "all damage materials"
    # Turrets belong with the weapons, whatever folder the game files them
    # in: the Cutlass's manned turret is under Seats/, so it was sorted as
    # interior and its guns floated 3-5 mm above the hull (v0.11.19). Any
    # part whose asset is a turret or that hangs on a turret hardpoint is
    # kept; the cab inside is dropped later as hidden, like any inner part.
    chain = str(o.get("spp_chain", ""))
    if rx["turret"].search(asset) or rx["turret_hp"].search(chain):
        return "WEAPON", "turret"
    if rx["int_asset"].search(asset):
        return "INTERNAL", "interior asset"
    if rx["int_mat"].search(sidecar.rsplit("/", 1)[-1]):
        return "INTERNAL", "interior material file"
    if mats and all(rx["int_mat"].search(m) for m in mats):
        return "INTERNAL", "all interior materials"
    if p.remove_components and rx["comp"].search(asset):
        return "COMPONENT", "component asset"
    if rx["weapon"].search(asset):
        return "WEAPON", "weapon asset"
    if rx["ladder"].search(name):
        return "LADDER", "ladder name"
    if rx["bay"].search(name) and not re.search(GEAR_DOOR_RE, name, re.I):
        # a bay's doors close it over the stowed gear (AEGS Eclipse:
        # front_gearbay_door_*), so they are hull, not bay interior
        return "BAY", "bay interior name"
    return "KEEP", ""


GEAR_DOOR_RE = r"door|hatch|cover|flap"
GEAR_HIDDEN_VIS = 0.05     # a stowed gear leg seen less than this (area weighted) is dropped
GEAR_RAYS = 9              # rays per sample point (normal + 8 around it)


def _seen_share(o, tree, n_pts=400, seed=5):
    """Share of sample points on 'o' (area weighted) from which a ray gets
    out to open space without hitting anything in 'tree'."""
    from mathutils import Vector
    me = o.data
    nf = len(me.polygons)
    if nf == 0:
        return 0.0
    mw = o.matrix_world
    nm = mw.to_3x3().inverted().transposed()
    area = np.empty(nf); me.polygons.foreach_get("area", area)
    if area.sum() <= 0:
        return 0.0
    rng = np.random.default_rng(seed)
    pick = rng.choice(nf, size=min(n_pts, nf * 3), replace=True, p=area / area.sum())
    dirs = rng.normal(size=(GEAR_RAYS, 3))
    seen = 0
    for i in pick.tolist():
        f = me.polygons[i]
        c = mw @ f.center
        nrm = (nm @ f.normal).normalized()
        out = False
        for k in range(GEAR_RAYS):
            d = nrm if k == 0 else (nrm + Vector(dirs[k].tolist()).normalized() * 0.9).normalized()
            if d.dot(nrm) <= 0.05:
                continue
            if tree.ray_cast(c + d * 1e-4, d, 1e6)[0] is None:
                out = True
                break
        seen += out
    return seen / len(pick)


def drop_hidden_gear(context, work, p):
    """Gear up: stowed gear parts that end up shut in behind closed gear
    doors inside the body are left out of the print (Chris, 30 Nov 2026).
    The doors themselves stay. A part counts as shut in when almost no ray
    from its surface reaches open space past the kept parts. Gear without
    doors, or that does not fit inside, stays visible and is kept."""
    from mathutils.bvhtree import BVHTree
    keep = cat_meshes(work, ["KEEP", "WEAPON"])
    gear_rx = re.compile(p.gear_asset_re, re.I)
    gear = [o for o in keep if o.get(GEAR_STOWED_PROP)
            and gear_rx.search(str(o.get("starbreaker_mesh_asset", "")))]
    if not gear:
        return []
    door_re = re.compile(GEAR_DOOR_RE, re.I)
    V, P, off = [], [], 0
    for o in keep:
        me = o.data
        mw = o.matrix_world
        V.extend([mw @ v.co for v in me.vertices])
        P.extend([[i + off for i in f.vertices] for f in me.polygons])
        off += len(me.vertices)
    tree = BVHTree.FromPolygons(V, P)
    # decide per gear leg (one gear asset): a leg whose surface is almost
    # all shut in goes as a whole, so no lone piston is left floating in
    # the bay; a leg that still shows stays whole (Cutlass)
    legs = {}
    for o in gear:
        name = str(o.get("spp_src", o.name)) + " " + str(o.get("starbreaker_mesh_asset", ""))
        if door_re.search(name):
            continue
        share = _seen_share(o, tree)
        o["spp_gear_seen"] = round(share, 4)
        a = np.empty(len(o.data.polygons)); o.data.polygons.foreach_get("area", a)
        area = float(a.sum()) * abs(o.matrix_world.determinant()) ** (2.0 / 3.0)
        legs.setdefault(str(o.get("starbreaker_mesh_asset", "")), []).append((o, share, area))
    dropped = []
    for leg, parts in legs.items():
        tot = sum(ar for _o, _s, ar in parts) or 1.0
        seen = sum(sh * ar for _o, sh, ar in parts) / tot
        for o, _sh, _ar in parts:
            o["spp_gear_leg_seen"] = round(seen, 4)
        if seen < GEAR_HIDDEN_VIS:
            for o, _sh, _ar in parts:
                o["spp_category"] = "GEAR"
                o["spp_reason"] = "stowed gear shut in behind its doors"
                move_to(o, work, "GEAR")
                dropped.append(o.name)
    return dropped


def _apply_part_transforms(work, p):
    """Move named parts by the hand-made world matrices in p.part_transforms
    (Chris placed the Gladiator wing feet by hand, 16 Dec 2026). Each part
    is moved once: the object remembers it was done."""
    txt = (getattr(p, "part_transforms", "") or "").strip()
    if not txt:
        return 0
    import json
    try:
        tr = json.loads(txt)
    except Exception:       # noqa: BLE001
        return 0
    n = 0
    for o in work.all_objects:
        if o.type != "MESH" or o.get("spp_part_moved"):
            continue
        m = tr.get(str(o.get("spp_src", o.name)))
        if not m:
            continue
        if isinstance(m, dict) and m.get("world"):
            o.matrix_world = Matrix(m["world"])     # placed by hand: absolute
        else:
            o.matrix_world = Matrix(m) @ o.matrix_world   # move on top of the pose
        o["spp_part_moved"] = True
        n += 1
    return n


def step_sort(context, work):
    p = context.scene.spp
    n_moved = _apply_part_transforms(work, p)
    rx = {
        "gear": re.compile(p.gear_asset_re, re.I),
        "int_asset": re.compile(p.internal_asset_re, re.I),
        "int_mat": re.compile(p.internal_mat_re, re.I),
        "comp": re.compile(p.component_asset_re, re.I),
        "dmg_name": re.compile(p.damage_name_re, re.I),
        "dmg_mat": re.compile(p.damage_mat_re, re.I),
        "weapon": re.compile(p.weapon_asset_re, re.I),
        "ladder": re.compile(p.ladder_name_re, re.I),
        "bay": re.compile(p.bay_name_re, re.I),
        "turret": re.compile(r"turret", re.I),
        "turret_hp": re.compile(r"hardpoint_turret", re.I),
        "leave_out": (re.compile(p.leave_out_re, re.I)
                      if getattr(p, "leave_out_re", "").strip() else None),
        "gear_out": (re.compile(p.gear_out_re, re.I)
                     if getattr(p, "gear_out_re", "").strip() else None),
        "keep": (re.compile(p.keep_re, re.I)
                 if getattr(p, "keep_re", "").strip() else None),
    }
    counts = {}
    for o in cat_meshes(work, ["STAGE"]):
        cat, why = classify_object(o, rx, p)
        o["spp_category"] = cat
        o["spp_reason"] = why
        move_to(o, work, cat)
        counts[cat] = counts.get(cat, 0) + 1
    shut_in = []
    if _gear_pose(p) == "UP" and getattr(p, "drop_shut_in_gear", True):
        shut_in = drop_hidden_gear(context, work, p)
        if shut_in:
            counts["KEEP"] = counts.get("KEEP", 0) - len(shut_in)
            counts["GEAR"] = counts.get("GEAR", 0) + len(shut_in)
    for cat in REMOVED_CATS:
        c = cat_collection(work, cat, create=False)
        if c and cat != "GEOM":
            set_excluded(context, c, True)
    for cat, flag in (("LADDER", p.remove_ladders), ("BAY", p.remove_bays)):
        c = cat_collection(work, cat, create=False)
        if c:
            set_excluded(context, c, flag)
    parts = [f"{CATS[k].replace('Removed - ', '').replace('Optional - ', '')}: {v}"
             for k, v in sorted(counts.items())]
    msg = "Sorted - " + ", ".join(parts)
    if shut_in:
        msg += (f" | {len(shut_in)} stowed gear parts shut in behind their doors "
                "left out")
    if n_moved:
        msg += f" | {n_moved} parts moved by this ship's part moves"
    return msg


# ---------------------------------------------------------------------------
# Step 5 - clean geometry
# ---------------------------------------------------------------------------

def _vg_mask(o):
    me = o.data
    mask = np.zeros(len(me.vertices), dtype=bool)
    gi = o.vertex_groups.find(DECAL_VG)
    if gi < 0:
        return mask
    for v in me.vertices:
        for g in v.groups:
            if g.group == gi:
                if g.weight > 0.5:
                    mask[v.index] = True
                break
    return mask


def mat_short(name):
    """The material's own name: the part after '_mtl_'. The part before it
    is the game file that holds the material, and some ships keep all their
    materials in a file named '..._decals' (MISC Razor: every hull material
    is misc_razor_decals_mtl_*), which made step 5 remove the whole hull."""
    i = name.lower().rfind("_mtl_")
    return name[i + 5:] if i >= 0 else name


# ---------------------------------------------------------------------------
# Game material data (StarBreaker *.materials.json)
# ---------------------------------------------------------------------------

MATDATA_DAMAGE_RE = re.compile(r"damage_internals|damage_structure|int_structure",
                               re.I)
_matdata = {"dir": None, "index": None, "files": {}, "verdict": {}}


def _matdata_dir(p):
    """The export's Data folder: the setting, else walk up from the open
    .blend (Packages/ship/<ship>/scene.blend -> <root>/Data)."""
    if p.sb_data_dir.strip():
        d = bpy.path.abspath(p.sb_data_dir)
        return d if os.path.isdir(d) else None
    if not bpy.data.filepath:
        return None
    d = os.path.dirname(bpy.data.filepath)
    for _i in range(5):
        cand = os.path.join(d, "Data")
        if os.path.isdir(os.path.join(cand, "Objects")):
            return cand
        up = os.path.dirname(d)
        if up == d:
            break
        d = up
    return None


def _matdata_reset(p):
    d = _matdata_dir(p)
    if d != _matdata["dir"]:
        _matdata.update(dir=d, index=None, files={}, verdict={})
    if d and _matdata["index"] is None:
        idx = {}
        for root, _dirs, files in os.walk(d):
            for f in files:
                fl = f.lower()
                if not fl.endswith(".materials.json"):
                    continue
                stem = fl[:-len(".materials.json")]
                m = re.match(r"(.*)_tex(\d+)$", stem)
                key, tex = (m.group(1), int(m.group(2))) if m else (stem, 0)
                old = idx.get(key)
                if old is None or tex < old[0]:
                    idx[key] = (tex, os.path.join(root, f))
        _matdata["index"] = {k: v[1] for k, v in idx.items()}
    return d


def _matdata_entry(name):
    """The submaterial entry for a Blender material name
    '<mtl stem>_mtl_<submaterial>_<NN>[.001]', or None."""
    idx = _matdata["index"]
    if not idx:
        return None
    n = re.sub(r"\.\d{3}$", "", name)
    i = n.lower().rfind("_mtl_")
    if i < 0:
        return None
    stem, sub = n[:i], re.sub(r"_\d+$", "", n[i + 5:])
    path = idx.get(stem.lower())
    if path is None:
        return None
    subs = _matdata["files"].get(path)
    if subs is None:
        subs = {}
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            for e in data.get("submaterials", []) or []:
                nm = str(e.get("submaterial_name") or "").lower()
                if nm and nm not in subs:
                    subs[nm] = e
        except (OSError, ValueError) as ex:
            print(f"Ship Print Prep: could not read {path}: {ex}")
        _matdata["files"][path] = subs
    return subs.get(sub.lower())


def _matdata_verdict(name):
    """'decal' (always removed), 'nokeep' (removed where tagged or checked:
    damaged-state insides and glow sheets), 'skin' (always kept) or None
    (no data: the name rules decide)."""
    v = _matdata["verdict"]
    if name in v:
        return v[name]
    e = _matdata_entry(name)
    res = None
    if e is not None:
        ff = e.get("decoded_feature_flags") or {}
        tokens = [str(t).upper() for t in (ff.get("tokens") or [])]
        tex = []
        for key in ("direct_textures", "texture_slots"):
            for t in e.get(key) or []:
                if isinstance(t, dict):
                    tex.append(str(t.get("source_path") or ""))
                    tex.append(str(t.get("export_path") or ""))
        shader = str(e.get("shader") or e.get("shader_family") or "")
        if shader.lower() == "meshdecal" or ff.get("has_decal") \
                or "DECAL" in tokens:
            res = "decal"
        elif MATDATA_DAMAGE_RE.search(" ".join(tex)):
            res = "nokeep"
        elif "ALPHAGLOW" in tokens:
            res = "nokeep"
        else:
            res = "skin"
    v[name] = res
    return res


def _slot_verdicts(o, p):
    """Per material slot (+1 spare): forced decal, forced skin, never keep."""
    n = len(o.data.materials)
    fd, fk, fn = [False] * (n + 1), [False] * (n + 1), [False] * (n + 1)
    if p.use_material_data and _matdata["index"]:
        for i, m in enumerate(o.data.materials):
            if m is None:
                continue
            v = _matdata_verdict(m.name)
            fd[i] = v == "decal"
            fk[i] = v == "skin"
            fn[i] = v == "nokeep"
    return fd, fk, fn


def _decal_check_keep(objs, p, dec_re, chk_re):
    """Faces whose material matches 'Decal if on top', and faces in the
    StarBreaker decal tag group, but not 'Decal material', are decals only
    where other surface lies just under them (a ray along the face's back
    side hits an untagged non-decal face within decal_under_mm). The rest is
    real skin and is kept: some exports tag the hull itself (ANVL Hornet F7A
    Mk2: hull_metal and pom_detail are all in the decal group). Returns
    {object name: face indices to keep} and the number of faces checked."""
    use_chk = chk_re is not None and p.use_decal_material
    nk_re = (re.compile(p.decal_nokeep_re, re.I)
             if p.decal_nokeep_re.strip() else None)
    use_vg = p.use_decal_group
    if not (use_chk or use_vg):
        return {}, 0
    V, P, todo = [], [], []
    vbase = 0
    for o in objs:
        me = o.data
        npoly = len(me.polygons)
        nv = len(me.vertices)
        names = [mat_short(m.name) if m else "" for m in me.materials]
        fd, fk, fn = _slot_verdicts(o, p)
        dec = [(bool(n and dec_re is not None and dec_re.search(n)) or a)
               and not b for n, a, b in zip(names, fd, fk)] + [False]
        nk = [bool(n and nk_re is not None and nk_re.search(n)) or c
              for n, c in zip(names, fn)] + [False]
        chk = [bool(use_chk and n and not d and not b and chk_re.search(n))
               for n, d, b in zip(names, dec, fk)] + [False]
        skin = list(fk[:len(names)]) + [False]
        mi = np.empty(npoly, dtype=np.int32)
        me.polygons.foreach_get("material_index", mi)
        mi = np.minimum(mi, len(dec) - 1)
        is_dec = np.array(dec, dtype=bool)[mi]
        if not p.use_decal_material:
            is_dec[:] = False
        is_chk = np.array(chk, dtype=bool)[mi]
        is_nk = np.array(nk, dtype=bool)[mi]
        is_skin = np.array(skin, dtype=bool)[mi]
        co = np.empty(nv * 3, dtype=np.float32)
        me.vertices.foreach_get("co", co)
        M = np.array(o.matrix_world, dtype=np.float64)
        w = co.reshape(-1, 3).astype(np.float64) @ M[:3, :3].T + M[:3, 3]
        ls = np.empty(npoly, dtype=np.int32)
        lt = np.empty(npoly, dtype=np.int32)
        me.polygons.foreach_get("loop_start", ls)
        me.polygons.foreach_get("loop_total", lt)
        lv = np.empty(len(me.loops), dtype=np.int32)
        me.loops.foreach_get("vertex_index", lv)
        if use_vg and npoly:
            vg = _vg_mask(o)
            if vg.any():
                is_chk |= (np.logical_and.reduceat(vg[lv], ls) & ~is_dec
                           & ~is_skin)
        lvl = (lv + vbase).tolist()
        lsl, ltl = ls.tolist(), lt.tolist()
        for f in np.nonzero(~is_dec & ~is_chk)[0].tolist():
            P.append(lvl[lsl[f]:lsl[f] + ltl[f]])
        V.extend(w.tolist())
        vbase += nv
        if is_chk.any():
            # 'never keep' faces stay decals: out of the tree, not tested
            fi = np.nonzero(is_chk & ~is_nk)[0]
        if is_chk.any() and len(fi):
            cen = np.empty(npoly * 3, dtype=np.float32)
            nor = np.empty(npoly * 3, dtype=np.float32)
            me.polygons.foreach_get("center", cen)
            me.polygons.foreach_get("normal", nor)
            cen = cen.reshape(-1, 3)[fi].astype(np.float64) @ M[:3, :3].T + M[:3, 3]
            try:
                N3 = np.linalg.inv(M[:3, :3]).T
            except np.linalg.LinAlgError:
                N3 = M[:3, :3]
            nor = nor.reshape(-1, 3)[fi].astype(np.float64) @ N3.T
            ln = np.linalg.norm(nor, axis=1)
            ok = ln > 1e-12
            nor[ok] /= ln[ok][:, None]
            todo.append((o, fi, cen, nor, ok))
    if not todo:
        return {}, 0
    tree = BVHTree.FromPolygons(V, P) if P else None
    dist = p.decal_under_mm / 1000.0
    eps = min(dist * 0.05, 0.0001)
    keep, n_chk = {}, 0
    for o, fi, cen, nor, ok in todo:
        n_chk += len(fi)
        under = np.zeros(len(fi), dtype=bool)
        if tree is not None:
            for j, (c, n, g) in enumerate(zip(cen.tolist(), nor.tolist(),
                                              ok.tolist())):
                if not g:
                    under[j] = True     # degenerate face: treat as a decal
                    continue
                cv, nv_ = Vector(c), Vector(n)
                if tree.ray_cast(cv + nv_ * eps, -nv_, dist + eps)[0] is not None:
                    under[j] = True
        if (~under).any():
            keep[o.name] = fi[~under]
    return keep, n_chk


def _analyse_object(o, p, dec_re, keep=None):
    me = o.data
    nv, npoly, nloop = len(me.vertices), len(me.polygons), len(me.loops)
    co = np.empty(nv * 3, dtype=np.float32)
    me.vertices.foreach_get("co", co)
    M = np.array(o.matrix_world, dtype=np.float64)
    w = co.reshape(-1, 3).astype(np.float64) @ M[:3, :3].T + M[:3, 3]
    ls = np.empty(npoly, dtype=np.int32)
    lt = np.empty(npoly, dtype=np.int32)
    mi = np.empty(npoly, dtype=np.int32)
    me.polygons.foreach_get("loop_start", ls)
    me.polygons.foreach_get("loop_total", lt)
    me.polygons.foreach_get("material_index", mi)
    lv = np.empty(nloop, dtype=np.int32)
    me.loops.foreach_get("vertex_index", lv)

    decal = np.zeros(npoly, dtype=bool)
    if p.use_decal_material:
        fd, fk, _fn = _slot_verdicts(o, p)
        flags = [(bool(m and dec_re.search(mat_short(m.name))) or a) and not b
                 for m, a, b in zip(me.materials, fd, fk)] + [False]
        decal |= np.array(flags, dtype=bool)[np.minimum(mi, len(flags) - 1)]
    damage = np.zeros(npoly, dtype=bool)
    if getattr(p, "remove_damage_faces", False) and p.damage_mat_re.strip():
        dm_re = re.compile(p.damage_mat_re, re.I)
        flags = [bool(m and dm_re.search(m.name)) for m in me.materials] + [False]
        damage = np.array(flags, dtype=bool)[np.minimum(mi, len(flags) - 1)]
        if damage.all():        # a whole damage part is step 4's business
            damage[:] = False
        decal_only = decal.copy()
        decal |= damage
    if p.use_decal_group:
        vg = _vg_mask(o)
        if vg.any():
            tagged = np.logical_and.reduceat(vg[lv], ls)
            fk = _slot_verdicts(o, p)[1]
            tagged &= ~np.array(fk, dtype=bool)[np.minimum(mi, len(fk) - 1)]
            decal |= tagged
    if keep is not None and len(keep):
        decal[keep] = False     # checked decal faces with nothing under them

    centres = np.add.reduceat(w[lv], ls, axis=0) / lt[:, None]
    if not damage.any():
        decal_only = decal
    rec = {"o": o, "w": w, "ls": ls, "lt": lt, "lv": lv, "decal": decal,
           "damage": damage & ~decal_only,
           "centres": centres, "npoly": npoly, "cands": []}
    nd_idx = np.nonzero(~decal)[0]
    rec["nd_idx"] = nd_idx
    if len(nd_idx) == 0:
        rec["local"] = np.zeros(0, dtype=np.int64)
        rec["n_islands"] = 0
        return rec

    # position-welded vertex ids
    q = np.round(w / WELD_EPS).astype(np.int64)
    _, first, vid = np.unique(q, axis=0, return_index=True, return_inverse=True)
    vid = vid.ravel()
    nu = len(first)
    lvid = vid[lv]
    lface = np.repeat(np.arange(npoly), lt)
    nd_loop = ~decal[lface]
    nxt = np.arange(nloop) + 1
    nxt[ls + lt - 1] = ls
    a = lvid[nd_loop]
    b = lvid[nxt][nd_loop]

    parent = list(range(nu))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for x, y in zip(a.tolist(), b.tolist()):
        rx_, ry_ = find(x), find(y)
        if rx_ != ry_:
            parent[ry_] = rx_
    roots = np.fromiter((find(i) for i in range(nu)), dtype=np.int64, count=nu)
    froot = roots[lvid[ls]]
    uroots, local, counts = np.unique(
        froot[nd_idx], return_inverse=True, return_counts=True)
    local = local.ravel()
    rec["local"] = local
    rec["n_islands"] = len(uroots)

    # boundary edges (used by exactly one non-decal face)
    ne = a != b
    lo = np.minimum(a, b)[ne]
    hi = np.maximum(a, b)[ne]
    uk, cnt = np.unique(lo * nu + hi, return_counts=True)
    bk = uk[cnt == 1]
    bverts = np.unique(np.concatenate([bk // nu, bk % nu]))
    bl = np.searchsorted(uroots, roots[bverts])
    bdict = {}
    for l_, v_ in zip(bl.tolist(), bverts.tolist()):
        bdict.setdefault(l_, []).append(v_)

    if p.remove_overlays:
        order = np.argsort(local, kind="stable")
        starts = np.concatenate([[0], np.cumsum(counts)])
        for l_, bv in bdict.items():
            n = int(counts[l_])
            if n > p.overlay_max_faces:
                continue
            faces = nd_idx[order[starts[l_]:starts[l_ + 1]]]
            rec["cands"].append((n, l_, faces, w[first[np.array(bv)]]))
    return rec


def step_geometry(context, work):
    p = context.scene.spp
    t0 = time.time()
    dec_re = re.compile(p.decal_mat_re, re.I) if p.decal_mat_re.strip() else None
    chk_re = (re.compile(p.decal_check_re, re.I)
              if p.decal_check_re.strip() else None)
    pats = [x for x in (p.decal_mat_re, p.decal_check_re) if x.strip()]
    any_re = (re.compile("|".join(f"(?:{x})" for x in pats), re.I) if pats
              else re.compile(r"(?!x)x"))
    objs = [o for o in active_meshes(work, p)
            if len(o.data.polygons) and not o.get("spp_removed_part")]
    md_msg = ""
    if p.use_material_data:
        d = _matdata_reset(p)
        if d and _matdata["index"]:
            seen = {m.name for o in objs for m in o.data.materials if m}
            vs = [_matdata_verdict(nm) for nm in seen]
            md_msg = (f", game material data for {sum(v is not None for v in vs)}"
                      f" of {len(vs)} materials ({vs.count('decal')} decal, "
                      f"{vs.count('nokeep')} damage/glow, {vs.count('skin')} skin)")
        else:
            md_msg = ", no game material data found (name rules used)"
    keep, n_chk = _decal_check_keep(objs, p, dec_re, chk_re)
    n_kept = sum(len(v) for v in keep.values())
    recs = [_analyse_object(o, p, any_re, keep.get(o.name)) for o in objs]

    overlay_faces = {}
    n_overlay_islands = 0
    if p.remove_overlays:
        V, P, gids = [], [], []
        vbase = gbase = 0
        for r in recs:
            V.extend(r["w"].tolist())
            lvl = (r["lv"] + vbase).tolist()
            lsl, ltl = r["ls"].tolist(), r["lt"].tolist()
            for f in r["nd_idx"].tolist():
                s = lsl[f]
                P.append(lvl[s:s + ltl[f]])
            gids.extend((r["local"] + gbase).tolist())
            r["gbase"] = gbase
            vbase += len(r["w"])
            gbase += r["n_islands"]
        tree = BVHTree.FromPolygons(V, P) if P else None
        tol = p.overlay_tol_mm / 1000.0
        flagged = set()

        def supported(pt, gid):
            for _loc, _n, idx, _d in tree.find_nearest_range(Vector(pt), tol):
                g = gids[idx]
                if g != gid and g not in flagged:
                    return True
            return False

        cands = []
        for ri, r in enumerate(recs):
            for n, l_, faces, bpts in r["cands"]:
                cands.append((n, ri, l_, faces, bpts))
        cands.sort(key=lambda c: c[0])
        for n, ri, l_, faces, bpts in cands:
            if tree is None:
                break
            r = recs[ri]
            gid = r["gbase"] + l_
            cs = r["centres"][faces[::max(1, len(faces) // 12)]]
            bs = bpts[::max(1, len(bpts) // 12)]
            if all(supported(c, gid) for c in cs) and \
                    all(supported(b, gid) for b in bs):
                flagged.add(gid)
                overlay_faces.setdefault(ri, []).append(faces)
                n_overlay_islands += 1

    geom = cat_collection(work, "GEOM")
    n_dec = n_ovl = n_obj = n_dmg = 0
    for ri, r in enumerate(recs):
        o = r["o"]
        me = o.data
        reason = np.zeros(r["npoly"], dtype=np.int32)
        reason[r["decal"]] = REASON_DECAL
        reason[r["damage"]] = REASON_DAMAGE
        for faces in overlay_faces.get(ri, []):
            reason[faces] = REASON_OVERLAY
        mask = reason > 0
        if not mask.any():
            continue
        n_obj += 1
        n_dec += int((reason == REASON_DECAL).sum())
        n_ovl += int((reason == REASON_OVERLAY).sum())
        n_dmg += int((reason == REASON_DAMAGE).sum())
        attr = me.attributes.get(REASON_ATTR)
        if attr is None:
            attr = me.attributes.new(REASON_ATTR, "INT", "FACE")
        attr.data.foreach_set("value", reason)

        rm = me.copy()
        bm = bmesh.new()
        bm.from_mesh(rm)
        bm.faces.ensure_lookup_table()
        kill = [f for f in bm.faces if not mask[f.index]]
        if kill:
            bmesh.ops.delete(bm, geom=kill, context="FACES")
        bm.to_mesh(rm)
        bm.free()
        ro = bpy.data.objects.new(o.name + " [removed]", rm)
        ro.matrix_world = o.matrix_world.copy()
        ro["spp_removed_part"] = True
        ro["spp_parent"] = o.name
        for k in ("spp_src",):
            if k in o:
                ro[k] = o[k]
        geom.objects.link(ro)

        bm = bmesh.new()
        bm.from_mesh(me)
        bm.faces.ensure_lookup_table()
        kill = [f for f in bm.faces if mask[f.index]]
        bmesh.ops.delete(bm, geom=kill, context="FACES")
        bm.to_mesh(me)
        bm.free()
        me.update()
        o["spp_removed_decal"] = int((reason == REASON_DECAL).sum())
        o["spp_removed_overlay"] = int((reason == REASON_OVERLAY).sum())
        o["spp_removed_damage"] = int((reason == REASON_DAMAGE).sum())
    set_excluded(context, geom, True)
    return (f"Geometry: removed {n_dec} decal faces, {n_dmg} built-in damage "
            f"faces and {n_ovl} overlay faces "
            f"({n_overlay_islands} sheets) from {n_obj} objects"
            + (f", kept {n_kept} of {n_chk} 'decal if on top' or decal-tagged "
               f"faces as hull skin (nothing under them)" if n_chk else "")
            + md_msg
            + f" in {time.time() - t0:.1f}s")


# ---------------------------------------------------------------------------
# Step 6 - modifiers
# ---------------------------------------------------------------------------

def step_modifiers(context, work):
    p = context.scene.spp
    n_disp = n_wn = n_weld = n_other = 0
    for o in active_meshes(work, p):
        for m in list(o.modifiers):
            if m.type == "DISPLACE" and (m.vertex_group == DECAL_VG
                                         or "decal" in m.name.lower()):
                o.modifiers.remove(m)
                n_disp += 1
            elif m.type == "WEIGHTED_NORMAL":
                o.modifiers.remove(m)
                n_wn += 1
            elif m.type == "WELD" and p.apply_weld:
                dist = m.merge_threshold
                bm = bmesh.new()
                bm.from_mesh(o.data)
                bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=dist)
                bm.to_mesh(o.data)
                bm.free()
                o.data.update()
                o.modifiers.remove(m)
                n_weld += 1
            else:
                n_other += 1
    msg = (f"Modifiers: removed {n_disp} decal offsets and {n_wn} weighted "
           f"normals, applied {n_weld} welds")
    if n_other:
        msg += f"; {n_other} other modifiers left in place"
    return msg


def _method_changed(p):
    # Remesh needs thickening to be printable; Original geometry grows thin
    # parts itself and a thickened core makes it slow and heavy
    p.manifold_wall_mode = "NONE" if p.manifold_method == "ORIGINAL" else "THIN"


# ---------------------------------------------------------------------------
# Memory, save reminder and error reports (v0.11.24)
# ---------------------------------------------------------------------------

ISSUES_URL = "https://github.com/duxluxvitae/ship-print-prep/issues/new"
ERROR_TEXT = "Ship Print Prep error report"
# step 7 memory estimate (GB): base + per million source triangles + per
# million core voxels (res^3 / 1e6 scaled by the ship's shape); calibrated
# on Chris's ships, see _mem_estimate
MEM_BASE_GB = 1.5
MEM_PER_MTRI_GB = 1.2
MEM_PER_MVOX_GB = 0.012
# Auto-tune runs, refitted 17 Dec 2026 on the 24m/24n runs (12 ships,
# 0.27-1.31 M source triangles, peak 4.2-16.3 GB): typical = base +
# per-M-tris sits near the middle; the upper figure is typical + spread and
# covered every one of them (largest overshoot of typical +5.8 GB, Inferno
# at res 1000). Older 3-round searches (Terrapin/Guardian 24l, ~24 GB) ran
# before the time limit existed.
MEM_AUTO_BASE_GB = 3.0
MEM_AUTO_PER_MTRI_GB = 9.0
MEM_AUTO_KNEE_MTRI = 2.0       # above this many M source triangles ...
MEM_AUTO_PER_MTRI_HI_GB = 4.0  # ... each extra M adds only this much
MEM_AUTO_SPREAD_GB = 8.0
# refitted 17 Dec 2026 on the 24m-rc1 runs (21 ships, 0.27-4.07 M source
# tris): Perseus 3.3 M peaked at 27.9 GB, Polaris 4.1 M at 29.3 GB, where the
# straight line said 36 and 44; largest overshoot of typical +6.3 (Inferno)
LONG_OPS = {"spp.make_manifold", "spp.build", "spp.auto7", "spp.find_seal7",
            "spp.find_res7", "spp.find_reduce7", "spp.simple_make",
            "spp.run_all"}


def _mem_info():
    """(total GB, free GB, this Blender now GB, this Blender peak GB); any
    value None when the system does not tell."""
    import sys as _sys
    tot = free = cur = peak = None
    try:
        if _sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            class MS(ctypes.Structure):
                _fields_ = [("dwLength", wintypes.DWORD),
                            ("dwMemoryLoad", wintypes.DWORD),
                            ("ullTotalPhys", ctypes.c_ulonglong),
                            ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong),
                            ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong),
                            ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            ms = MS()
            ms.dwLength = ctypes.sizeof(MS)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                tot, free = ms.ullTotalPhys / 2**30, ms.ullAvailPhys / 2**30

            class PMC(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD),
                            ("PageFaultCount", wintypes.DWORD),
                            ("PeakWorkingSetSize", ctypes.c_size_t),
                            ("WorkingSetSize", ctypes.c_size_t),
                            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                            ("PagefileUsage", ctypes.c_size_t),
                            ("PeakPagefileUsage", ctypes.c_size_t)]
            pm = PMC()
            pm.cb = ctypes.sizeof(PMC)
            k32 = ctypes.windll.kernel32
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            fn = getattr(k32, "K32GetProcessMemoryInfo", None)
            if fn is not None:
                fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
                if fn(k32.GetCurrentProcess(), ctypes.byref(pm), pm.cb):
                    cur = pm.WorkingSetSize / 2**30
                    peak = pm.PeakWorkingSetSize / 2**30
        elif os.path.exists("/proc/meminfo"):
            mi = {}
            for line in open("/proc/meminfo"):
                k_, v_ = line.split(":", 1)
                mi[k_] = float(v_.split()[0]) / 2**20
            tot, free = mi.get("MemTotal"), mi.get("MemAvailable")
            for line in open("/proc/self/status"):
                if line.startswith("VmRSS:"):
                    cur = float(line.split()[1]) / 2**20
                elif line.startswith("VmHWM:"):
                    peak = float(line.split()[1]) / 2**20
        else:                                   # macOS: total only
            import subprocess as _sp
            tot = int(_sp.run(["sysctl", "-n", "hw.memsize"], capture_output=True,
                              text=True, timeout=2).stdout.strip()) / 2**30
    except Exception:       # noqa: BLE001 - memory info is only a hint
        pass
    return tot, free, cur, peak


def _mem_estimate(context):
    """Rough peak memory (GB) step 7 adds for the current settings, the
    kept triangle count and the core voxel count. None before step 1."""
    p = context.scene.spp
    if not p.work:
        return None, 0, 0
    try:
        hull, weap = build_groups(p.work, p)
    except Exception:       # noqa: BLE001
        return None, 0, 0
    objs = hull + weap
    if not objs:
        return None, 0, 0
    tris = 0
    for o in objs:
        me = o.data
        tris += len(me.loops) - 2 * len(me.polygons)
    mn, mx = world_bounds(objs)
    size = np.maximum(np.array(mx - mn, dtype=float), 1e-9)
    vox = size.max() / max(p.manifold_res, 1)
    mvox = float(np.prod(size / vox)) / 1e6
    if getattr(p, "auto7_on_build", False):
        mt = tris / 1e6
        est = (MEM_AUTO_BASE_GB
               + MEM_AUTO_PER_MTRI_GB * min(mt, MEM_AUTO_KNEE_MTRI)
               + MEM_AUTO_PER_MTRI_HI_GB * max(mt - MEM_AUTO_KNEE_MTRI, 0.0))
    else:
        est = MEM_BASE_GB + MEM_PER_MTRI_GB * tris / 1e6 + MEM_PER_MVOX_GB * mvox
    return est, tris, mvox


def _long_step_warnings(context, idname):
    """Lines for the 'before a long step' dialog; empty = nothing to say."""
    p = context.scene.spp
    if idname == "spp.run_all" and not (p.do_manifold or p.do_build):
        return []
    lines = []
    tot, free, cur, _pk = _mem_info()
    est, tris, _mv = _mem_estimate(context)
    heavy = idname not in ("spp.build",) and not (
        idname == "spp.simple_make" and p.simple_route == "BUILD")
    if est is not None and heavy:
        auto = getattr(p, "auto7_on_build", False)
        hi = est + MEM_AUTO_SPREAD_GB if auto else est
        if auto:
            lines.append(f"Step 7 with auto-tune usually needs about {est:.0f} GB "
                         f"of memory, and can reach {hi:.0f} GB "
                         f"({tris / 1e6:.1f} M triangles).")
        else:
            lines.append(f"Step 7 may need about {est:.0f} GB of memory "
                         f"({tris / 1e6:.1f} M triangles, resolution {p.manifold_res}).")
        if free is not None:
            lines.append(f"Free now: {free:.0f} GB of {tot:.0f} GB.")
            if hi > free * 0.9:
                lines.append("!That is more than is free: Blender may run "
                             "out of memory and close.")
                lines.append("!Close other programs, lower 'Resolution', "
                             "or turn off 'Fuse into one solid'.")
    if not bpy.data.filepath:
        lines.append("!This file has never been saved. Save it first "
                     "(File > Save As), so a crash doesn't lose your work.")
    elif bpy.data.is_dirty:
        lines.append("The file has unsaved changes.")
    lines.append("Blender stops responding until the step is done "
                 "(minutes on big ships). Progress shows in the status bar.")
    return lines


def _write_error_report(context, idname, tb):
    """Put everything needed to reproduce a failure into a text block and
    flag it for the panel. Returns the report text."""
    import platform
    p = context.scene.spp
    tot, free, cur, peak = _mem_info()
    ver = ".".join(str(v) for v in bl_info["version"])
    lines = ["Ship Print Prep error report",
             f"Add-on: {ver}",
             f"Blender: {bpy.app.version_string}",
             f"System: {platform.platform()}",
             f"Time: {time.strftime('%Y-%m-%d %H:%M:%S')}",
             f"Button: {idname}"]
    if tot is not None:
        f_ = lambda v: "?" if v is None else f"{v:.1f}"   # noqa: E731
        lines.append(f"Memory GB: total {f_(tot)}, free {f_(free)}, "
                     f"Blender now {f_(cur)}, Blender peak {f_(peak)}")
    try:
        if p.source:
            n = sum(1 for o in p.source.all_objects if o.type == "MESH")
            lines.append(f"Source collection: {p.source.name} ({n} meshes)")
        est, tris, mvox = _mem_estimate(context)
        if est is not None:
            lines.append(f"Kept triangles: {tris}, core voxels {mvox:.0f} M, "
                         f"step 7 memory estimate {est:.1f} GB")
    except Exception:       # noqa: BLE001
        pass
    lines += ["", "Error:", tb.rstrip(), "", "Last report:", p.last_report or "-",
              "", "Settings:"]
    for prop in p.bl_rna.properties:
        k_ = prop.identifier
        if k_ in ("rna_type", "last_report", "color_groups", "filaments"):
            continue
        try:
            v = getattr(p, k_)
        except Exception:   # noqa: BLE001
            continue
        if isinstance(v, (bool, int, float, str)):
            lines.append(f"  {k_} = {v!r}")
        elif hasattr(v, "name"):
            lines.append(f"  {k_} = {v.name!r}")
    text = "\n".join(lines)
    tx = bpy.data.texts.get(ERROR_TEXT) or bpy.data.texts.new(ERROR_TEXT)
    tx.clear()
    tx.write(text)
    p.error_pending = True
    print(text)
    return text


def _guard_execute(cls):
    """Wrap an operator's execute so an unexpected error becomes an error
    report the user can copy, not just a Python traceback in the console."""
    fn = cls.execute
    if getattr(fn, "_spp_guarded", False):
        return

    def execute(self, context):
        if type(self).bl_idname in LONG_OPS and getattr(self, "_spp_asked", False):
            p = context.scene.spp
            if p.save_before_long and bpy.data.filepath and bpy.data.is_dirty:
                try:
                    bpy.ops.wm.save_mainfile()
                except Exception as e:      # noqa: BLE001 - go on unsaved
                    print("Ship Print Prep: save before the step failed:", e)
        try:
            return fn(self, context)
        except Exception:   # noqa: BLE001 - reported to the user below
            import traceback
            tb = traceback.format_exc()
            _write_error_report(context, type(self).bl_idname, tb)
            last = tb.strip().splitlines()[-1][:160]
            msg = (f"{type(self).bl_label} failed: {last}. Click 'Copy Error "
                   "Report' at the top of the Ship Prep panel and paste it "
                   "into a GitHub issue")
            try:
                context.scene.spp.last_report = msg
            except Exception:   # noqa: BLE001
                pass
            self.report({"ERROR"}, msg)
            return {"CANCELLED"}
    execute._spp_guarded = True
    cls.execute = execute
    if cls.bl_idname in LONG_OPS \
            and not hasattr(cls, "invoke"):
        cls.invoke = _long_invoke
        cls.draw = _long_draw


def _long_invoke(self, context, event):
    p = context.scene.spp
    lines = _long_step_warnings(context, self.bl_idname) if p.ask_before_long else []
    if not lines:
        return self.execute(context)
    self._spp_asked = True
    self._spp_lines = lines
    return context.window_manager.invoke_props_dialog(self, width=480)


def _long_draw(self, context):
    p = context.scene.spp
    col = self.layout.column(align=True)
    for line in getattr(self, "_spp_lines", None) or \
            _long_step_warnings(context, self.bl_idname):
        row = col.row()
        if line.startswith("!"):
            row.alert = True
            row.label(text=line[1:], icon="ERROR")
        else:
            row.label(text=line)
    if bpy.data.filepath:
        self.layout.prop(p, "save_before_long")
    self.layout.prop(p, "ask_before_long", text="Show this before long steps")


class SPP_OT_copy_error_report(bpy.types.Operator):
    bl_idname = "spp.copy_error_report"
    bl_label = "Copy Error Report"
    bl_description = ("Copy the report of the last error to the clipboard, "
                      "to paste into a GitHub issue")

    def execute(self, context):
        tx = bpy.data.texts.get(ERROR_TEXT)
        if tx is None:
            self.report({"WARNING"}, "No error report")
            return {"CANCELLED"}
        context.window_manager.clipboard = tx.as_string()
        self.report({"INFO"}, "Error report copied. Paste it into a new "
                              "issue on GitHub (Report on GitHub button)")
        return {"FINISHED"}


class SPP_OT_open_issues(bpy.types.Operator):
    bl_idname = "spp.open_issues"
    bl_label = "Report on GitHub"
    bl_description = "Open a new issue for Ship Print Prep on GitHub"

    def execute(self, context):
        bpy.ops.wm.url_open(url=ISSUES_URL)
        return {"FINISHED"}


class SPP_OT_dismiss_error(bpy.types.Operator):
    bl_idname = "spp.dismiss_error"
    bl_label = "Dismiss"
    bl_description = "Hide the error box (the report stays in the Text Editor)"

    def execute(self, context):
        context.scene.spp.error_pending = False
        return {"FINISHED"}


# ---------------------------------------------------------------------------
# Operators
# ---------------------------------------------------------------------------

def _finish(op, context, msg):
    context.scene.spp.last_report = msg
    if getattr(context.scene.spp, "print_preview", False):
        try:
            update_print_preview(context)
        except Exception as e:
            print("Ship Print Prep: print position preview:", e)
    print("Ship Print Prep:", msg)
    op.report({"INFO"}, msg)
    return {"FINISHED"}


class SPP_OT_prepare(bpy.types.Operator):
    bl_idname = "spp.prepare"
    bl_label = "1. Working Copy + Metadata"
    bl_description = ("Copy the source collection into a working collection "
                      "(local, single-user) and record StarBreaker metadata. "
                      "The source is never modified")
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        if context.scene.spp.source is None:
            self.report({"ERROR"}, "Pick the source collection first")
            return {"CANCELLED"}
        if context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        return _finish(self, context, step_prepare(context))


class _WorkOp:
    bl_options = {"REGISTER", "UNDO"}
    step = None

    def execute(self, context):
        work = need_work(self, context)
        if work is None:
            return {"CANCELLED"}
        if context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        return _finish(self, context, type(self).step(context, work))


class SPP_OT_empties(_WorkOp, bpy.types.Operator):
    bl_idname = "spp.clear_empties"
    bl_label = "2. Clear Empties (Keep Transforms)"
    bl_description = "Unparent every mesh keeping its position, then remove all empties"
    step = staticmethod(step_empties)


class SPP_OT_hidden(_WorkOp, bpy.types.Operator):
    bl_idname = "spp.remove_hidden"
    bl_label = "3. Remove Hidden"
    bl_description = "Move meshes that were hidden in the import to 'Removed - Hidden'"
    step = staticmethod(step_hidden)


class SPP_OT_sort(_WorkOp, bpy.types.Operator):
    bl_idname = "spp.sort_objects"
    bl_label = "4. Sort Objects"
    bl_description = ("Sort meshes into Keep / Landing gear / Internal / "
                      "Components / Damaged / Optional using StarBreaker asset "
                      "paths, then names and materials")
    step = staticmethod(step_sort)


class SPP_OT_geometry(_WorkOp, bpy.types.Operator):
    bl_idname = "spp.clean_geometry"
    bl_label = "5. Clean Geometry"
    bl_description = ("Per face: split tagged decals and overlay sheets out of "
                      "every kept object into 'Removed - Geometry'")
    step = staticmethod(step_geometry)


class SPP_OT_modifiers(_WorkOp, bpy.types.Operator):
    bl_idname = "spp.finalize_modifiers"
    bl_label = "6. Finalize Modifiers"
    bl_description = ("Remove the StarBreaker decal offset and weighted normal "
                      "modifiers and apply the weld")
    step = staticmethod(step_modifiers)


class SPP_OT_run_all(bpy.types.Operator):
    bl_idname = "spp.run_all"
    bl_label = "Run Ticked Steps"
    bl_description = "Run every ticked step in order"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        p = context.scene.spp
        if p.source is None:
            self.report({"ERROR"}, "Pick the source collection first")
            return {"CANCELLED"}
        if context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        msgs = []
        if p.do_prepare:
            msgs.append(step_prepare(context))
        work = need_work(self, context)
        if work is None:
            return {"CANCELLED"}
        for flag, fn in ((p.do_empties, step_empties), (p.do_hidden, step_hidden),
                         (p.do_sort, step_sort), (p.do_geometry, step_geometry),
                         (p.do_modifiers, step_modifiers),
                         (p.do_manifold, step_manifold),
                         (p.do_build, step_build),
                         (p.do_check, step_check_prints),
                         (p.do_colors, step_colors)):
            if flag:
                msgs.append(fn(context, work))
        for m in msgs:
            print("Ship Print Prep:", m)
        p.last_report = " | ".join(msgs)
        self.report({"INFO"}, f"Ran {len(msgs)} steps - see the report in the panel")
        return {"FINISHED"}


def _simple_route_changed(p):
    # step 10 paints the model Simple mode just built
    p.color_target = "MANIFOLD" if p.simple_route == "MANIFOLD" else "PRINT"


class SPP_OT_simple_make(bpy.types.Operator):
    bl_idname = "spp.simple_make"
    bl_label = "Make Printable Model"
    bl_description = ("Run steps 1-6 (working copy, empties, hidden, sort, "
                      "geometry, modifiers) and then step 7 or step 8, "
                      "whichever is picked. Uses the current settings of "
                      "every step")
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        p = context.scene.spp
        if p.source is None:
            self.report({"ERROR"}, "Pick the source collection first")
            return {"CANCELLED"}
        if context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        msgs = [step_prepare(context)]
        work = need_work(self, context)
        if work is None:
            return {"CANCELLED"}
        last = step_manifold if p.simple_route == "MANIFOLD" else step_build
        for fn in (step_empties, step_hidden, step_sort, step_geometry,
                   step_modifiers, last):
            msgs.append(fn(context, work))
        _simple_route_changed(p)
        for m in msgs:
            print("Ship Print Prep:", m)
        return _finish(self, context, " | ".join(msgs))


class SPP_OT_purge(bpy.types.Operator):
    bl_idname = "spp.purge_removed"
    bl_label = "Delete Everything Marked Removed"
    bl_description = ("Permanently delete the 'Removed - ...' collections of the "
                      "working copy (the source import is not affected)")
    bl_options = {"REGISTER", "UNDO"}

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        work = need_work(self, context)
        if work is None:
            return {"CANCELLED"}
        p = context.scene.spp
        cats = list(REMOVED_CATS)
        if p.remove_ladders:
            cats.append("LADDER")
        if p.remove_bays:
            cats.append("BAY")
        n = 0
        for cat in cats:
            c = cat_collection(work, cat, create=False)
            if c:
                n += len(c.objects)
                remove_collection_tree(c)
        return _finish(self, context, f"Deleted {n} removed objects")


# ---------------------------------------------------------------------------
# UI
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Steps 7 and 8 - manifold and printable model
# ---------------------------------------------------------------------------

def world_bounds(objs):
    mn = np.full(3, 1e18)
    mx = -mn
    for o in objs:
        M = np.array(o.matrix_world, dtype=np.float64)
        bb = np.array([list(c) for c in o.bound_box]) @ M[:3, :3].T + M[:3, 3]
        mn = np.minimum(mn, bb.min(0))
        mx = np.maximum(mx, bb.max(0))
    return mn, mx


def print_numbers(p, objs):
    mn, mx = world_bounds(objs)
    length = float((mx - mn).max())
    mm_per_unit = p.target_length_mm / max(length, 1e-9)
    if p.printer_type == "FDM":
        line = p.line_width_mm or p.nozzle_mm * 1.05
        wall = line * p.min_perimeters
        detail = p.detail_mm or p.nozzle_mm / 2.0
    else:
        wall = p.resin_min_wall_mm
        line = wall / 2.0
        detail = p.detail_mm or max(p.resin_pixel_mm * 2.0, 0.1)
    detail = min(detail, wall / 3.0)
    detail = max(detail, p.target_length_mm / 3000.0)
    return {"length": length, "mm_per_unit": mm_per_unit,
            "wall_mm": wall, "line_mm": line, "detail_mm": detail}


RECOMMEND_SHARE = 0.99    # share of the ship (by part length) that prints at its own shape
_RECOMMEND_CACHE = {}


def recommend_print_size(objs, min_feature_mm):
    """Smallest print length (mm) at which the parts making up
    RECOMMEND_SHARE of the ship, counted by each part's length, are at
    least min_feature_mm across their middle size: big enough to print at
    their own shape, without being grown into blobs. Returns
    {"length_mm", "needs"} (needs: sorted print length each part needs),
    or None. Cached until the parts or the minimum feature change."""
    objs = [o for o in objs if o.type == "MESH"]
    if not objs or min_feature_mm <= 0.0:
        return None
    key = (len(objs), objs[0].name, objs[-1].name, round(min_feature_mm, 4))
    hit = _RECOMMEND_CACHE.get(key)
    if hit is not None:
        return hit
    mn, mx = world_bounds(objs)
    length = float((mx - mn).max())
    if not np.isfinite(length) or length <= 0.0:
        return None
    need, wt = [], []
    for o in objs:
        e = np.sort(np.abs(np.array(o.dimensions, dtype=np.float64)))
        if not np.all(np.isfinite(e)) or e[2] <= 0.0:
            continue
        need.append(min_feature_mm * length / max(e[1], 1e-9))
        wt.append(e[2])
    if not need:
        return None
    need, wt = np.array(need), np.array(wt)
    o = np.argsort(need)
    cum = np.cumsum(wt[o]) / wt.sum()
    i = min(int(np.searchsorted(cum, RECOMMEND_SHARE)), len(o) - 1)
    rec = float(np.ceil(need[o][i] / 10.0) * 10.0)
    out = {"length_mm": min(max(rec, 10.0), 2000.0), "needs": need[o]}
    _RECOMMEND_CACHE.clear()
    _RECOMMEND_CACHE[key] = out
    return out


def build_groups(work, p):
    hull_cats = [c for c in active_cats(p) if c != "WEAPON"]
    hull = [o for o in cat_meshes(work, hull_cats) if len(o.data.polygons)]
    weap = [o for o in cat_meshes(work, ["WEAPON"]) if len(o.data.polygons)]
    return hull, weap


def mesh_from_arrays(name, V, LV, LS):
    me = bpy.data.meshes.new(name)
    me.vertices.add(len(V))
    me.vertices.foreach_set("co", np.ascontiguousarray(V, dtype=np.float32).ravel())
    me.loops.add(len(LV))
    me.loops.foreach_set("vertex_index", np.ascontiguousarray(LV, dtype=np.int32))
    me.polygons.add(len(LS))
    me.polygons.foreach_set("loop_start", np.ascontiguousarray(LS, dtype=np.int32))
    me.update(calc_edges=True)
    return me


def mesh_arrays(me):
    nv, npoly, nloop = len(me.vertices), len(me.polygons), len(me.loops)
    co = np.empty(nv * 3, dtype=np.float32)
    me.vertices.foreach_get("co", co)
    lv = np.empty(nloop, dtype=np.int32)
    me.loops.foreach_get("vertex_index", lv)
    ls = np.empty(npoly, dtype=np.int32)
    me.polygons.foreach_get("loop_start", ls)
    lt = np.diff(np.append(ls, nloop)).astype(np.int32)
    return co.reshape(-1, 3), lv, ls, lt


def joined_mesh(objs, name):
    Vs, LVs, LSs = [], [], []
    vbase = lbase = 0
    for o in objs:
        V, lv, ls, _lt = mesh_arrays(o.data)
        M = np.array(o.matrix_world, dtype=np.float64)
        Vs.append((V.astype(np.float64) @ M[:3, :3].T + M[:3, 3]).astype(np.float32))
        LVs.append(lv + vbase)
        LSs.append(ls + lbase)
        vbase += len(V)
        lbase += len(lv)
    return mesh_from_arrays(name, np.concatenate(Vs), np.concatenate(LVs),
                            np.concatenate(LSs))


def eval_nodes(context, me, build):
    """Run a throw-away geometry-node tree on a mesh and return the result."""
    ob = bpy.data.objects.new("spp_tmp", me)
    context.scene.collection.objects.link(ob)
    ng = bpy.data.node_groups.new("spp_tmp", "GeometryNodeTree")
    ng.interface.new_socket("Geometry", in_out="INPUT",
                            socket_type="NodeSocketGeometry")
    ng.interface.new_socket("Geometry", in_out="OUTPUT",
                            socket_type="NodeSocketGeometry")
    gi = ng.nodes.new("NodeGroupInput")
    go = ng.nodes.new("NodeGroupOutput")
    out = build(ng, gi.outputs[0])
    isl = ng.nodes.new("GeometryNodeInputMeshIsland")
    st = ng.nodes.new("GeometryNodeStoreNamedAttribute")
    st.data_type = "INT"
    st.domain = "FACE"
    st.inputs["Name"].default_value = "spp_isl"
    ng.links.new(out, st.inputs["Geometry"])
    ng.links.new(isl.outputs["Island Index"], st.inputs["Value"])
    ng.links.new(st.outputs["Geometry"], go.inputs[0])
    md = ob.modifiers.new("spp", "NODES")
    md.node_group = ng
    try:
        dg = context.evaluated_depsgraph_get()
        ev = ob.evaluated_get(dg)
        res = bpy.data.meshes.new_from_object(
            ev, preserve_all_data_layers=True, depsgraph=dg)
    finally:
        bpy.data.objects.remove(ob)
        bpy.data.node_groups.remove(ng)
    return res


def island_volumes(me):
    V, lv, ls, lt = mesh_arrays(me)
    npoly = len(ls)
    isl = np.zeros(npoly, dtype=np.int32)
    attr = me.attributes.get("spp_isl")
    if attr is not None and npoly:
        attr.data.foreach_get("value", isl)
    if npoly == 0:
        return V, lv, ls, lt, isl, np.zeros(0)
    Vd = V.astype(np.float64)
    Vd -= Vd.mean(0)
    v0 = Vd[lv[ls]]
    vol = np.zeros(npoly)
    for k in range(1, int(lt.max()) - 1):
        m = lt > k + 1
        a = Vd[lv[ls[m] + k]]
        b = Vd[lv[ls[m] + k + 1]]
        vol[m] += np.einsum("ij,ij->i", v0[m], np.cross(a, b))
    ivol = np.bincount(isl, weights=vol) / 6.0
    return V, lv, ls, lt, isl, ivol


def drop_cavities(me, name):
    """Delete inward-facing shells (enclosed cavities) so the model is solid."""
    V, lv, ls, lt, isl, ivol = island_volumes(me)
    keep = (ivol > 0)[isl]
    lmask = np.repeat(keep, lt)
    used, lv2 = np.unique(lv[lmask], return_inverse=True)
    lt2 = lt[keep]
    ls2 = np.concatenate([[0], np.cumsum(lt2)[:-1]]) if len(lt2) else np.zeros(0)
    out = mesh_from_arrays(name, V[used], lv2.ravel(), ls2)
    return out, int((ivol < 0).sum())


def mesh_report(me, mm_per_unit):
    V, lv, ls, lt, isl, ivol = island_volumes(me)
    nloop = len(lv)
    if nloop == 0:
        return {"faces": 0, "bad_edges": 0, "parts": 0, "cavities": 0, "cm3": 0.0}
    nxt = np.arange(nloop) + 1
    nxt[ls + lt - 1] = ls
    a = lv.astype(np.int64)
    b = lv[nxt].astype(np.int64)
    key = np.minimum(a, b) * (len(V) + 1) + np.maximum(a, b)
    _, cnt = np.unique(key, return_counts=True)
    return {"faces": len(ls), "bad_edges": int((cnt != 2).sum()),
            "parts": int((ivol > 0).sum()), "cavities": int((ivol < 0).sum()),
            "cm3": float(ivol.sum()) * mm_per_unit ** 3 / 1000.0}


def build_solid(context, objs, name, voxel, half, seal, hwall, simplify,
                mm_per_unit, thin_only=False, prog=None):
    """Volumetric build (all sizes in scene units).
    Pass 1: every surface becomes a skin (plus the seal radius), which closes
    open panels and small gaps. Enclosed cavities are then deleted so the
    inside is solid.
    Pass 2: shrink back by the seal radius, thicken, optionally hollow to a
    wall of 'hwall' (0 = solid), and mesh the result.

    Thickening, thin_only=False: the skin is 'half' thick on each side, so
    every surface of the model moves outward by 'half'.
    Thickening, thin_only=True: the skin is one voxel, which is taken off
    again, so thick parts keep their true surface. Parts thinner than the
    minimum wall (2 x half) are found by eroding and re-growing the solid
    (whatever does not survive is thin) and only those are grown, in two
    bands so that nearly-thick-enough parts grow less than paper-thin ones."""
    hollow = hwall > 0
    thin_only = thin_only and half > voxel * 1.05
    skin_half = voxel if thin_only else half
    thr = skin_half + seal
    band1 = int(np.ceil(thr / voxel)) + 3
    reach = max(hwall if hollow else 0.0,
                half * 1.7 + 3 * voxel if thin_only else 0.0)
    band2 = int(np.ceil((seal + reach) / voxel)) + 3

    def skin(ng, geo):
        a = ng.nodes.new("GeometryNodeMeshToSDFGrid")
        ng.links.new(geo, a.inputs["Mesh"])
        a.inputs["Voxel Size"].default_value = voxel
        a.inputs["Band Width"].default_value = band1
        c = ng.nodes.new("GeometryNodeGridToMesh")
        ng.links.new(a.outputs[0], c.inputs["Grid"])
        c.inputs["Threshold"].default_value = thr
        c.inputs["Adaptivity"].default_value = 0.0
        return c.outputs[0]

    def finish(ng, geo):
        def offset(grid, dist):
            n = ng.nodes.new("GeometryNodeSDFGridOffset")
            ng.links.new(grid, n.inputs["Grid"])
            n.inputs["Distance"].default_value = dist
            return n.outputs[0]

        def boolean(op, g1, g2):
            n = ng.nodes.new("GeometryNodeSDFGridBoolean")
            n.operation = op
            if op == "DIFFERENCE":
                ng.links.new(g1, n.inputs["Grid 1"])
                ng.links.new(g2, n.inputs["Grid 2"])
            else:       # union / intersect take both grids on one multi-socket
                sock = [s for s in n.inputs if s.enabled][-1]
                ng.links.new(g1, sock)
                ng.links.new(g2, sock)
            return n.outputs[0]

        a = ng.nodes.new("GeometryNodeMeshToSDFGrid")
        ng.links.new(geo, a.inputs["Mesh"])
        a.inputs["Voxel Size"].default_value = voxel
        a.inputs["Band Width"].default_value = band2
        g = a.outputs[0]
        if seal > 0:
            g = offset(g, -seal)
        if thin_only:
            fat = g                      # true surface + one voxel
            g = offset(fat, -voxel)      # true surface; zero-thickness sheets vanish
            levels = 2
            for k in range(1, levels + 1):
                # parts of 'fat' that do not survive eroding by e are thinner
                # than 2e; level 1 = under half the min wall, level 2 = under it
                e = half * k / levels * (1.05 if k == levels else 1.0) + voxel
                grow = max(half * (levels - k + 1) / levels - voxel, 0.0)
                margin = e * 0.6 + voxel         # ignores rounded-off sharp edges
                core = offset(offset(fat, -e), e + margin)
                thin = boolean("DIFFERENCE", fat, core)
                # grow the model only near the thin parts (this also covers
                # the strip where a thin part joins a thick one)
                near = offset(thin, grow + margin + voxel)
                grown = offset(fat, grow) if grow > voxel * 0.05 else fat
                g = boolean("UNION", g, boolean("INTERSECT", grown, near))
        if hollow:
            g = boolean("DIFFERENCE", g, offset(g, -hwall))
        c = ng.nodes.new("GeometryNodeGridToMesh")
        ng.links.new(g, c.inputs["Grid"])
        c.inputs["Threshold"].default_value = 0.0
        c.inputs["Adaptivity"].default_value = simplify
        return c.outputs[0]

    joined = joined_mesh(objs, "spp_join")
    if prog is not None:
        prog.stage("sealing gaps and filling the inside")
    m1 = eval_nodes(context, joined, skin)
    bpy.data.meshes.remove(joined)
    solid, n_cav = drop_cavities(m1, "spp_solid")
    bpy.data.meshes.remove(m1)
    if prog is not None:
        prog.stage("thickening and meshing",
                   "one long pass, no finer progress")
    m2 = eval_nodes(context, solid, finish)
    if prog is not None:
        prog.stage("finishing")
    bpy.data.meshes.remove(solid)
    rep = mesh_report(m2, mm_per_unit)
    if rep["cavities"] and not hollow:
        # small voids enclosed between grown parts
        m3, _n = drop_cavities(m2, "spp_final")
        bpy.data.meshes.remove(m2)
        m2 = m3
        rep["faces"] = len(m2.polygons)
        rep["cavities"] = 0
    m2.name = name
    rep["filled_cavities"] = n_cav
    return m2, rep


def clear_collection(coll):
    for o in list(coll.objects):
        data = o.data
        bpy.data.objects.remove(o, do_unlink=True)
        if data is not None and data.users == 0:
            bpy.data.meshes.remove(data)


def show_only(context, work, cat):
    """Show one result collection and hide the source and other results."""
    for other in ("KEEP", "WEAPON", "MANIFOLD", "PRINT"):
        c = cat_collection(work, other, create=False)
        if c:
            set_excluded(context, c, other != cat)


# ---------------------------------------------------------------------------
# Find the minimum 'Seal gaps' value (steps 7 and 8)
# ---------------------------------------------------------------------------

SEAL_FILLED = 0.85      # share of the sealed volume that counts as "filled"


def seal_scan(context, objs, voxel, skin_half, radii):
    """Test-fill the objects at several seal radii in one evaluation, exactly
    as pass 1 of build_solid does (all sizes in scene units). Returns, per
    radius, the volume of the model once its enclosed cavities are filled,
    with the skin + seal offset taken off again: a hull whose inside leaks
    to the outside scores only its skin, a sealed hull scores its full
    volume."""
    radii = [float(r) for r in radii]
    band = int(np.ceil((skin_half + max(radii)) / voxel)) + 3

    def build(ng, geo):
        a = ng.nodes.new("GeometryNodeMeshToSDFGrid")
        ng.links.new(geo, a.inputs["Mesh"])
        a.inputs["Voxel Size"].default_value = voxel
        a.inputs["Band Width"].default_value = band
        j = ng.nodes.new("GeometryNodeJoinGeometry")
        for k, r in enumerate(radii):
            c = ng.nodes.new("GeometryNodeGridToMesh")
            ng.links.new(a.outputs[0], c.inputs["Grid"])
            c.inputs["Threshold"].default_value = skin_half + r
            c.inputs["Adaptivity"].default_value = 0.0
            st = ng.nodes.new("GeometryNodeStoreNamedAttribute")
            st.data_type = "INT"
            st.domain = "FACE"
            st.inputs["Name"].default_value = "spp_lvl"
            st.inputs["Value"].default_value = k
            ng.links.new(c.outputs[0], st.inputs["Geometry"])
            ng.links.new(st.outputs["Geometry"], j.inputs[0])
        return j.outputs[0]

    joined = joined_mesh(objs, "spp_join")
    me = eval_nodes(context, joined, build)
    bpy.data.meshes.remove(joined)
    V, lv, ls, lt = mesh_arrays(me)
    npoly = len(ls)
    isl = np.zeros(npoly, dtype=np.int32)
    lvl = np.zeros(npoly, dtype=np.int32)
    if npoly:
        me.attributes["spp_isl"].data.foreach_get("value", isl)
        me.attributes["spp_lvl"].data.foreach_get("value", lvl)
    bpy.data.meshes.remove(me)
    nisl = int(isl.max()) + 1 if npoly else 0
    ivol = np.zeros(nisl)
    iarea = np.zeros(nisl)
    ilvl = np.zeros(nisl, dtype=np.int64)
    if npoly:
        ilvl[isl] = lvl
        centre = V.mean(0, dtype=np.float64)
    chunk = 1500000         # keeps memory flat on multi-million face meshes
    for c0 in range(0, npoly, chunk):
        s, t, i = ls[c0:c0 + chunk], lt[c0:c0 + chunk], isl[c0:c0 + chunk]
        v0 = V[lv[s]].astype(np.float64) - centre
        vol = np.zeros(len(s))
        area = np.zeros(len(s))
        for k in range(1, int(t.max()) - 1):
            m = t > k + 1
            a = V[lv[s[m] + k]].astype(np.float64) - centre
            b = V[lv[s[m] + k + 1]].astype(np.float64) - centre
            vol[m] += np.einsum("ij,ij->i", v0[m], np.cross(a, b))
            area[m] += np.linalg.norm(np.cross(a - v0[m], b - v0[m]), axis=1)
        ivol += np.bincount(i, weights=vol, minlength=nisl) / 6.0
        iarea += np.bincount(i, weights=area, minlength=nisl) / 2.0
    out = []
    for k, r in enumerate(radii):
        pos = (ilvl == k) & (ivol > 0)
        out.append(float(ivol[pos].sum()) - float(iarea[pos].sum()) * (skin_half + r))
    return out


def find_min_seal(context, objs, voxel, skin_half, max_radius, log=None):
    """Search for the smallest seal radius at which the inside fills.
    Returns (radius, filled_volume, volume_without_seal, rows) where rows is
    every (radius, volume) that was tested, sorted. radius is None if the
    volume never changes, i.e. no seal is needed (or nothing ever seals)."""
    tested = {}

    def scan(radii):
        radii = [r for r in radii if r not in tested]
        if radii:
            for r, v in zip(radii, seal_scan(context, objs, voxel, skin_half, radii)):
                tested[r] = v
                if log:
                    log(r, v)

    scan([0.0, max_radius * 0.1, max_radius * 0.3, max_radius])
    lo, hi = None, max_radius
    for _round in range(4):
        ref = tested[hi]
        order = sorted(tested)
        ok = [r for r in order if tested[r] >= ref * SEAL_FILLED]
        hi = ok[0]
        below = [r for r in order if r < hi]
        if not below:               # already filled with no seal at all
            lo = None
            break
        lo = below[-1]
        if hi - lo <= max(max_radius / 250.0, voxel * 0.02):
            break
        step = (hi - lo) / 4.0
        scan([lo + step, lo + 2 * step, lo + 3 * step])
    else:
        ok = [r for r in sorted(tested) if tested[r] >= tested[hi] * SEAL_FILLED]
        hi = ok[0]
    rows = sorted(tested.items())
    if hi == 0.0:
        return None, tested[0.0], tested[0.0], rows
    return hi, tested[hi], tested[0.0], rows


def seal7_numbers(p, objs):
    """Voxel and skin thickness that step 7 will use (scene units)."""
    mn, mx = world_bounds(objs)
    voxel = float((mx - mn).max()) / p.manifold_res
    half = voxel
    if p.manifold_wall_mode != "NONE":
        num = print_numbers(p, objs)
        half = max(voxel, num["wall_mm"] * 0.5 / num["mm_per_unit"])
    thin = p.manifold_wall_mode == "THIN" and half > voxel * 1.05
    return voxel, (voxel if thin else half)


def seal_extra(rows, r):
    """A clearly larger filled volume just above the chosen radius means a
    second, smaller space seals there. Returns (radius, gain %) or None."""
    if r is None:
        return None
    base = dict(rows)[r]
    above = [(a, v) for a, v in rows if r < a <= 2.0 * r]
    if not above or base <= 0 or above[-1][1] < base * 1.03:
        return None
    for a, v in above:
        if v >= above[-1][1] * 0.99:
            return a, 100.0 * (v / base - 1.0)


def seal_message(step, value, unit, digits, filled, before, max_value, secs,
                 extra=None):
    if value is None:
        return (f"Find seal, step {step}: the inside already fills with "
                f"'Seal gaps' at 0 (set to 0). If step 9 still reports a thin "
                f"skin, the hull has an opening wider than {max_value:.{digits}f} "
                f"{unit} (an open door or a missing part), {secs:.0f}s")
    pct = 100.0 * before / filled if filled > 0 else 0.0
    more = ""
    if extra:
        more = (f"Raising it to {extra[0]:.{digits}f} fills a further "
                f"{extra[1]:.0f}% (a smaller enclosed space) | ")
    return (f"Find seal, step {step}: smallest value that fills the inside is "
            f"{value:.{digits}f} {unit} ('Seal gaps' set to it) | "
            f"Without sealing only {pct:.0f}% of the volume is filled | {more}"
            f"Run this again after changing the resolution, wall or print "
            f"size settings, {secs:.0f}s")


def step_find_seal7(context, work):
    p = context.scene.spp
    hull, weap = build_groups(work, p)
    objs = hull + weap
    if not objs:
        return "Find seal: nothing to measure - run the earlier steps first"
    t0 = time.time()
    voxel, skin_half = seal7_numbers(p, objs)
    max_mm = 500.0
    r, filled, before, rows = find_min_seal(
        context, objs, voxel, skin_half, max_mm / 2000.0,
        log=lambda r, v: print(f"  seal {r * 2000:7.1f} mm -> {v:.2f} m3"))
    # round up to a whole mm: a larger seal never opens a gap again
    value = None if r is None else float(np.ceil(r * 2000.0 - 1e-6))
    p.manifold_seal_mm = value or 0.0
    extra = seal_extra(rows, r)
    if extra:
        extra = (float(np.ceil(extra[0] * 2000.0 - 1e-6)), extra[1])
    return seal_message(7, value, "mm at ship scale", 0, filled, before,
                        max_mm, time.time() - t0, extra)


def step_find_seal8(context, work):
    p = context.scene.spp
    hull, weap = build_groups(work, p)
    objs = hull + weap if p.pieces == "ONE" else (hull or weap)
    if not objs:
        return "Find seal: nothing to measure - run the earlier steps first"
    t0 = time.time()
    num = print_numbers(p, hull + weap)
    u = 1.0 / num["mm_per_unit"]            # scene units per print mm
    voxel = num["detail_mm"] * u
    half = num["wall_mm"] * 0.5 * u
    thin = p.thin_only and half > voxel * 1.05
    max_mm = min(20.0, max(1.0, 0.5 * num["mm_per_unit"]))   # 500 mm of ship
    r, filled, before, rows = find_min_seal(
        context, objs, voxel, voxel if thin else half, max_mm * 0.5 * u,
        log=lambda r, v: print(f"  seal {r * 2 / u:6.2f} mm -> "
                               f"{v / u ** 3 / 1000:.1f} cm3"))
    value = None if r is None else float(np.ceil(r * 2.0 / u * 100.0 - 1e-6)) / 100.0
    p.seal_gap_mm = value or 0.0
    extra = seal_extra(rows, r)
    if extra:
        extra = (float(np.ceil(extra[0] * 2.0 / u * 100.0 - 1e-6)) / 100.0, extra[1])
    return seal_message(8, value, "mm on the print", 2, filled, before,
                        max_mm, time.time() - t0, extra)


# ---------------------------------------------------------------------------
# Step 7 - Find Minimum Resolution
# ---------------------------------------------------------------------------

RES_STEP = 50           # the result is rounded up to a multiple of this
RES_REF_MIN = 1500      # the comparison build is at most this fine (was: at least)
RES_REF_PRINT_MM = 0.2  # ...and fine enough for this detail on the print
RES_FILL_TOL = 0.97     # the inside must stay this filled vs the fine core
RES_VIS_TOL = 1.25      # the visible core may grow by this factor ...
RES_VIS_ABS = 0.002     # ... plus this share of the fine core's area
RES_SHIP_VOXEL_MAX = 0.25  # core voxel at most this big at ship scale (m):
                           # only long ships are affected (above 75 m); the
                           # Polaris (166 m) ended at res 350 = 473 mm voxels
                           # with 8% of the surface >0.25 mm off (0.12.0-rc1)


def core_probe(context, src, tree, voxel, seal, inset, open_depth, reach):
    """Build only the step 7 hidden core at one voxel size (exactly as step 7
    does) and measure it: the filled volume (as seal_scan scores it) and how
    much of the core can be seen from outside, i.e. the area whose straight
    outward ray does not hit the ship's own faces."""
    core, solid, fat, n_cav = build_core(context, src, voxel, seal, inset,
                                         ORIG_CORE_SIMPLIFY, None, open_depth)
    try:
        sV, slv, sls, slt = mesh_arrays(solid)
        svol, sarea = _face_volumes(sV.astype(np.float64), slv.astype(np.int64),
                                    sls.astype(np.int64), slt)
        filled = float(svol.sum()) - float(sarea.sum()) * (seal + voxel)
        V, lv, ls, lt = mesh_arrays(core)
        V = V.astype(np.float64)
        lv = lv.astype(np.int64)
        ls = ls.astype(np.int64)
        _fv, farea = _face_volumes(V, lv, ls, lt)
        N = np.empty(len(V) * 3, dtype=np.float32)
        core.vertices.foreach_get("normal", N)
        N = N.reshape(-1, 3).astype(np.float64)
        seen = np.zeros(len(V), dtype=bool)
        cast = tree.ray_cast
        starts = (V + N * 1e-3).tolist()
        dirs = N.tolist()
        for i in range(len(starts)):
            if cast(starts[i], dirs[i], reach)[0] is None:
                seen[i] = True
        fseen = (np.add.reduceat(seen[lv].astype(np.float64), ls) / lt) \
            if len(lt) else np.zeros(0)
        return {"filled": filled, "core_area": float(farea.sum()),
                "visible": float((farea * fseen).sum()), "cavities": n_cav}
    finally:
        for me in (core, solid, fat):
            bpy.data.meshes.remove(me)


def _res_up(r):
    return int(np.ceil(r / RES_STEP - 1e-9) * RES_STEP)


def step_find_res7(context, work):
    p = context.scene.spp
    hull, weap = build_groups(work, p)
    objs = hull + weap
    if not objs:
        return "Find resolution: nothing to measure - run the earlier steps first"
    t0 = time.time()
    mn, mx = world_bounds(objs)
    length = float((mx - mn).max())
    num = print_numbers(p, objs)
    k = num["mm_per_unit"]                  # print mm per scene unit
    seal = p.manifold_seal_mm / 2000.0
    r_min, r_max = 300, 4000
    # finest core that still matters: one voxel = the step 8 detail size
    r_detail = _res_up(length * k / num["detail_mm"])

    if p.manifold_method != "ORIGINAL":
        # Remesh: the voxels ARE the surface, so the answer is the
        # resolution whose voxel is the step 8 detail size on the print
        r = min(max(r_detail, r_min), r_max)
        voxel = length / r
        skin_half = voxel
        if p.manifold_wall_mode != "NONE":
            half = max(voxel, num["wall_mm"] * 0.5 / k)
            thin = p.manifold_wall_mode == "THIN" and half > voxel * 1.05
            skin_half = voxel if thin else half
        v_seal, v_open = seal_scan(context, objs, voxel, skin_half,
                                   [seal, 0.25])
        old = p.manifold_res
        p.manifold_res = r
        msg = (f"Find resolution (Remesh): {r} ('Resolution' set to it, "
               f"was {old}). Its detail is {length / r * 1000:.0f} mm at ship "
               f"scale = {length / r * k:.2f} mm on the print, the step 8 "
               f"detail size; anything finer does not show at "
               f"{p.target_length_mm:.0f} mm")
        if v_open > 0 and v_seal < v_open * SEAL_FILLED:
            msg += (" | WARNING: at this resolution 'Seal gaps' no longer "
                    "fills the inside. Run Find Minimum Seal next")
        return msg + f" | {time.time() - t0:.0f}s"

    # Original geometry: the visible surface is the game mesh at any
    # resolution, the hidden core is what changes. Test-build the core at
    # falling resolutions and keep the lowest that (1) still fills the
    # inside, (2) still lets thin parts be thickened and (3) shows no more
    # core from outside than a fine core does
    thicken = p.manifold_wall_mode != "NONE"
    wall = num["wall_mm"] / k
    r_thick = _res_up(length * 2.1 / wall) if thicken else r_min
    r_ship = _res_up(length / RES_SHIP_VOXEL_MAX)
    floor_r = max(r_min, r_thick, r_ship)
    # the comparison core only needs to be finer than the printer can show:
    # 0.2 mm on the print (1000 at 200 mm), never coarser than the current
    # setting; a fixed 1500 took 18-23 min per round on big ships (v0.11.24)
    ref_print = _res_up(p.target_length_mm / RES_REF_PRINT_MM)
    ref_r = min(max(p.manifold_res, min(ref_print, RES_REF_MIN)), r_max)
    open_depth = 0.0
    if p.orig_open_gaps:
        open_depth = (p.orig_open_depth_mm / 1000.0
                      if p.orig_open_depth_mm > 0.0 else seal * 6.0)

    plan = [ref_r]
    r = ref_r
    while True:
        r = _res_up(r * 0.75)
        if r <= floor_r:
            break
        plan.append(r)
    if floor_r < ref_r:
        plan.append(floor_r)
    prog = Progress(context, "Step 7, find minimum resolution",
                    [(f"core at {r}", 180.0 * (r / 1500.0) ** 2.8) for r in plan]
                    + [("narrowing down", 60)])
    src = joined_mesh(objs, "spp_join")
    rows = {}
    try:
        bm = bmesh.new()
        bm.from_mesh(src)
        tree = BVHTree.FromBMesh(bm)
        bm.free()

        def probe(r):
            if r not in rows:
                v = length / r
                inset = max(v * 1.5, p.orig_core_depth_mm / 1000.0)
                t1 = time.time()
                rows[r] = core_probe(context, src, tree, v, seal, inset,
                                     open_depth, length)
                rows[r]["secs"] = time.time() - t1
                print(f"  core resolution {r:5d}: filled "
                      f"{rows[r]['filled']:.1f} m3, visible core "
                      f"{rows[r]['visible']:.2f} m2, "
                      f"{rows[r]['secs']:.0f}s")
            return rows[r]

        ref = None

        def why_not(r):
            m = probe(r)
            if m["filled"] < ref["filled"] * RES_FILL_TOL:
                return "the inside no longer fills"
            lim = ref["visible"] * RES_VIS_TOL + ref["core_area"] * RES_VIS_ABS
            if m["visible"] > lim:
                return (f"{(m['visible'] / max(ref['visible'], 1e-9) - 1) * 100:.0f}% "
                        f"more core shows (narrow grooves stay filled)")
            return None

        prog.stage(f"core at {ref_r}")
        ref = probe(ref_r)
        best, fail, reason = ref_r, None, None
        for r in plan[1:]:
            prog.stage(f"core at {r}")
            why = why_not(r)
            if why:
                fail, reason = r, why
                break
            best = r
        prog.stage("narrowing down")
        if fail is not None:
            lo, hi = fail, best
            for _i in range(2):
                mid = _res_up((lo + hi) / 2)
                if mid >= hi or mid <= lo:
                    break
                if why_not(mid):
                    lo = mid
                else:
                    hi = mid
            best = hi
    finally:
        prog.end()
        bpy.data.meshes.remove(src)

    old = p.manifold_res
    p.manifold_res = best
    speed = rows[ref_r]["secs"] / max(rows[best]["secs"], 1e-3)
    v = length / best
    msg = (f"Find resolution (original geometry): lowest core resolution "
           f"that still works is {best} ('Resolution' set to it, was {old}). "
           f"The core builds about {speed:.1f}x faster than at {ref_r}; "
           f"core detail {v * 1000:.0f} mm at ship scale = {v * k:.2f} mm "
           f"on the print")
    if fail is not None:
        msg += f" | Lower fails: at {lo} {why_not(lo)}"
    elif best == r_thick and thicken:
        msg += (f" | Lower is not allowed: below {r_thick} the voxels are "
                f"too coarse to thicken parts to the "
                f"{num['wall_mm']:.2f} mm minimum wall")
    elif best == r_ship and r_ship > r_min:
        msg += (f" | Lower is not allowed: below {r_ship} the core is coarser "
                f"than {RES_SHIP_VOXEL_MAX * 1000:.0f} mm at ship scale and "
                f"panel edges go soft on a ship this long")
    elif best == r_min:
        msg += f" | {r_min} is the lowest setting"
    if best < r_detail:
        msg += (f" | The core's steps ({v * k:.2f} mm) are coarser than the "
                f"step 8 detail size ({num['detail_mm']:.2f} mm), but they "
                f"only show at the bottom of sealed gaps")
    msg += (" | Tested: " + ", ".join(
        f"{r}: {rows[r]['visible']:.1f} m2 core showing"
        for r in sorted(rows, reverse=True)))
    return (msg + " | Run this again after changing Seal gaps, the wall or "
            f"print size | {time.time() - t0:.0f}s")


# ---------------------------------------------------------------------------
# Step 7 - Find Best Reduce (flat-face merge angle)
# ---------------------------------------------------------------------------

REDUCE_TOL = 0.5        # allowed surface change, x the step 8 detail size
REDUCE_TAIL = 99.9      # percentile of the moved points that must be in it
REDUCE_MAX = 2.0        # ... and no single point may move more than this x


def reduce_probe(context, src, co, k, angle):
    """Merge flat faces of 'src' at one angle (exactly as step 7 does) and
    measure how far the surface moved: every point the merge removed is
    measured to the new surface, in print mm (k = print mm per unit).
    'src' carries each point's own number in 'spp_vid'."""
    red = _dissolve_flat(context, src, angle)
    try:
        kv = np.empty(len(red.vertices), dtype=np.int32)
        red.attributes["spp_vid"].data.foreach_get("value", kv)
        gone = np.ones(len(co), dtype=bool)
        gone[kv] = False
        bm = bmesh.new()
        bm.from_mesh(red)
        tree = BVHTree.FromBMesh(bm)
        bm.free()
        near = tree.find_nearest
        d = np.array([near(v)[3] for v in co[gone].tolist()]) * k
        if len(d) == 0:
            d = np.zeros(1)
        red.calc_loop_triangles()
        return {"tris": len(red.loop_triangles), "faces": len(red.polygons),
                "tail": float(np.percentile(d, REDUCE_TAIL)),
                "max": float(d.max())}
    finally:
        bpy.data.meshes.remove(red)


def step_find_reduce7(context, work):
    p = context.scene.spp
    hull, weap = build_groups(work, p)
    objs = hull + weap
    if not objs:
        return "Find reduce: nothing to measure - run the earlier steps first"
    t0 = time.time()
    num = print_numbers(p, objs)
    k = num["mm_per_unit"]
    tol = num["detail_mm"] * REDUCE_TOL
    src = joined_mesh(objs, "spp_join")
    rows = {}
    try:
        nv = len(src.vertices)
        a = src.attributes.new("spp_vid", "INT", "POINT")
        a.data.foreach_set("value", np.arange(nv, dtype=np.int32))
        co = np.empty(nv * 3, dtype=np.float32)
        src.vertices.foreach_get("co", co)
        co = co.reshape(-1, 3)
        src.calc_loop_triangles()
        tris0 = len(src.loop_triangles)

        def ok(deg):
            if deg not in rows:
                rows[deg] = reduce_probe(context, src, co, k, np.radians(deg))
                m = rows[deg]
                print(f"  flat within {deg:5.2f} deg: {m['tris']:,} triangles, "
                      f"surface moved {m['tail']:.3f} mm "
                      f"(max {m['max']:.3f} mm) on the print")
            m = rows[deg]
            return m["tail"] <= tol and m["max"] <= tol * REDUCE_MAX

        lo_lim, hi_lim = 0.05, 10.0
        best, fail = None, None
        deg = 0.25
        while deg <= hi_lim:
            if ok(deg):
                best = deg
                deg *= 2.0
            else:
                fail = deg
                break
        if best is None:                # even 0.25 is too much: go finer
            fail, deg = 0.25, 0.125
            while deg >= lo_lim:
                if ok(deg):
                    best = deg
                    break
                fail = deg
                deg /= 2.0
        if best is not None and fail is not None:
            lo, hi = best, fail
            for _i in range(3):
                mid = round((lo + hi) / 2.0, 2)
                if mid <= lo or mid >= hi:
                    break
                if ok(mid):
                    lo = mid
                else:
                    hi = mid
            best, fail = lo, hi
    finally:
        bpy.data.meshes.remove(src)

    secs = time.time() - t0
    if best is None:
        p.orig_reduce = False
        return (f"Find reduce: even a {lo_lim:.2f} degree merge moves the "
                f"surface by more than {tol:.2f} mm on the print, so 'Reduce "
                f"faces' was turned off | {secs:.0f}s")
    m = rows[best]
    old = p.orig_reduce_deg if p.orig_reduce else None
    p.orig_reduce = True
    p.orig_reduce_deg = best
    cut = 100.0 * (1.0 - m["tris"] / max(tris0, 1))
    msg = (f"Find reduce: best 'Flat within' is {best:.2f} degrees ('Reduce "
           f"faces' turned on and set to it"
           + (f", was {old:.2f}" if old is not None else "") + "). "
           f"On the ship's own faces it cuts the triangles by {cut:.0f}% "
           f"({tris0:,} to {m['tris']:,}). On the print, {REDUCE_TAIL:g}% "
           f"of the surface moves by {m['tail']:.3f} mm or less (limit "
           f"{tol:.2f} mm, half the step 8 detail size) and the worst "
           f"single point by {m['max']:.3f} mm (limit "
           f"{tol * REDUCE_MAX:.2f} mm)")
    if fail is not None and fail in rows:
        f = rows[fail]
        msg += (f" | At {fail:.2f} degrees the surface would move up to "
                f"{f['max']:.3f} mm, which can show")
    msg += (" | Tested: " + ", ".join(
        f"{d:.2f} deg: {rows[d]['tris']:,} tris, max {rows[d]['max']:.3f} mm"
        for d in sorted(rows)))
    return msg + f" | Run this again after changing the print size | {secs:.0f}s"


# ---------------------------------------------------------------------------
# Step 7 - Auto (all three finders in turn)
# ---------------------------------------------------------------------------

AUTO_ROUNDS = 3         # most seal/resolution passes before giving up
AUTO_SEAL_SETTLE = 0.15  # seal moving less than this share counts as settled
AUTO_RES_SETTLE = 0.30   # ...and resolution moving one search step or less


def step_auto7(context, work):
    """Run Find Min Seal, Find Min Resolution and Find Best Reduce in turn
    and keep their results. Seal and resolution depend on each other (the
    seal test fills at the current resolution, the resolution test uses the
    current seal), so they are repeated until neither changes."""
    p = context.scene.spp
    hull, weap = build_groups(work, p)
    if not hull + weap:
        return "Auto: nothing to measure - run the earlier steps first"
    t0 = time.time()
    start = (p.manifold_res, p.manifold_seal_mm,
             p.orig_reduce, p.orig_reduce_deg)
    detail = []

    def run(name, fn):
        print(f"Ship Print Prep, Auto: {name}")
        msg = fn(context, work)
        print("  " + msg)
        detail.append(msg.split(" | ")[0])
        return msg

    limit = p.auto7_max_min * 60.0

    def over():
        return limit > 0 and time.time() - t0 > limit

    def close(a, b, tol):
        return abs(a - b) <= tol * max(abs(a), abs(b), 1e-9)

    run("seal", step_find_seal7)
    settled = timed_out = False
    hist = [(p.manifold_res, p.manifold_seal_mm)]
    # each search's own answers, to pick the safe side from two ROUNDS (hist
    # holds a resolution and a seal entry per round, so its last two were
    # one round: Gladius 24n kept res 300 and dropped the 600 of round 2)
    res_ans, seal_ans = [], [p.manifold_seal_mm]
    for _round in range(AUTO_ROUNDS):
        before = (p.manifold_res, p.manifold_seal_mm)
        if over():
            timed_out = True
            break
        run("resolution", step_find_res7)
        hist.append((p.manifold_res, p.manifold_seal_mm))
        res_ans.append(p.manifold_res)
        # one resolution step (x0.75) or less counts as settled
        if close(p.manifold_res, before[0], AUTO_RES_SETTLE):
            settled = True
            break
        if over():
            timed_out = True
            break
        run("seal", step_find_seal7)
        hist.append((p.manifold_res, p.manifold_seal_mm))
        seal_ans.append(p.manifold_seal_mm)
        if close(p.manifold_seal_mm, before[1], AUTO_SEAL_SETTLE) or (
                p.manifold_seal_mm < 0.5 and before[1] < 0.5):
            settled = True
            break
    if not settled and res_ans:
        # still moving: keep the safe side of the last two answers, the
        # finer resolution and the wider seal (Sabre fell to res 300 with a
        # seal it never tested there, v0.11.24)
        p.manifold_res = max(res_ans[-2:])
        p.manifold_seal_mm = max(seal_ans[-2:])
    # 'Reduce faces' is not used while fusing, so don't spend time on it
    fusing = (p.manifold_method == "ORIGINAL" and p.orig_fuse
              and not p.orig_union)
    if p.manifold_method == "ORIGINAL" and not fusing:
        run("reduce", step_find_reduce7)

    def was(now, old, fmt):
        return fmt.format(now) + ("" if now == old else
                                  " (was " + fmt.format(old) + ")")

    parts = [was(p.manifold_res, start[0], "resolution {}"),
             was(p.manifold_seal_mm, start[1], "seal gaps {:.0f} mm")]
    if p.manifold_method == "ORIGINAL" and not fusing:
        now = (f"reduce faces {p.orig_reduce_deg:.2f} deg" if p.orig_reduce
               else "reduce faces off")
        old = (f"{start[3]:.2f} deg" if start[2] else "off")
        parts.append(now if now.endswith(old) else f"{now} (was {old})")
    msg = ("Auto: set " + ", ".join(parts) + ". Run 7. Make Manifold to "
           "build with them")
    if timed_out:
        msg += (f" | Stopped at the {p.auto7_max_min} min time limit; the "
                "safest values found so far are kept")
    elif not settled:
        msg += (" | Seal and resolution were still moving after "
                f"{AUTO_ROUNDS} rounds; the finer resolution and wider seal "
                "of the last two are kept")
    return (msg + " | " + " | ".join(detail)
            + f" | Full results are in the system console | "
            f"{time.time() - t0:.0f}s")


# ---------------------------------------------------------------------------
# Step 9 - wall thickness check and heatmap
# ---------------------------------------------------------------------------

FILL_ATTR = "spp_joint_fill"     # face attribute: hidden joint fill shell (step 7)


def _fill_faces(me):
    """Faces of the hidden 'Fill joints' shell, or None."""
    a = me.attributes.get(FILL_ATTR)
    if a is None or a.domain != "FACE" or len(a.data) != len(me.polygons):
        return None
    v = np.zeros(len(me.polygons), dtype=bool)
    a.data.foreach_get("value", v)
    return v if v.any() else None


def measure_walls(ob, mm_per_unit, wall_mm, line_mm):
    """Measure the wall thickness of a print model at every vertex (a ray
    cast straight into the solid to the opposite surface), store it in mm in
    the 'spp_wall_mm' attribute and paint the 'Wall thickness' colours.
    Returns the summary, or None for an empty mesh."""
    me = ob.data
    nv = len(me.vertices)
    if nv == 0 or len(me.polygons) == 0:
        return None
    tree = None
    fill = _fill_faces(me)
    fill_v = None
    if fill is not None:
        # the 'Fill joints' shell overlaps the model on purpose (the slicer
        # merges them); measured with it, every wall next to it reads thin.
        # Measure the model alone and leave the shell grey
        _V0, lv0, ls0, lt0 = mesh_arrays(me)
        keep_f = np.flatnonzero(~fill)
        fill_v = np.ones(nv, dtype=bool)
        fill_v[lv0[np.repeat(~fill, lt0)]] = False
        polys = [lv0[ls0[i]:ls0[i] + lt0[i]].tolist() for i in keep_f.tolist()]
        tree = BVHTree.FromPolygons(_V0.tolist(), polys)
    if tree is None:
        try:        # fast path, needs the object to be in the view layer
            tree = BVHTree.FromObject(ob, bpy.context.evaluated_depsgraph_get())
        except Exception:
            tree = None
    if tree is None:
        bm = bmesh.new()
        bm.from_mesh(me)
        tree = BVHTree.FromBMesh(bm)
        bm.free()
    co = np.empty(nv * 3, dtype=np.float32)
    me.vertices.foreach_get("co", co)
    no = np.empty(nv * 3, dtype=np.float32)
    me.vertices.foreach_get("normal", no)
    co = co.reshape(-1, 3).astype(np.float64)
    no = no.reshape(-1, 3).astype(np.float64)
    eps = 0.005 / mm_per_unit
    dist = np.full(nv, np.inf)
    cast = tree.ray_cast
    chunk = 250000          # keeps memory flat on multi-million vertex meshes
    for c0 in range(0, nv, chunk):
        starts = (co[c0:c0 + chunk] - no[c0:c0 + chunk] * eps).tolist()
        dirs = (-no[c0:c0 + chunk]).tolist()
        for i in range(len(starts)):
            if fill_v is not None and fill_v[c0 + i]:
                continue
            hit = cast(starts[i], dirs[i])
            if hit[0] is not None:
                dist[c0 + i] = hit[3]
    t = (dist + eps) * mm_per_unit                  # thickness in print mm
    if fill_v is not None:
        t[fill_v] = np.inf          # not measured: shown as fine, not counted

    # surface area carried by each vertex, so the percentages are by area
    _V, lv, ls, lt = mesh_arrays(me)
    pa = np.empty(len(ls), dtype=np.float32)
    me.polygons.foreach_get("area", pa)
    va = np.bincount(lv, weights=np.repeat(pa / np.maximum(lt, 1), lt),
                     minlength=nv)
    if fill_v is not None:
        va = np.where(fill_v, 0.0, va)
    total = max(float(va.sum()), 1e-30)

    under_line = t < line_mm * WALL_TOL
    under_wall = t < wall_mm * WALL_TOL
    skin = t < wall_mm * SKIN_FACTOR
    thin = t < wall_mm * 2.0
    rgba = np.empty((nv, 4), dtype=np.float32)
    rgba[:] = COL_OK
    rgba[thin] = COL_THIN
    rgba[under_wall] = COL_WALL
    rgba[under_line] = COL_LINE

    attr = me.attributes.get(WALL_ATTR)
    if attr is None:
        attr = me.attributes.new(WALL_ATTR, "FLOAT", "POINT")
    attr.data.foreach_set("value", np.minimum(t, 1e6).astype(np.float32))
    if me.color_attributes.get(WALL_COLOR) is None:
        me.color_attributes.new(WALL_COLOR, "BYTE_COLOR", "POINT")
    col = me.color_attributes[WALL_COLOR]
    col.data.foreach_set("color", rgba.ravel())
    me.color_attributes.active_color = col
    me.update()

    finite = t[np.isfinite(t)]
    res = {
        "thinnest_mm": float(np.percentile(finite, 1)) if len(finite) else 0.0,
        "typical_mm": float(np.median(finite)) if len(finite) else 0.0,
        "under_line_pct": 100.0 * float(va[under_line].sum()) / total,
        "under_wall_pct": 100.0 * float(va[under_wall].sum()) / total,
        "skin_pct": 100.0 * float(va[skin].sum()) / total,
        "wall_mm": wall_mm, "line_mm": line_mm,
        "fill_left_out": fill_v is not None,
    }
    for k, v in res.items():
        ob["spp_wall_" + k] = v
    return res


def wall_message(name, res, solid, seal="8. Seal gaps up to' (1 mm is the default)"):
    if res.get("fill_left_out"):
        name += ", joint fill left out"
    msg = (f"Walls, {name}: thinnest {res['thinnest_mm']:.2f} mm, "
           f"{res['under_wall_pct']:.1f}% of the surface under the "
           f"{res['wall_mm']:.2f} mm min wall, "
           f"{res['under_line_pct']:.1f}% under one {res['line_mm']:.2f} mm line")
    if solid and res["skin_pct"] > 30.0:
        msg += (f" | WARNING: {res['skin_pct']:.0f}% of {name} is a thin skin "
                f"about {res['typical_mm']:.2f} mm thick, so the inside was NOT "
                f"filled. Openings in the hull let the inside connect to the "
                f"outside. Raise '{seal} and rebuild")
    return msg


def show_heatmap(context, on):
    """Switch every 3D viewport between the heatmap and normal colours."""
    for win in context.window_manager.windows:
        for area in win.screen.areas:
            if area.type != "VIEW_3D":
                continue
            for space in area.spaces:
                if space.type != "VIEW_3D":
                    continue
                if on:
                    if space.shading.type not in ("SOLID", "WIREFRAME"):
                        space.shading.type = "SOLID"
                    space.shading.color_type = "VERTEX"
                elif space.shading.color_type == "VERTEX":
                    space.shading.color_type = "MATERIAL"
            area.tag_redraw()


def check_target(context):
    """The object step 9 should measure: the active object when it is a
    selected mesh, otherwise None (= the print models)."""
    o = context.view_layer.objects.active
    if o is not None and o.type == "MESH" and o.select_get() \
            and len(o.data.polygons):
        return o
    return None


def step_check(context, work, use_active=True):
    """Measure wall thickness against the current step 8 printer settings.
    Target: the selected active mesh (any object, for example the step 7
    manifold), otherwise every print model. Objects that are not print models
    are at ship scale, so their thickness is converted to print mm using the
    step 8 print length. Nothing is rebuilt."""
    p = context.scene.spp
    pc = cat_collection(work, "PRINT", create=False)
    prints = [o for o in pc.objects if o.type == "MESH"] if pc else []
    target = check_target(context) if use_active else None
    objs = [target] if target is not None else prints
    if not objs:
        return ("Wall check: nothing to check - select an object or run "
                "step 8 first")
    hull, weap = build_groups(work, p)
    num = print_numbers(p, hull + weap) if (hull or weap) else None
    t0 = time.time()
    msgs = []
    for o in objs:
        if o.get("spp_original") and not o.get("spp_unioned"):
            msgs.append(f"Walls, {o.name}: not measured - this model is "
                        f"overlapping shells, so a measurement would read "
                        f"the shells and not the finished print")
            continue
        if "spp_mm_per_unit" in o:
            mm = float(o["spp_mm_per_unit"])
        elif num:
            mm = num["mm_per_unit"]
        else:       # no kept objects to take the ship length from
            mm = p.target_length_mm / max(max(o.dimensions), 1e-9)
        if "spp_mm_per_unit" not in o or o.get("spp_manifold"):
            # object scale (print models and the manifold are unscaled)
            sc = o.matrix_world.to_scale()
            mm *= (abs(sc.x) + abs(sc.y) + abs(sc.z)) / 3.0
        if num:
            wall, line = num["wall_mm"], num["line_mm"]
        else:
            line = (p.line_width_mm or p.nozzle_mm * 1.05) \
                if p.printer_type == "FDM" else p.resin_min_wall_mm / 2.0
            wall = line * p.min_perimeters \
                if p.printer_type == "FDM" else p.resin_min_wall_mm
        res = measure_walls(o, mm, wall, line)
        if not res:
            continue
        name = str(o.get("spp_print_name", o.name))
        if "spp_print_name" in o:
            msgs.append(wall_message(name, res, "hollow" not in name))
        elif o.get("spp_manifold"):
            msgs.append(wall_message(
                name + " (at print scale)", res, True,
                "7. Seal gaps up to'"))
        else:
            msgs.append(wall_message(name + " (at print scale)", res, False))
    if target is None:
        show_only(context, work, "PRINT")
    show_heatmap(context, True)
    msgs.append(f"Heatmap shown ({time.time() - t0:.0f}s)")
    return " | ".join(msgs)


def step_check_prints(context, work):
    return step_check(context, work, use_active=False)


# ---------------------------------------------------------------------------
# Step 11 - slicer check (Bambu Studio on the command line)
# ---------------------------------------------------------------------------
#
# Slices the model with the real Bambu Studio (no window), reads the G-code
# back and marks every part of the surface that has no extrusion next to it:
# that part will not print. The model is placed on the plate at a known
# spot (no auto-arrange), so G-code and model line up; a small search then
# takes out the plate's own offset.

SLICE_ATTR = "spp_unprinted"            # face attribute, 1 = will not print
SLICE_COLOR = "Slicer check"            # corner colours for the viewport
COL_PRINTS = (0.55, 0.75, 0.55, 1.0)
COL_MISSING = (1.0, 0.05, 0.6, 1.0)
AIR_ATTR = "spp_mid_air"                # face attribute, 1 = starts in mid-air
COL_AIR = (0.9, 0.05, 0.02, 1.0)


def _mid_air_starts(ex, ey, li, cell=0.2, log=print):
    """Printed pieces that start in mid-air: on a 0.2 mm grid per layer, a
    printed cell is held when the layer below printed within one cell of it,
    or when it joins (through printed cells of its own layer) a cell that is
    held - so bridges and overhangs fixed at one end do not count, only
    pieces with nothing under any part of them. ex, ey: points along the
    lines (mm), li: their layer. Returns the cells and the places where
    such pieces start."""
    x0, y0 = float(ex.min()), float(ey.min())
    gx = np.floor((ex - x0) / cell).astype(np.int64) + 1
    gy = np.floor((ey - y0) / cell).astype(np.int64) + 1
    W = int(gx.max()) + 3
    H = int(gy.max()) + 3
    K = np.unique((li * H + gy) * W + gx)
    lay = K // (W * H)
    cy = (K // W) % H
    cx = K % W

    def has(k_):
        pos = np.minimum(np.searchsorted(K, k_), len(K) - 1)
        return K[pos] == k_

    held = lay == 0
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            held |= (lay > 0) & has(((lay - 1) * H + cy + dy) * W + cx + dx)
    # grow 'held' through the cells of each layer (bridges, overhangs)
    free = np.flatnonzero(~held)
    Kf = K[free]
    reached = np.zeros(len(free), dtype=bool)
    nb = [(dx, dy) for dy in (-1, 0, 1) for dx in (-1, 0, 1) if dx or dy]
    front = K[held]
    for it in range(2000):
        if not len(front):
            break
        cand = np.unique(np.concatenate([front + dy * W + dx for dx, dy in nb]))
        pos = np.minimum(np.searchsorted(Kf, cand), len(Kf) - 1) if len(Kf) else None
        if pos is None:
            break
        hit = Kf[pos] == cand
        pos = pos[hit]
        pos = pos[~reached[pos]]
        reached[pos] = True
        front = Kf[pos]
    air = free[~reached]
    keys = K[air]
    out = {"keys": keys, "x0": x0, "y0": y0, "cell": cell, "W": W, "H": H,
           "n_cells": int(len(keys)), "starts": [], "n_starts": 0}
    if not len(keys):
        log("no piece starts in mid-air")
        return out
    # group the cells into pieces (same layer or next layer, touching)
    al, ay_, ax_ = lay[air], cy[air], cx[air]
    order = np.lexsort((ax_, ay_, al))
    al, ay_, ax_ = al[order], ay_[order], ax_[order]
    kk = K[air][order]
    parent = np.arange(len(kk))

    def root(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a
    for dl in (0, 1):
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                if dl == 0 and (dy, dx) <= (0, 0):
                    continue
                q = ((al + dl) * H + ay_ + dy) * W + ax_ + dx
                pos = np.minimum(np.searchsorted(kk, q), len(kk) - 1)
                ok = np.flatnonzero(kk[pos] == q)
                for i_, j_ in zip(ok.tolist(), pos[ok].tolist()):
                    ra, rb = root(i_), root(j_)
                    if ra != rb:
                        parent[ra] = rb
    roots = np.array([root(i) for i in range(len(kk))])
    starts = []
    for r_ in np.unique(roots):
        m_ = roots == r_
        xs = x0 + (ax_[m_] - 0.5) * cell
        ys = y0 + (ay_[m_] - 0.5) * cell
        starts.append({"cells": int(m_.sum()), "layer": int(al[m_].min()),
                       "centre": [float(xs.mean()), float(ys.mean()), 0.0],
                       "size_mm": [round(float(xs.max() - xs.min()) + cell, 1),
                                   round(float(ys.max() - ys.min()) + cell, 1)]})
    # a single cell or two (under 0.1 mm2) is a line end, not a piece
    starts = [q for q in starts if q["cells"] >= 3]
    starts.sort(key=lambda q: -q["cells"])
    out["starts"] = starts
    out["n_starts"] = len(starts)
    log(f"{len(starts)} pieces start in mid-air ({len(keys)} cells)")
    return out
SLICE_SKIP = ("Custom", "Prime tower", "Wipe tower", "Skirt", "Brim",
              "Support", "Support interface", "Support transition")


def _bambu_dirs():
    import os
    app = os.path.join(os.environ.get("APPDATA", ""), "BambuStudio")
    return app


def find_bambu(path=""):
    """The Bambu Studio executable: the given path, else the usual places."""
    import os
    cands = [path] if path else []
    for root in (os.environ.get("ProgramFiles", r"C:\Program Files"),
                 os.environ.get("ProgramFiles(x86)", ""),
                 os.environ.get("LOCALAPPDATA", "")):
        if root:
            cands.append(os.path.join(root, "Bambu Studio", "bambu-studio.exe"))
    for d in "CDEFGH":
        cands.append(f"{d}:\\Bambu Studio\\bambu-studio.exe")
    cands += ["/Applications/BambuStudio.app/Contents/MacOS/BambuStudio",
              "/usr/bin/bambu-studio"]
    for c in cands:
        c = bpy.path.abspath(c) if c else c
        if c and os.path.isfile(c):
            return c
    return None


def bambu_current_presets():
    """The printer, process and filament Bambu Studio has selected now."""
    import os
    try:
        s = open(os.path.join(_bambu_dirs(), "BambuStudio.conf"),
                 encoding="utf-8", errors="replace").read()
        conf, _ = json.JSONDecoder().raw_decode(s)
        pr = conf.get("presets", {})
        fil = pr.get("filaments") or [pr.get("filament", "")]
        return pr.get("machine", ""), pr.get("process", ""), (fil[0] if fil else "")
    except Exception:
        return "", "", ""


def _preset_index(exe):
    """name -> preset json for the system and the user's own presets."""
    import os, glob
    idx = {}
    res = os.path.join(os.path.dirname(exe), "resources", "profiles")
    roots = glob.glob(os.path.join(res, "*")) + \
        glob.glob(os.path.join(_bambu_dirs(), "system", "*")) + \
        glob.glob(os.path.join(_bambu_dirs(), "user", "*"))
    for root in roots:
        for kind in ("machine", "process", "filament"):
            for f in glob.glob(os.path.join(root, kind, "**", "*.json"),
                               recursive=True):
                try:
                    j = json.load(open(f, encoding="utf-8"))
                except Exception:
                    continue
                if isinstance(j, dict) and "name" in j:
                    # the user's own presets win over system ones of that name
                    if (kind, j["name"]) not in idx or "user" in root:
                        idx[(kind, j["name"])] = j
    return idx


def _resolve_preset(idx, kind, name):
    chain, n, seen = [], name, set()
    while n and n not in seen:
        seen.add(n)
        j = idx.get((kind, n))
        if j is None:
            if not chain:
                raise RuntimeError(f"Bambu Studio {kind} preset not found: {n}")
            break
        chain.append(j)
        n = j.get("inherits")
    out = {}
    for j in reversed(chain):
        out.update(j)
    out.pop("inherits", None)
    out["name"] = name
    return out


def _write_stl(path, tris):
    """Binary STL from an (n, 3, 3) float array in mm."""
    n = len(tris)
    rec = np.zeros(n, dtype=[("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")])
    rec["v"] = tris
    with open(path, "wb") as fh:
        fh.write(b"\0" * 80)
        fh.write(np.uint32(n).tobytes())
        fh.write(rec.tobytes())


# File tag and fingerprint (v0.12.1). Every exported file gets a short tag
# (STL header, 3MF metadata, OBJ comment) and an invisible fingerprint: each
# vertex's X is nudged by at most 0.0007 mm so that round(X / 0.0001 mm) mod 7
# matches a hash of its Y and Z. Shared corners get the same nudge, so the
# mesh stays closed. A file from anything else matches on about 1 in 7
# vertices; a fingerprinted one on nearly all. It lasts while the file's own
# coordinates are kept (not after a re-export by another program).
_FP_UNIT = 1e-4
_FP_MOD = 7
_FP_BUCKET = 0.01


def _fp_want(y, z):
    by = np.round(np.asarray(y, dtype=np.float64) / _FP_BUCKET).astype(np.int64)
    bz = np.round(np.asarray(z, dtype=np.float64) / _FP_BUCKET).astype(np.int64)
    return ((by * 73856093) ^ (bz * 19349663)) % _FP_MOD


def _fp_apply(v):
    """Fingerprint an (n, 3) array of coordinates in mm (a new array)."""
    v = np.array(v, dtype=np.float64)
    if len(v) == 0:
        return v
    n = np.round(v[:, 0] / _FP_UNIT).astype(np.int64)
    d = (_fp_want(v[:, 1], v[:, 2]) - n) % _FP_MOD
    d = np.where(d > _FP_MOD // 2, d - _FP_MOD, d)
    v[:, 0] = (n + d) * _FP_UNIT
    return v


def _fp_apply_safe(v, tris, quant):
    """Fingerprint unique vertices 'v' of a mesh with triangles 'tris'
    (indices), leaving in place any vertex whose nudge would merge it with
    another one or flip or flatten a triangle. 'quant' turns coordinates into
    what the file will hold (float32 for STL, 6 decimals for text)."""
    v = np.asarray(v, dtype=np.float64)
    tris = np.asarray(tris, dtype=np.int64)
    new = _fp_apply(v)
    keep = np.zeros(len(v), bool)
    if len(tris):
        n0 = np.cross(v[tris[:, 1]] - v[tris[:, 0]], v[tris[:, 2]] - v[tris[:, 0]])
        has_area = np.linalg.norm(n0, axis=1) > 0
    cur = quant(new)
    for _ in range(10):
        cur = quant(np.where(keep[:, None], v, new))
        c = np.ascontiguousarray(cur + 0.0)     # +0.0 folds -0.0 into 0.0
        _, inv, cnt = np.unique(c.view(np.dtype((np.void, c.dtype.itemsize * 3))).ravel(),
                                return_inverse=True, return_counts=True)
        bad = cnt[inv.ravel()] > 1
        if len(tris):
            n1 = np.cross(cur[tris[:, 1]] - cur[tris[:, 0]], cur[tris[:, 2]] - cur[tris[:, 0]])
            badt = ((n0 * n1).sum(1) <= 0) & has_area
            bad[tris[badt].ravel()] = True
        bad &= ~keep
        if not bad.any():
            break
        keep |= bad
    return cur


def _q32(v):
    return np.asarray(v, dtype=np.float64).astype(np.float32).astype(np.float64)


def _q6(v):
    return np.round(np.asarray(v, dtype=np.float64), 6)


def _fp_score(v):
    """Share of distinct vertices that carry the fingerprint (0..1), allowing
    for the whole model having been moved along X (Bambu Studio re-centres
    the mesh when it saves a project)."""
    v = np.unique(np.asarray(v, dtype=np.float64).reshape(-1, 3), axis=0)
    if len(v) == 0:
        return 0.0, 0
    d = np.mod(v[:, 0] / _FP_UNIT - _fp_want(v[:, 1], v[:, 2]), _FP_MOD)
    h, e = np.histogram(d, bins=70, range=(0, _FP_MOD))
    k = int(np.argmax(np.convolve(np.r_[h, h[:9]], np.ones(10), "valid")[:70]))
    c = e[k] + 0.5
    ok = np.abs((d - c + 3.5) % _FP_MOD - 3.5) <= 0.5
    return float(ok.mean()), len(v)


def _spp_tag_text(name=""):
    ver = ".".join(str(x) for x in bl_info["version"])
    return (f"Ship Print Prep {ver}" + (f" | {name}" if name else "")
            + time.strftime(" | %Y-%m-%d"))


def _tag_stl(path, name="", fingerprint=True, tag=True):
    """Tag and fingerprint a binary STL written by Blender or the add-on."""
    with open(path, "rb") as fh:
        data = fh.read()
    if len(data) < 84:
        return False
    n = int(np.frombuffer(data, "<u4", 1, 80)[0])
    if 84 + n * 50 != len(data):
        return False                        # ASCII STL: left alone
    rec = np.frombuffer(data, dtype=[("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")],
                        count=n, offset=84).copy()
    if fingerprint and n:
        uv, inv = np.unique(rec["v"].reshape(-1, 3), axis=0, return_inverse=True)
        cur = _fp_apply_safe(uv.astype(np.float64), inv.reshape(-1, 3), _q32)
        rec["v"] = cur[inv.ravel()].astype(np.float32).reshape(-1, 3, 3)
    head = data[:80]
    if tag:
        head = _spp_tag_text(name).encode("ascii", "replace")[:80].ljust(80, b" ")
        if head[:5].lower() == b"solid":
            head = b"_" + head[1:]
    with open(path, "wb") as fh:
        fh.write(head + np.uint32(n).tobytes() + rec.tobytes())
    return True


def _tag_obj(path, name="", fingerprint=True, tag=True):
    """Tag and fingerprint an OBJ file (its 'v' lines)."""
    with open(path, encoding="utf-8", errors="replace") as fh:
        lines = fh.readlines()
    idx = [i for i, ln in enumerate(lines) if ln.startswith("v ")]
    if fingerprint and idx:
        v = np.array([[float(x) for x in lines[i].split()[1:4]] for i in idx])
        faces = []
        for ln in lines:
            if ln.startswith("f "):
                f = [int(t.split("/")[0]) for t in ln.split()[1:]]
                f = [k - 1 if k > 0 else len(v) + k for k in f]
                faces += [(f[0], f[j], f[j + 1]) for j in range(1, len(f) - 1)]
        tris = np.array(faces, dtype=np.int64).reshape(-1, 3)
        uq, inv = np.unique(_q6(v), axis=0, return_inverse=True)
        inv = inv.ravel()
        cur = _fp_apply_safe(uq, inv[tris], _q6)
        v = cur[inv]
        for i, (x, y, z) in zip(idx, v):
            rest = lines[i].split()[4:]
            lines[i] = f"v {x:.6f} {y:.6f} {z:.6f}" + ("".join(" " + r for r in rest)) + "\n"
    if tag:
        lines.insert(0, "# " + _spp_tag_text(name) + "\n")
    with open(path, "w", encoding="utf-8") as fh:
        fh.writelines(lines)
    return True


_VERT_RE = re.compile(r'<vertex x="([-0-9.eE+]+)" y="([-0-9.eE+]+)" z="([-0-9.eE+]+)"\s*/>')


_TRI_RE = re.compile(r'<triangle v1="(\d+)" v2="(\d+)" v3="(\d+)"')
_VERTS_BLOCK_RE = re.compile(r"(<vertices>)(.*?)(</vertices>)(.*?)(</triangles>|</mesh>)", re.S)


def _fp_mesh_text(m):
    """Fingerprint one <vertices>...</vertices><triangles>... block. Y and Z
    stay exactly as written; X is rewritten only where it is nudged."""
    vt = _VERT_RE.findall(m.group(2))
    if not vt:
        return m.group(0)
    v = np.array(vt, dtype=np.float64)
    tris = np.array(_TRI_RE.findall(m.group(4)), dtype=np.int64).reshape(-1, 3)
    uq, inv = np.unique(v, axis=0, return_inverse=True)
    inv = inv.ravel()
    cur = _fp_apply_safe(uq, inv[tris] if len(tris) else tris, lambda a: np.asarray(a, dtype=np.float64))[inv]
    moved = cur[:, 0] != v[:, 0]
    body = "".join(
        f'<vertex x="{nx:.4f}" y="{y}" z="{z}"/>' if mv else f'<vertex x="{x}" y="{y}" z="{z}"/>'
        for (x, y, z), nx, mv in zip(vt, cur[:, 0].tolist(), moved.tolist()))
    return m.group(1) + body + m.group(3) + m.group(4) + m.group(5)


def _tag_3mf(path, name="", fingerprint=True, tag=True):
    """Tag and fingerprint a Bambu project: the vertices of its mesh files
    (in the file's own coordinates) and a metadata entry in the main model
    file."""
    import os, zipfile, shutil, tempfile
    tmp = tempfile.mktemp(suffix=".3mf", dir=os.path.dirname(path))
    with zipfile.ZipFile(path) as zin, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout:
        for it in zin.infolist():
            data = zin.read(it.filename)
            if it.filename.startswith("3D/") and it.filename.endswith(".model"):
                txt = data.decode("utf-8")
                if fingerprint:
                    txt = _VERTS_BLOCK_RE.sub(_fp_mesh_text, txt)
                if tag and it.filename == "3D/3dmodel.model":
                    t = _spp_tag_text(name).replace("&", "&amp;").replace("<", "&lt;").replace('"', "&quot;")
                    m = re.search(r"<model\b[^>]*>", txt)
                    if m:
                        head = m.group(0)
                        if "xmlns:spp=" not in head:
                            head = head[:-1] + ' xmlns:spp="http://schemas.shipprintprep/2026"' + ">"
                        txt = (txt[:m.start()] + head + f'\n <metadata name="spp:Maker">{t}</metadata>'
                               + txt[m.end():])
                data = txt.encode("utf-8")
            zout.writestr(it, data)
    shutil.move(tmp, path)
    return True


def check_file_fingerprint(path):
    """Look for the add-on's tag and fingerprint in an STL, OBJ or 3MF.
    Returns a dict: tag (text or None), share (0..1), vertices, verdict."""
    import zipfile
    low = path.lower()
    tag, verts = None, np.zeros((0, 3))
    if low.endswith(".3mf"):
        z = zipfile.ZipFile(path)
        vs = []
        for nm in z.namelist():
            if nm.startswith("3D/") and nm.endswith(".model"):
                txt = z.read(nm).decode("utf-8", "replace")
                m = re.search(r'<metadata name="spp:Maker">([^<]*)</metadata>', txt)
                if m:
                    tag = m.group(1)
                vs += [[float(a), float(b), float(c)] for a, b, c in _VERT_RE.findall(txt)]
        verts = np.array(vs) if vs else verts
    elif low.endswith(".obj"):
        vs = []
        with open(path, encoding="utf-8", errors="replace") as fh:
            for ln in fh:
                if ln.startswith("v "):
                    vs.append([float(x) for x in ln.split()[1:4]])
                elif ln.startswith("# Ship Print Prep"):
                    tag = ln[2:].strip()
        verts = np.array(vs) if vs else verts
    else:
        with open(path, "rb") as fh:
            data = fh.read()
        n = int(np.frombuffer(data, "<u4", 1, 80)[0]) if len(data) >= 84 else 0
        if n and 84 + n * 50 == len(data):
            rec = np.frombuffer(data, dtype=[("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")],
                                count=n, offset=84)
            verts = rec["v"].reshape(-1, 3).astype(np.float64)
            h = data[:80].decode("ascii", "replace")
            if "Ship Print Prep" in h:
                tag = h.strip().lstrip("_").strip()
    share, nv = _fp_score(verts)
    if nv < 50:
        verdict = "too few points to tell"
    elif share > 0.6:
        verdict = "fingerprint found"
    elif share > 0.3:
        verdict = "partly there (the file may have been edited)"
    else:
        verdict = "no fingerprint"
    return {"tag": tag, "share": share, "vertices": nv, "verdict": verdict}


def _gcode_lines(path):
    """Lines of a G-code file, or of the G-code inside a sliced Bambu
    project (.gcode.3mf / .3mf)."""
    import zipfile, io
    if path.lower().endswith(".3mf"):
        z = zipfile.ZipFile(path)
        names = [n for n in z.namelist() if n.lower().endswith(".gcode")]
        if not names:
            raise RuntimeError("the project has no G-code - slice it and use "
                               "'Export plate sliced file' in Bambu Studio")
        return io.TextIOWrapper(z.open(sorted(names)[0]), encoding="utf-8",
                                errors="replace")
    return open(path, "r", encoding="utf-8", errors="replace")


def read_slice_settings(path):
    """Print settings stored in a sliced Bambu project, or the
    '; key = value' lines at the end of a plain G-code file."""
    import os, zipfile
    cfg = {}
    try:
        if path.lower().endswith(".3mf"):
            with zipfile.ZipFile(path) as z:
                n = [k for k in z.namelist()
                     if k.lower().endswith("project_settings.config")]
                if n:
                    cfg = json.loads(z.read(n[0]).decode("utf-8", "replace"))
        else:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                fh.seek(max(0, os.path.getsize(path) - 400000))
                for line in fh:
                    if line.startswith("; ") and " = " in line:
                        k, v = line[2:].split(" = ", 1)
                        cfg[k.strip()] = v.strip()
    except Exception:
        pass
    return cfg


def _read_gcode(path):
    """Extrusion moves: arrays x0, y0, x1, y1, layer, and per layer the
    middle height of the layer (mm). Reads .gcode or a sliced .3mf; arcs
    (G2/G3, Bambu's arc fitting) are split into short lines."""
    import math
    segs = []
    layers = []
    z_top = 0.0
    h = 0.1
    lay = -1
    x = y = 0.0
    e_abs = False
    e_last = 0.0
    feat_ok = False
    started = False
    with _gcode_lines(path) as fh:
        for line in fh:
            c = line[:1]
            if c == "G":
                arc = line.startswith("G2 ") or line.startswith("G3 ")
                if not (arc or line.startswith("G1 ") or line.startswith("G0 ")):
                    if line.startswith("G92"):
                        e_last = 0.0
                    continue
                nx, ny, ne = x, y, None
                ci = cj = 0.0
                for tok in line.split(";", 1)[0].split()[1:]:
                    k = tok[:1]
                    if k == "X":
                        nx = float(tok[1:])
                    elif k == "Y":
                        ny = float(tok[1:])
                    elif k == "E":
                        ne = float(tok[1:])
                    elif k == "I":
                        ci = float(tok[1:])
                    elif k == "J":
                        cj = float(tok[1:])
                if ne is not None:
                    de = ne - e_last if e_abs else ne
                    if e_abs:
                        e_last = ne
                    if de > 0 and started and feat_ok and lay >= 0:
                        if arc:
                            cx, cy = x + ci, y + cj
                            r = math.hypot(x - cx, y - cy)
                            a0 = math.atan2(y - cy, x - cx)
                            a1 = math.atan2(ny - cy, nx - cx)
                            if line[1] == "2":          # clockwise
                                while a1 >= a0:
                                    a1 -= 2 * math.pi
                            else:
                                while a1 <= a0:
                                    a1 += 2 * math.pi
                            n = max(2, int(abs(a1 - a0) * r / 0.2) + 1)
                            px_, py_ = x, y
                            for t in range(1, n + 1):
                                if t == n:
                                    qx, qy = nx, ny
                                else:
                                    a = a0 + (a1 - a0) * t / n
                                    qx = cx + r * math.cos(a)
                                    qy = cy + r * math.sin(a)
                                segs.append((px_, py_, qx, qy, lay))
                                px_, py_ = qx, qy
                        elif nx != x or ny != y:
                            segs.append((x, y, nx, ny, lay))
                x, y = nx, ny
            elif c == ";":
                if line.startswith("; FEATURE:"):
                    feat_ok = line[10:].strip() not in SLICE_SKIP
                elif line.startswith("; Z_HEIGHT:"):
                    z_top = float(line[11:])
                    lay += 1
                    layers.append(z_top - h * 0.5)
                elif line.startswith("; LAYER_HEIGHT:"):
                    h = float(line[15:])
                    if layers and lay >= 0:
                        layers[lay] = z_top - h * 0.5
                elif line.startswith("; MACHINE_START_GCODE_END"):
                    started = True
                elif line.startswith("; MACHINE_END_GCODE_START"):
                    started = False
            elif c == "M":
                if line.startswith("M82"):
                    e_abs = True
                elif line.startswith("M83"):
                    e_abs = False
    s = np.array(segs, dtype=np.float64).reshape(-1, 5)
    lz = np.array(layers, dtype=np.float64)
    # with supports Bambu Studio adds support-only layers between the
    # model's own (independent support layer height); counted as model
    # layers, points snapped to them and read as unprinted (Gladius 29%,
    # v0.11.19). Keep only layers with model lines and renumber.
    if len(s):
        used = np.unique(s[:, 4].astype(np.int64))
        if len(used) < len(lz):
            remap = np.full(len(lz), -1, dtype=np.int64)
            remap[used] = np.arange(len(used))
            s[:, 4] = remap[s[:, 4].astype(np.int64)]
            lz = lz[used]
    return s, lz


def _mark_unprinted(ob, P, tv, tp, R, shift, segs, lay_z, tol_mm,
                    log=print):
    """Mark the faces of 'ob' that the G-code does not print (pink, face
    attribute SLICE_ATTR, selected) and the ones that start printing in
    mid-air (red, AIR_ATTR). P: the model's vertices in print position (mm,
    plate coordinates), tv/tp: loop triangles and their faces, R/shift: how
    P was made from the model (for the reported places)."""
    from mathutils.kdtree import KDTree
    me = ob.data
    nt = len(tv)
    if not len(segs):
        raise RuntimeError("the G-code has no extrusion")

    # extrusion lines as points every 0.1 mm, at their layer's middle height
    ZS = 10.0           # layers count as far apart: only same-layer matches
    step = 0.1
    L = np.hypot(segs[:, 2] - segs[:, 0], segs[:, 3] - segs[:, 1])
    n = np.maximum(np.ceil(L / step).astype(np.int64), 1) + 1
    si = np.repeat(np.arange(len(segs)), n)
    tt = (np.arange(len(si)) - np.repeat(np.cumsum(n) - n, n)) / np.repeat(n - 1, n)
    ex = segs[si, 0] + (segs[si, 2] - segs[si, 0]) * tt
    ey = segs[si, 1] + (segs[si, 3] - segs[si, 1]) * tt
    ez = lay_z[segs[si, 4].astype(np.int64)] * ZS
    log(f"{len(segs):,} extrusion moves on {len(lay_z)} layers, "
        f"{len(ex):,} points")
    isl = _mid_air_starts(ex, ey, segs[si, 4].astype(np.int64), log=log)
    for q in isl["starts"]:
        q["centre"][2] = float(lay_z[q["layer"]])
    # each layer's printed extent, for the plate offset below
    nl = len(lay_z)
    li = segs[si, 4].astype(np.int64)
    e_lo = np.full((nl, 2), np.inf)
    e_hi = np.full((nl, 2), -np.inf)
    exy = np.stack([ex, ey], axis=1)
    np.minimum.at(e_lo, li, exy)
    np.maximum.at(e_hi, li, exy)
    del exy, li
    kd = KDTree(len(ex))
    ins = kd.insert
    for i, p_ in enumerate(np.stack([ex, ey, ez], axis=1).tolist()):
        ins(p_, i)
    kd.balance()
    del ex, ey, ez, si, tt

    # surface samples: every triangle's centre, plus more on big triangles
    tri = P[tv]
    area = 0.5 * np.linalg.norm(np.cross(tri[:, 1] - tri[:, 0],
                                         tri[:, 2] - tri[:, 0]), axis=1)
    spacing = 0.3
    extra = int(min(1500000, area.sum() / spacing ** 2))
    rng = np.random.default_rng(1)
    ti = np.concatenate([np.arange(nt), rng.choice(nt, extra, p=area / area.sum())])
    u = rng.random((len(ti), 2))
    u[:nt] = 1.0 / 3.0
    flip = u.sum(1) > 1.0
    u[flip] = 1.0 - u[flip]
    S = tri[ti, 0] + (tri[ti, 1] - tri[ti, 0]) * u[:, :1] + \
        (tri[ti, 2] - tri[ti, 0]) * u[:, 1:]

    lz = lay_z
    j = np.clip(np.searchsorted(lz, S[:, 2]), 0, len(lz) - 1)
    j0 = np.clip(j - 1, 0, len(lz) - 1)

    def dist(Sxy, ja, jb, off):
        out = np.empty(len(Sxy))
        find = kd.find
        q = Sxy + off
        za, zb = lz[ja] * ZS, lz[jb] * ZS
        for i in range(len(q)):
            a = find((q[i, 0], q[i, 1], za[i]))[2]
            if a > tol_mm:
                b = find((q[i, 0], q[i, 1], zb[i]))[2]
                a = min(a, b)
            out[i] = a
        return out

    # the plate's own offset (a few mm on some printers). On every layer,
    # how far the printed edge sits from the model's edge, on each side;
    # the value most layers agree on, per side (a wing tip that does not
    # print moves its side on those layers only), and the two sides
    # averaged (the walls sit the same half line inside on both, so that
    # cancels). A best fit over 1,500 samples wandered 0.2 mm between two
    # builds of the same ship and marked walls that print as missing
    # (MOLE); the middle of the printed extent was thrown 3 mm by the A1's
    # wing tips.
    # the model's edge on each layer: exactly where its edges cross the
    # layer's slicing height (the middle of the layer, as the slicer cuts)
    m_lo = np.full((nl, 2), np.inf)
    m_hi = np.full((nl, 2), -np.inf)
    for _a, _b in ((0, 1), (1, 2), (2, 0)):
        A_ = tri[:, _a]
        B_ = tri[:, _b]
        i0 = np.searchsorted(lay_z, np.minimum(A_[:, 2], B_[:, 2]))
        i1 = np.searchsorted(lay_z, np.maximum(A_[:, 2], B_[:, 2]))
        cnt = i1 - i0
        sel = np.flatnonzero(cnt > 0)
        if not len(sel):
            continue
        c_ = cnt[sel]
        rep = np.repeat(sel, c_)
        first = np.concatenate([[0], np.cumsum(c_)[:-1]])
        li_ = np.repeat(i0[sel], c_) + np.arange(len(rep)) - np.repeat(first, c_)
        za, zb = A_[rep, 2], B_[rep, 2]
        tt_ = (lay_z[li_] - za) / np.where(zb != za, zb - za, 1.0)
        xy = A_[rep, :2] + (B_[rep, :2] - A_[rep, :2]) * tt_[:, None]
        np.minimum.at(m_lo, li_, xy)
        np.maximum.at(m_hi, li_, xy)
        del rep, li_, xy, tt_, za, zb
    ok = (np.isfinite(e_lo).all(1) & np.isfinite(m_lo).all(1)
          & ((e_hi - e_lo) > 2.0).all(1))

    def _mode(x):
        x = x[np.abs(x) < 10.0]
        if len(x) < 5:
            return 0.0
        h, edges = np.histogram(x, bins=np.arange(-10.0, 10.0001, 0.02))
        h = np.convolve(h, np.ones(5), mode="same")
        c = 0.5 * (edges[np.argmax(h)] + edges[np.argmax(h) + 1])
        near = x[np.abs(x - c) <= 0.06]
        return float(near.mean()) if len(near) else c
    off_s = np.zeros(2)
    if ok.sum() >= 5:
        for ax in range(2):
            lo_d = _mode(e_lo[ok, ax] - m_lo[ok, ax])
            hi_d = _mode(e_hi[ok, ax] - m_hi[ok, ax])
            off_s[ax] = -0.5 * (lo_d + hi_d)  # dist() looks at S - off
    off = off_s
    pick = rng.choice(len(S), min(1500, len(S)), replace=False)
    fit = float(np.minimum(dist(S[pick, :2], j[pick], j0[pick], -off),
                           0.5).mean())
    log(f"plate offset {off[0]:+.2f}, {off[1]:+.2f} mm (fit {fit:.3f} mm)")
    d = dist(S[:, :2], j, j0, -off)
    miss = d > tol_mm
    # samples on a layer cell that prints in mid-air (or next to one)
    isl_hit = np.zeros(len(S), dtype=bool)
    if isl["n_cells"]:
        gx = np.floor((S[:, 0] - off[0] - isl["x0"]) / isl["cell"]).astype(np.int64) + 1
        gy = np.floor((S[:, 1] - off[1] - isl["y0"]) / isl["cell"]).astype(np.int64) + 1
        for jj in (j, j0):
            for dy in (-2, -1, 0, 1, 2):
                for dx in (-2, -1, 0, 1, 2):
                    k_ = (jj * isl["H"] + gy + dy) * isl["W"] + gx + dx
                    pos = np.minimum(np.searchsorted(isl["keys"], k_), len(isl["keys"]) - 1)
                    isl_hit |= isl["keys"][pos] == k_

    # faces: share of their samples that do not print
    fp = tp[ti]
    nf = len(me.polygons)
    m_cnt = np.bincount(fp, weights=miss, minlength=nf)
    a_cnt = np.bincount(fp, minlength=nf)
    bad = (a_cnt > 0) & (m_cnt > 0.5 * a_cnt)
    i_cnt = np.bincount(fp, weights=isl_hit, minlength=nf)
    air = (a_cnt > 0) & (i_cnt > 0.3 * a_cnt)
    w = area[ti] / np.maximum(np.bincount(ti, minlength=nt)[ti], 1)
    pct = 100.0 * float(w[miss].sum()) / max(float(w.sum()), 1e-30)

    attr = me.attributes.get(SLICE_ATTR)
    if attr is None:
        attr = me.attributes.new(SLICE_ATTR, "FLOAT", "FACE")
    attr.data.foreach_set("value", bad.astype(np.float32))
    if me.color_attributes.get(SLICE_COLOR) is None:
        me.color_attributes.new(SLICE_COLOR, "BYTE_COLOR", "CORNER")
    col = me.color_attributes[SLICE_COLOR]
    ls_ = np.empty(nf, dtype=np.int64)
    me.polygons.foreach_get("loop_total", ls_)
    rgba = np.where(np.repeat(bad, ls_)[:, None], COL_MISSING, COL_PRINTS)
    rgba = np.where(np.repeat(air, ls_)[:, None], COL_AIR, rgba)
    a_attr = me.attributes.get(AIR_ATTR)
    if a_attr is None:
        a_attr = me.attributes.new(AIR_ATTR, "FLOAT", "FACE")
    a_attr.data.foreach_set("value", air.astype(np.float32))
    col.data.foreach_set("color", rgba.astype(np.float32).ravel())
    me.color_attributes.active_color = col
    me.polygons.foreach_set("select", bad)
    me.update()

    # where: clusters of missing samples on a 2 mm grid (print mm, model axes)
    places = []
    if miss.any():
        cell = np.floor(((S[miss] - shift) @ R) / 2.0).astype(np.int64)
        keys, cnt = np.unique(cell, axis=0, return_counts=True)
        lab = {tuple(k): i for i, k in enumerate(keys)}
        parent = list(range(len(keys)))

        def root(a):
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a
        for i, k in enumerate(keys):
            for dxyz in ((1, 0, 0), (0, 1, 0), (0, 0, 1)):
                o_ = lab.get((k[0] + dxyz[0], k[1] + dxyz[1], k[2] + dxyz[2]))
                if o_ is not None:
                    ra, rb = root(i), root(o_)
                    if ra != rb:
                        parent[ra] = rb
        roots = np.array([root(i) for i in range(len(keys))])
        for r_ in np.unique(roots):
            m_ = roots == r_
            c_ = (keys[m_] * 2.0 + 1.0)
            places.append({"samples": int(cnt[m_].sum()),
                           "centre_mm": [round(float(v), 1) for v in
                                         np.average(c_, axis=0, weights=cnt[m_])],
                           "size_mm": [round(float(v), 1) for v in
                                       c_.max(0) - c_.min(0) + 2.0]})
        places.sort(key=lambda q: -q["samples"])
    lw_len = np.hypot(segs[:, 2] - segs[:, 0], segs[:, 3] - segs[:, 1])
    first = segs[:, 4] == 0
    res = {"unprinted_pct": pct, "faces_unprinted": int(bad.sum()),
           "places": places[:25], "n_places": len(places),
           "layers": int(len(lay_z)),
           "tol_mm": round(float(tol_mm), 3),
           "plate_offset_mm": [round(float(v), 3) for v in off],
           "plate_fit_mm": round(fit, 4),
           "air_starts": isl["n_starts"], "air_faces": int(air.sum()),
           "air_places": [{"centre_mm": [round(float(v), 1) for v in
                                         (np.array(q["centre"]) + [off[0], off[1], 0.0] - shift) @ R],
                           "layer": q["layer"], "size_mm": q["size_mm"]}
                          for q in isl["starts"][:25]],
           "first_layer_mm": round(float(lw_len[first].sum()), 1),
           "height_mm": round(float(lay_z.max() + 0.5 * (lay_z[1] - lay_z[0])
                                    if len(lay_z) > 1 else lay_z.max()), 1)}
    ob["spp_slice_unprinted_pct"] = pct
    ob["spp_slice_faces"] = int(bad.sum())
    ob["spp_slice_places"] = len(places)
    ob["spp_slice_air_starts"] = isl["n_starts"]
    ob["spp_slice_offset"] = [float(off[0]), float(off[1])]
    return res


def slice_check(ob, mm_per_unit, exe, printer, process, filament,
                arachne=True, tol_mm=0.25, workdir=None, log=print,
                tilt_x=0.0, tilt_y=0.0, tilt_z=0.0, close_seams_mm=0.0):
    """Slice 'ob' with Bambu Studio and mark the faces that do not print.
    Returns a summary dict; stores the face attribute SLICE_ATTR, the corner
    colours SLICE_COLOR and selects the faces that do not print."""
    import os, subprocess, tempfile, time as _t
    from mathutils.kdtree import KDTree
    t0 = _t.time()
    me = ob.data
    me.calc_loop_triangles()
    nt = len(me.loop_triangles)
    if nt == 0:
        raise RuntimeError("the object has no faces")
    co = np.empty(len(me.vertices) * 3, dtype=np.float32)
    me.vertices.foreach_get("co", co)
    co = co.reshape(-1, 3).astype(np.float64)
    mw = np.array(ob.matrix_world, dtype=np.float64)
    co = (co @ mw[:3, :3].T + mw[:3, 3]) * mm_per_unit
    # turned to the print position (Bambu 'Rotate (absolute)': X, then Y,
    # then Z about the world axes)
    R = print_rotation(tilt_x, tilt_y, tilt_z)
    co = co @ R.T
    tv = np.empty(nt * 3, dtype=np.int64)
    me.loop_triangles.foreach_get("vertices", tv)
    tv = tv.reshape(-1, 3)
    tp = np.empty(nt, dtype=np.int64)
    me.loop_triangles.foreach_get("polygon_index", tp)

    # place on the plate: lowest point on the bed, centred on the bed
    idx = _preset_index(exe)
    m_cfg = _resolve_preset(idx, "machine", printer)
    p_cfg = _resolve_preset(idx, "process", process)
    f_cfg = _resolve_preset(idx, "filament", filament)
    try:
        pts = [tuple(float(v) for v in s.split("x"))
               for s in m_cfg.get("printable_area", ["0x0", "256x256"])]
        bx = np.array(pts)
        bed_c = (bx.min(0) + bx.max(0)) * 0.5
        bed_sz = bx.max(0) - bx.min(0)
    except Exception:
        bed_c, bed_sz = np.array([128.0, 128.0]), np.array([256.0, 256.0])
    lo, hi = co.min(0), co.max(0)
    size = hi - lo
    if size[0] > bed_sz[0] or size[1] > bed_sz[1]:
        raise RuntimeError(f"the model is {size[0]:.0f} x {size[1]:.0f} mm, "
                           f"bigger than the {bed_sz[0]:.0f} x {bed_sz[1]:.0f} "
                           f"mm plate - lower the print length")
    shift = np.array([bed_c[0] - (lo[0] + hi[0]) * 0.5,
                      bed_c[1] - (lo[1] + hi[1]) * 0.5, -lo[2]])
    P = co + shift

    if close_seams_mm > 0.0:
        p_cfg["slice_closing_radius"] = f"{close_seams_mm * 0.5:g}"
    walls_preset = str(p_cfg.get("wall_generator", "classic"))
    if arachne:
        p_cfg["wall_generator"] = "arachne"
    # the outer wall's centre line sits half a line inside the surface, so
    # a wider nozzle needs a wider margin (0.4 nozzle: 0.42 mm lines)
    def _num(v, base):
        v = v[0] if isinstance(v, list) else v
        v = str(v).strip()
        return base * float(v[:-1]) / 100.0 if v.endswith("%") else float(v)
    try:
        nozzle = _num(m_cfg.get("nozzle_diameter", "0.4"), 0.4)
        lw = _num(p_cfg.get("outer_wall_line_width")
                  or p_cfg.get("line_width") or nozzle, nozzle)
        lw = lw if lw > 0 else nozzle
    except Exception:
        lw = 0.42
    # half a line (the outer wall's middle sits that far in) + 0.1 mm. With
    # + 0.2 a thin fin next to a printed wall was within reach of that
    # wall's line and counted as printed (MOLE, v0.11.8)
    tol_mm = max(tol_mm, 0.5 * lw + 0.1)
    # supports only when needed: a tilted model, or one Bambu Studio will
    # not slice without them (parts that start in mid-air). Support lines
    # are left out when the G-code is read.
    tilted = abs(R[2, 2] - 1.0) > 1e-6     # turning about Z alone is not a tilt
    p_cfg.update({"brim_type": "no_brim",
                  "enable_support": "1" if tilted else "0",
                  "enable_arc_fitting": "0", "enable_prime_tower": "0",
                  "skirt_loops": "0"})
    wd = workdir or tempfile.mkdtemp(prefix="spp_slice_")
    os.makedirs(wd, exist_ok=True)
    stl = os.path.join(wd, "model.stl")
    _write_stl(stl, P[tv])
    flags = 0x08000000 if os.name == "nt" else 0     # no console window
    gpath = os.path.join(wd, "plate_1.gcode")
    for attempt in (0, 1):
        for f in ("plate_1.gcode", "result.json"):
            if os.path.exists(os.path.join(wd, f)):
                os.remove(os.path.join(wd, f))
        paths = {}
        for k, cfg in (("machine", m_cfg), ("process", p_cfg), ("filament", f_cfg)):
            paths[k] = os.path.join(wd, k + ".json")
            json.dump(cfg, open(paths[k], "w", encoding="utf-8"), indent=1)
        log(f"slicing {nt:,} triangles with Bambu Studio ({process}"
            + (", with supports" if p_cfg["enable_support"] == "1" else "") + ")")
        r = subprocess.run([exe, "--arrange", "0", "--slice", "0",
                            "--load-settings", paths["machine"] + ";" + paths["process"],
                            "--load-filaments", paths["filament"],
                            "--outputdir", wd, stl],
                           capture_output=True, text=True, timeout=4 * 3600,
                           creationflags=flags)
        if os.path.exists(gpath) or p_cfg["enable_support"] == "1":
            break
        p_cfg["enable_support"] = "1"
    if not os.path.exists(gpath):
        msg = ""
        try:
            msg = json.load(open(os.path.join(wd, "result.json"))).get("error_string", "")
        except Exception:
            pass
        raise RuntimeError(f"Bambu Studio did not slice (code {r.returncode}) {msg}")
    t_slice = _t.time() - t0
    log(f"sliced in {t_slice:.0f}s, reading the G-code")
    segs, lay_z = _read_gcode(gpath)
    res = _mark_unprinted(ob, P, tv, tp, R, shift, segs, lay_z, tol_mm, log)
    res.update({"slice_s": round(t_slice, 1), "total_s": round(_t.time() - t0, 1),
                "process": process, "printer": printer, "filament": filament,
                "tilt": [float(tilt_x), float(tilt_y), float(tilt_z)],
                "line_mm": round(float(lw), 3), "workdir": wd,
                "walls": p_cfg.get("wall_generator", "classic"),
                "walls_preset": walls_preset})
    res["first_layer_mm2"] = round(res["first_layer_mm"] * lw, 1)
    ob["spp_slice_process"] = process
    return res


def _cfg1(v, default=""):
    """One value from a Bambu config entry (they are often lists)."""
    if isinstance(v, list):
        v = v[0] if v else default
    return default if v is None else str(v)


def slice_file_check(ob, mm_per_unit, path, tilt_x=0.0, tilt_y=0.0, tilt_z=0.0,
                     tol_mm=0.25, log=print):
    """Read a slice made in Bambu Studio (sliced .3mf or .gcode, exported
    from Bambu Studio with your own settings) and mark the faces of 'ob' it
    does not print, as slice_check does after slicing itself. The model is
    turned to the step 11 print position; the slice's own place on the
    plate is found from its printed lines."""
    import time as _t
    t0 = _t.time()
    me = ob.data
    me.calc_loop_triangles()
    nt = len(me.loop_triangles)
    if nt == 0:
        raise RuntimeError("the object has no faces")
    co = np.empty(len(me.vertices) * 3, dtype=np.float32)
    me.vertices.foreach_get("co", co)
    co = co.reshape(-1, 3).astype(np.float64)
    mw = np.array(ob.matrix_world, dtype=np.float64)
    co = (co @ mw[:3, :3].T + mw[:3, 3]) * mm_per_unit
    R = print_rotation(tilt_x, tilt_y, tilt_z)
    co = co @ R.T
    tv = np.empty(nt * 3, dtype=np.int64)
    me.loop_triangles.foreach_get("vertices", tv)
    tv = tv.reshape(-1, 3)
    tp = np.empty(nt, dtype=np.int64)
    me.loop_triangles.foreach_get("polygon_index", tp)
    cfg = read_slice_settings(path)
    log(f"reading {path}")
    segs, lay_z = _read_gcode(path)
    if not len(segs):
        raise RuntimeError("the file has no printed lines")
    lo, hi = co.min(0), co.max(0)
    g_lo = np.array([min(segs[:, 0].min(), segs[:, 2].min()),
                     min(segs[:, 1].min(), segs[:, 3].min())])
    g_hi = np.array([max(segs[:, 0].max(), segs[:, 2].max()),
                     max(segs[:, 1].max(), segs[:, 3].max())])
    dz = float(lay_z[1] - lay_z[0]) if len(lay_z) > 1 else 0.2
    g_size = np.array([*(g_hi - g_lo), float(lay_z.max()) + 0.5 * dz])
    m_size = hi - lo
    if (np.abs(g_size - m_size) > np.maximum(3.0, 0.04 * m_size)).any():
        raise RuntimeError(
            f"the slice is {g_size[0]:.0f} x {g_size[1]:.0f} x {g_size[2]:.0f} mm but "
            f"the model in the print position X {tilt_x:g} Y {tilt_y:g} Z {tilt_z:g} "
            f"is {m_size[0]:.0f} x {m_size[1]:.0f} x {m_size[2]:.0f} mm - set the "
            "step 11 print position to the slice's 'Rotate (absolute)' values "
            "and check the print length (or Bambu's scale)")
    shift = np.array([*((g_lo + g_hi) * 0.5 - (lo[:2] + hi[:2]) * 0.5), -lo[2]])
    P = co + shift
    try:
        lw = float(_cfg1(cfg.get("outer_wall_line_width"), "0") or 0) or \
            float(_cfg1(cfg.get("line_width"), "0.42") or 0.42)
    except ValueError:
        lw = 0.42
    lw = lw if lw > 0 else 0.42
    tol_mm = max(tol_mm, 0.5 * lw + 0.1)
    res = _mark_unprinted(ob, P, tv, tp, R, shift, segs, lay_z, tol_mm, log)
    res.update({"total_s": round(_t.time() - t0, 1), "file": path,
                "process": _cfg1(cfg.get("print_settings_id"), "?"),
                "printer": _cfg1(cfg.get("printer_settings_id"), "?"),
                "walls": _cfg1(cfg.get("wall_generator"), "?"),
                "supports": _cfg1(cfg.get("enable_support"), "?"),
                "tilt": [float(tilt_x), float(tilt_y), float(tilt_z)],
                "line_mm": round(float(lw), 3)})
    res["first_layer_mm2"] = round(res["first_layer_mm"] * lw, 1)
    ob["spp_slice_process"] = res["process"] + " (from file)"
    return res


def _mark_project_changes(path, keys):
    """List 'keys' as changed from the system process preset in a Bambu
    project. Bambu Studio keeps a project's process values only for the
    keys listed there; the rest it takes from the system preset again when
    the project is opened, which put the gap closing back to 0.049 (Titan,
    v0.11.21a)."""
    import os, zipfile, shutil, tempfile
    tmp = tempfile.mktemp(suffix=".3mf", dir=os.path.dirname(path))
    with zipfile.ZipFile(path) as zin, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout:
        for it in zin.infolist():
            data = zin.read(it.filename)
            if it.filename.endswith("project_settings.config"):
                cfg = json.loads(data.decode("utf-8"))
                diff = cfg.get("different_settings_to_system") or [""]
                if not isinstance(diff, list):
                    diff = [str(diff)]
                have = [k for k in str(diff[0]).split(";") if k]
                for k in keys:
                    if k not in have:
                        have.append(k)
                diff[0] = ";".join(sorted(have))
                cfg["different_settings_to_system"] = diff
                data = json.dumps(cfg, indent=4).encode("utf-8")
            zout.writestr(it, data)
    shutil.move(tmp, path)


def _box_mesh(x0, x1, y0, y1, z0, z1):
    """A closed box as numpy verts, tris (outward faces)."""
    v = np.array([[x, y, z] for z in (z0, z1) for y in (y0, y1) for x in (x0, x1)], float)
    t = np.array([[0, 2, 1], [1, 2, 3], [4, 5, 6], [5, 7, 6], [0, 1, 4], [1, 5, 4],
                  [2, 6, 3], [3, 6, 7], [0, 4, 2], [2, 4, 6], [1, 3, 5], [3, 7, 5]])
    return v, t


def _stamp_site(co, tv, w_mm, h_mm, allowed=None, margin_mm=2.0, cell=0.5, bin_mm=0.3):
    """Find room for a w x h mm box (plus margin) on a flat face that faces
    down in the print: the face on the plate first, else the biggest flat
    underside at any height. 'allowed' limits it to some triangles (the
    ship's own underside). Returns the centre (x, y), the face height z and
    whether the box is turned 90 degrees, or None."""
    tri = co[tv]
    n = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
    ln = np.linalg.norm(n, axis=1)
    ok = ln > 1e-12
    nz = np.zeros(len(tri))
    nz[ok] = n[ok, 2] / ln[ok]
    dn = nz < -0.97
    if allowed is not None:
        dn &= allowed
    if not dn.any():
        return None
    tz = tri[:, :, 2].mean(1)
    area = ln * 0.5
    zb = np.floor(tz / bin_mm).astype(np.int64)
    bins = {}
    for k in np.unique(zb[dn]):
        bins[int(k)] = float(area[dn & (zb == k)].sum())
    order = sorted(bins, key=lambda k: (k != 0, -bins[k]))
    need = (w_mm + 2 * margin_mm) * (h_mm + 2 * margin_mm)
    for k in order[:12]:
        if bins[k] < need:
            continue
        sel = dn & (zb == k)
        got = _stamp_window(tri[sel][:, :, :2], w_mm, h_mm, margin_mm, cell)
        if got is not None:
            return got[0], got[1], float(tz[sel].mean()), got[2]
    return None


def _stamp_window(tri, w_mm, h_mm, margin_mm, cell):
    """The box position on one flat area (2D triangles), or None."""
    lo = tri.reshape(-1, 2).min(0) - cell
    hi = tri.reshape(-1, 2).max(0) + cell
    nx, ny = (np.ceil((hi - lo) / cell)).astype(int) + 1
    if nx * ny > 40_000_000:
        return None
    grid = np.zeros((ny, nx), dtype=bool)
    for a, b, c in tri:
        tl = np.floor((np.minimum(np.minimum(a, b), c) - lo) / cell).astype(int)
        th = np.ceil((np.maximum(np.maximum(a, b), c) - lo) / cell).astype(int)
        xs = lo[0] + (np.arange(tl[0], th[0] + 1) + 0.5) * cell
        ys = lo[1] + (np.arange(tl[1], th[1] + 1) + 0.5) * cell
        X, Y = np.meshgrid(xs, ys)
        d = (b[1] - c[1]) * (a[0] - c[0]) + (c[0] - b[0]) * (a[1] - c[1])
        if abs(d) < 1e-12:
            continue
        l1 = ((b[1] - c[1]) * (X - c[0]) + (c[0] - b[0]) * (Y - c[1])) / d
        l2 = ((c[1] - a[1]) * (X - c[0]) + (a[0] - c[0]) * (Y - c[1])) / d
        inside = (l1 >= -1e-9) & (l2 >= -1e-9) & (1 - l1 - l2 >= -1e-9)
        grid[tl[1]:th[1] + 1, tl[0]:th[0] + 1] |= inside[:grid.shape[0] - tl[1], :grid.shape[1] - tl[0]]
    sat = np.zeros((ny + 1, nx + 1), dtype=np.int64)
    sat[1:, 1:] = grid.cumsum(0).cumsum(1)
    best = None
    for turned in (False, True):
        bw, bh = (h_mm, w_mm) if turned else (w_mm, h_mm)
        kx = int(np.ceil((bw + 2 * margin_mm) / cell))
        ky = int(np.ceil((bh + 2 * margin_mm) / cell))
        if kx > nx or ky > ny:
            continue
        full = (sat[ky:, kx:] - sat[:-ky, kx:] - sat[ky:, :-kx] + sat[:-ky, :-kx]) == kx * ky
        iy, ix = np.nonzero(full)
        if len(iy) == 0:
            continue
        cx = lo[0] + (ix + kx * 0.5) * cell
        cy = lo[1] + (iy + ky * 0.5) * cell
        mid = np.array([cx.mean(), cy.mean()])
        k = int(np.argmin((cx - mid[0]) ** 2 + (cy - mid[1]) ** 2))
        cand = (float(cx[k]), float(cy[k]), turned, len(iy))
        if best is None or cand[3] > best[3]:
            best = cand
    return None if best is None else best[:3]


def _parse_transform(s):
    """A 3MF transform string as a 4x4 matrix."""
    f = [float(x) for x in s.split()]
    m = np.eye(4)
    m[:3, 0], m[:3, 1], m[:3, 2], m[:3, 3] = f[0:3], f[3:6], f[6:9], f[9:12]
    return m


def _add_stamp_to_3mf(path, co, tv, rot=None, size_mm=6.0, log=print):
    """Add the maker's mark to a Bambu project: two side-by-side squares on a
    flat face of the ship's underside, as modifiers of the same object (no
    second part, no second filament). On a raised underside, which prints as
    a bridge, one square's lines run at 45 degrees and the other's at 135,
    so the mark shows as a small herringbone patch in the sheen; on a face on
    the plate both squares print concentric. The surface stays flush.
    'rot' is the print rotation, so that only faces that are the ship's own
    underside are used. Returns a note for the report, or None."""
    import os, re as _re, uuid, zipfile, shutil, tempfile
    allowed = None
    if rot is not None:
        tri = co[tv]
        n = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
        ln = np.linalg.norm(n, axis=1)
        ln[ln < 1e-12] = 1.0
        ship_n = (n / ln[:, None]) @ np.asarray(rot)      # back to ship axes
        allowed = ship_n[:, 2] < -0.9
    site = None
    for s in (size_mm, size_mm * 0.75, size_mm * 0.5):
        if s < 2.5:
            break
        site = _stamp_site(co, tv, 2 * s, s, allowed)
        if site is not None:
            break
    if site is None:
        log("stamp: no flat face on the ship's underside big enough for it, left out")
        return None
    cx, cy, fz, turned = site
    fz = 0.0 if fz < 0.3 else fz
    z0, z1 = fz - 0.2, fz + 1.2              # all the bottom layers
    boxes = []
    for i, ang in enumerate((45, 135)):
        a0, a1 = -s + i * s, i * s            # the two squares side by side
        if turned:
            v, t = _box_mesh(cx - s * 0.5, cx + s * 0.5, cy + a0, cy + a1, z0, z1)
        else:
            v, t = _box_mesh(cx + a0, cx + a1, cy - s * 0.5, cy + s * 0.5, z0, z1)
        boxes.append((v, t, ang))
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        root = z.read("3D/3dmodel.model").decode("utf-8")
        mcfg_name = "Metadata/model_settings.config"
        mcfg = z.read(mcfg_name).decode("utf-8") if mcfg_name in names else None
        comp = _re.search(r'<component\b[^>]*?p:path="([^"]+)"[^>]*?/>', root)
        if comp is None or mcfg is None:
            log("stamp: the project layout is not the one expected, left out")
            return None
        sub = comp.group(1).lstrip("/")
        subxml = z.read(sub).decode("utf-8")
    ctag = comp.group(0)
    m_t = _re.search(r'transform="([^"]+)"', ctag)
    m_obj = _re.search(r'objectid="(\d+)"', ctag)
    total = _parse_transform(m_t.group(1)) if m_t else np.eye(4)
    pid = None
    for ob_m in _re.finditer(r'<object\b[^>]*\bid="(\d+)"[^>]*>.*?</object>', root, _re.S):
        if ctag in ob_m.group(0):
            pid = ob_m.group(1)
            break
    m_ob = _re.search(r'<object id="' + str(pid) + r'"[^>]*>.*?</object>', mcfg, _re.S)
    if pid is None or m_ob is None:
        log("stamp: the project layout is not the one expected, left out")
        return None
    item = _re.search(r'<item\b[^>]*objectid="' + pid + r'"[^>]*/>', root)
    if item is not None:
        it_t = _re.search(r'transform="([^"]+)"', item.group(0))
        if it_t:
            total = _parse_transform(it_t.group(1)) @ total
    # where Bambu put the model, against where we put it on the plate
    sv = np.array([[float(a), float(b), float(c)] for a, b, c in _re.findall(
        r'<vertex x="([-0-9.eE+]+)" y="([-0-9.eE+]+)" z="([-0-9.eE+]+)"', subxml)])
    shift = np.zeros(3)
    if len(sv):
        on_plate = sv @ total[:3, :3].T + total[:3, 3]
        shift = (on_plate.min(0) + on_plate.max(0)) * 0.5 - (co.min(0) + co.max(0)) * 0.5
        shift[2] = on_plate.min(0)[2] - co.min(0)[2]
        if np.abs(shift).max() > 0.05:
            log(f"stamp: Bambu moved the model by {np.round(shift, 2).tolist()} mm, following it")
    inv = np.linalg.inv(total)
    ids = [int(x) for x in _re.findall(r'<object\b[^>]*\bid="(\d+)"', subxml)]
    ids += [int(x) for x in _re.findall(r'<object\b[^>]*\bid="(\d+)"', root)]
    nid = max(ids + [0]) + 1
    blk = m_ob.group(0)
    mat = _re.search(r'<part id="' + (m_obj.group(1) if m_obj else "1")
                     + r'"[^>]*>.*?(<metadata key="matrix" value="[^"]*"/>)', blk, _re.S)
    objs, comps, parts = "", "", ""
    for i, (v, t, ang) in enumerate(boxes):
        oid = nid + i
        lv = (v + shift) @ inv[:3, :3].T + inv[:3, 3]
        vx = "".join(f'<vertex x="{a:.6f}" y="{b:.6f}" z="{c:.6f}"/>' for a, b, c in lv)
        tx = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in t)
        u = f' p:UUID="{uuid.uuid4()}"' if "p:UUID" in subxml else ""
        objs += (f'<object id="{oid}"{u} type="model"><mesh><vertices>{vx}</vertices>'
                 f'<triangles>{tx}</triangles></mesh></object>\n')
        u2 = f' p:UUID="{uuid.uuid4()}"' if "p:UUID" in ctag else ""
        comps += (f'<component p:path="{comp.group(1)}" objectid="{oid}"{u2}'
                  + (f' transform="{m_t.group(1)}"' if m_t else "") + "/>")
        parts += (f'    <part id="{oid}" subtype="modifier_part">\n'
                  f'      <metadata key="name" value="Ship Print Prep mark {i + 1}"/>\n'
                  + (f"      {mat.group(1)}\n" if mat else "")
                  + f'      <metadata key="bridge_angle" value="{ang}"/>\n'
                  f'      <metadata key="bottom_surface_pattern" value="concentric"/>\n'
                  f'    </part>\n')
    k = subxml.rfind("</resources>")
    subxml = subxml[:k] + objs + subxml[k:]
    root = root.replace(ctag, ctag + comps, 1)
    k = blk.rfind("</object>")
    mcfg = mcfg.replace(blk, blk[:k] + parts + blk[k:], 1)
    tmp = tempfile.mktemp(suffix=".3mf", dir=os.path.dirname(path))
    with zipfile.ZipFile(path) as zin, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout:
        for it in zin.infolist():
            if it.filename == "3D/3dmodel.model":
                data = root.encode("utf-8")
            elif it.filename == sub:
                data = subxml.encode("utf-8")
            elif it.filename == mcfg_name:
                data = mcfg.encode("utf-8")
            else:
                data = zin.read(it.filename)
            zout.writestr(it, data)
    shutil.move(tmp, path)
    where = "the face on the plate" if fz == 0.0 else f"the flat underside {fz:.1f} mm up"
    note = (f"maker's mark ({2 * s:g} x {s:g} mm) on the ship's underside at "
            f"{cx:.0f}, {cy:.0f} mm, {where}, same filament")
    log(note)
    return note


def export_bambu_project(ob, mm_per_unit, path, exe, printer, process, filament,
                         tilt_x=0.0, tilt_y=0.0, tilt_z=0.0, arachne=True,
                         close_seams_mm=0.4, stamp=None, tag=True,
                         fingerprint=True, ship_name="", log=print):
    """Write a Bambu Studio project (.3mf) with the model turned to the print
    position and standing in the middle of the plate, and the printer,
    process and filament presets in it, with Arachne walls (if asked) and
    seams narrower than 'close_seams_mm' closed on every layer. Opens in
    Bambu Studio ready to slice."""
    import os, subprocess, tempfile
    me = ob.data
    me.calc_loop_triangles()
    nt = len(me.loop_triangles)
    if nt == 0:
        raise RuntimeError("the object has no faces")
    co = np.empty(len(me.vertices) * 3, dtype=np.float32)
    me.vertices.foreach_get("co", co)
    co = co.reshape(-1, 3).astype(np.float64)
    mw = np.array(ob.matrix_world, dtype=np.float64)
    co = (co @ mw[:3, :3].T + mw[:3, 3]) * mm_per_unit
    co = co @ print_rotation(tilt_x, tilt_y, tilt_z).T
    tv = np.empty(nt * 3, dtype=np.int64)
    me.loop_triangles.foreach_get("vertices", tv)
    tv = tv.reshape(-1, 3)
    idx = _preset_index(exe)
    m_cfg = _resolve_preset(idx, "machine", printer)
    p_cfg = _resolve_preset(idx, "process", process)
    f_cfg = _resolve_preset(idx, "filament", filament)
    try:
        bx = np.array([[float(v) for v in s_.split("x")]
                       for s_ in m_cfg.get("printable_area", ["0x0", "256x256"])])
        bed_c, bed_sz = (bx.min(0) + bx.max(0)) * 0.5, bx.max(0) - bx.min(0)
    except Exception:
        bed_c, bed_sz = np.array([128.0, 128.0]), np.array([256.0, 256.0])
    lo, hi = co.min(0), co.max(0)
    size = hi - lo
    if size[0] > bed_sz[0] or size[1] > bed_sz[1]:
        raise RuntimeError(f"the model is {size[0]:.0f} x {size[1]:.0f} mm, "
                           f"bigger than the {bed_sz[0]:.0f} x {bed_sz[1]:.0f} mm plate")
    co += np.array([bed_c[0] - (lo[0] + hi[0]) * 0.5,
                    bed_c[1] - (lo[1] + hi[1]) * 0.5, -lo[2]])
    changed = []
    if arachne and p_cfg.get("wall_generator", "classic") != "arachne":
        p_cfg["wall_generator"] = "arachne"
        changed.append("Arachne walls")
    if close_seams_mm > 0.0:
        p_cfg["slice_closing_radius"] = f"{close_seams_mm * 0.5:g}"
        changed.append(f"seams under {close_seams_mm:g} mm closed "
                       f"(gap closing radius {close_seams_mm * 0.5:g})")
    wd = tempfile.mkdtemp(prefix="spp_project_")
    name = str(ob.get("spp_print_name", ob.name))
    safe = "".join(c if c.isalnum() or c in " -_." else "_" for c in name).strip() or "model"
    stl = os.path.join(wd, safe + ".stl")
    _write_stl(stl, co[tv])
    paths = {}
    for k, cfg in (("machine", m_cfg), ("process", p_cfg), ("filament", f_cfg)):
        paths[k] = os.path.join(wd, k + ".json")
        json.dump(cfg, open(paths[k], "w", encoding="utf-8"), indent=1)
    out_dir, out_name = os.path.split(os.path.abspath(path))
    os.makedirs(out_dir, exist_ok=True)
    flags = 0x08000000 if os.name == "nt" else 0
    log(f"writing the Bambu project {path}")
    r = subprocess.run([exe, "--arrange", "0",
                        "--load-settings", paths["machine"] + ";" + paths["process"],
                        "--load-filaments", paths["filament"],
                        "--outputdir", out_dir, "--export-3mf", out_name, stl],
                       capture_output=True, text=True, timeout=3600, creationflags=flags)
    if not os.path.exists(path):
        raise RuntimeError(f"Bambu Studio did not write the project (code {r.returncode})")
    keys = [k for k in ("wall_generator", "slice_closing_radius")
            if (k == "wall_generator" and arachne) or (k == "slice_closing_radius" and close_seams_mm > 0.0)]
    if keys:
        _mark_project_changes(path, keys)
    if stamp:
        try:
            note = _add_stamp_to_3mf(path, co, tv, rot=print_rotation(tilt_x, tilt_y, tilt_z),
                                     log=log, **stamp)
        except Exception as e:
            note = None
            log(f"stamp: left out ({e})")
        changed.append("maker's mark added" if note else "no room for the maker's mark")
    if tag or fingerprint:
        try:
            _tag_3mf(path, ship_name or name, fingerprint, tag)
        except Exception as e:      # noqa: BLE001 - the project is still fine
            log(f"tag: left out ({e})")
    return {"path": path, "changed": changed, "size_mm": [round(float(v), 1) for v in size],
            "process": process, "printer": printer}


def _slice_message(name, res, p):
    """The step 11 report line for one model."""
    m = (f"Slicer check, {name}: {res['unprinted_pct']:.2f}% of the surface "
         f"does not print ({res['faces_unprinted']:,} faces in "
         f"{res['n_places']} places, pink, selected; {res['layers']} layers, "
         f"{res.get('process', '')}"
         + (", from your slice file" if res.get("file") else "")
         + (f", print position X {p.slicer_tilt_x:g} Y {p.slicer_tilt_y:g} "
            f"Z {p.slicer_tilt_z:g} degrees"
            if (p.slicer_tilt_x or p.slicer_tilt_y or p.slicer_tilt_z) else "") + ")")
    if res["places"]:
        m += " | biggest at " + "; ".join(
            f"{q['centre_mm']} mm ({q['size_mm'][0]:.0f}x{q['size_mm'][1]:.0f}x{q['size_mm'][2]:.0f})"
            for q in res["places"][:3])
    if res.get("air_starts"):
        m += (f" | {res['air_starts']} pieces start in mid-air (red"
              + (", supports are off in the slice" if res.get("supports") == "0" else "")
              + "), biggest at " + "; ".join(
                  f"{q['centre_mm']} mm" for q in res["air_places"][:3]))
    a, h = res.get("first_layer_mm2", 0.0), res.get("height_mm", 0.0)
    if h > 40 and a < h * h / 100.0:
        m += (f" | small base: the first layer touches the plate on about "
              f"{a:.0f} mm2 for a {h:.0f} mm tall print - it may tip over")
    walls = res.get("walls", "")
    if walls == "classic":
        m += (" | Classic walls: hull skin thinner than about one line gets no "
              "wall at all and leaves a hole - set Wall generator to Arachne in "
              "Bambu Studio (Quality > Wall generator)")
    elif res.get("walls_preset") == "classic":
        m += (" | Your Bambu process uses Classic walls; this check sliced with "
              "Arachne. With Classic, thin hull skin does not print - set Arachne "
              "in Bambu Studio, or untick 'Arachne walls' here to see what "
              "Classic leaves out")
    return m


def _view_attr(mode):
    return SLICE_COLOR if mode == "SLICE" else WALL_COLOR


def view_objects(context, mode):
    """Objects that have the colours for 'mode': the selected active mesh if
    it has them, otherwise every visible mesh that has them."""
    name = _view_attr(mode)
    o = context.view_layer.objects.active
    if o is not None and o.type == "MESH" and o.select_get() \
            and o.data.color_attributes.get(name) is not None:
        return [o]
    return [o for o in context.view_layer.objects
            if o.type == "MESH" and o.visible_get()
            and o.data.color_attributes.get(name) is not None]


def view_is_on(context, mode):
    """True when the viewports show colours and the models show 'mode'."""
    on = False
    for win in context.window_manager.windows:
        for area in win.screen.areas:
            if area.type == "VIEW_3D":
                sh = area.spaces.active.shading
                if sh.type in ("SOLID", "WIREFRAME") and sh.color_type == "VERTEX":
                    on = True
    if not on:
        return False
    objs = view_objects(context, mode)
    name = _view_attr(mode)
    return bool(objs) and all(
        o.data.color_attributes.active_color is not None
        and o.data.color_attributes.active_color.name == name for o in objs)


def set_view(context, mode, on):
    """Show the slicer check ('SLICE') or wall heatmap ('WALLS') colours, or
    go back to normal colours. Showing the slicer view also selects the
    faces that do not print again."""
    if not on:
        show_heatmap(context, False)
        return 0
    objs = view_objects(context, mode)
    name = _view_attr(mode)
    was_edit = context.mode == "EDIT_MESH"
    if was_edit:
        bpy.ops.object.mode_set(mode="OBJECT")
    for o in objs:
        me = o.data
        me.color_attributes.active_color = me.color_attributes[name]
        if mode == "SLICE" and me.attributes.get(SLICE_ATTR) is not None:
            a = np.empty(len(me.polygons), dtype=np.float32)
            me.attributes[SLICE_ATTR].data.foreach_get("value", a)
            me.polygons.foreach_set("select", a > 0.5)
        me.update()
    if was_edit:
        bpy.ops.object.mode_set(mode="EDIT")
    show_heatmap(context, True)
    return len(objs)


# ---------------------------------------------------------------------------
# Print position (step 11): X/Y/Z as Bambu Studio shows them, import from a
# Bambu Studio project, and a preview of the model turned to it
# ---------------------------------------------------------------------------
#
# Bambu Studio keeps an object's rotation as rotation_transform(x, y, z) =
# Rz(z) * Ry(y) * Rx(x) about the world axes, the same matrix as Blender's
# XYZ Euler, and both use Z up. The add-on's STL/OBJ exports keep Blender's
# axes (forward Y, up Z), so 0, 0, 0 in Bambu is the model as it is in
# Blender. Bambu shows 'Rotate (absolute)' as Eigen's eulerAngles(2, 1, 0)
# of that matrix (Z within 0..180), which bambu_angles() repeats so that an
# imported position reads exactly as it does in Bambu Studio.

PREVIEW_COLL_PROP = "spp_print_preview"
PREVIEW_GAP = 0.15            # gap between ship and preview, share of ship size


def print_rotation(x_deg, y_deg, z_deg):
    """3x3 rotation for a print position in degrees (Bambu = Blender XYZ)."""
    from mathutils import Euler
    e = Euler((np.radians(x_deg), np.radians(y_deg), np.radians(z_deg)), "XYZ")
    return np.array(e.to_matrix(), dtype=np.float64)


def bambu_angles(R):
    """X, Y, Z in degrees as Bambu Studio's 'Rotate (absolute)' shows the
    rotation R (Eigen eulerAngles(2, 1, 0), then X and Z swapped)."""
    import math
    m = np.asarray(R, dtype=np.float64)
    i, j, k = 2, 1, 0          # Eigen: a0 = 2, a1 = 1 -> odd
    r0 = math.atan2(m[j, k], m[k, k])
    c2 = math.hypot(m[i, i], m[i, j])
    if r0 < 0:
        r0 += math.pi
        r1 = math.atan2(-m[i, k], -c2)
    else:
        r1 = math.atan2(-m[i, k], c2)
    s1, c1 = math.sin(r0), math.cos(r0)
    r2 = math.atan2(s1 * m[k, i] - c1 * m[j, i], c1 * m[j, j] - s1 * m[k, j])
    z, y, x = r0, r1, r2
    out = [math.degrees(v) for v in (x, y, z)]
    return [0.0 if abs(v) < 0.001 else round(v, 2) for v in out]


def _3mf_matrix(text):
    """3MF transform attribute (12 numbers, row vector form) as a 3x3
    rotation for column vectors, with any scale taken out."""
    v = [float(t) for t in (text or "").split()]
    if len(v) != 12:
        return np.eye(3)
    M = np.array(v[:9], dtype=np.float64).reshape(3, 3).T
    n = np.linalg.norm(M, axis=0)
    n[n < 1e-12] = 1.0
    return M / n


def read_bambu_position(path):
    """Print position of the biggest model in a Bambu Studio project
    (.3mf). Returns (x, y, z) degrees as Bambu shows them, the model's name
    and how many models the project has."""
    import zipfile
    import xml.etree.ElementTree as ET
    ns3 = "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"
    nsp = "{http://schemas.microsoft.com/3dmanufacturing/production/2015/06}"
    with zipfile.ZipFile(path) as z:
        names = {n.lower(): n for n in z.namelist()}
        main = names.get("3d/3dmodel.model")
        if main is None:
            raise RuntimeError("not a 3MF project (no 3D/3dmodel.model)")
        root = ET.fromstring(z.read(main))
        sizes = {"/" + n.lstrip("/").lower(): z.getinfo(n).file_size
                 for n in z.namelist()}
        names_cfg = {}
        cfg = names.get("metadata/model_settings.config")
        if cfg:
            try:
                for ob in ET.fromstring(z.read(cfg)).iter("object"):
                    for md in ob.findall("metadata"):
                        if md.get("key") == "name":
                            names_cfg[ob.get("id")] = md.get("value")
            except Exception:
                pass
    objs = {o.get("id"): o for o in root.iter(ns3 + "object")}
    items = list(root.iter(ns3 + "item"))
    if not items:
        raise RuntimeError("the project has no models on its plates")
    best = None
    for it in items:
        oid = it.get("objectid")
        ob = objs.get(oid)
        R_item = _3mf_matrix(it.get("transform"))
        R = R_item
        score = 0
        if ob is not None:
            comps = list(ob.iter(ns3 + "component"))
            if comps:
                # the biggest part (volume) sets the model's own turn
                def csize(c):
                    pth = (c.get(nsp + "path") or "").lower()
                    return sizes.get("/" + pth.lstrip("/"), 0)
                big = max(comps, key=csize)
                score = sum(csize(c) for c in comps)
                R = R_item @ _3mf_matrix(big.get("transform"))
            else:
                score = len(ob.findall(".//" + ns3 + "vertex"))
        name = names_cfg.get(oid) or (ob.get("name") if ob is not None else None) \
            or f"object {oid}"
        if best is None or score > best[0]:
            best = (score, R, name)
    return bambu_angles(best[1]), best[2], len(items)


def _preview_sources(context):
    """The models the preview shows: step 8 print models, otherwise the
    step 7 model. Returns (objects, mm per Blender unit or None)."""
    p = context.scene.spp
    work = p.work
    if work is None or work.name not in bpy.data.collections:
        return [], None
    for cat in ("PRINT", "MANIFOLD"):
        c = cat_collection(work, cat, create=False)
        objs = [o for o in c.objects if o.type == "MESH"
                and len(o.data.vertices)] if c else []
        if objs:
            break
    if not objs:
        return [], None
    mm = None
    o = objs[0]
    if "spp_mm_per_unit" in o and not o.get("spp_manifold"):
        mm = float(o["spp_mm_per_unit"])
    else:
        try:
            hull, weap = build_groups(work, p)
            if hull or weap:
                mm = print_numbers(p, hull + weap)["mm_per_unit"]
        except Exception:
            mm = None
    return objs, mm


def _preview_collection(create=True):
    for c in bpy.data.collections:
        if c.get(PREVIEW_COLL_PROP):
            return c
    if not create:
        return None
    c = bpy.data.collections.new("SPP Print Position (preview)")
    c[PREVIEW_COLL_PROP] = True
    c.color_tag = "COLOR_05"
    return c


def remove_print_preview():
    c = _preview_collection(create=False)
    if c is None:
        return
    for o in list(c.objects):
        me = o.data
        bpy.data.objects.remove(o, do_unlink=True)
        if me is not None and me.users == 0 and me.get(PREVIEW_COLL_PROP):
            bpy.data.meshes.remove(me)
    bpy.data.collections.remove(c)


def _bed_size_mm(p):
    """Width and depth of the current Bambu printer's plate in mm."""
    try:
        exe = find_bambu(p.slicer_path)
        if exe:
            m_cfg = _resolve_preset(_preset_index(exe), "machine",
                                    p.slicer_printer or bambu_current_presets()[0])
            pts = np.array([[float(v) for v in s_.split("x")]
                            for s_ in m_cfg.get("printable_area", [])])
            if len(pts):
                return pts.max(0) - pts.min(0)
    except Exception:
        pass
    return np.array([256.0, 256.0])


_BED_CACHE = {}


def update_print_preview(context):
    """Build or refresh the print position preview (or remove it when it is
    switched off). Returns the model size on the plate in mm, or None."""
    p = context.scene.spp
    if not p.print_preview:
        remove_print_preview()
        return None
    objs, mm = _preview_sources(context)
    c = _preview_collection()
    if c.name not in context.scene.collection.children:
        context.scene.collection.children.link(c)
    for o in list(c.objects):
        me = o.data
        bpy.data.objects.remove(o, do_unlink=True)
        if me is not None and me.users == 0 and me.get(PREVIEW_COLL_PROP):
            bpy.data.meshes.remove(me)
    c["spp_info"] = ""
    if not objs:
        c["spp_info"] = "Nothing to show yet - run step 7 or 8 first"
        return None
    R = print_rotation(p.slicer_tilt_x, p.slicer_tilt_y, p.slicer_tilt_z)
    # world points of every model (the turn is about their common middle)
    lo_s, hi_s = np.full(3, np.inf), np.full(3, -np.inf)
    pts = []
    for o in objs:
        me = o.data
        co = np.empty(len(me.vertices) * 3, dtype=np.float32)
        me.vertices.foreach_get("co", co)
        co = co.reshape(-1, 3).astype(np.float64)
        mw = np.array(o.matrix_world, dtype=np.float64)
        co = co @ mw[:3, :3].T + mw[:3, 3]
        lo_s, hi_s = np.minimum(lo_s, co.min(0)), np.maximum(hi_s, co.max(0))
        pts.append(co)
    ctr = (lo_s + hi_s) * 0.5
    lo_r, hi_r = np.full(3, np.inf), np.full(3, -np.inf)
    for co in pts:
        q = (co - ctr) @ R.T
        lo_r, hi_r = np.minimum(lo_r, q.min(0)), np.maximum(hi_r, q.max(0))
    size_r = hi_r - lo_r
    # stand it on the ship's floor, beside the ship (+X)
    gap = PREVIEW_GAP * float(max(hi_s - lo_s))
    place = np.array([hi_s[0] + gap + size_r[0] * 0.5, ctr[1], lo_s[2]])
    shift = place - np.array([(lo_r[0] + hi_r[0]) * 0.5,
                              (lo_r[1] + hi_r[1]) * 0.5, lo_r[2]])
    M = Matrix.Identity(4)
    M3 = Matrix(R.tolist())
    for r in range(3):
        for k in range(3):
            M[r][k] = M3[r][k]
    T = Matrix.Translation(Vector(shift.tolist())) @ M \
        @ Matrix.Translation(Vector((-ctr).tolist()))
    for o in objs:
        name = str(o.get("spp_print_name", o.name))
        po = bpy.data.objects.new(f"{name} (print position)", o.data)
        po.matrix_world = T @ o.matrix_world
        po.hide_select = True
        po["spp_preview"] = True
        c.objects.link(po)
    # the plate outline, at print scale when the scale is known
    key = (p.slicer_path, p.slicer_printer)
    bed = _BED_CACHE.get(key)
    if bed is None:
        bed = _bed_size_mm(p)
        _BED_CACHE.clear()
        _BED_CACHE[key] = bed
    info = ""
    if mm:
        w, d = bed / mm
        x0, y0, z0 = place
        bm_ = bpy.data.meshes.new("SPP plate outline")
        bm_[PREVIEW_COLL_PROP] = True
        v = [(x0 - w / 2, y0 - d / 2, z0), (x0 + w / 2, y0 - d / 2, z0),
             (x0 + w / 2, y0 + d / 2, z0), (x0 - w / 2, y0 + d / 2, z0)]
        bm_.from_pydata(v, [(0, 1), (1, 2), (2, 3), (3, 0)], [])
        pl = bpy.data.objects.new("Bambu plate (print position)", bm_)
        pl.hide_select = True
        pl["spp_preview"] = True
        c.objects.link(pl)
        smm = size_r * mm
        fits = smm[0] <= bed[0] + 1e-6 and smm[1] <= bed[1] + 1e-6
        info = (f"On the plate: {smm[0]:.0f} x {smm[1]:.0f} mm, "
                f"{smm[2]:.0f} mm high"
                + ("" if fits else f" - bigger than the {bed[0]:.0f} x "
                                   f"{bed[1]:.0f} mm plate"))
    c["spp_info"] = info
    return info


def _draw_print_position(box, p):
    sub = box.box()
    sub.label(text="Print position (degrees)", icon="ORIENTATION_GIMBAL")
    sub.label(text="As Bambu Studio 'Rotate (absolute)'")
    row = sub.row(align=True)
    row.prop(p, "slicer_tilt_x")
    row.prop(p, "slicer_tilt_y")
    row.prop(p, "slicer_tilt_z")
    row = sub.row(align=True)
    row.operator("spp.import_bambu_position", icon="IMPORT")
    row.operator("spp.reset_print_position", icon="LOOP_BACK", text="")
    sub.prop(p, "print_preview", toggle=True,
             icon="HIDE_OFF" if p.print_preview else "HIDE_ON")
    if p.print_preview:
        c = _preview_collection(create=False)
        info = c.get("spp_info", "") if c else ""
        for part in (info.split(" - ") if info else []):
            r = sub.row()
            r.alert = "bigger" in part
            r.label(text=part)


def step_slice_check(context, work):
    """Slice the step 9 target (the selected active mesh, otherwise the
    print models) in Bambu Studio and mark the faces that do not print."""
    p = context.scene.spp
    exe = find_bambu(p.slicer_path)
    if exe is None:
        return ("Slicer check: Bambu Studio not found - set its path in "
                "'Bambu Studio' under 11")
    cur = bambu_current_presets()
    printer = p.slicer_printer or cur[0]
    process = p.slicer_process or cur[1]
    filament = p.slicer_filament or cur[2]
    if not (printer and process and filament):
        return ("Slicer check: no Bambu Studio presets - fill in printer, "
                "process and filament under 11")
    pc = cat_collection(work, "PRINT", create=False)
    prints = [o for o in pc.objects if o.type == "MESH"] if pc else []
    target = check_target(context)
    objs = [target] if target is not None else prints
    if not objs:
        return "Slicer check: nothing to check - select an object or run step 8 first"
    hull, weap = build_groups(work, p)
    num = print_numbers(p, hull + weap) if (hull or weap) else None
    msgs = []
    for o in objs:
        if "spp_mm_per_unit" in o and not o.get("spp_manifold"):
            mm = float(o["spp_mm_per_unit"])
        elif num:
            mm = num["mm_per_unit"]
        else:
            mm = p.target_length_mm / max(max(o.dimensions), 1e-9)
        res = slice_check(o, mm, exe, printer, process, filament,
                          arachne=p.slicer_arachne, tol_mm=p.slicer_tol_mm,
                          tilt_x=p.slicer_tilt_x, tilt_y=p.slicer_tilt_y,
                          tilt_z=p.slicer_tilt_z,
                          close_seams_mm=p.slicer_close_seams_mm,
                          log=lambda m: print("Ship Print Prep: slicer check:", m))
        name = str(o.get("spp_print_name", o.name))
        msgs.append(_slice_message(name, res, p))
    show_heatmap(context, True)
    return " | ".join(msgs)


def _model_mm(o, p, work):
    """mm per Blender unit of a model, as step 11 uses it."""
    if "spp_mm_per_unit" in o and not o.get("spp_manifold"):
        return float(o["spp_mm_per_unit"])
    hull, weap = build_groups(work, p) if work is not None else ([], [])
    if hull or weap:
        return print_numbers(p, hull + weap)["mm_per_unit"]
    return p.target_length_mm / max(max(o.dimensions), 1e-9)


def step_slice_file(context, work, path):
    """Mark what a slice made in Bambu Studio (sliced .3mf or .gcode) does
    not print, on the selected active mesh or the single print model."""
    p = context.scene.spp
    target = check_target(context)
    if target is None:
        pc = cat_collection(work, "PRINT", create=False)
        prints = [o for o in pc.objects if o.type == "MESH"] if pc else []
        if len(prints) != 1:
            return ("Slice file check: select the model the slice was made from "
                    "(a slice file holds one plate)")
        target = prints[0]
    res = slice_file_check(target, _model_mm(target, p, work), path,
                           p.slicer_tilt_x, p.slicer_tilt_y, p.slicer_tilt_z,
                           tol_mm=p.slicer_tol_mm,
                           log=lambda m: print("Ship Print Prep: slice file check:", m))
    show_heatmap(context, True)
    return _slice_message(str(target.get("spp_print_name", target.name)), res, p)


# ---------------------------------------------------------------------------
# Step 10 - colours
# ---------------------------------------------------------------------------

MAX_COLOR_GROUPS = 20
COLOR_WORDS = (       # first match wins; used to guess a preview colour
    ("white", (0.90, 0.90, 0.90)), ("black", (0.02, 0.02, 0.02)),
    ("red", (0.60, 0.03, 0.03)), ("blue", (0.05, 0.15, 0.60)),
    ("green", (0.05, 0.35, 0.08)), ("yellow", (0.85, 0.65, 0.05)),
    ("orange", (0.85, 0.30, 0.03)), ("gold", (0.70, 0.50, 0.10)),
    ("glass", (0.02, 0.04, 0.08)), ("glow", (0.10, 0.55, 0.90)),
    ("dark", (0.04, 0.04, 0.05)), ("grey", (0.30, 0.30, 0.30)),
    ("gray", (0.30, 0.30, 0.30)), ("primary", (0.75, 0.75, 0.75)),
    ("secondary", (0.20, 0.25, 0.30)), ("tertiary", (0.70, 0.30, 0.05)),
    ("metal", (0.45, 0.45, 0.50)), ("trim", (0.12, 0.12, 0.12)),
)
COLOR_KEYWORDS = ("glass", "glow", "metal", "trim", "rubber", "cable",
                  "light", "engine", "thruster")
COLOR_SAME = 0.2      # guessed colours closer than this share a filament
COLOR_NAMED = {w: w for w in ("white", "black", "grey", "red", "blue",
                                "green", "yellow", "orange", "gold", "silver",
                                "dark")}
COLOR_NAMED["gray"] = "grey"
COLOR_NOISE = {"hs", "panel", "lf", "mf", "hf", "alpha", "mat", "mtl", "h", "a",
               "b", "c", "d"}


def color_group_key(name):
    """Reduce a StarBreaker material name to a short group label, for example
    'crus_spirit_ext_mtl_HS_Panel_LF_Paint_Dark_A_022' -> 'Paint Dark'."""
    s = re.sub(r"\.\d+$", "", name)
    s = re.sub(r"^.*_mtl_", "", s, flags=re.I)        # material-file prefix
    s = re.sub(r"(_[A-Za-z])?(_\d+)+$", "", s)        # variant letter + index
    m = re.search(r"paint_([a-z]+(?:_[a-z]+)?)", s, re.I)
    if m:
        return "Paint " + m.group(1).replace("_", " ").title()
    low = s.lower()
    for w in COLOR_KEYWORDS:
        if w in low:
            return w.title()
    # a colour named outright: 'Hard_Surface_d_White_Panal_b' -> 'White'.
    # Without this every 400i hull panel fell into one 'Hard Surface' group.
    # Checked after the keywords so existing groups (Metal, Trim) stay put
    cw = [COLOR_NAMED[w.lower()] for w in re.split(r"[_\s]+", s)
          if w.lower() in COLOR_NAMED]
    if cw:
        return " ".join(dict.fromkeys(cw[:2])).title()
    words = [w for w in re.split(r"[_\s]+", s)
             if w and w.lower() not in COLOR_NOISE and not w.isdigit()]
    return " ".join(words[:2]).title() or "Other"


def guess_color(label):
    low = label.lower()
    for w, c in COLOR_WORDS:
        if w in low:
            return c
    return (0.5, 0.5, 0.5)


def color_skip_re(p):
    """Materials that never give the print its colour: decals were removed in
    step 5 and damage-model internals sit under the hull."""
    pats = [x for x in (p.damage_mat_re, p.decal_mat_re) if x.strip()]
    return re.compile("|".join(f"(?:{x})" for x in pats), re.I) if pats else None


def material_areas(objs, skip):
    """World-space area per colour group over the given objects."""
    area = {}
    for o in objs:
        me = o.data
        n = len(me.polygons)
        if n == 0:
            continue
        mi = np.empty(n, dtype=np.int32)
        me.polygons.foreach_get("material_index", mi)
        ar = np.empty(n, dtype=np.float32)
        me.polygons.foreach_get("area", ar)
        sc = abs(o.matrix_world.determinant()) ** (2.0 / 3.0)
        per = np.bincount(mi, weights=ar)
        for i, a in enumerate(per.tolist()):
            if a <= 0:
                continue
            mat = me.materials[i] if i < len(me.materials) else None
            nm = mat.name if mat else ""
            if nm and skip is not None and skip.search(mat_short(nm)):
                continue
            key = color_group_key(nm) if nm else "Other"
            area[key] = area.get(key, 0.0) + a * sc
    return area


def ensure_filaments(p):
    while len(p.filaments) < 16:
        p.filaments.add()


def scan_color_groups(work, p):
    """Rebuild the colour group list from the kept objects and hand out
    filaments: the biggest groups get their own, the rest share filament 1."""
    if p.color_from == "SHADER":
        return scan_shader_groups(work, p)
    hull, weap = build_groups(work, p)
    area = material_areas(hull + weap, color_skip_re(p))
    ranked = sorted(area.items(), key=lambda kv: -kv[1])
    if len(ranked) > MAX_COLOR_GROUPS:
        merged = dict(ranked[:MAX_COLOR_GROUPS - 1])
        merged["Other"] = merged.get("Other", 0.0) + sum(
            a for _k, a in ranked[MAX_COLOR_GROUPS - 1:])
        ranked = sorted(merged.items(), key=lambda kv: -kv[1])
    total = max(sum(a for _k, a in ranked), 1e-30)
    ensure_filaments(p)
    p.color_groups.clear()
    # Hand out filaments by colour, not by group: groups that look the same
    # (Black panels, Trim, Glass) share one, so a ship with many dark groups
    # still gets its white, grey and accent colours. The most used colours
    # get their own filament, every other group takes the nearest one.
    cols = []                       # (colour, area) of distinct colours
    for key, a in ranked:
        c = guess_color(key)
        for j, (cc, aa) in enumerate(cols):
            if sum((x - y) ** 2 for x, y in zip(c, cc)) < COLOR_SAME ** 2:
                cols[j] = (cc, aa + a)
                break
        else:
            cols.append((c, a))
    gen = (0.5, 0.5, 0.5)           # 'no idea' grey only if nothing better
    cols.sort(key=lambda ca: (ca[0] == gen, -ca[1]))
    fil_cols = [c for c, _a in cols[:max(p.n_filaments, 1)]]
    for i, c in enumerate(fil_cols):
        p.filaments[i].color = c
    for key, a in ranked:
        g = p.color_groups.add()
        g.name = key
        g.area_pct = 100.0 * a / total
        c = guess_color(key)
        g.filament = 1 + min(range(len(fil_cols)), key=lambda i: sum(
            (x - y) ** 2 for x, y in zip(c, fil_cols[i])))
    return (f"Colours: found {len(ranked)} colour groups, "
            f"{len(fil_cols)} filament colours")


def filament_material(k, color):
    name = f"SPP Filament {k}"
    mat = bpy.data.materials.get(name)
    if mat is None:
        mat = bpy.data.materials.new(name)
    rgba = (color[0], color[1], color[2], 1.0)
    mat.diffuse_color = rgba
    try:        # the OBJ exporter reads the Principled base colour if present
        if hasattr(mat, "use_nodes") and not mat.node_tree:
            mat.use_nodes = True
        if mat.node_tree:
            for n in mat.node_tree.nodes:
                if n.bl_idname == "ShaderNodeBsdfPrincipled":
                    n.inputs["Base Color"].default_value = rgba
    except Exception:
        pass
    return mat


def color_source(objs, p):
    """BVH of every kept face that carries colour, plus the filament number
    of each of those faces."""
    skip = color_skip_re(p)
    fil_of = {g.name: min(g.filament, p.n_filaments) for g in p.color_groups}
    other = fil_of.get("Other", 1)
    shader_fil = shader_group_of(p)[0] if p.color_from == "SHADER" else None
    Vs, LVs, LTs, Fs = [], [], [], []
    vbase = 0
    for o in objs:
        me = o.data
        if len(me.polygons) == 0:
            continue
        V, lv, _ls, lt = mesh_arrays(me)
        mi = np.empty(len(lt), dtype=np.int32)
        me.polygons.foreach_get("material_index", mi)
        slots = []
        for mat in (slot_materials(o) if shader_fil is not None
                    else me.materials):
            nm = mat.name if mat else ""
            if nm and skip is not None and skip.search(mat_short(nm)):
                slots.append(0)
            elif shader_fil is not None:
                slots.append(shader_fil(nm) or other)
            else:
                slots.append(fil_of.get(color_group_key(nm) if nm else "Other", other))
        slots.append(other)                 # faces without a valid slot
        ff = np.array(slots, dtype=np.int32)[np.minimum(mi, len(slots) - 1)]
        keep = ff > 0
        if not keep.any():
            continue
        M = np.array(o.matrix_world, dtype=np.float64)
        Vs.append((V.astype(np.float64) @ M[:3, :3].T + M[:3, 3]).astype(np.float32))
        LVs.append(lv[np.repeat(keep, lt)] + vbase)
        LTs.append(lt[keep])
        Fs.append(ff[keep])
        vbase += len(V)
    if not Fs:
        return None, None
    lt_all = np.concatenate(LTs)
    ls_all = np.concatenate([[0], np.cumsum(lt_all)[:-1]])
    me = mesh_from_arrays("spp_color_src", np.concatenate(Vs),
                          np.concatenate(LVs), ls_all)
    bm = bmesh.new()
    bm.from_mesh(me)
    tree = BVHTree.FromBMesh(bm)
    bm.free()
    bpy.data.meshes.remove(me)
    return tree, np.concatenate(Fs)


BURY_DIRS = ((0.577, 0.577, 0.577), (-0.577, 0.577, -0.577),
             (0.577, -0.577, -0.577), (-0.577, -0.577, 0.577))
BURY_EXTRA_RAYS = 2       # rays besides the face normal
BURY_EPS = 1e-4           # start offset, as a share of the model's size
BURY_REACH = 0.01         # how far a buried face looks for the surface above


def _polys_tree(V, lv, lt):
    ls = np.concatenate([[0], np.cumsum(lt)[:-1]]).astype(np.int64)
    polys = [lv[s:s + t].tolist() for s, t in zip(ls.tolist(), lt.tolist())]
    return BVHTree.FromPolygons(V.tolist(), polys)


def _buried_faces(tree, cen, nrm, eps):
    """Faces that lie inside another closed shell of the same model. From a
    point just outside the face, rays go outward: if the first face one of
    them meets is a back face, the point is inside some shell."""
    n = len(cen)
    buried = np.zeros(n, dtype=bool)
    dirs = [np.asarray(d, dtype=np.float64) for d in BURY_DIRS[:BURY_EXTRA_RAYS]]
    cast = tree.ray_cast
    chunk = 200000
    for c0 in range(0, n, chunk):
        N = nrm[c0:c0 + chunk]
        P = (cen[c0:c0 + chunk] + N * eps).tolist()
        Ds = [N.tolist()]
        for d in dirs:      # turned to the face's outer side
            s = np.where((N @ d) < 0.0, -1.0, 1.0)[:, None]
            Ds.append((s * d).tolist())
        for i in range(len(P)):
            p = P[i]
            for D in Ds:
                d = D[i]
                hit = cast(p, d)
                if hit[0] is not None and (hit[1][0] * d[0] + hit[1][1] * d[1]
                                           + hit[1][2] * d[2]) > 0.0:
                    buried[c0 + i] = True
                    break
    return buried


def _recolor_buried(ob, me, cen, fil):
    """Give every buried face the filament of the visible surface right
    above it. Slicers colour each layer's outline from every face near it,
    buried ones included, so a buried face just under a panel must carry
    that panel's colour. 'Above' = the first visible face met going along
    the face's normal or against it (whichever is closer), within
    BURY_REACH of the model's size; failing that, the nearest visible face.
    The nearest visible face alone often picked the neighbouring panel at
    colour borders, which showed as blended, ragged borders that differed
    between the two sides of the ship."""
    n = len(fil)
    if n == 0:
        return fil
    V, lv, _ls, lt = mesh_arrays(me)
    M = np.array(ob.matrix_world, dtype=np.float64)
    V = V.astype(np.float64) @ M[:3, :3].T + M[:3, 3]
    lv = lv.astype(np.int64)
    nrm = np.empty(n * 3, dtype=np.float32)
    me.polygons.foreach_get("normal", nrm)
    nrm = nrm.reshape(-1, 3).astype(np.float64) @ np.linalg.inv(M[:3, :3])
    nrm /= np.maximum(np.linalg.norm(nrm, axis=1), 1e-30)[:, None]
    size = float(np.linalg.norm(V.max(axis=0) - V.min(axis=0))) if len(V) else 1.0
    buried = _buried_faces(_polys_tree(V, lv, lt), cen, nrm, size * BURY_EPS)
    if not buried.any() or buried.all():
        return fil
    vis = np.flatnonzero(~buried)
    keep_l = np.repeat(~buried, lt)
    vtree = _polys_tree(V, lv[keep_l], lt[~buried])
    nearest = vtree.find_nearest
    cast = vtree.ray_cast
    reach = size * BURY_REACH
    eps = size * BURY_EPS
    out = fil.copy()
    bi = np.flatnonzero(buried)
    pts = cen[bi].tolist()
    nos = nrm[bi].tolist()
    for k in range(len(pts)):
        p = pts[k]
        d = nos[k]
        best, bdist = None, reach
        for sg in (1.0, -1.0):
            dd = (d[0] * sg, d[1] * sg, d[2] * sg)
            q = (p[0] - dd[0] * eps, p[1] - dd[1] * eps, p[2] - dd[2] * eps)
            hit = cast(q, dd, bdist)
            if hit[0] is not None and hit[3] < bdist:
                best, bdist = hit[2], hit[3]
        if best is None:
            best = nearest(p)[2]
        if best is not None:
            out[bi[k]] = fil[vis[best]]
    return out


COVER_MM = 0.6            # print mm a hidden face looks for the outer surface


def _world_normals(me, M):
    n = len(me.polygons)
    nrm = np.empty(n * 3, dtype=np.float32)
    me.polygons.foreach_get("normal", nrm)
    nrm = nrm.reshape(-1, 3).astype(np.float64) @ np.linalg.inv(M[:3, :3])
    nrm /= np.maximum(np.linalg.norm(nrm, axis=1), 1e-30)[:, None]
    return nrm


def _recolor_covered(ob, me, cen, fil, reach):
    """Give every face that cannot be seen from outside, but lies within
    'reach' of the outside, the filament of that nearby outer surface.
    Slicers colour the top and side skins of each layer from every face
    within a few tenths of a millimetre of the outside, so such faces bled
    their colour into the panel above them. Two kinds, both missed by
    _recolor_buried because they sit in thin gaps rather than inside a
    shell:
      - a face with another part lying over it (a hull face 0.2 mm under
        a black panel): walk out along the normal through the stacked
        surfaces to the last one crossed on the way out;
      - the hidden back of a thin skin (a plate's back face, or the
        underside of a thin panel): walk the other way, through its own
        skin, to the outer face on the far side.
    A face counts as outer only when a ray along its normal leaves the
    model for good, so faces deep inside the hull never pass on their
    colour. Faces that are themselves outer are never changed.

    A big hidden face that lies under two colours at once keeps the
    colour seen from its centre. Cutting such faces until each piece sees
    one colour was tried: it took a further 25% off the remaining bleed but
    added 40% more triangles and several minutes, so it is not done."""
    n = len(fil)
    if n == 0 or reach <= 0.0:
        return fil
    V, lv, _ls, lt = mesh_arrays(me)
    M = np.array(ob.matrix_world, dtype=np.float64)
    V = V.astype(np.float64) @ M[:3, :3].T + M[:3, 3]
    lv = lv.astype(np.int64)
    nrm = _world_normals(me, M)
    tree = _polys_tree(V, lv, lt)
    cast = tree.ray_cast
    eps = reach * 1e-3
    src = fil.copy()            # colours of the outer faces never change

    def walk(p, d):
        """Outer surface met going from p along d within reach, as
        (face, distance), or None."""
        q = (p[0] + d[0] * eps, p[1] + d[1] * eps, p[2] + d[2] * eps)
        left = reach
        last = None
        for _ in range(12):
            hit = cast(q, d, left)
            if hit[0] is None:
                break
            h = hit[0]
            hn = hit[1]
            left -= hit[3] + eps
            q = (h[0] + d[0] * eps, h[1] + d[1] * eps, h[2] + d[2] * eps)
            if hn[0] * d[0] + hn[1] * d[1] + hn[2] * d[2] > 0.0:
                last = (hit[2], q, reach - left)
            if left <= 0.0:
                break
        if last is None or cast(last[1], d)[0] is not None:
            return None
        return last[0], last[2]

    def color_at(p, d):
        """Filament of the nearest outer surface from a hidden point p
        with normal d, or 0 for none within reach."""
        a = walk(p, d)
        b = walk(p, (-d[0], -d[1], -d[2]))
        if a is None or (b is not None and b[1] < a[1]):
            a = b
        return 0 if a is None else int(src[a[0]])

    def hidden(p, d):
        q = (p[0] + d[0] * eps, p[1] + d[1] * eps, p[2] + d[2] * eps)
        return cast(q, d)[0] is not None

    out = fil.copy()
    pts = cen.tolist()
    nos = nrm.tolist()
    for i in range(n):
        p = pts[i]
        d = nos[i]
        if not hidden(p, d):
            continue                    # seen from outside: keep
        c = color_at(p, d)
        if c:
            out[i] = c
    return out


def _carried_filaments(ob, me, cen, p):
    """Filament of every face from the game material the face carries (step 7
    'Fuse into one solid'). Faces without one (the hidden core where it
    shows, thickening, skipped materials) take the nearest coloured face."""
    from mathutils.kdtree import KDTree
    skip = color_skip_re(p)
    fil_of = {g.name: min(g.filament, p.n_filaments) for g in p.color_groups}
    other = fil_of.get("Other", 1)
    shader_fil = shader_group_of(p)[0] if p.color_from == "SHADER" else None
    lut = []
    for nm in list(ob.get("spp_mat_names") or []):
        if nm and skip is not None and skip.search(mat_short(nm)):
            lut.append(0)
            continue
        if shader_fil is not None:
            f = shader_fil(nm) if nm else 0
            if f:
                lut.append(f)
                continue
        # slot names can carry a variant letter or '#id' the group list
        # does not ('Paint_Primary_A#123'): drop words until a group fits
        key = color_group_key(re.sub(r"#\d+$", "", nm)) if nm else "Other"
        words = key.split()
        while len(words) > 1 and " ".join(words) not in fil_of:
            words = words[:-1]
        lut.append(fil_of.get(" ".join(words), other))
    lut = np.array(lut + [0], dtype=np.int32)
    n = len(me.polygons)
    mid = np.zeros(n, dtype=np.int32)
    me.attributes["spp_mat"].data.foreach_get("value", mid)
    ok = (mid >= 0) & (mid < len(lut) - 1)
    fil = np.where(ok, lut[np.clip(mid, 0, len(lut) - 1)], 0).astype(np.int32)
    known = np.flatnonzero(fil > 0)
    todo = np.flatnonzero(fil == 0)
    if len(known) and len(todo):
        kd = KDTree(len(known))
        for i, co in enumerate(cen[known].tolist()):
            kd.insert(co, i)
        kd.balance()
        find = kd.find
        kf = fil[known]
        for i, co in zip(todo.tolist(), cen[todo].tolist()):
            fil[i] = kf[find(co)[1]]
    fil[fil == 0] = other
    return fil


def paint_object(ob, tree, face_fil, p, mm_per_unit=None):
    """Give every face of a built model the filament of the nearest kept
    face of the original ship. Returns the area share per filament."""
    me = ob.data
    n = len(me.polygons)
    cen = np.empty(n * 3, dtype=np.float32)
    me.polygons.foreach_get("center", cen)
    M = np.array(ob.matrix_world, dtype=np.float64)
    cen = cen.reshape(-1, 3).astype(np.float64) @ M[:3, :3].T + M[:3, 3]
    carried = (me.attributes.get("spp_mat") is not None
               and ob.get("spp_mat_names") is not None)
    if carried:
        # exact colours from the game materials. The fused solid has no
        # buried faces, but it still has faces inside thin slots under
        # panels (a dark recess running on under a light panel). Bambu
        # colours each layer from those too, which printed the panel as
        # dark blotches, so they take the colour of the surface over them
        fil = _carried_filaments(ob, me, cen, p)
        if p.color_from == "SHADER":
            if mm_per_unit:
                fil, _n = _recolor_hidden_rendered(ob, fil, mm_per_unit)
        elif mm_per_unit:
            fil = _recolor_covered(ob, me, cen, fil, COVER_MM / mm_per_unit)
        return _apply_filaments(ob, me, fil, p)
    fil = np.ones(n, dtype=np.int32)
    nearest = tree.find_nearest
    chunk = 250000
    for c0 in range(0, n, chunk):
        pts = cen[c0:c0 + chunk].tolist()
        for i in range(len(pts)):
            idx = nearest(pts[i])[2]
            if idx is not None:
                fil[c0 + i] = face_fil[idx]
    # Faces buried inside another shell (the step 7 model's hidden core,
    # plate backs, booster and inner parts) are never seen, but slicers still
    # use their colour when they paint the outline of each layer. A buried
    # face just under a black panel whose nearest original face was a grey
    # part underneath showed up as grey slivers in the black. Buried faces
    # now take the colour of the nearest visible face instead.
    if p.color_from == "SHADER":
        # faces not seen from outside take the colour of the seen surface
        # over them (from the model's own render: seen faces never change)
        if mm_per_unit:
            fil, _n = _recolor_hidden_rendered(ob, fil, mm_per_unit)
        return _apply_filaments(ob, me, fil, p)
    fil = _recolor_buried(ob, me, cen, fil)
    # Faces in the thin gap under another part take the colour of that
    # part's outer surface, so stacked panels don't bleed into each other.
    if mm_per_unit:
        fil = _recolor_covered(ob, me, cen, fil, COVER_MM / mm_per_unit)
    return _apply_filaments(ob, me, fil, p)


def _apply_filaments(ob, me, fil, p):
    n = len(me.polygons)
    me.materials.clear()
    for k in range(1, p.n_filaments + 1):
        me.materials.append(filament_material(k, p.filaments[k - 1].color))
    me.polygons.foreach_set("material_index", (fil - 1).astype(np.int32))
    me.update()
    ar = np.empty(n, dtype=np.float32)
    me.polygons.foreach_get("area", ar)
    share = np.bincount(fil, weights=ar, minlength=p.n_filaments + 1)[1:]
    ob["spp_colored"] = True
    return 100.0 * share / max(float(share.sum()), 1e-30)


def show_colors(context):
    for win in context.window_manager.windows:
        for area in win.screen.areas:
            if area.type != "VIEW_3D":
                continue
            for space in area.spaces:
                if space.type == "VIEW_3D" and space.shading.type == "SOLID":
                    space.shading.color_type = "MATERIAL"
            area.tag_redraw()


def color_targets(context, work, p):
    """The models step 10 paints and exports, chosen by '10. Model'."""
    if p.color_target == "ACTIVE":
        o = check_target(context)
        return [o] if o is not None else []
    c = cat_collection(
        work, "MANIFOLD" if p.color_target == "MANIFOLD" else "PRINT",
        create=False)
    return [o for o in c.objects
            if o.type == "MESH" and len(o.data.polygons)] if c else []


def color_target_missing(p):
    return {"PRINT": "no print model - run step 8 first",
            "MANIFOLD": "no step 7 model - run step 7 first",
            "ACTIVE": "select a mesh object first"}[p.color_target]


def step_colors(context, work):
    """Paint the chosen models with the filament of the nearest original
    surface."""
    p = context.scene.spp
    msgs = []
    if len(p.color_groups) == 0 or (p.color_from == "SHADER"
                                    and not p.get("spp_mat_group")):
        msgs.append(scan_color_groups(work, p))
    ensure_filaments(p)
    targets = color_targets(context, work, p)
    if not targets:
        return "Colours: " + color_target_missing(p)
    hull, weap = build_groups(work, p)
    t0 = time.time()
    tree, face_fil = color_source(hull + weap, p)
    if tree is None:
        return "Colours: the kept objects have no usable materials"
    k = print_numbers(p, hull + weap)["mm_per_unit"]
    for o in targets:
        share = paint_object(o, tree, face_fil, p, k)
        parts = ", ".join(f"filament {k + 1} {v:.0f}%"
                          for k, v in enumerate(share.tolist()) if v >= 0.05)
        msgs.append(f"Colours, {o.get('spp_print_name', o.name)}: {parts}")
        if len(o.data.polygons) > 2000000:
            msgs.append(f"NOTE: {o.name} has {len(o.data.polygons):,} faces, "
                        f"so its OBJ will be very large and slow in the slicer")
    if p.color_target == "MANIFOLD":
        show_only(context, work, "MANIFOLD")
    elif p.color_target == "PRINT":
        show_only(context, work, "PRINT")
    show_colors(context)
    msgs.append(f"Colours shown ({time.time() - t0:.0f}s)")
    return " | ".join(msgs)


# ---------------------------------------------------------------------------
# Step 10 - colours from the game shaders (v0.11)
# ---------------------------------------------------------------------------
# Material names do not say what colour a part really is (the 400i's
# 'Black_Panal_b' renders white), so colour groups are built from what the
# game's shaders actually show:
#   - every kept part is rendered from 14 directions with Cycles' albedo
#     pass (the surface colour without light or shadow: paint palette,
#     tint and texture together);
#   - each material gets the mean colour of its faces seen in those views;
#   - materials tinted by the ship's paint palette are grouped by palette
#     slot (Paint Primary / Secondary / Tertiary / Glass), so a slot can be
#     given another filament for a different paint scheme;
#   - the rest are grouped by the colour they render (Black, Grey, Metal...).
# When painting, the step 7 model's own render tells which faces are seen
# from outside. Faces that are not seen but lie within HIDDEN_MM of a seen
# face (in thin slots under panels, plate backs) take that face's filament,
# because slicers colour each layer from them too. Seen faces never change.

HIDDEN_MM = 1.5            # print mm a hidden face looks for the surface over it
SHADE_PX = 1600            # render size along the longest side
SHADE_TOL_MM = 0.12        # print mm: a face is 'seen' if within this of the depth
SHADE_SAME_DE = 15.0       # Lab: colours under 0.4 x this apart always share a filament
PALETTE_SLOTS = ("Primary", "Secondary", "Tertiary", "Glass Color")
_SD = 0.57735
SHADE_VIEWS = [((0, 0, 1), (0, 1, 0)), ((0, 0, -1), (0, 1, 0)),
               ((-1, 0, 0), (0, 0, 1)), ((1, 0, 0), (0, 0, 1)),
               ((0, 1, 0), (0, 0, 1)), ((0, -1, 0), (0, 0, 1))] + [
    ((sx * _SD, sy * _SD, sz * _SD), (0, 0, 1))
    for sx in (1, -1) for sy in (1, -1) for sz in (1, -1)]


def palette_slot(mat):
    """Paint palette slot that tints this material ('Primary', ...), or ''
    for a material with a colour of its own."""
    if mat is None or not getattr(mat, "node_tree", None):
        return ""
    count = {}
    for lk in mat.node_tree.links:
        n = lk.from_node
        if (n.bl_idname == "ShaderNodeGroup" and n.node_tree is not None
                and n.node_tree.name.startswith("StarBreaker Palette")
                and lk.from_socket.name in PALETTE_SLOTS
                and "Spec" not in lk.to_socket.name
                and "Gloss" not in lk.to_socket.name):
            count[lk.from_socket.name] = count.get(lk.from_socket.name, 0) + 1
    if not count:
        return ""
    return max(PALETTE_SLOTS, key=lambda s: (count.get(s, 0),
                                             -PALETTE_SLOTS.index(s)))


def lin_to_lab(c):
    c = np.clip(np.asarray(c, dtype=np.float64).reshape(-1, 3), 0, None)
    M = np.array([[0.4124, 0.3576, 0.1805], [0.2126, 0.7152, 0.0722],
                  [0.0193, 0.1192, 0.9505]])
    xyz = c @ M.T / np.array([0.9505, 1.0, 1.089])
    f = np.where(xyz > 0.008856, np.cbrt(xyz), 7.787 * xyz + 16 / 116)
    return np.stack([116 * f[:, 1] - 16, 500 * (f[:, 0] - f[:, 1]),
                     200 * (f[:, 1] - f[:, 2])], 1)


def shade_name(rgb):
    L, a, b = lin_to_lab(rgb)[0]
    chroma = float(np.hypot(a, b))
    if chroma < 14:
        for lim, nm in ((15, "Black"), (35, "Dark grey"), (60, "Grey"),
                        (80, "Light grey")):
            if L < lim:
                return nm
        return "White"
    hue = float(np.degrees(np.arctan2(b, a))) % 360
    for lim, nm in ((20, "Pink"), (50, "Red"), (75, "Orange"), (100, "Yellow"),
                    (160, "Green"), (230, "Cyan"), (290, "Blue"),
                    (340, "Purple"), (361, "Pink")):
        if hue < lim:
            return ("Dark " if L < 30 else "") + nm


# --- rendering ---------------------------------------------------------------
class _ShadeRig:
    """A throw-away scene that renders given objects (albedo + depth) from
    SHADE_VIEWS. Everything it makes is removed again by close()."""

    def __init__(self, objs, bounds_objs=None):
        import tempfile
        self.dir = tempfile.mkdtemp(prefix="spp_shade_")
        sc = bpy.data.scenes.new("SPP shade (temporary)")
        self.sc = sc
        for o in objs:
            sc.collection.objects.link(o)
        mn, mx = world_bounds(bounds_objs or objs)
        self.ctr = (Vector(mn) + Vector(mx)) / 2
        self.ext = Vector(mx) - Vector(mn)
        cd = bpy.data.cameras.new("SPP shade cam")
        cam = bpy.data.objects.new("SPP shade cam", cd)
        sc.collection.objects.link(cam)
        cd.type = "ORTHO"
        cd.clip_start = 0.001 * max(self.ext.length, 1e-6)
        cd.clip_end = 10.0 * max(self.ext.length, 1e-6)
        sc.camera = cam
        self.cam = cam
        sc.render.engine = "CYCLES"
        sc.cycles.samples = 4
        sc.cycles.use_denoising = False
        try:
            prefs = bpy.context.preferences.addons["cycles"].preferences
            if prefs.compute_device_type != "NONE":
                sc.cycles.device = "GPU"
        except Exception:
            pass
        sc.render.film_transparent = True
        sc.render.resolution_percentage = 100
        sc.render.use_compositing = True
        vl = sc.view_layers[0]
        vl.cycles.denoising_store_passes = True
        vl.use_pass_z = True
        if hasattr(sc, "compositing_node_group"):          # Blender 5
            ng = bpy.data.node_groups.new("SPP shade comp", "CompositorNodeTree")
            sc.compositing_node_group = ng
            self.ng = ng
        else:                                              # Blender 4
            sc.use_nodes = True
            ng = sc.node_tree
            ng.nodes.clear()
            self.ng = None
        rl = ng.nodes.new("CompositorNodeRLayers")
        rl.scene = sc
        fo = ng.nodes.new("CompositorNodeOutputFile")
        fmt = fo.format
        if hasattr(fmt, "media_type"):
            fmt.media_type = "MULTI_LAYER_IMAGE"
        fmt.file_format = "OPEN_EXR_MULTILAYER"
        fmt.color_depth = "32"
        if hasattr(fo, "file_output_items"):
            fo.file_output_items.clear()
            fo.file_output_items.new("RGBA", "Albedo")
            fo.file_output_items.new("FLOAT", "Depth")
        else:
            fo.file_slots.clear()
            fo.file_slots.new("Albedo")
            fo.file_slots.new("Depth")
        ng.links.new(rl.outputs["Denoising Albedo"], fo.inputs["Albedo"])
        ng.links.new(rl.outputs["Depth"], fo.inputs["Depth"])
        self.fo = fo

    def _set_view(self, d, u):
        z = Vector(d).normalized()
        x = Vector(u).cross(z).normalized()
        y = z.cross(x)
        c, e = self.ctr, self.ext
        corners = [Vector((c.x + sx * e.x / 2, c.y + sy * e.y / 2, c.z + sz * e.z / 2))
                   for sx in (-1, 1) for sy in (-1, 1) for sz in (-1, 1)]
        w = 2 * max(abs((k - c).dot(x)) for k in corners) * 1.03
        h = 2 * max(abs((k - c).dot(y)) for k in corners) * 1.03
        cd = self.cam.data
        cd.ortho_scale = max(w, h, 1e-6)
        r = self.sc.render
        if w >= h:
            r.resolution_x = SHADE_PX
            r.resolution_y = max(16, int(round(SHADE_PX * h / max(w, 1e-9))))
        else:
            r.resolution_y = SHADE_PX
            r.resolution_x = max(16, int(round(SHADE_PX * w / max(h, 1e-9))))
        self.cam.location = c + z * (e.length * 1.5)
        R = Matrix((x, y, z)).transposed()
        self.cam.rotation_euler = R.to_euler()
        return {"loc": np.array(self.cam.location, dtype=np.float64),
                "R": np.array(R, dtype=np.float64), "scale": cd.ortho_scale,
                "rx": r.resolution_x, "ry": r.resolution_y,
                "dir": np.array(z, dtype=np.float64)}

    def _read(self, prefix):
        import glob
        import os
        import OpenImageIO as oiio
        fs = sorted(glob.glob(os.path.join(self.dir, prefix + "*.exr")),
                    key=os.path.getmtime)
        inp = oiio.ImageInput.open(fs[-1])
        ch = {}
        i = 0
        while inp.seek_subimage(i, 0):
            s = inp.spec()
            names = list(s.channelnames)
            px = np.asarray(inp.read_image(i, 0, 0, len(names), oiio.FLOAT))
            px = px.reshape(s.height, s.width, len(names))
            for j, nm in enumerate(names):
                ch[nm.split(".")[-2] + "." + nm.split(".")[-1]
                   if nm.count(".") >= 1 else nm] = px[..., j]
            i += 1
        inp.close()
        alb = np.stack([ch["Albedo.R"], ch["Albedo.G"], ch["Albedo.B"]], -1)
        dep = ch.get("Depth.V", ch.get("Depth.Z", ch.get("Depth.R")))
        return alb, dep

    def render(self, prog=None):
        import os
        views = []
        for k, (d, u) in enumerate(SHADE_VIEWS):
            cp = self._set_view(d, u)
            prefix = f"v{k:02d}_"
            if hasattr(self.fo, "file_output_items"):
                self.fo.directory = self.dir + os.sep
                self.fo.file_name = prefix
            else:
                self.fo.base_path = os.path.join(self.dir, prefix)
            bpy.ops.render.render(write_still=False, scene=self.sc.name)
            alb, dep = self._read(prefix)
            views.append((alb, dep, cp))
            if prog:
                prog.tick(k + 1, len(SHADE_VIEWS))
        return views

    def close(self):
        import shutil
        cam = self.cam
        cd = cam.data
        bpy.data.scenes.remove(self.sc)
        bpy.data.objects.remove(cam)
        bpy.data.cameras.remove(cd)
        if self.ng is not None:
            bpy.data.node_groups.remove(self.ng)
        shutil.rmtree(self.dir, ignore_errors=True)


def _project(P, cp):
    pc = (P - cp["loc"]) @ cp["R"]
    half = cp["scale"] / 2
    rx, ry = cp["rx"], cp["ry"]
    if rx >= ry:
        sx, sy = half, half * ry / rx
    else:
        sx, sy = half * rx / ry, half
    col = np.floor((pc[:, 0] / sx + 1) / 2 * rx).astype(np.int64)
    row = (ry - 1 - np.floor((pc[:, 1] / sy + 1) / 2 * ry)).astype(np.int64)
    return col, row, -pc[:, 2]


def seen_in_views(cen, nrm, views, tol, want_colour=False):
    """Weight with which each point is the visible surface in the views,
    and (optionally) the mean albedo seen there."""
    wsum = np.zeros(len(cen))
    acc = np.zeros((len(cen), 3)) if want_colour else None
    for alb, dep, cp in views:
        col, row, d = _project(cen, cp)
        cosv = nrm @ cp["dir"]
        ok = ((col >= 0) & (col < cp["rx"]) & (row >= 0) & (row < cp["ry"])
              & (cosv > 0.15))
        idx = np.flatnonzero(ok)
        td = dep[row[idx], col[idx]]
        pix = cp["scale"] / max(cp["rx"], cp["ry"])
        c = np.clip(cosv[idx], 1e-3, 1.0)
        tl = np.minimum(tol + 1.5 * pix * np.sqrt(1 - c * c) / c, tol + 4 * pix)
        vis = (td < 1e9) & (np.abs(td - d[idx]) < tl)
        idx = idx[vis]
        w = cosv[idx] ** 2
        wsum[idx] += w
        if want_colour:
            acc[idx] += alb[row[idx], col[idx]] * w[:, None]
    if want_colour:
        acc = np.where(wsum[:, None] > 0, acc / np.maximum(wsum, 1e-12)[:, None], np.nan)
    return wsum, acc


def slot_materials(o):
    """The materials faces really render with: StarBreaker links its
    materials to the object, so the mesh's own list holds placeholders."""
    mats = [s.material for s in o.material_slots]
    return mats if mats else list(o.data.materials)


def _object_faces(o):
    me = o.data
    n = len(me.polygons)
    M = np.array(o.matrix_world, dtype=np.float64)
    cen = np.empty(n * 3, dtype=np.float32)
    me.polygons.foreach_get("center", cen)
    cen = cen.reshape(-1, 3).astype(np.float64) @ M[:3, :3].T + M[:3, 3]
    nrm = _world_normals(me, M)
    if np.linalg.det(M[:3, :3]) < 0:
        nrm = -nrm
    ar = np.empty(n, dtype=np.float32)
    me.polygons.foreach_get("area", ar)
    ar = ar.astype(np.float64) * abs(np.linalg.det(M[:3, :3])) ** (2.0 / 3.0)
    mi = np.empty(n, dtype=np.int32)
    me.polygons.foreach_get("material_index", mi)
    return cen, nrm, ar, mi


def shader_material_colours(objs, mm_per_unit, prog=None):
    """{material name: (rgb, seen area)} from renders of the objects."""
    rig = _ShadeRig(objs)
    try:
        views = rig.render(prog)
    finally:
        rig.close()
    tol = SHADE_TOL_MM / max(mm_per_unit, 1e-12)
    out = {}
    for o in objs:
        me = o.data
        if len(me.polygons) == 0:
            continue
        cen, nrm, ar, mi = _object_faces(o)
        w, col = seen_in_views(cen, nrm, views, tol, want_colour=True)
        seen = w > 0
        for k, mat in enumerate(slot_materials(o)):
            if mat is None:
                continue
            m = seen & (mi == k)
            a = float(ar[m].sum())
            rgb, area = out.get(mat.name, (np.zeros(3), 0.0))
            if a > 0:
                rgb = (rgb * area + (col[m] * ar[m, None]).sum(0)) / (area + a)
                out[mat.name] = (rgb, area + a)
            elif mat.name not in out:
                out[mat.name] = (rgb, 0.0)
    for nm, (rgb, a) in list(out.items()):
        if a <= 0:      # never seen: the material's own viewport colour
            mat = bpy.data.materials.get(nm)
            dc = tuple(mat.diffuse_color[:3]) if mat else (0.5, 0.5, 0.5)
            out[nm] = (np.array(dc, dtype=np.float64), 0.0)
    return out


def scan_shader_groups(work, p):
    """Colour groups from what the game shaders show (see above)."""
    import json
    hull, weap = build_groups(work, p)
    objs = hull + weap
    if not objs:
        return "Colours: no kept objects"
    t0 = time.time()
    k = print_numbers(p, objs)["mm_per_unit"]
    mc = shader_material_colours(objs, k)
    skip = color_skip_re(p)
    area = {}
    for o in objs:
        me = o.data
        n = len(me.polygons)
        if n == 0:
            continue
        mi = np.empty(n, dtype=np.int32)
        me.polygons.foreach_get("material_index", mi)
        ar = np.empty(n, dtype=np.float32)
        me.polygons.foreach_get("area", ar)
        sc = abs(o.matrix_world.determinant()) ** (2.0 / 3.0)
        mats = slot_materials(o)
        for i, a in enumerate(np.bincount(mi, weights=ar).tolist()):
            if a > 0 and i < len(mats) and mats[i]:
                nm = mats[i].name
                area[nm] = area.get(nm, 0.0) + a * sc
    # group every material
    mat_group = {}
    gacc = {}                       # label -> [rgb*area, area, seen area]
    for nm, a in area.items():
        if skip is not None and skip.search(mat_short(nm)):
            continue
        rgb, seen = mc.get(nm, (np.array([0.5, 0.5, 0.5]), 0.0))
        slot = palette_slot(bpy.data.materials.get(nm))
        if slot == "Glass Color":
            label = "Glass"
        elif slot:
            label = "Paint " + slot
        else:
            label = shade_name(rgb)
        mat_group[nm] = label
        w = max(seen, 1e-9 * a)
        g = gacc.setdefault(label, [np.zeros(3), 0.0, 0.0, 0.0])
        g[0] = g[0] + rgb * w
        g[1] += w
        g[2] += a
        g[3] += seen
    if not gacc:
        return "Colours: the kept objects have no usable materials"
    # rank by area seen from outside (what the print shows), then total
    ranked = sorted(gacc.items(), key=lambda kv: (-kv[1][3], -kv[1][2]))
    total = max(sum(g[3] for _k, g in ranked), 1e-30)
    gcol = {lab: g[0] / max(g[1], 1e-30) for lab, g in ranked}
    # filament colours: start with one cluster per group, then keep
    # merging the two clusters whose colours are closest (Lab) until they
    # fit the filaments. Merging by colour distance, not by area, keeps a
    # small accent colour (red stripes) apart from the greys.
    clus = [[lin_to_lab(gcol[lab])[0], gcol[lab] * max(g[3], 1e-9),
             max(g[3], 1e-9)] for lab, g in ranked]
    while len(clus) > max(p.n_filaments, 1) or (
            len(clus) > 1 and min(
                np.linalg.norm(clus[i][0] - clus[j][0])
                for i in range(len(clus)) for j in range(i + 1, len(clus)))
            < SHADE_SAME_DE * 0.4):
        best = None
        for i in range(len(clus)):
            for j in range(i + 1, len(clus)):
                d = float(np.linalg.norm(clus[i][0] - clus[j][0]))
                if best is None or d < best[0]:
                    best = (d, i, j)
        _d, i, j = best
        rgb = clus[i][1] + clus[j][1]
        a = clus[i][2] + clus[j][2]
        clus[i] = [lin_to_lab(rgb / a)[0], rgb, a]
        del clus[j]
    clus.sort(key=lambda c: -c[2])
    fil = [(c[0], c[1] / c[2]) for c in clus]
    ensure_filaments(p)
    for i, (_L, rgb) in enumerate(fil):
        p.filaments[i].color = tuple(float(x) for x in np.clip(rgb, 0, 1))
    filL = np.array([c[0] for c in fil])
    p.color_groups.clear()
    for lab, g in ranked:
        cg = p.color_groups.add()
        cg.name = lab
        cg.area_pct = 100.0 * g[3] / total
        cg.color = tuple(float(x) for x in np.clip(gcol[lab], 0, 1))
        L = lin_to_lab(gcol[lab])[0]
        cg.filament = 1 + int(np.argmin(np.linalg.norm(filL - L, axis=1)))
    p["spp_mat_group"] = json.dumps(mat_group)
    n_slot = sum(1 for lab in gacc if lab.startswith("Paint") or lab == "Glass")
    return (f"Colours: {len(ranked)} groups from the game shaders "
            f"({n_slot} paint palette slots), {len(fil)} filament colours "
            f"({time.time() - t0:.0f}s)")


def shader_group_of(p):
    """material name -> filament, from the last shader scan."""
    import json
    try:
        mg = json.loads(p.get("spp_mat_group") or "{}")
    except Exception:
        mg = {}
    fil_of = {g.name: min(g.filament, p.n_filaments) for g in p.color_groups}
    other = fil_of.get("Other", 1)

    def f(nm):
        lab = mg.get(nm)
        if lab is None:
            lab = mg.get(re.sub(r"\.\d+$", "", nm or ""))
        return fil_of.get(lab, 0) if lab is not None else 0
    return f, other


def _recolor_hidden_rendered(ob, fil, mm_per_unit, prog=None):
    """Faces not seen from outside but within HIDDEN_MM (print) of a seen
    face, along their normal either way, take that face's filament."""
    me = ob.data
    n = len(me.polygons)
    cen, nrm, _ar, _mi = _object_faces(ob)
    rig = _ShadeRig([ob])
    try:
        views = rig.render(prog)
    finally:
        rig.close()
    tol = SHADE_TOL_MM / max(mm_per_unit, 1e-12)
    w, _c = seen_in_views(cen, nrm, views, tol)
    vis = w > 0
    if vis.all() or not vis.any():
        return fil, 0
    V, lv, _ls, lt = mesh_arrays(me)
    M = np.array(ob.matrix_world, dtype=np.float64)
    V = V.astype(np.float64) @ M[:3, :3].T + M[:3, 3]
    tree = _polys_tree(V, lv.astype(np.int64), lt)
    cast = tree.ray_cast
    reach = HIDDEN_MM / max(mm_per_unit, 1e-12)
    eps = reach * 1e-4
    out = fil.copy()
    hid = np.flatnonzero(~vis)
    C = cen[hid].tolist()
    N = nrm[hid].tolist()
    changed = 0
    for k in range(len(hid)):
        c = C[k]
        d0 = N[k]
        best, bd = -1, reach
        for sg in (1.0, -1.0):
            d = (d0[0] * sg, d0[1] * sg, d0[2] * sg)
            r = cast((c[0] + d[0] * eps, c[1] + d[1] * eps, c[2] + d[2] * eps), d, bd)
            if r[2] is not None and vis[r[2]] and r[3] < bd:
                best, bd = r[2], r[3]
        if best >= 0 and out[hid[k]] != fil[best]:
            out[hid[k]] = fil[best]
            changed += 1
    return out, changed


# ---------------------------------------------------------------------------
# Progress for the long steps
# ---------------------------------------------------------------------------
# Blender cannot redraw while an operator is working, so progress is shown
# three ways: the mouse cursor turns into a percentage, the status bar at
# the bottom of the window shows the stage with elapsed and remaining time,
# and the system console (Window > Toggle System Console) gets a line per
# stage plus a "still working" line every 20 seconds from a helper thread.

def _fmt_time(sec):
    sec = int(max(sec, 0))
    return f"{sec // 60}:{sec % 60:02d}"


class Progress:
    """stages: list of (name, weight); weights are typical seconds."""

    def __init__(self, context, title, stages):
        import threading
        self.context = context
        self.title = title
        self.names = [s[0] for s in stages]
        self.weights = [float(s[1]) for s in stages]
        self.total_w = max(sum(self.weights), 1e-9)
        self.t0 = time.time()
        self.i = -1
        self.t_stage = self.t0
        self.frac = 0.0
        self.detail = ""
        self.done_w = 0.0
        self.scale = 1.0          # this machine and ship vs the typical times
        self._stop = threading.Event()
        self.wm = None if bpy.app.background else context.window_manager
        if self.wm is not None:
            self.wm.progress_begin(0, 100)
        self._beat = threading.Thread(target=self._heartbeat, daemon=True)
        self._beat.start()

    def _remaining(self):
        left_w = self.total_w - self.done_w
        if self.i >= 0:
            left_w -= self.weights[self.i] * self.frac
            # a stage that overruns its typical time still needs some more
            spent = time.time() - self.t_stage
            typical = self.weights[self.i] * self.scale * (1.0 - self.frac)
            if self.frac == 0.0 and spent > typical:
                return (left_w - self.weights[self.i]) * self.scale + spent * 0.25
            # part way through a stage that runs slower than its typical
            # time: go by its own pace (Guardian fuse showed '0:03 left' for
            # 29 min, v0.11.24m)
            if 0.0 < self.frac < 1.0:
                own = spent * (1.0 - self.frac) / self.frac
                if own > typical:
                    return (left_w - self.weights[self.i] * (1.0 - self.frac)) * self.scale + own
        return left_w * self.scale

    def _line(self):
        now = time.time()
        if self.i < 0:
            return f"{self.title}: starting"
        txt = (f"{self.title}: stage {self.i + 1} of {len(self.names)}, "
               f"{self.names[self.i]}")
        if self.detail:
            txt += f" ({self.detail})"
        txt += (f" | this stage {_fmt_time(now - self.t_stage)}, "
                f"total {_fmt_time(now - self.t0)}, "
                f"about {_fmt_time(self._remaining())} left")
        return txt

    def _heartbeat(self):           # console only: no Blender data is touched
        while not self._stop.wait(20.0):
            print("Ship Print Prep: still working - " + self._line(), flush=True)

    def _show(self):
        line = self._line()
        print("Ship Print Prep: " + line, flush=True)
        if self.wm is None:
            return
        done = self.done_w + (self.weights[self.i] * self.frac if self.i >= 0 else 0.0)
        try:
            self.wm.progress_update(int(100 * done / self.total_w))
            self.context.workspace.status_text_set(line)
            bpy.ops.wm.redraw_timer(type="DRAW_WIN_SWAP", iterations=1)
        except Exception:           # noqa: BLE001 - progress must never stop the work
            pass

    def _close_stage(self):
        if self.i < 0:
            return
        now = time.time()
        print(f"Ship Print Prep: {self.title}: {self.names[self.i]} done in "
              f"{_fmt_time(now - self.t_stage)}", flush=True)
        self.done_w += self.weights[self.i]
        # how this run compares with the typical times, from the big stages
        if self.done_w > 0 and now - self.t0 > 5.0:
            self.scale = (now - self.t0) / self.done_w

    def stage(self, name, detail=""):
        self._close_stage()
        self.i = self.names.index(name)
        self.t_stage = time.time()
        self.frac = 0.0
        self.detail = detail
        self._show()

    def phase(self, frac, text):
        """Part of the running stage that has no counter (one long call)."""
        self.frac = min(max(frac, 0.0), 1.0)
        self.detail = text
        self._show()

    def sub(self, done, total, what="part"):
        self.frac = min(done / max(total, 1), 1.0)
        self.detail = f"{what} {done} of {total}"
        self._show()

    def end(self):
        if self._stop.is_set():
            return
        self._close_stage()
        self.i = -1
        self._stop.set()
        print(f"Ship Print Prep: {self.title}: finished in "
              f"{_fmt_time(time.time() - self.t0)}", flush=True)
        if self.wm is None:
            return
        try:
            self.wm.progress_end()
            self.context.workspace.status_text_set(None)
        except Exception:           # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# Step 7, "Original geometry" method
# ---------------------------------------------------------------------------
# The kept objects' own faces form the visible surface:
#   * closed parts are used exactly as they are,
#   * open skins get a back face (extruded inward) so they become closed plates,
#   * a voxel core, shrunk inward so it hides under the plates, fills the inside,
#   * parts thinner than the minimum wall are wrapped in a voxel "booster"
#     that is just thick enough; no original face is ever moved,
#   * the few parts that cannot be made watertight are remeshed on their own.
# The result is a set of closed shells that overlap, which slicers merge when
# slicing. Optionally they are unioned into one solid, but game geometry makes
# that union slow and memory hungry, so it is off by default.

ORIG_JITTER = 1e-4          # scene units: 0.1 mm on the real ship
ORIG_CORE_SIMPLIFY = 0.3    # the core is hidden, so it can be coarse
ORIG_GROUPS_MAX = 400       # most operands handed to the union
CORE_CLEAR = True           # keep the core clear of every face (v0.11.1)


def _loop_edges(lv, ls, lt, nv):
    """Per loop: its edge as (from vertex, to vertex, undirected key)."""
    nloop = len(lv)
    nxt = np.arange(nloop) + 1
    nxt[ls + lt - 1] = ls
    a = lv.astype(np.int64)
    b = lv[nxt].astype(np.int64)
    return a, b, np.minimum(a, b) * (nv + 1) + np.maximum(a, b)


def _edge_state(lv, ls, lt, nv):
    """Per loop: (edge is a boundary, edge is properly shared by two faces
    that run along it in opposite directions)."""
    a, b, key = _loop_edges(lv, ls, lt, nv)
    _, inv, cnt = np.unique(key, return_inverse=True, return_counts=True)
    inv = inv.ravel()
    dsum = np.bincount(inv, weights=np.where(a < b, 1.0, -1.0))
    return cnt[inv] == 1, (cnt[inv] == 2) & (dsum[inv] == 0)


def _face_volumes(V, lv, ls, lt):
    """Signed volume and area contribution of every face (fan triangles)."""
    Vd = V.astype(np.float64)
    Vd = Vd - Vd.mean(0)
    v0 = Vd[lv[ls]]
    vol = np.zeros(len(ls))
    area = np.zeros(len(ls))
    for k in range(1, int(lt.max()) - 1 if len(lt) else 0):
        m = lt > k + 1
        a = Vd[lv[ls[m] + k]]
        b = Vd[lv[ls[m] + k + 1]]
        cr = np.cross(a - v0[m], b - v0[m])
        vol[m] += np.einsum("ij,ij->i", v0[m], np.cross(a, b))
        area[m] += np.linalg.norm(cr, axis=1) * 0.5
    return vol / 6.0, area


def _take_faces(V, lv, ls, lt, fmask):
    """Arrays of the sub-mesh made of the selected faces (vertices compacted)."""
    lmask = np.repeat(fmask, lt)
    used, lv2 = np.unique(lv[lmask], return_inverse=True)
    lt2 = lt[fmask]
    ls2 = (np.concatenate([[0], np.cumsum(lt2)[:-1]]) if len(lt2)
           else np.zeros(0, dtype=np.int64))
    return V[used], lv2.ravel(), ls2.astype(np.int32), lt2


def _reverse_faces(lv, ls, lt, fmask):
    """Flip the winding of the selected faces (in place)."""
    idx = np.arange(len(lv))
    f = np.repeat(np.arange(len(ls)), lt)
    m = fmask[f]
    k = idx[m] - ls[f[m]]
    lv[idx[m]] = lv[ls[f[m]] + lt[f[m]] - 1 - k]


SEAM_WELD_MM = 0.005    # open borders of different parts closer than this join


def _components(nv, u, w):
    """Connected component label of every vertex, given the edges u-w."""
    lab = np.arange(nv)
    for _i in range(200):
        ru, rw = lab[u], lab[w]
        diff = ru != rw
        if not diff.any():
            break
        m = np.minimum(ru[diff], rw[diff])
        np.minimum.at(lab, ru[diff], m)
        np.minimum.at(lab, rw[diff], m)
        while True:
            l2 = lab[lab]
            if np.array_equal(l2, lab):
                break
            lab = l2
    return lab


def _weld_seams_once(V, lv, ls, lt, tol, skip):
    """Join the open borders of different game parts that meet edge to edge
    (the 400i nose and body skins: corners a few thousandths of a mm apart,
    and one side cut into more edges than the other). Each part used to get
    its own backing plate at such a seam, the plates crossed and the thin
    push then folded them into a sharp ridge (v0.11.10).
    Border corners of different parts within tol are merged, and a corner
    that sits on the other part's border edge is added to that edge first.
    Anything this joins badly is cut apart again by _split_fans.
    Corners marked in skip are left alone.
    Returns (V, lv, ls, lt, number of corners joined, lv before merging)."""
    from mathutils.kdtree import KDTree
    nv = len(V)
    if not len(lv) or tol <= 0.0:
        return V, lv, ls, lt, 0, lv
    a, b, _key = _loop_edges(lv, ls, lt, nv)
    bnd = _edge_state(lv, ls, lt, nv)[0]
    comp = _components(nv, a, b)
    bv = np.unique(np.concatenate([a[bnd], b[bnd]]))
    bv = bv[~skip[bv]]
    if not len(bv):
        return V, lv, ls, lt, 0, lv
    Vd = np.asarray(V, np.float64)
    kd = KDTree(len(bv))
    for i, p in enumerate(Vd[bv]):
        kd.insert(p, i)
    kd.balance()
    # 1. corners lying on another part's border edge (T joints)
    bl = np.nonzero(bnd)[0]
    ins_l, ins_t, ins_v = [], [], []
    for li in bl:
        pa, pb = Vd[a[li]], Vd[b[li]]
        ab = pb - pa
        L2 = float(ab @ ab)
        if L2 <= tol * tol * 4.0:
            continue
        L = L2 ** 0.5
        ca = comp[a[li]]
        for _co, j, _d in kd.find_range((pa + pb) * 0.5, L * 0.5 + tol):
            v = bv[j]
            if comp[v] == ca:
                continue
            tpar = float((Vd[v] - pa) @ ab) / L2
            if tpar * L <= tol or (1.0 - tpar) * L <= tol:
                continue
            if np.linalg.norm(pa + ab * tpar - Vd[v]) > tol:
                continue
            ins_l.append(li)
            ins_t.append(tpar)
            ins_v.append(v)
    n_t = len(ins_l)
    if n_t:
        ins_l = np.asarray(ins_l, np.int64)
        ins_t = np.asarray(ins_t)
        ins_v = np.asarray(ins_v, np.int64)
        o = np.lexsort((ins_t, ins_l))
        ins_l, ins_v = ins_l[o], ins_v[o]
        nloop = len(lv)
        per_loop = np.bincount(ins_l, minlength=nloop)
        before = np.concatenate([[0], np.cumsum(per_loop)[:-1]])
        pos = np.arange(nloop) + before
        rank = np.arange(n_t) - before[ins_l]
        lv2 = np.empty(nloop + n_t, np.int64)
        lv2[pos] = lv
        lv2[pos[ins_l] + 1 + rank] = ins_v
        per_face = np.add.reduceat(per_loop, ls) if len(ls) else per_loop[:0]
        ls = pos[ls]
        lt = (lt + per_face).astype(lt.dtype)
        lv = lv2
    # 2. merge border corners of different parts that sit on top of each other
    u, w = [], []
    for i, p in enumerate(Vd[bv]):
        for _co, j, _d in kd.find_range(p, tol):
            if j > i and comp[bv[i]] != comp[bv[j]]:
                u.append(bv[i])
                w.append(bv[j])
    lv = lv.astype(np.int64)
    if not u:
        return V, lv, ls, lt, n_t, lv
    lab = _components(nv, np.asarray(u, np.int64), np.asarray(w, np.int64))
    used, inv = np.unique(lab, return_inverse=True)
    inv = inv.ravel()
    return V[used], inv[lv].astype(np.int64), ls, lt, len(u) + n_t, lv


def _weld_seams(V, lv, ls, lt, tol):
    """_weld_seams_once, leaving out the corners whose joining put the same
    point twice in one face (two corners of a small face both landing on
    one corner of the other part). Such faces broke the plates and the part
    fell back to the remesh, 0.3 mm under the game surface (A1, v0.11.10)."""
    skip = np.zeros(len(V), dtype=bool)
    out = (V, lv, ls, lt, 0)
    for _i in range(6):
        V2, lv2, ls2, lt2, n, lv_pre = _weld_seams_once(V, lv, ls, lt, tol, skip)
        out = (V2, lv2, ls2, lt2, n)
        nl = len(lv2)
        if not nl:
            break
        nxt = np.arange(nl) + 1
        nxt[ls2 + lt2 - 1] = ls2
        rep = lv2 == lv2[nxt]
        if not rep.any():
            break
        bad = np.concatenate([lv_pre[rep], lv_pre[nxt[rep]]])
        # every corner of a face that went wrong stays apart
        lf = np.repeat(np.arange(len(ls2)), lt2)
        fbad = np.zeros(len(ls2), dtype=bool)
        fbad[lf[rep]] = True
        bad = np.concatenate([bad, lv_pre[fbad[lf]]])
        skip[bad[bad < len(V)]] = True
    else:
        out = (V, lv, ls, lt, 0)       # never settled: join nothing
    return out


def _slope_lift(idx, vals, eu, ev, P, slope, iters=40):
    """Raise the moves around points idx so the move changes by at most
    'slope' per unit of distance along each edge eu-ev (points P).
    Returns (points, moves)."""
    if not len(idx):
        return idx, vals
    nv = len(P)
    D = np.zeros(nv)
    D[idx] = vals
    L = np.linalg.norm(P[eu] - P[ev], axis=1) * slope
    act = np.zeros(nv, dtype=bool)
    act[idx] = True
    for _i in range(iters):
        live = act[eu] | act[ev]
        if not live.any():
            break
        a, b, l = eu[live], ev[live], L[live]
        new = D.copy()
        np.maximum.at(new, b, D[a] - l)
        np.maximum.at(new, a, D[b] - l)
        act = new > D + 1e-12
        if not act.any():
            D = new
            break
        D = new
    out = np.flatnonzero(D > 0.0)
    return out, D[out]


def _slope_lift_capped(idx, vals, caps, eu, ev, P, slope, iters=40):
    """Raise the moves of points idx so no move drops by more than 'slope'
    per unit of distance to a neighbour, but never above caps (the moves
    those points are allowed). Smooths the steps left where single points
    keep a bigger move than the points around them."""
    if not len(idx):
        return vals
    nv = len(P)
    D = np.zeros(nv)
    D[idx] = vals
    C = np.zeros(nv)
    C[idx] = caps
    L = np.linalg.norm(P[eu] - P[ev], axis=1) * slope
    for _i in range(iters):
        new = D.copy()
        np.maximum.at(new, ev, D[eu] - L)
        np.maximum.at(new, eu, D[ev] - L)
        new = np.minimum(new, np.maximum(C, D))
        if not (new > D + 1e-12).any():
            break
        D = new
    return D[idx]


def _slope_lower(idx, vals, part, eu, ev, P, slope, iters=40):
    """Lower the moves of points idx[part] so the move changes by at most
    'slope' per unit of distance along each edge between two of them."""
    nv = len(P)
    D = np.full(nv, np.inf)
    D[idx[part]] = vals[part]
    L = np.linalg.norm(P[eu] - P[ev], axis=1) * slope
    m = np.isfinite(D[eu]) & np.isfinite(D[ev])
    a, b, l = eu[m], ev[m], L[m]
    for _i in range(iters):
        new = D.copy()
        np.minimum.at(new, b, D[a] + l)
        np.minimum.at(new, a, D[b] + l)
        if np.array_equal(new, D):
            break
        D = new
    out = vals.copy()
    out[part] = D[idx[part]]
    return out


def _smooth_moves(idx, vals, eu, ev, nv, rings=None, iters=None):
    """Spread the outward moves of points idx smoothly over the surface
    (edges eu-ev): out to a couple of rings of neighbours, then averaged
    with the neighbours a few times. Moving each point by its own amount
    tilted a thin panel's long triangles in and out (sawtooth on the 400i
    intake rims, v0.11.11). Returns (points, moves)."""
    if not len(idx):
        return idx, vals
    rings = THIN_SMOOTH_RINGS if rings is None else rings
    iters = THIN_SMOOTH_ITERS if iters is None else iters
    D = np.zeros(nv)
    D[idx] = vals
    act = np.zeros(nv, dtype=bool)
    act[idx] = True
    for _r in range(rings):
        nxt = act.copy()
        nxt[ev[act[eu]]] = True
        nxt[eu[act[ev]]] = True
        act = nxt
    cnt = (np.bincount(eu, minlength=nv) + np.bincount(ev, minlength=nv)).astype(np.float64)
    for _i in range(iters):
        s = (np.bincount(eu, weights=D[ev], minlength=nv)
             + np.bincount(ev, weights=D[eu], minlength=nv))
        D = np.where(act, (D + s) / (1.0 + cnt), D)
    out = np.flatnonzero(act & (D > 0.0))
    return out, D[out]


def _flat_panels(V, lv, ls, lt, tol, min_area, join_deg=None, spread_deg=None):
    """Large flat or nearly flat panels of the game mesh (roof plates, wing
    tops). Faces join a panel across shared edges whose fold is under
    FLAT_JOIN_DEG; a panel is kept if it covers at least 'min_area' and no
    face of it turns more than FLAT_SPREAD_DEG from its mean direction.
    Returns (face panel id or -1, face normals, per panel: mean normal, plane offset,
    area, centre, planar (every corner within 'tol' of the plane))."""
    join_deg = FLAT_JOIN_DEG if join_deg is None else join_deg
    spread_deg = FLAT_SPREAD_DEG if spread_deg is None else spread_deg
    nf, nv = len(ls), len(V)
    z3 = np.zeros((0, 3))
    empty = (np.full(nf, -1, dtype=np.int64), np.zeros((nf, 3)), z3, np.zeros(0), np.zeros(0),
             z3, np.zeros(0, dtype=bool))
    if not nf:
        return empty
    a, b, _key = _loop_edges(lv, ls, lt, nv)
    lf = np.repeat(np.arange(nf), lt)
    fn = np.zeros((nf, 3))
    np.add.at(fn, lf, np.cross(V[a], V[b]))
    # faces join across edges whose corners are in the same place, even
    # where the mesh is cut there (a cut down the middle of the 400i's
    # front roof made it two panels at two heights, v0.11.12c)
    _u, canon = np.unique(np.round(V / (0.05 * tol)).astype(np.int64),
                          axis=0, return_inverse=True)
    canon = canon.ravel()
    _a, _b, key = _loop_edges(canon[lv], ls, lt, len(_u))
    farea = 0.5 * np.linalg.norm(fn, axis=1)
    fnu = fn / np.maximum(2.0 * farea, 1e-30)[:, None]
    order = np.argsort(key, kind="stable")
    ks = key[order]
    same = np.flatnonzero(ks[1:] == ks[:-1])
    fu, fw = lf[order[same]], lf[order[same + 1]]
    ok = ((fnu[fu] * fnu[fw]).sum(1) > np.cos(np.radians(join_deg))) \
        & (farea[fu] > 0) & (farea[fw] > 0)
    lab = _components(nf, fu[ok], fw[ok])
    parea = np.bincount(lab, weights=farea, minlength=nf)
    big = parea >= min_area
    if not big[lab].any():
        return empty
    pn = np.zeros((nf, 3))
    np.add.at(pn, lab, fnu * farea[:, None])
    pn = pn / np.maximum(np.linalg.norm(pn, axis=1), 1e-30)[:, None]
    fdot = np.where(farea > 0, (fnu * pn[lab]).sum(1), 1.0)
    pmin = np.ones(nf)
    np.minimum.at(pmin, lab, fdot)
    fcen = np.zeros((nf, 3))
    np.add.at(fcen, lf, V[lv])
    fcen /= lt[:, None]
    pc = np.zeros((nf, 3))
    np.add.at(pc, lab, fcen * farea[:, None])
    pc /= np.maximum(parea, 1e-30)[:, None]
    pd = (pc * pn).sum(1)
    dev = np.abs((V[lv] * pn[lab[lf]]).sum(1) - pd[lab[lf]])
    pdev = np.zeros(nf)
    np.maximum.at(pdev, lab[lf], dev)
    keep = big & (pmin >= np.cos(np.radians(spread_deg)))
    ids = np.flatnonzero(keep)
    remap = np.full(nf, -1, dtype=np.int64)
    remap[ids] = np.arange(len(ids))
    return (remap[lab], fnu, pn[ids], pd[ids], parea[ids], pc[ids],
            pdev[ids] <= tol)


def _split_thin_faces(me, g_min, max_len):
    """Split big faces that are thin in the middle. The push measures and
    moves corner points only, so a panel made of a few big triangles whose
    corners sit on a thicker frame was never pushed, however thin its
    middle (MOLE spine hatch: 9 triangles, 89 mm^2, 0.016 mm thick,
    v0.11.12). Edges of such faces are halved until none is longer than
    'max_len', and the faces around them are re-triangulated. Returns the
    number of faces added."""
    nf0 = len(me.polygons)
    if not nf0:
        return 0
    V, lv, ls, lt = mesh_arrays(me)
    V = V.astype(np.float64)
    lv = lv.astype(np.int64)
    a, b, _k = _loop_edges(lv, ls.astype(np.int64), lt, len(V))
    elen = np.linalg.norm(V[a] - V[b], axis=1)
    fmax = np.maximum.reduceat(elen, ls.astype(np.int64))
    big = np.flatnonzero(fmax > max_len)
    if not len(big):
        return 0
    c = np.empty(nf0 * 3)
    me.polygons.foreach_get("center", c)
    c = c.reshape(-1, 3)
    n = np.empty(nf0 * 3)
    me.polygons.foreach_get("normal", n)
    n = n.reshape(-1, 3)
    t, f_behind, _d = _first_hit(me, c[big], n[big], g_min, faces=True)
    thin_c = t < g_min
    sel = big[thin_c]
    f_behind = f_behind[thin_c]
    if not len(sel):
        return 0
    # ... only where the corners don't already see it: if every corner of
    # the face is thin the push moves the whole face anyway
    nv = len(V)
    lf = np.repeat(np.arange(nf0), lt)
    m = np.isin(lf, sel)
    cv = np.unique(lv[m])
    vn = np.empty(nv * 3)
    me.vertices.foreach_get("normal", vn)
    vn = vn.reshape(-1, 3)
    vthin = np.zeros(nv, dtype=bool)
    vthin[cv] = _first_hit(me, V[cv], vn[cv], g_min) < g_min
    allthin = np.bincount(lf[m], weights=~vthin[lv[m]], minlength=nf0) == 0
    keep = ~allthin[sel]
    sel, f_behind = sel[keep], f_behind[keep]
    if not len(sel):
        return 0
    # ... and only faces seen from outside: hidden ones don't print anyway
    # and splitting them added millions of triangles (400i, v0.11.13a)
    bm = bmesh.new()
    bm.from_mesh(me)
    tree = BVHTree.FromBMesh(bm)
    sky = _open_sky(tree, c[sel] + n[sel] * 1e-5, n[sel], 0.0, n_dir=12)
    seen = sky > 0.05
    # ... together with the face right behind each one: the far side of a
    # thin panel faces into the hull, so it isn't seen, but the push can
    # only thicken the panel from there when the panel's own front stays
    # put (a level flat panel, v0.11.12)
    fb = f_behind[seen]
    sel = np.unique(np.concatenate([sel[seen], fb[fb >= 0]]))
    if not len(sel):
        bm.free()
        return 0
    lay = bm.faces.layers.int.new("spp_thin_split")
    bm.faces.ensure_lookup_table()
    for i in sel.tolist():
        bm.faces[i][lay] = 1
    for _it in range(8):
        edges = {e for f in bm.faces if f[lay] for e in f.edges
                 if e.calc_length() > max_len}
        if not edges:
            break
        res = bmesh.ops.subdivide_edges(bm, edges=list(edges), cuts=1,
                                        use_grid_fill=False)
        mids = {v for v in res["geom_inner"] if isinstance(v, bmesh.types.BMVert)}
        touched = {f for v in mids for f in v.link_faces if len(f.verts) > 3}
        # fan out from a new midpoint: the face was a triangle, so no fan
        # triangle has three corners on one line (the stock triangulation
        # made flat slivers that shared edges three ways)
        for f in touched:
            vs = list(f.verts)
            i0 = next(i for i, v in enumerate(vs) if v in mids)
            vs = vs[i0:] + vs[:i0]
            for j in range(1, len(vs) - 1):
                bm.faces.new((vs[0], vs[j], vs[j + 1]), f)
            bm.faces.remove(f)
    bm.faces.layers.int.remove(lay)
    bm.to_mesh(me)
    bm.free()
    me.update()
    return len(me.polygons) - nf0


def _game_side_points(me, V, lv, ls, lt, tol):
    """Points of the finished solid that lie on a game surface, on the side
    the game face shows. Everything else (the backs the build adds behind
    single-sided panels) is not part of the game's look."""
    nvr = len(me.vertices)
    on = np.zeros(nvr, dtype=bool)
    if not nvr or not len(ls):
        return on
    polys = [lv[s0:s0 + c].tolist() for s0, c in zip(ls.tolist(), lt.tolist())]
    tree = BVHTree.FromPolygons(V.tolist(), polys, all_triangles=False)
    pv = np.empty(nvr * 3)
    me.vertices.foreach_get("co", pv)
    pv = pv.reshape(-1, 3)
    vn = np.empty(nvr * 3)
    me.vertices.foreach_get("normal", vn)
    vn = vn.reshape(-1, 3)
    near = tree.find_nearest
    pl, nl = pv.tolist(), vn.tolist()
    for i in range(nvr):
        h = near(pl[i], tol)
        if h[0] is not None:
            fn = h[1]
            if fn[0] * nl[i][0] + fn[1] * nl[i][1] + fn[2] * nl[i][2] > 0.0:
                on[i] = True
    return on


def _level_panel_points(me, V, lv, ls, lt, fpanel, fnu, pn, tol):
    """Points of the finished solid that lie on an upward-facing level flat
    panel of the game (FLAT_SLOPE_DEG): on its shown side, within 'tol' of
    it. Only tops: the layer steps show there, while undersides print on
    supports (and locking both sides of a thin wing left it unpushed)."""
    nvr = len(me.vertices)
    lock = np.zeros(nvr, dtype=bool)
    level = pn[:, 2] > np.cos(np.radians(FLAT_SLOPE_DEG))
    fsel = np.flatnonzero(fpanel >= 0)
    fsel = fsel[level[fpanel[fsel]]]
    if not len(fsel) or not nvr:
        return lock
    polys = [lv[s0:s0 + c].tolist()
             for s0, c in zip(ls[fsel].tolist(), lt[fsel].tolist())]
    tree = BVHTree.FromPolygons(V.tolist(), polys, all_triangles=False)
    pv = np.empty(nvr * 3)
    me.vertices.foreach_get("co", pv)
    pv = pv.reshape(-1, 3)
    vn = np.empty(nvr * 3)
    me.vertices.foreach_get("normal", vn)
    vn = vn.reshape(-1, 3)
    near = tree.find_nearest
    pl = pv.tolist()
    for i in range(nvr):
        h = near(pl[i], tol)
        # the shown side only: the back of a thin roof lies within reach too
        if h[0] is not None and (vn[i] * fnu[fsel[h[2]]]).sum() > 0.0:
            lock[i] = True
    return lock

def _split_fans(V, lv, ls, lt):
    """Cut the mesh along every edge that is not cleanly shared by two faces
    (three or more faces on one edge, or two faces wound in opposite senses)
    and separate sheets that only touch at one vertex, by giving every fan of
    faces around such a vertex its own copy of the vertex. Afterwards every
    piece is a closed part or an open sheet with a simple border.
    Returns the new vertex array and loop vertex indices."""
    nv = len(V)
    nloop = len(lv)
    a, b, key = _loop_edges(lv, ls, lt, nv)
    order = np.argsort(key, kind="stable")
    ks = key[order]
    first = np.ones(nloop, dtype=bool)
    first[1:] = ks[1:] != ks[:-1]
    start = np.flatnonzero(first)
    cnt = np.diff(np.append(start, nloop))
    # properly paired edges: exactly two loops, opposite directions
    two = start[cnt == 2]
    l1, l2 = order[two], order[two + 1]
    ok = a[l1] == b[l2]
    l1, l2 = l1[ok], l2[ok]
    paired = np.zeros(nloop, dtype=bool)
    paired[l1] = True
    paired[l2] = True
    open_inc = np.bincount(a[~paired], minlength=nv) + np.bincount(b[~paired], minlength=nv)
    cut = np.repeat(cnt, cnt) > 1               # in sorted order
    cut_loop = np.zeros(nloop, dtype=bool)
    cut_loop[order] = cut
    cut_loop &= ~paired                          # shared by faces but not cleanly
    special = open_inc > 2
    special[a[cut_loop]] = True
    special[b[cut_loop]] = True
    n_cut = int(cut_loop.sum())
    if not special.any():
        return V, lv, 0, 0
    nxt = np.arange(nloop) + 1
    nxt[ls + lt - 1] = ls
    # corners (loops) that stay glued across a paired edge
    p = np.concatenate([l1, nxt[l1]])
    q = np.concatenate([nxt[l2], l2])
    m = special[lv[p]]
    p, q = p[m], q[m]
    lab = np.arange(nloop)
    for _i in range(10000):                      # label propagation, tiny fans
        lo = np.minimum(lab[p], lab[q])
        if np.array_equal(lo, lab[p]) and np.array_equal(lo, lab[q]):
            break
        np.minimum.at(lab, p, lo)
        np.minimum.at(lab, q, lo)
        lab = lab[lab]                           # pointer jumping
    corners = np.flatnonzero(special[lv])
    fans, inv = np.unique(lab[corners], return_inverse=True)
    lv2 = lv.copy()
    lv2[corners] = nv + inv.ravel()
    V2 = np.concatenate([V, V[lv[fans]]])
    return V2, lv2, n_cut, len(fans) - int(special.sum())


def _exit_distance(solid_me, V, N, reach):
    """Per vertex: how far a ray going straight into the part (against the
    vertex normal) travels before it leaves the clean, sealed solid
    'solid_me' again; inf when that is further than 'reach'."""
    bm = bmesh.new()
    bm.from_mesh(solid_me)
    tree = BVHTree.FromBMesh(bm)
    bm.free()
    nv = len(V)
    t = np.full(nv, np.inf)
    cast = tree.ray_cast
    chunk = 250000
    for c0 in range(0, nv, chunk):
        starts = V[c0:c0 + chunk].tolist()
        dirs = (-N[c0:c0 + chunk]).tolist()
        for i in range(len(starts)):
            hit = cast(starts[i], dirs[i], reach)
            if hit[0] is not None:
                t[c0 + i] = hit[3]
    return t


def _open_sky(tree, P, N, skip, n_dir=24):
    """Per point: the share of rays over the half sphere around N that get
    away from the ship. Surfaces closer than 'skip' to the point are passed
    through (the glass right in front of an inner pane). An outside skin
    sees more open sky outward than inward; a face that looks into the ship
    sees more inward (through the skin in front of it) than outward."""
    n = len(P)
    out = np.zeros(n)
    if n == 0:
        return out
    g = np.pi * (3.0 - np.sqrt(5.0))
    i = np.arange(n_dir) + 0.5
    z = np.sqrt(1.0 - i / n_dir)            # cosine weighted
    r = np.sqrt(np.maximum(1.0 - z * z, 0.0))
    loc = np.stack([r * np.cos(g * i), r * np.sin(g * i), z], axis=1)
    a = np.where(np.abs(N[:, :1]) < 0.9, np.array([[1.0, 0.0, 0.0]]),
                 np.array([[0.0, 1.0, 0.0]]))
    u = np.cross(N, a)
    u /= np.maximum(np.linalg.norm(u, axis=1), 1e-30)[:, None]
    w = np.cross(N, u)
    skip = np.broadcast_to(np.asarray(skip, dtype=np.float64), (n,))
    cast = tree.ray_cast
    eps = 2e-4
    for k in range(n):
        dirs = (loc[:, :1] * u[k] + loc[:, 1:2] * w[k] + loc[:, 2:] * N[k]).tolist()
        p0 = P[k]
        sk = float(skip[k])
        free = 0
        for dv in dirs:
            q = (p0[0] + dv[0] * eps, p0[1] + dv[1] * eps, p0[2] + dv[2] * eps)
            gone = False
            for _ in range(6):
                hit = cast(q, dv, 1e6)
                if hit[0] is None:
                    gone = True
                    break
                h = hit[0]
                if ((h[0] - p0[0]) ** 2 + (h[1] - p0[1]) ** 2
                        + (h[2] - p0[2]) ** 2) > sk * sk:
                    break
                q = (h[0] + dv[0] * eps, h[1] + dv[1] * eps, h[2] + dv[2] * eps)
            free += gone
        out[k] = free / n_dir
    return out


def _first_hit(me, V, N, reach, faces=False):
    """Per vertex: distance straight into the part (against the vertex
    normal) to the next face of the ship's own geometry; inf if none within
    'reach'. Exact, unlike the voxel solid, so it also works on small parts.
    faces=True: also return the face hit (-1 if none) and how much that face
    looks back at the vertex (its normal dotted with the vertex normal)."""
    bm = bmesh.new()
    bm.from_mesh(me)
    tree = BVHTree.FromBMesh(bm)
    bm.free()
    nv = len(V)
    eps = 2e-4
    t = np.full(nv, np.inf)
    hf = np.full(nv, -1, dtype=np.int64)
    hd = np.zeros(nv)
    cast = tree.ray_cast
    chunk = 250000
    for c0 in range(0, nv, chunk):
        d = -N[c0:c0 + chunk]
        starts = (V[c0:c0 + chunk] + d * eps).tolist()
        dirs = d.tolist()
        for i in range(len(starts)):
            hit = cast(starts[i], dirs[i], reach)
            if hit[0] is not None:
                t[c0 + i] = hit[3] + eps
                if faces:
                    hf[c0 + i] = hit[2]
                    nn = hit[1]
                    hd[c0 + i] = -(nn[0] * dirs[i][0] + nn[1] * dirs[i][1]
                                   + nn[2] * dirs[i][2])
    if faces:
        return t, hf, hd
    return t


def build_core(context, me, voxel, seal, inset, simplify=0.0, prog=None,
               open_depth=0.0, clear=0.0):
    """Voxel solid of the whole ship (gaps sealed, inside filled), shrunk
    inward by 'inset' so it sits under the original surfaces.

    open_depth > 0: the seal also fills every open gap narrower than itself
    (engine vanes, intakes, panel lines), and that fill shows. It is carved
    out again: the solid is eaten away from outside in small steps, up to
    'open_depth' deep, and after every step a one-voxel skin around the
    ship's own faces is put back, and so is everything that is not between
    two surfaces closer together than the seal. Open gaps empty out; the
    hull's skin stops the carving, and the wide open inside of the ship is
    never touched, so the hull keeps its backing.

    clear > 0: the core is also kept at least this far from every one of
    the ship's own faces. Sealing fills narrow gaps and recesses (between
    pipes, behind grilles, in engine bays); shrinking the sealed solid does
    not open them again, so without this the core came out in front of the
    game surface there and buried its detail.

    Returns (core, sealed solid before shrinking back, 'fat' = the true
    surface plus one voxel, number of cavities filled)."""
    thr = voxel + seal
    band1 = int(np.ceil(thr / voxel)) + 3
    shrink = seal + voxel + inset
    band2 = int(np.ceil(shrink / voxel)) + 3
    skin_r = voxel              # half thickness of the skin that is kept
    step = voxel * 1.7          # must stay under the skin's full thickness
    n_carve = int(np.ceil(open_depth / step)) if open_depth > 0.0 else 0
    near = seal + voxel         # gaps up to twice this count as 'between'
    src_ob = None

    def skin(ng, geo):
        a = ng.nodes.new("GeometryNodeMeshToSDFGrid")
        ng.links.new(geo, a.inputs["Mesh"])
        a.inputs["Voxel Size"].default_value = voxel
        a.inputs["Band Width"].default_value = band1
        c = ng.nodes.new("GeometryNodeGridToMesh")
        ng.links.new(a.outputs[0], c.inputs["Grid"])
        c.inputs["Threshold"].default_value = thr
        c.inputs["Adaptivity"].default_value = 0.0
        return c.outputs[0]

    def finish(ng, geo):
        a = ng.nodes.new("GeometryNodeMeshToSDFGrid")
        ng.links.new(geo, a.inputs["Mesh"])
        a.inputs["Voxel Size"].default_value = voxel
        a.inputs["Band Width"].default_value = band2
        n = ng.nodes.new("GeometryNodeSDFGridOffset")
        ng.links.new(a.outputs[0], n.inputs["Grid"])
        n.inputs["Distance"].default_value = -(seal + voxel)
        g = n.outputs[0]
        if n_carve:
            oi = ng.nodes.new("GeometryNodeObjectInfo")
            oi.inputs["Object"].default_value = src_ob
            b = ng.nodes.new("GeometryNodeMeshToSDFGrid")
            ng.links.new(oi.outputs["Geometry"], b.inputs["Mesh"])
            b.inputs["Voxel Size"].default_value = voxel
            b.inputs["Band Width"].default_value = \
                int(np.ceil((skin_r + near) / voxel)) + 3
            bo = ng.nodes.new("GeometryNodeSDFGridOffset")
            ng.links.new(b.outputs[0], bo.inputs["Grid"])
            bo.inputs["Distance"].default_value = skin_r
            w0 = ng.nodes.new("GeometryNodeSDFGridBoolean")
            w0.operation = "INTERSECT"
            multi = [i for i in w0.inputs if i.enabled][-1]
            ng.links.new(bo.outputs[0], multi)
            ng.links.new(g, multi)
            # 'between surfaces' = the skin with every gap narrower than the
            # seal bridged. Only that may be carved: the wide open inside of
            # the ship is kept, or the carving would get in through a seam
            # and hollow the hull out from behind
            p1 = ng.nodes.new("GeometryNodeSDFGridOffset")
            ng.links.new(b.outputs[0], p1.inputs["Grid"])
            p1.inputs["Distance"].default_value = skin_r + near
            p2 = ng.nodes.new("GeometryNodeSDFGridOffset")
            ng.links.new(p1.outputs[0], p2.inputs["Grid"])
            p2.inputs["Distance"].default_value = -near
            kp = ng.nodes.new("GeometryNodeSDFGridBoolean")
            kp.operation = "DIFFERENCE"
            ng.links.new(g, kp.inputs[0])
            ng.links.new(p2.outputs[0], kp.inputs[1])
            w = ng.nodes.new("GeometryNodeSDFGridBoolean")
            w.operation = "UNION"
            multi = [i for i in w.inputs if i.enabled][-1]
            ng.links.new(w0.outputs[0], multi)
            ng.links.new(kp.outputs[0], multi)
            for _ in range(n_carve):
                e = ng.nodes.new("GeometryNodeSDFGridOffset")
                ng.links.new(g, e.inputs["Grid"])
                e.inputs["Distance"].default_value = -step
                u = ng.nodes.new("GeometryNodeSDFGridBoolean")
                u.operation = "UNION"
                multi = [i for i in u.inputs if i.enabled][-1]
                ng.links.new(e.outputs[0], multi)
                ng.links.new(w.outputs[0], multi)
                g = u.outputs[0]
        n = ng.nodes.new("GeometryNodeSDFGridOffset")
        ng.links.new(g, n.inputs["Grid"])
        n.inputs["Distance"].default_value = -inset
        g = n.outputs[0]
        try:        # smooth the voxel steps: the core shows in sealed gaps
            f = ng.nodes.new("GeometryNodeSDFGridMean")
            ng.links.new(g, f.inputs["Grid"])
            f.inputs["Width"].default_value = 1
            f.inputs["Iterations"].default_value = 3
            g = f.outputs[0]
        except Exception:       # noqa: BLE001 - node not in this Blender
            pass
        if clear > 0.0:     # keep clear of every face, either side
            oi = ng.nodes.new("GeometryNodeObjectInfo")
            oi.inputs["Object"].default_value = src_ob
            b = ng.nodes.new("GeometryNodeMeshToSDFGrid")
            ng.links.new(oi.outputs["Geometry"], b.inputs["Mesh"])
            b.inputs["Voxel Size"].default_value = voxel
            b.inputs["Band Width"].default_value = int(np.ceil(clear / voxel)) + 3
            ab = ng.nodes.new("ShaderNodeMath")
            ab.operation = "ABSOLUTE"
            ng.links.new(b.outputs[0], ab.inputs[0])
            sb = ng.nodes.new("ShaderNodeMath")
            sb.operation = "SUBTRACT"
            ng.links.new(ab.outputs[0], sb.inputs[0])
            sb.inputs[1].default_value = clear
            d = ng.nodes.new("GeometryNodeSDFGridBoolean")
            d.operation = "DIFFERENCE"
            ng.links.new(g, d.inputs["Grid 1"])
            ng.links.new(sb.outputs[0], d.inputs["Grid 2"])
            g = d.outputs[0]
        c = ng.nodes.new("GeometryNodeGridToMesh")
        ng.links.new(g, c.inputs["Grid"])
        c.inputs["Threshold"].default_value = 0.0
        c.inputs["Adaptivity"].default_value = simplify
        return c.outputs[0]

    def fat(ng, geo):
        a = ng.nodes.new("GeometryNodeMeshToSDFGrid")
        ng.links.new(geo, a.inputs["Mesh"])
        a.inputs["Voxel Size"].default_value = voxel
        a.inputs["Band Width"].default_value = int(np.ceil(seal / voxel)) + 3
        n = ng.nodes.new("GeometryNodeSDFGridOffset")
        ng.links.new(a.outputs[0], n.inputs["Grid"])
        n.inputs["Distance"].default_value = -seal
        c = ng.nodes.new("GeometryNodeGridToMesh")
        ng.links.new(n.outputs[0], c.inputs["Grid"])
        c.inputs["Threshold"].default_value = 0.0
        c.inputs["Adaptivity"].default_value = max(simplify, 0.1)
        return c.outputs[0]

    def sub(k):
        if prog is not None:
            prog.sub(k, 3, "pass")

    m1 = eval_nodes(context, me, skin)
    solid, n_cav = drop_cavities(m1, "spp_core_solid")
    bpy.data.meshes.remove(m1)
    sub(1)
    if n_carve or clear > 0.0:
        try:
            src_ob = bpy.data.objects.new("spp_tmp_src", me)
            context.scene.collection.objects.link(src_ob)
            m2 = eval_nodes(context, solid, finish)
        except Exception:       # noqa: BLE001 - nodes missing: plain core
            n_carve = 0
            clear = 0.0
            m2 = eval_nodes(context, solid, finish)
        finally:
            if src_ob is not None:
                bpy.data.objects.remove(src_ob)
        if n_carve or clear > 0.0:  # carving can leave closed pockets
            m2b, _n = drop_cavities(m2, "spp_core")
            bpy.data.meshes.remove(m2)
            m2 = m2b
    else:
        m2 = eval_nodes(context, solid, finish)
    sub(2)
    m3 = eval_nodes(context, solid, fat)
    return m2, solid, m3, n_cav


def build_booster(context, me, voxel, seal, half):
    """Voxel wrap around only those parts of the sealed, filled solid 'me'
    (as left by build_core: true surface + seal + one voxel) that are thinner
    than the minimum wall (2 x half). Same two-band rule as build_solid."""
    reach = half * 1.7 + 3 * voxel
    band = int(np.ceil((seal + reach) / voxel)) + 3

    def finish(ng, geo):
        def offset(grid, dist):
            n = ng.nodes.new("GeometryNodeSDFGridOffset")
            ng.links.new(grid, n.inputs["Grid"])
            n.inputs["Distance"].default_value = dist
            return n.outputs[0]

        def boolean(op, g1, g2):
            n = ng.nodes.new("GeometryNodeSDFGridBoolean")
            n.operation = op
            if op == "DIFFERENCE":
                ng.links.new(g1, n.inputs["Grid 1"])
                ng.links.new(g2, n.inputs["Grid 2"])
            else:
                sock = [s for s in n.inputs if s.enabled][-1]
                ng.links.new(g1, sock)
                ng.links.new(g2, sock)
            return n.outputs[0]

        a = ng.nodes.new("GeometryNodeMeshToSDFGrid")
        ng.links.new(geo, a.inputs["Mesh"])
        a.inputs["Voxel Size"].default_value = voxel
        a.inputs["Band Width"].default_value = band
        fat = offset(a.outputs[0], -seal) if seal > 0 else a.outputs[0]
        g = None
        levels = 2
        for k in range(1, levels + 1):
            e = half * k / levels * (1.05 if k == levels else 1.0) + voxel
            grow = max(half * (levels - k + 1) / levels - voxel, 0.0)
            margin = e * 0.6 + voxel
            core = offset(offset(fat, -e), e + margin)
            thin = boolean("DIFFERENCE", fat, core)
            near = offset(thin, grow + margin + voxel)
            grown = offset(fat, grow) if grow > voxel * 0.05 else fat
            part = boolean("INTERSECT", grown, near)
            g = part if g is None else boolean("UNION", g, part)
        c = ng.nodes.new("GeometryNodeGridToMesh")
        ng.links.new(g, c.inputs["Grid"])
        c.inputs["Threshold"].default_value = 0.0
        c.inputs["Adaptivity"].default_value = 0.0
        return c.outputs[0]

    return eval_nodes(context, me, finish)


def build_skin(context, me, voxel, half):
    """Fallback for parts that cannot be made watertight: a voxel skin of
    thickness 2 x half around just those faces, cavities filled."""
    thr = max(half, voxel * 1.5)
    band = int(np.ceil(thr / voxel)) + 3

    def skin(ng, geo):
        a = ng.nodes.new("GeometryNodeMeshToSDFGrid")
        ng.links.new(geo, a.inputs["Mesh"])
        a.inputs["Voxel Size"].default_value = voxel
        a.inputs["Band Width"].default_value = band
        c = ng.nodes.new("GeometryNodeGridToMesh")
        ng.links.new(a.outputs[0], c.inputs["Grid"])
        c.inputs["Threshold"].default_value = thr
        c.inputs["Adaptivity"].default_value = 0.0
        return c.outputs[0]

    m1 = eval_nodes(context, me, skin)
    out, _n = drop_cavities(m1, "spp_skin")
    bpy.data.meshes.remove(m1)
    return out


def _pack_islands(fisl, V, lv, lt, n_isl, max_groups):
    """Put the shells into as few groups as possible so that no two shells in
    one group can touch (their bounding boxes do not overlap). Each group is
    one operand of the union. Returns the group of every island."""
    lisl = np.repeat(fisl, lt)
    P = V[lv].astype(np.float64)
    mn = np.full((n_isl, 3), np.inf)
    mx = np.full((n_isl, 3), -np.inf)
    np.minimum.at(mn, lisl, P)
    np.maximum.at(mx, lisl, P)
    present = np.isfinite(mn[:, 0])
    pad = 1e-4
    mn -= pad
    mx += pad
    size = np.where(present, np.prod(np.maximum(mx - mn, 1e-9), axis=1), -1.0)
    grp = np.full(n_isl, -1, dtype=np.int32)
    g_mn, g_mx = [], []
    for i in np.argsort(-size):
        if not present[i]:
            continue
        for g in range(len(g_mn)):
            hit = np.all((g_mn[g] < mx[i]) & (g_mx[g] > mn[i]), axis=1)
            if not hit.any():
                break
        else:
            g = len(g_mn)
            if g >= max_groups:
                return None
            g_mn.append(np.empty((0, 3)))
            g_mx.append(np.empty((0, 3)))
        g_mn[g] = np.vstack([g_mn[g], mn[i]])
        g_mx[g] = np.vstack([g_mx[g], mx[i]])
        grp[i] = g
    return grp


def _separate_coincident(V, amount):
    """Nudge points that sit at exactly the same position as another point.
    An STL has no shared points, so a slicer joins points by position when it
    loads the file; shells that touch at a point or along an edge would then
    be read as one surface with edges shared by four or more faces
    ("non-manifold edges"). 'amount' is far below anything printable.
    Returns (points, how many were nudged)."""
    V = np.ascontiguousarray(V, dtype=np.float32).copy()
    rng = np.random.default_rng(11)
    moved = np.zeros(len(V), dtype=bool)
    for _round in range(8):
        _u, first, inv = np.unique(V.view([("", np.float32)] * 3).ravel(),
                                   return_index=True, return_inverse=True)
        dup = np.ones(len(V), dtype=bool)
        dup[first] = False
        if not dup.any():
            break
        off = rng.random((int(dup.sum()), 3)) - 0.5
        off /= np.maximum(np.linalg.norm(off, axis=1, keepdims=True), 1e-9)
        V[dup] += (off * amount * (1.0 + rng.random((len(off), 1)))).astype(np.float32)
        moved |= dup
    return V, int(moved.sum())


def _inside_solid(solid_me, P):
    """Per point: True when it lies inside the closed mesh 'solid_me'."""
    bm = bmesh.new()
    bm.from_mesh(solid_me)
    tree = BVHTree.FromBMesh(bm)
    bm.free()
    out = np.zeros(len(P), dtype=bool)
    near = tree.find_nearest
    pts = P.tolist()
    for i in range(len(pts)):
        p = pts[i]
        loc, nor, _idx, _dist = near(p)
        if loc is not None:
            out[i] = ((p[0] - loc[0]) * nor[0] + (p[1] - loc[1]) * nor[1]
                      + (p[2] - loc[2]) * nor[2]) < 0.0
    return out


def _dissolve_flat(context, me, angle):
    """Merge faces that lie in one plane (within 'angle', radians) into big
    faces. No point is moved and no edge with a visible angle is touched, so
    the shape is the same; only the tessellation of flat areas goes."""
    ob = bpy.data.objects.new("spp_reduce", me)
    context.scene.collection.objects.link(ob)
    try:
        md = ob.modifiers.new("spp", "DECIMATE")
        md.decimate_type = "DISSOLVE"
        md.angle_limit = angle
        md.use_dissolve_boundaries = False
        dg = context.evaluated_depsgraph_get()
        return bpy.data.meshes.new_from_object(ob.evaluated_get(dg), depsgraph=dg)
    finally:
        bpy.data.objects.remove(ob)


def _reduce_safely(context, me, shell, angle):
    """Merge flat faces (see _dissolve_flat), then check every shell: a shell
    that is no longer watertight afterwards (the merge occasionally breaks
    slivers and folded faces) is put back exactly as it was.
    'shell' = shell number of every face. Returns (mesh, shells put back)."""
    attr = me.attributes.new("spp_shell", "INT", "FACE")
    attr.data.foreach_set("value", np.ascontiguousarray(shell, dtype=np.int32))
    red = _dissolve_flat(context, me, angle)
    rV, rlv, rls, rlt = mesh_arrays(red)
    rlv = rlv.astype(np.int64)
    rls = rls.astype(np.int64)
    rsh = np.zeros(len(rls), dtype=np.int32)
    ra = red.attributes.get("spp_shell")
    if ra is None or ra.domain != "FACE" or len(rls) == 0:
        bpy.data.meshes.remove(red)
        me.attributes.remove(me.attributes["spp_shell"])
        return me, -1
    ra.data.foreach_get("value", rsh)
    # An STL is triangles: a merged face can be cut along a line that is
    # already an edge elsewhere in the shell (slivers, folded faces), which
    # a slicer reads as an edge shared by four faces. Check the triangles too
    tri_bad = np.zeros(0, dtype=np.int64)
    try:
        red.calc_loop_triangles()
        nt = len(red.loop_triangles)
        tv = np.empty(nt * 3, dtype=np.int32)
        red.loop_triangles.foreach_get("vertices", tv)
        tp = np.empty(nt, dtype=np.int32)
        red.loop_triangles.foreach_get("polygon_index", tp)
        tv = tv.reshape(-1, 3).astype(np.int64)
        ta = tv.ravel()
        tb = tv[:, [1, 2, 0]].ravel()
        key = np.minimum(ta, tb) * (len(rV) + 1) + np.maximum(ta, tb)
        _u, inv, cnt = np.unique(key, return_inverse=True, return_counts=True)
        tri_bad = rsh[np.repeat(tp, 3)[cnt[inv.ravel()] != 2]]
    except Exception:       # noqa: BLE001 - keep the face check only
        pass
    bpy.data.meshes.remove(red)
    n_sh = int(max(shell.max(), rsh.max())) + 1
    _bnd, paired = _edge_state(rlv, rls, rlt, len(rV))
    bad = np.bincount(np.repeat(rsh, rlt), weights=~paired, minlength=n_sh) > 0
    bad |= np.bincount(rsh, weights=rlt < 3, minlength=n_sh) > 0
    if len(tri_bad):
        bad[np.unique(tri_bad)] = True
    oV, olv, ols, olt = mesh_arrays(me)
    olv = olv.astype(np.int64)
    ols = ols.astype(np.int64)
    # a shell that vanished completely also counts as broken
    bad |= (np.bincount(shell, minlength=n_sh) > 0) & (np.bincount(rsh, minlength=n_sh) == 0)
    name = me.name
    gV, glv, _gls, glt = _take_faces(rV, rlv, rls, rlt, ~bad[rsh])
    kV, klv, _kls, klt = _take_faces(oV, olv, ols, olt, bad[shell])
    LT = np.concatenate([glt, klt])
    LS = np.concatenate([[0], np.cumsum(LT)[:-1]])
    out = mesh_from_arrays(name, np.concatenate([gV, kV]),
                           np.concatenate([glv, klv + len(gV)]), LS)
    bpy.data.meshes.remove(me)
    return out, int(bad.sum())


def _union(context, host, operands, solver="MANIFOLD"):
    """Union 'host' (a mesh) with the operand meshes. Returns a new mesh."""
    coll = bpy.data.collections.new("spp_operands")
    obs = []
    for k, me in enumerate(operands):
        ob = bpy.data.objects.new(f"spp_operand_{k}", me)
        coll.objects.link(ob)
        obs.append(ob)
    hob = bpy.data.objects.new("spp_host", host)
    context.scene.collection.objects.link(hob)
    context.scene.collection.children.link(coll)
    try:
        md = hob.modifiers.new("spp", "BOOLEAN")
        md.operation = "UNION"
        md.solver = solver
        md.operand_type = "COLLECTION"
        md.collection = coll
        dg = context.evaluated_depsgraph_get()
        return bpy.data.meshes.new_from_object(hob.evaluated_get(dg), depsgraph=dg)
    finally:
        bpy.data.objects.remove(hob)
        for ob in obs:
            bpy.data.objects.remove(ob)
        bpy.data.collections.remove(coll)


def _clean_union(context, res, name, min_vol):
    """Drop what a union of game geometry leaves behind: enclosed voids and
    specks smaller than 'min_vol'. Returns (mesh, report)."""
    tagged = eval_nodes(context, res, lambda ng, geo: geo)
    V, lv, ls, lt, isl, ivol = island_volumes(tagged)
    bpy.data.meshes.remove(tagged)
    keep_i = ivol >= min_vol
    if len(ivol):
        keep_i[np.argmax(ivol)] = True
    keep = keep_i[isl]
    V2, lv2, ls2, lt2 = _take_faces(V, lv.astype(np.int64), ls.astype(np.int64), lt, keep)
    boundary, paired = _edge_state(lv2, ls2.astype(np.int64), lt2, len(V2))
    out = mesh_from_arrays(name, V2, lv2, ls2)
    return out, {"parts": int(keep_i.sum()),
                 "specks": int(((ivol > 0) & ~keep_i).sum()),
                 "voids": int((ivol < 0).sum()),
                 "open_edges": int(boundary.sum()),
                 "pinched_edges": int((~paired & ~boundary).sum()) // 4,
                 "volume": float(ivol[keep_i].sum())}


SIMPLIFY_LEVELS = (0.75, 0.5, 0.25, 0.12)   # decimate ratios, finest first
SIMPLIFY_HIDDEN = 2.0       # buried faces may move this x the tolerance
SIMPLIFY_GUARD = 1000.0     # how strongly colour edges are kept (max 1000)
SIMPLIFY_FLIP_SHARE = 0.01   # share of a part's faces that may fold


def _face_materials(objs):
    """Per face of joined_mesh(objs): a number for its material (-1 none)."""
    ids, out = {}, []
    for o in objs:
        me = o.data
        n = len(me.polygons)
        mi = np.zeros(n, dtype=np.int32)
        if n:
            me.polygons.foreach_get("material_index", mi)
        slots = [ids.setdefault(s.material.name if s.material else None,
                                len(ids)) for s in o.material_slots] or [-1]
        lut = np.array(slots, dtype=np.int64)
        out.append(lut[np.clip(mi, 0, len(lut) - 1)])
    return np.concatenate(out) if out else np.zeros(0, dtype=np.int64)


def _face_geometry(me, V):
    n = len(me.polygons)
    cen = np.empty(n * 3, dtype=np.float32)
    me.polygons.foreach_get("center", cen)
    nrm = np.empty(n * 3, dtype=np.float32)
    me.polygons.foreach_get("normal", nrm)
    size = float(np.linalg.norm(V.max(axis=0) - V.min(axis=0))) if len(V) else 1.0
    return (cen.reshape(-1, 3).astype(np.float64),
            nrm.reshape(-1, 3).astype(np.float64), size)


def _drop_buried_shells(me, shell, buried, keep_ids, cen, nrm, size):
    """Leave out every shell whose faces all lie inside OTHER shells, so the
    print is the same and every remaining shell stays closed. A shell is
    only dropped if it is still buried once all the other candidates are
    gone too (two parts lying exactly inside each other keep one).
    Returns (mesh, faces kept or None, shells dropped, faces dropped)."""
    n_sh = int(shell.max()) + 1 if len(shell) else 0
    nf = np.bincount(shell, minlength=n_sh)
    nb = np.bincount(shell, weights=buried, minlength=n_sh)
    cand = (nf > 0) & (nb == nf)
    cand[[k for k in keep_ids if 0 <= k < n_sh]] = False
    if not cand.any():
        return me, None, 0, 0
    V, lv, ls, lt = mesh_arrays(me)
    V = V.astype(np.float64)
    lv = lv.astype(np.int64)
    fc = cand[shell]
    # check again against the shells that stay
    rest = ~fc
    tree = _polys_tree(V, lv[np.repeat(rest, lt)], lt[rest])
    still = _buried_faces(tree, cen[fc], nrm[fc], size * BURY_EPS)
    fidx = np.flatnonzero(fc)
    ok = np.ones(n_sh, dtype=bool)
    np.logical_and.at(ok, shell[fidx], still)
    drop = cand & ok
    if not drop.any():
        return me, None, 0, 0
    keep = ~drop[shell]
    kV, klv, kls, _klt = _take_faces(V, lv, ls.astype(np.int64), lt, keep)
    out = mesh_from_arrays(me.name, kV, klv, kls)
    n_drop_f = int((~keep).sum())
    bpy.data.meshes.remove(me)
    return out, keep, int(drop.sum()), n_drop_f


def _decimate(context, me, ratio, protect):
    """Collapse-decimate a copy of 'me' to 'ratio' of its faces. Vertices in
    'protect' are kept where possible (they carry the colour borders)."""
    ob = bpy.data.objects.new("spp_decimate", me)
    context.scene.collection.objects.link(ob)
    try:
        md = ob.modifiers.new("spp", "DECIMATE")
        md.decimate_type = "COLLAPSE"
        md.ratio = ratio
        md.use_collapse_triangulate = True
        if protect.any():
            vg = ob.vertex_groups.new(name="spp_free")
            vg.add(np.flatnonzero(~protect).tolist(), 1.0, "REPLACE")
            md.vertex_group = vg.name
            md.vertex_group_factor = SIMPLIFY_GUARD
        dg = context.evaluated_depsgraph_get()
        return bpy.data.meshes.new_from_object(
            ob.evaluated_get(dg), preserve_all_data_layers=True, depsgraph=dg)
    finally:
        ob.vertex_groups.clear()
        bpy.data.objects.remove(ob)


def _simplify_safely(context, me, shell, fmat, buried, tol, tol_hidden,
                     prog=None):
    """Error-bounded simplification. The whole model is collapse-decimated
    at a few ratios; for every shell the coarsest version is kept that
      * is still closed (every edge shared by exactly two faces),
      * stays within 'tol' of the original surface both ways (faces that
        are buried inside other shells: within 'tol_hidden'),
      * keeps every colour border (point between two visible faces of
        different materials) exactly where it was,
      * has no face turned inside out and no zero-size triangle.
    A shell that fails at every ratio keeps its original faces.
    Returns (mesh, shell ids, report)."""
    from mathutils.kdtree import KDTree
    V, lv, ls, lt = mesh_arrays(me)
    V = V.astype(np.float64)
    lv = lv.astype(np.int64)
    ls = ls.astype(np.int64)
    nv, nf = len(V), len(ls)
    n_sh = int(shell.max()) + 1 if nf else 0
    rep = {"tris_before": int((lt - 2).sum()), "levels": []}
    tri0 = np.bincount(shell, weights=lt - 2, minlength=int(shell.max()) + 1
                       if len(shell) else 0)
    if nf == 0:
        rep["tris_after"] = 0
        rep["face_mat"] = fmat
        return me, shell, rep
    lsh = np.repeat(shell, lt)
    vsh = np.zeros(nv, dtype=np.int64)
    vsh[lv] = lsh
    lb = np.repeat(buried, lt)
    v_vis = np.zeros(nv, dtype=bool)
    v_vis[lv[~lb]] = True
    vtol = np.where(v_vis, tol, tol_hidden)
    ftol = np.where(buried, tol_hidden, tol)
    # colour borders: points between visible faces of different materials
    lm = np.repeat(fmat, lt)[~lb]
    vmin = np.full(nv, np.iinfo(np.int64).max)
    vmax = np.full(nv, np.iinfo(np.int64).min)
    np.minimum.at(vmin, lv[~lb], lm)
    np.maximum.at(vmax, lv[~lb], lm)
    protect = v_vis & (vmin != vmax)
    rep["colour_points"] = int(protect.sum())
    tree0 = _polys_tree(V, lv, lt)
    near0 = tree0.find_nearest
    cast0 = tree0.ray_cast
    # zero-size faces the game model already has do not count against it
    _fv0, farea0 = _face_volumes(V, lv, ls, lt)
    tiny0 = np.bincount(shell, weights=farea0 <= (tol * 1e-5) ** 2,
                        minlength=n_sh)
    attr = me.attributes.new("spp_shell", "INT", "FACE")
    attr.data.foreach_set("value", np.ascontiguousarray(shell, dtype=np.int32))
    # the material of every face rides along, for exact colours later
    mattr = me.attributes.new("spp_fmat", "INT", "FACE")
    mattr.data.foreach_set("value", np.ascontiguousarray(fmat, dtype=np.int32))
    best = np.full(n_sh, -1, dtype=np.int64)
    kept = []
    for li, ratio in enumerate(SIMPLIFY_LEVELS):
        if prog is not None:
            prog.sub(li, len(SIMPLIFY_LEVELS), "pass")
        red = _decimate(context, me, ratio, protect)
        rV, rlv, rls, rlt = mesh_arrays(red)
        rV = rV.astype(np.float64)
        rlv = rlv.astype(np.int64)
        rls = rls.astype(np.int64)
        rsh = np.zeros(len(rls), dtype=np.int32)
        ra = red.attributes.get("spp_shell")
        if ra is None or ra.domain != "FACE" or len(rls) == 0:
            bpy.data.meshes.remove(red)
            break
        ra.data.foreach_get("value", rsh)
        rsh = rsh.astype(np.int64)
        rmat = np.full(len(rls), -1, dtype=np.int32)
        rm = red.attributes.get("spp_fmat")
        if rm is not None and rm.domain == "FACE":
            rm.data.foreach_get("value", rmat)
        rcen, rnrm, _s = _face_geometry(red, rV)
        bpy.data.meshes.remove(red)
        bad = np.zeros(n_sh, dtype=bool)
        why = {}

        def note(name):
            new = bad & ~note.seen
            why[name] = int(tri0[new].sum())
            note.seen = bad.copy()
        note.seen = bad.copy()
        # closed, no stray polygons, no zero-size triangles
        _bnd, paired = _edge_state(rlv, rls, rlt, len(rV))
        bad |= np.bincount(np.repeat(rsh, rlt), weights=~paired,
                           minlength=n_sh) > 0
        bad |= np.bincount(rsh, weights=rlt != 3, minlength=n_sh) > 0
        note("open")
        _fv, farea = _face_volumes(rV, rlv, rls, rlt)
        bad |= np.bincount(rsh, weights=farea <= (tol * 1e-5) ** 2,
                           minlength=n_sh) > tiny0
        # a shell that vanished
        bad |= (np.bincount(shell, minlength=n_sh) > 0) & \
            (np.bincount(rsh, minlength=n_sh) == 0)
        note("tiny")
        # new points and face centres -> the original surface
        rvsh = np.zeros(len(rV), dtype=np.int64)
        rvsh[rlv] = np.repeat(rsh, rlt)
        cand = ~bad
        pts = rV[cand[rvsh]]
        psh = rvsh[cand[rvsh]]
        far = np.zeros(len(pts), dtype=bool)
        P = pts.tolist()
        for i in range(len(P)):
            _loc, _nor, idx, dist = near0(P[i])
            far[i] = idx is None or dist > ftol[idx]
        bad[psh[far]] = True
        note("points off")
        cand = ~bad
        fsel = np.flatnonzero(cand[rsh])
        far = np.zeros(len(fsel), dtype=bool)
        flip = np.zeros(len(fsel), dtype=bool)
        C = rcen[fsel].tolist()
        Nn = rnrm[fsel].tolist()
        Fs = rsh[fsel].tolist()
        for i in range(len(C)):
            _loc, nor, idx, dist = near0(C[i])
            if idx is None or dist > ftol[idx]:
                far[i] = True
            elif not buried[idx] and shell[idx] == Fs[i]:
                n = Nn[i]
                if n[0] * nor[0] + n[1] * nor[1] + n[2] * nor[2] < -0.5:
                    # The nearest face of the part's own original points
                    # the other way. On a thin plate that only means the
                    # face sank past the middle; it has come out of the far
                    # side (a real fold) only if, looking along its own
                    # normal, it sees the outside of that part's back face
                    hit = cast0(C[i], n, ftol[idx] * 2.0)
                    if hit[0] is not None and shell[hit[2]] == Fs[i] and (
                            n[0] * hit[1][0] + n[1] * hit[1][1]
                            + n[2] * hit[1][2]) < 0.0:
                        flip[i] = True
        bad[rsh[fsel[far]]] = True
        note("faces off")
        # A few folded faces are allowed: they are within the tolerance of
        # the surface anyway (checked above), so they cannot show. Many
        # mean the part has been flattened through itself
        n_flip = np.bincount(rsh[fsel[flip]], minlength=n_sh)
        n_new = np.bincount(rsh, minlength=n_sh)
        bad |= n_flip > np.maximum(2, n_new * SIMPLIFY_FLIP_SHARE)
        note("flipped")
        # original points -> the simplified surface
        cand = ~bad
        if cand.any():
            keep_l = np.repeat(cand[rsh], rlt)
            t_red = _polys_tree(rV, rlv[keep_l], rlt[cand[rsh]])
            near1 = t_red.find_nearest
            vsel = np.flatnonzero(cand[vsh])
            P = V[vsel].tolist()
            far = np.zeros(len(vsel), dtype=bool)
            for i in range(len(P)):
                r = near1(P[i])
                far[i] = r[0] is None or r[3] > vtol[vsel[i]]
            bad[vsh[vsel[far]]] = True
        note("detail lost")
        # colour borders must not move
        cand = ~bad
        psel = np.flatnonzero(protect & cand[vsh])
        if len(psel):
            kd = KDTree(len(rV))
            for i, co in enumerate(rV.tolist()):
                kd.insert(co, i)
            kd.balance()
            eps = tol * 1e-3
            P = V[psel].tolist()
            moved = np.array([kd.find(p)[2] > eps for p in P], dtype=bool)
            bad[vsh[psel[moved]]] = True
        note("colour border moved")
        ok = ~bad & (np.bincount(rsh, minlength=n_sh) > 0)
        n_ok = int(ok.sum())
        rep["levels"].append((ratio, n_ok, int(tri0[ok].sum()), why))
        if n_ok == 0:
            break
        best[ok] = len(kept)
        kept.append((rV, rlv, rls, rlt, rsh, rmat))
    me.attributes.remove(me.attributes["spp_shell"])
    me.attributes.remove(me.attributes["spp_fmat"])
    if not kept:
        rep["tris_after"] = rep["tris_before"]
        rep["shells"] = 0
        rep["face_mat"] = fmat
        return me, shell, rep
    Vs, LVs, LTs, SHs, MTs, base = [], [], [], [], [], 0
    pieces = [(V, lv, ls, lt, shell, fmat, -1)] + \
        [(a, b, c, d, e, f, k) for k, (a, b, c, d, e, f) in enumerate(kept)]
    for pV, plv, pls, plt, psh, pmat, k in pieces:
        sel = best[psh] == k
        if not sel.any():
            continue
        tV, tlv, _tls, tlt = _take_faces(pV, plv, pls, plt, sel)
        Vs.append(tV)
        LVs.append(tlv + base)
        LTs.append(tlt)
        SHs.append(psh[sel])
        MTs.append(np.asarray(pmat, dtype=np.int64)[sel])
        base += len(tV)
    LT = np.concatenate(LTs)
    LS = np.concatenate([[0], np.cumsum(LT)[:-1]])
    out = mesh_from_arrays(me.name, np.concatenate(Vs), np.concatenate(LVs), LS)
    bpy.data.meshes.remove(me)
    rep["tris_after"] = int((LT - 2).sum())
    rep["shells"] = int((best >= 0).sum())
    rep["shells_total"] = int((np.bincount(shell, minlength=n_sh) > 0).sum())
    rep["face_mat"] = np.concatenate(MTs)
    return out, np.concatenate(SHs), rep


MANIFOLD_PIN = "manifold3d==3.5.5"


def _manifold_module():
    """The manifold3d library, or None when it is not installed."""
    try:
        import manifold3d
        return manifold3d
    except Exception:       # noqa: BLE001 - missing or broken install
        return None


def _material_names(objs):
    """Material name for every number _face_materials(objs) gives out."""
    ids = {}
    for o in objs:
        for s in o.material_slots:
            ids.setdefault(s.material.name if s.material else None, len(ids))
    names = [""] * len(ids)
    for nm, k in ids.items():
        names[k] = nm or ""
    return names


BRIDGE_MM = 0.03              # plates reach this far into the part behind
BRIDGE_MAX_MM = 0.8           # ... but only across gaps up to this (print mm)
PLATE_SLOPE = 1.0             # plate depth changes at most this per unit length
THIN_SMOOTH_RINGS = 2        # thin moves spread this many rings out
THIN_SMOOTH_ITERS = 6        # ... and are averaged this many times
THIN_PUSH_MAX_MM = 0.2        # thin spots may move out this far (print mm)
THIN_SPLIT_MM = 2.0           # thin faces longer than this are split before the push
THIN_KEEP_FRAC = 0.0          # seen points needing more than this x THIN_PUSH_MAX_MM are not tapered
THIN_SLOPE_DEG = 10.0         # pushed surfaces tilt at most this much
TINY_PRINTABLE = False        # tiny parts may still grow to the minimum feature
TINY_FLOOR = 1.1             # ... times this
THIN_HIDDEN_MM = 0.5          # walls with a hidden side are thickened to this (print mm)
FLAT_JOIN_DEG = 1.0           # faces folded less than this can share a flat panel
FLAT_SPREAD_DEG = 3.0         # no face of a flat panel turns more than this
FLAT_MIN_MM2 = 4.0            # smaller flat panels are left alone (print mm^2)
FLAT_TOL_MM = 0.02            # flat panel matching tolerance (print mm)
FLAT_SLOPE_DEG = 25.0         # only panels this close to level (the slicer's layers
                              # show height steps there, not on walls)
MIN_FEATURE_MM = 0.4          # thinner parts are grown to this (print mm)
SLICER_MERGE_MM = 0.0005      # sliver edges shorter than this get merged
SLICER_PUSH_MM = 0.002        # coincident corners are moved this far apart


def _slicer_safe(V, T, mm_per_unit):
    """A slicer welds every STL corner that has the same float position in
    print mm. Where the fused solid has two separate corners at one spot
    (shells that touch along an edge or a point) that weld makes edges with
    four faces and collapsed triangles, which Bambu Studio reports as
    non-manifold. Move such corners apart by SLICER_PUSH_MM, first inward
    along their own surface, then (for the few that still meet) in a fixed
    pseudo-random direction. Returns (V, corners moved, still shared)."""
    V = np.asarray(V, dtype=np.float32).astype(np.float64)
    k = float(mm_per_unit)
    k32 = np.float32(k)

    def shared(V):          # the same float32 sums the STL export does
        P = V.astype(np.float32) * k32
        _u, inv, cnt = np.unique(P, axis=0, return_inverse=True,
                                 return_counts=True)
        return cnt[inv.ravel()] > 1

    sh = shared(V)
    moved = int(sh.sum())
    if not moved:
        return V, 0, 0
    fn = np.cross(V[T[:, 1]] - V[T[:, 0]], V[T[:, 2]] - V[T[:, 0]])
    vn = np.zeros_like(V)
    for c in range(3):
        np.add.at(vn, T[:, c], fn)
    ln = np.linalg.norm(vn, axis=1)
    ln[ln == 0.0] = 1.0
    vn /= ln[:, None]
    V[sh] -= vn[sh] * (SLICER_PUSH_MM / k)
    rng = np.random.default_rng(1)
    for _ in range(5):
        sh = shared(V)
        n = int(sh.sum())
        if not n:
            break
        d = rng.normal(size=(n, 3))
        d /= np.linalg.norm(d, axis=1)[:, None]
        V[sh] += d * (SLICER_PUSH_MM / k)
    return V, moved, int(shared(V).sum())


def _inner_parts(V, T):
    """The fused solid can hold sealed air pockets (gaps between game parts
    that the hidden core did not reach) and loose parts floating inside
    them. They are invisible from outside, but a slicer prints walls around
    them, and the pockets just under the skin show as outlines in the top
    layers. Returns (triangles to keep, report): everything except pockets
    (parts with negative volume) and parts that sit inside another part."""
    from mathutils.bvhtree import BVHTree
    V = np.asarray(V, dtype=np.float64)
    nv = len(V)
    lab = np.arange(nv)
    E = np.concatenate([T[:, [0, 1]], T[:, [1, 2]]])
    for _ in range(10000):
        m = np.minimum(lab[E[:, 0]], lab[E[:, 1]])
        new = lab.copy()
        np.minimum.at(new, E[:, 0], m)
        np.minimum.at(new, E[:, 1], m)
        new = new[new]
        if (new == lab).all():
            break
        lab = new
    _u, fc = np.unique(lab[T[:, 0]], return_inverse=True)
    vol = np.einsum("ij,ij->i", V[T[:, 0]],
                    np.cross(V[T[:, 1]], V[T[:, 2]])) / 6.0
    cv = np.bincount(fc, weights=vol)
    drop = cv <= max(float(cv.max()), 0.0) * 1e-12   # pockets and flat bits
    pos = np.flatnonzero(~drop)
    fi = np.flatnonzero(~drop[fc])
    tree = BVHTree.FromPolygons(V[T[fi]].reshape(-1, 3).tolist(),
                                np.arange(3 * len(fi)).reshape(-1, 3).tolist())
    eps = 1e-6
    first = np.full(len(cv), -1, dtype=np.int64)
    first[fc[::-1]] = np.arange(len(fc))[::-1]
    for c in pos[np.argsort(-cv[pos])][1:].tolist():
        f = int(first[c])
        a, b, d = V[T[f, 0]], V[T[f, 1]], V[T[f, 2]]
        n = np.cross(b - a, d - a)
        n /= max(float(np.linalg.norm(n)), 1e-30)
        start = (a + b + d) / 3.0 - n * eps
        hits = 0
        for _ in range(2000):       # count crossings straight up
            h = tree.ray_cast(start.tolist(), (0.0, 0.0, 1.0))
            if h[0] is None:
                break
            if fc[fi[h[2]]] != c:
                hits += 1
            start = np.array(h[0]) + np.array((0.0, 0.0, eps))
        if hits % 2 == 1:
            drop[c] = True
    n_void = int((cv <= max(float(cv.max()), 0.0) * 1e-12).sum())
    return ~drop[fc], {"pockets": n_void,
                       "inner_parts": int(drop.sum()) - n_void,
                       "parts_left": int((~drop).sum())}


def _join_loose(V, T, fid, join_core, voxel, mm_per_unit, mf,
                core_grow=0.0, min_reach=0.0):
    """Join parts that float free of the main body across thin gaps. With
    the core kept clear of every face, parts that sat a fraction of a
    millimetre apart in the game (a belly section under the hull) are no
    longer glued by it and would print as loose pieces. The joint is the
    part of the full core that is within reach of both the loose part and
    the body: it fills the gap between them and nothing in front of it.
    'join_core' is the sealed solid; 'core_grow' (negative) shrinks it back
    to the sealed surface, so the joint stays inside the closed hull.
    Returns (V, T, face ids, report)."""
    rep = {"loose": 0, "joined": 0}
    if join_core is None or len(T) == 0 or mm_per_unit <= 0.0:
        return V, T, fid, rep
    nv = len(V)
    lab = np.arange(nv)
    E = np.concatenate([T[:, [0, 1]], T[:, [1, 2]]])
    for _ in range(10000):
        m = np.minimum(lab[E[:, 0]], lab[E[:, 1]])
        new = lab.copy()
        np.minimum.at(new, E[:, 0], m)
        np.minimum.at(new, E[:, 1], m)
        new = new[new]
        if (new == lab).all():
            break
        lab = new
    _u, fc = np.unique(lab[T[:, 0]], return_inverse=True)
    Vd = V.astype(np.float64)
    vol = np.einsum("ij,ij->i", Vd[T[:, 0]],
                    np.cross(Vd[T[:, 1]], Vd[T[:, 2]])) / 6.0
    cv = np.bincount(fc, weights=vol)
    if len(cv) < 2:
        return V, T, fid, rep
    main = int(np.argmax(cv))
    min_vol = (JOIN_MIN_MM3 / mm_per_unit ** 3)
    loose = (cv > min_vol)
    loose[main] = False
    rep["loose"] = int(loose.sum())
    if not loose.any():
        return V, T, fid, rep
    # a part held only by the core (a door in its frame) is 'clear' away
    # from it, so both reaches must overlap across that by two voxels
    reach = max(voxel, JOIN_GAP_MM / mm_per_unit, min_reach)

    def sub_mesh(mask, name):
        tt = T[mask]
        used, inv = np.unique(tt.ravel(), return_inverse=True)
        return mesh_from_arrays(name, Vd[used], inv.astype(np.int64),
                                np.arange(0, 3 * len(tt), 3, dtype=np.int64))
    me_main = sub_mesh(fc == main, "spp_join_main")
    me_loose = sub_mesh(loose[fc], "spp_join_loose")
    obs = []
    try:
        for nm, m_ in (("spp_join_loose", me_loose),
                       ("spp_join_core", join_core)):
            o = bpy.data.objects.new(nm, m_)
            bpy.context.scene.collection.objects.link(o)
            obs.append(o)

        def build(ng, geo):
            def sdf(g_in):
                a = ng.nodes.new("GeometryNodeMeshToSDFGrid")
                ng.links.new(g_in, a.inputs["Mesh"])
                a.inputs["Voxel Size"].default_value = voxel
                a.inputs["Band Width"].default_value = \
                    int(np.ceil((reach + abs(core_grow)) / voxel)) + 3
                return a.outputs[0]

            def grow(g_in, dist):
                n = ng.nodes.new("GeometryNodeSDFGridOffset")
                ng.links.new(g_in, n.inputs["Grid"])
                n.inputs["Distance"].default_value = dist
                return n.outputs[0]

            def obj(o):
                oi = ng.nodes.new("GeometryNodeObjectInfo")
                oi.inputs["Object"].default_value = o
                return oi.outputs["Geometry"]
            i = ng.nodes.new("GeometryNodeSDFGridBoolean")
            i.operation = "INTERSECT"
            multi = [x for x in i.inputs if x.enabled][-1]
            ng.links.new(grow(sdf(geo), reach), multi)
            ng.links.new(grow(sdf(obj(obs[0])), reach), multi)
            cg = sdf(obj(obs[1]))
            ng.links.new(grow(cg, core_grow) if core_grow != 0.0 else cg,
                         multi)
            c = ng.nodes.new("GeometryNodeGridToMesh")
            ng.links.new(i.outputs[0], c.inputs["Grid"])
            c.inputs["Threshold"].default_value = 0.0
            c.inputs["Adaptivity"].default_value = 0.0
            return c.outputs[0]
        joint = eval_nodes(bpy.context, me_main, build)
    finally:
        for o in obs:
            bpy.data.objects.remove(o)
        bpy.data.meshes.remove(me_main)
        bpy.data.meshes.remove(me_loose)
    jV, jlv, _jls, jlt = mesh_arrays(joint)
    bpy.data.meshes.remove(joint)
    if len(jlt) == 0:
        return V, T, fid, rep
    # triangulate the joint (quads from the grid)
    starts = np.concatenate([[0], np.cumsum(jlt)[:-1]])
    tris = []
    for k in range(1, int(jlt.max()) - 1):
        sel = jlt > k + 1
        tris.append(np.stack([jlv[starts[sel]], jlv[starts[sel] + k],
                              jlv[starts[sel] + k + 1]], axis=1))
    jT = np.concatenate(tris).astype(np.uint32)
    try:
        body = mf.Manifold(mf.Mesh(
            vert_properties=np.array(V, dtype=np.float32),
            tri_verts=np.array(T, dtype=np.uint32),
            face_id=np.array(fid, dtype=np.uint32)))
        jm = mf.Manifold(mf.Mesh(
            vert_properties=np.array(jV, dtype=np.float32),
            tri_verts=np.array(jT, dtype=np.uint32),
            face_id=np.zeros(len(jT), dtype=np.uint32)))
        if not str(jm.status()).endswith("NoError") or jm.is_empty():
            rep["error"] = f"joint not solid ({jm.status()})"
            return V, T, fid, rep
        u = body + jm
        out = u.to_mesh()
    except Exception as ex:        # noqa: BLE001 - keep the parts as they are
        rep["error"] = str(ex)
        return V, T, fid, rep
    nV = np.array(out.vert_properties, dtype=np.float32)[:, :3]
    nT = np.array(out.tri_verts, dtype=np.int64)
    nid = np.array(out.face_id, dtype=np.int64)
    rep["parts_before"] = int(len(cv))
    rep["joint_tris"] = int(len(jT))
    return nV, nT, nid, rep


JOIN_GAP_MM = 0.6       # parts this close to the body (print mm) are joined
JOIN_MIN_MM3 = 0.05     # ... unless smaller than this


def _fuse_shells(me, shell, fmat, prog=None, mm_per_unit=0.0,
                 join_core=None, voxel=0.0, join_grow=0.0, join_reach=0.0):
    """Fuse the closed shells of 'me' ('shell' = shell number per face) into
    one solid with the manifold library. Every face that comes out keeps the
    material number ('fmat', -1 = none) of the face it was cut from. Hidden
    faces are gone. Returns (mesh or None, material per face, report)."""
    mf = _manifold_module()
    rep = {}
    if mf is None:
        rep["error"] = "the manifold library is not installed"
        return None, None, rep
    me.calc_loop_triangles()
    nt = len(me.loop_triangles)
    tv = np.empty(nt * 3, dtype=np.int32)
    me.loop_triangles.foreach_get("vertices", tv)
    tp = np.empty(nt, dtype=np.int32)
    me.loop_triangles.foreach_get("polygon_index", tp)
    V = np.empty(len(me.vertices) * 3, dtype=np.float32)
    me.vertices.foreach_get("co", V)
    V = V.reshape(-1, 3)
    T = tv.reshape(-1, 3).astype(np.int64)
    tsh = np.asarray(shell, dtype=np.int64)[tp]
    tid = np.asarray(fmat, dtype=np.int64)[tp] + 1      # 0 = no material
    order = np.argsort(tsh, kind="stable")
    groups = np.split(order, np.flatnonzero(np.diff(tsh[order])) + 1) \
        if nt else []
    parts, n_rej, t_rej = [], 0, 0
    for k, idx in enumerate(groups):
        if prog is not None and k % 250 == 0:
            prog.phase(0.10 * k / max(len(groups), 1),
                       f"part {k} of {len(groups)}")
        uv, inv = np.unique(T[idx].ravel(), return_inverse=True)
        try:
            m = mf.Manifold(mf.Mesh(
                vert_properties=np.array(V[uv], dtype=np.float32),
                tri_verts=np.array(inv.reshape(-1, 3), dtype=np.uint32),
                face_id=np.array(tid[idx], dtype=np.uint32)))
            ok = str(m.status()).endswith("NoError") and not m.is_empty()
        except Exception:   # noqa: BLE001 - count it as rejected
            ok = False
        if ok:
            parts.append(m)
        else:
            n_rej += 1
            t_rej += len(idx)
    rep.update(parts=len(parts), rejected=n_rej, rejected_tris=t_rej,
               tris_in=nt)
    if not parts:
        rep["error"] = "no part could be fused"
        return None, None, rep
    if prog is not None:
        prog.phase(0.10, f"joining {len(parts):,} parts into one solid")
    u = mf.Manifold.batch_boolean(parts, mf.OpType.Add)
    # the union is lazy: without this it ran inside simplify() under the
    # 'cleaning up' label (Guardian: 18 min at '0:03 left', 0.12.0-rc1)
    u.num_tri()
    # the clean-up after the join can take longer than the join itself
    # (Polaris rc2: 30 s join, 20+ min clean-up), so each part is shown
    if prog is not None:
        prog.phase(0.20, "merging sliver edges")
    if mm_per_unit > 0.0:       # merge sliver edges a slicer would collapse
        u = u.simplify(SLICER_MERGE_MM / mm_per_unit)
    out = u.to_mesh()
    oV = np.array(out.vert_properties, dtype=np.float32)[:, :3]
    oT = np.array(out.tri_verts, dtype=np.int64)
    oid = np.array(out.face_id, dtype=np.int64)
    if join_core is not None:
        if prog is not None:
            prog.phase(0.25, "joining loose pieces to the hull")
        oV, oT, oid, rep["join"] = _join_loose(oV, oT, oid, join_core, voxel,
                                               mm_per_unit, mf, join_grow,
                                               join_reach)
    if prog is not None:
        prog.phase(0.30, "removing parts sealed inside")
    keep, rep["inner"] = _inner_parts(oV, oT)
    rep["inner"]["tris_removed"] = int((~keep).sum())
    if not keep.all():
        oT, oid = oT[keep], oid[keep]
        used, inv = np.unique(oT.ravel(), return_inverse=True)
        oV, oT = oV[used], inv.reshape(-1, 3).astype(np.int64)
    if prog is not None:
        prog.phase(0.35, "moving touching corners apart for the slicer")
    if mm_per_unit > 0.0:
        oV, rep["corners_moved"], rep["corners_still_shared"] = \
            _slicer_safe(oV, oT, mm_per_unit)
    rep["tris_out"] = int(len(oT))
    res = mesh_from_arrays(me.name, oV, oT.ravel(),
                           np.arange(0, 3 * len(oT), 3, dtype=np.int64))
    return res, oid - 1, rep


def _tiny_parts(objs, mm_per_unit, min_feature_mm, mode):
    """Objects too small to print in every direction: their middle size is
    under the minimum feature. mode "CAP": returns their world boxes
    (expanded a little) and how far each side may grow (half the object's
    smallest size). mode "DROP": also lists the ones thinner than half the
    minimum feature, to be left out."""
    out = {"boxes": None, "drop": []}
    if mm_per_unit <= 0.0 or min_feature_mm <= 0.0 or not objs:
        return out, 0
    g_min = min_feature_mm / mm_per_unit
    rows, verts, polys, face_row = [], [], [], []
    for o in objs:
        if o.type != "MESH" or not len(o.data.vertices):
            continue
        bb = np.array([o.matrix_world @ Vector(c) for c in o.bound_box])
        mn, mx = bb.min(0), bb.max(0)
        # size along the object's own axes (a barrel lying diagonally)
        ext = np.sort(np.abs(np.array(o.dimensions)))
        if not np.all(np.isfinite(ext)) or ext[1] >= g_min:
            continue
        if mode == "DROP" and ext[0] < 0.5 * g_min:
            out["drop"].append(o)
            continue
        pad = 0.25 * g_min
        grow = 0.5 * ext[0]
        if TINY_PRINTABLE:
            # still grown to the minimum feature, but no further
            grow = max(grow, 0.5 * (TINY_FLOOR * g_min - ext[0]))
        rows.append(np.concatenate([mn - pad, mx + pad, [grow]]))
        mw = o.matrix_world
        base = len(verts)
        verts.extend(mw @ v.co for v in o.data.vertices)
        for poly in o.data.polygons:
            polys.append([base + i for i in poly.vertices])
            face_row.append(len(rows) - 1)
    if rows:
        out["boxes"] = np.array(rows)
        # only points on a tiny part's own surface are held back, not the
        # hull or panels its box happens to reach
        out["bvh"] = BVHTree.FromPolygons(verts, polys, all_triangles=False)
        out["face_row"] = np.array(face_row, dtype=np.int64)
        out["tol"] = 0.1 * g_min
    return out, len(out["drop"])


def _tiny_caps(P, boxes, cell, extra=None):
    """How far each point P may still grow: half the smallest size of a tiny
    part whose box holds it (np.inf elsewhere)."""
    cap = np.full(len(P), np.inf)
    if boxes is None or not len(boxes) or not len(P):
        return cap
    lo = np.floor(boxes[:, :3] / cell).astype(np.int64)
    hi = np.floor(boxes[:, 3:6] / cell).astype(np.int64)
    cells = {}
    for b in range(len(boxes)):
        for i in range(lo[b, 0], hi[b, 0] + 1):
            for j in range(lo[b, 1], hi[b, 1] + 1):
                for k in range(lo[b, 2], hi[b, 2] + 1):
                    cells.setdefault((i, j, k), []).append(b)
    key = np.floor(P / cell).astype(np.int64)
    base = key.min(0)
    span = key.max(0) - base + 1
    code = ((key[:, 0] - base[0]) * span[1] + (key[:, 1] - base[1])) * span[2] + (key[:, 2] - base[2])
    ckeys = np.array([((c[0] - base[0]) * span[1] + (c[1] - base[1])) * span[2] + (c[2] - base[2])
                      for c in cells], dtype=np.int64)
    cand = np.flatnonzero(np.isin(code, ckeys))
    bvh = extra.get("bvh") if extra else None
    for i in cand:
        if bvh is not None:
            hit = bvh.find_nearest(Vector(P[i]), extra["tol"])
            if hit[0] is None:
                continue
            cap[i] = min(cap[i], boxes[extra["face_row"][hit[2]], 6])
            continue
        for b in cells.get(tuple(key[i]), ()):
            if np.all(P[i] >= boxes[b, :3]) and np.all(P[i] <= boxes[b, 3:6]):
                cap[i] = min(cap[i], boxes[b, 6])
    return cap


def build_original(context, objs, name, voxel, wall, seal, thicken=True,
                   union=False, core_simplify=ORIG_CORE_SIMPLIFY, log=None,
                   drop_hidden=True, reduce_angle=0.0, core_depth=0.0,
                   open_depth=0.0, simplify_tol=0.0, fuse=False,
                   mm_per_unit=0.0, min_feature_mm=MIN_FEATURE_MM,
                   tiny_mode="CAP", seam_gap_mm=0.0):
    """Watertight model that keeps the objects' own geometry.
    All sizes in scene units. 'wall' is the minimum wall. simplify_tol > 0:
    simplify every shell as far as it stays within that of its shape."""
    boost_on = thicken and wall * 0.5 > voxel * 1.05
    # typical seconds per stage (Spirit A1, 1.3 million faces, resolution 1500)
    prog = Progress(context, "Step 7, original geometry", [
        ("splitting the ship into pieces", 4),
        ("building the hidden core", 68),
        ("measuring plate depth", 2),
        ("building plates", 2),
        ("thickening thin parts", 190 if boost_on else 1),
        ("union into one solid", 600 if union else 1),
        ("finishing", 3),
        ("finding hidden faces", 40 if (drop_hidden or simplify_tol > 0)
         and not union else 1),
        ("simplifying", 120 if simplify_tol > 0 and not union else 1),
        ("merging flat faces", 60 if reduce_angle > 0 and not fuse else 1),
        ("fusing into one solid", 15 if fuse and not union else 1)])
    # parts too small to print in every direction (a big ship printed small:
    # the Polaris' gun barrels came out 0.16 mm thick at 200 mm, and growing
    # them to the minimum feature made blobs 2-4 times their size)
    tiny_boxes, n_tiny_dropped = _tiny_parts(objs, mm_per_unit, min_feature_mm,
                                             tiny_mode)
    if n_tiny_dropped:
        drop = {id(o) for o in tiny_boxes.pop("drop")}
        objs = [o for o in objs if id(o) not in drop]
    else:
        tiny_boxes.pop("drop", None)
    try:
        me, info = _build_original(context, objs, name, voxel, wall, seal,
                                   thicken, union, core_simplify, log, prog,
                                   boost_on, drop_hidden, reduce_angle,
                                   core_depth, open_depth, simplify_tol, fuse,
                                   mm_per_unit, min_feature_mm,
                                   tiny_boxes, seam_gap_mm=seam_gap_mm)
        info["tiny_dropped"] = n_tiny_dropped
        return me, info
    finally:
        prog.end()


def _build_original(context, objs, name, voxel, wall, seal, thicken, union,
                    core_simplify, log, prog, boost_on, drop_hidden,
                    reduce_angle, core_depth, open_depth=0.0,
                    simplify_tol=0.0, fuse=False, mm_per_unit=0.0,
                    min_feature_mm=0.0, tiny_boxes=None, seam_gap_mm=0.0):
    info = {}
    prog.stage("splitting the ship into pieces",
               f"{sum(len(o.data.polygons) for o in objs):,} faces")

    # the core sits this far under the surface (never less than 1.5 voxels,
    # or its voxel steps would show through)
    inset = max(voxel * 1.5, core_depth)
    # the core also stays this far from every face: anything sealing filled
    # lies within seal + one voxel of a face (two voxels for the grid steps)
    clear = max(inset, seal + voxel * 2.0) if CORE_CLEAR else 0.0
    # how far plates reach inward: just far enough to overlap the core. Not
    # tied to the minimum wall: the core behind the plates provides that
    depth = max(inset, clear) + voxel * 2.5

    # -- 1. pieces: split non-manifold edges, find the islands ---------------
    joined = joined_mesh(objs, "spp_join")
    fmat = _face_materials(objs)
    V, lv, ls, lt = mesh_arrays(joined)
    bpy.data.meshes.remove(joined)
    lv = lv.astype(np.int64)
    ls = ls.astype(np.int64)
    info["seams_joined"] = 0
    if SEAM_WELD_MM > 0.0 and mm_per_unit > 0.0:
        V, lv, ls, lt, info["seams_joined"] = _weld_seams(
            V, lv, ls, lt, SEAM_WELD_MM / mm_per_unit)
    V, lv, info["cut_edges"], _n = _split_fans(V, lv, ls, lt)
    cutme = mesh_from_arrays("spp_cut", V, lv, ls)
    src = eval_nodes(context, cutme, lambda ng, geo: geo)
    bpy.data.meshes.remove(cutme)
    V, lv, ls, lt = mesh_arrays(src)
    V = V.astype(np.float64)
    lv = lv.astype(np.int64)
    ls = ls.astype(np.int64)
    nv, nf = len(V), len(ls)
    fisl = np.zeros(nf, dtype=np.int32)
    if nf:
        src.attributes["spp_isl"].data.foreach_get("value", fisl)
    fisl = fisl.astype(np.int64)
    if len(fmat) != nf:             # face order lost: no colour borders
        fmat = np.zeros(nf, dtype=np.int64)
    n_isl = int(fisl.max()) + 1 if nf else 0
    lisl = np.repeat(fisl, lt)
    N = np.empty(nv * 3, dtype=np.float32)
    src.vertices.foreach_get("normal", N)
    N = N.reshape(-1, 3).astype(np.float64)

    boundary, paired = _edge_state(lv, ls, lt, nv)
    isl_open = np.bincount(lisl, weights=boundary, minlength=n_isl) > 0
    isl_bad = np.bincount(lisl, weights=~(boundary | paired), minlength=n_isl) > 0
    fvol, farea = _face_volumes(V, lv, ls, lt)
    ivol = np.bincount(fisl, weights=fvol, minlength=n_isl)
    iarea = np.bincount(fisl, weights=farea, minlength=n_isl)
    present = np.bincount(fisl, minlength=n_isl) > 0
    closed = present & ~isl_open & ~isl_bad
    visl = np.zeros(nv, dtype=np.int64)     # island of every vertex
    visl[lv] = lisl
    # closed parts that are inside out
    flip = closed & (ivol < 0)
    info["flipped"] = int(flip.sum())
    if flip.any():
        _reverse_faces(lv, ls, lt, flip[fisl])
        N[flip[visl]] *= -1.0
        ivol = np.abs(ivol)
    # double-sided sheets: closed but with (almost) no volume
    flat = closed & (ivol < 0.02 * iarea * wall)

    prog.stage("building the hidden core", "pass 0 of 3")
    # -- 2. hidden core, and how far the plates may reach inward ------------
    core, solid, fat, n_cav = build_core(context, src, voxel, seal, inset,
                                         core_simplify, prog, open_depth,
                                         clear)
    # the sealed solid (every face grown by seal + one voxel, inside filled)
    # is kept for the fuse: it joins parts the cleared core no longer reaches
    core_full = solid.copy() if fuse and clear > 0.0 else None
    info["core_clear"] = clear
    info["open_depth"] = open_depth
    info["filled_cavities"] = n_cav
    info["core_faces"] = len(core.polygons)
    cV, clv, cls_, clt = mesh_arrays(core)
    info["core_volume"] = float(_face_volumes(
        cV, clv.astype(np.int64), cls_.astype(np.int64), clt)[0].sum())
    prog.stage("measuring plate depth", f"{nv:,} points")
    # a plate must not come out of the far side of a thin part: measure how
    # much solid there is behind every vertex ('fat' is one voxel oversize)
    t = _exit_distance(fat, V, N, depth / 0.6 + voxel * 2.0) - voxel
    bpy.data.meshes.remove(fat)
    # ... and the same against the ship's own faces, which is exact on parts
    # too small for the voxels (guns, pipes, greebles)
    t_self, t_face, t_look = _first_hit(src, V, N, depth * 2.5, faces=True)
    V_out = V
    prog.stage("building plates")
    # -- 3. plates: back faces and rims for the open sheets ------------------
    sheet = isl_open & ~isl_bad
    v_sheet = sheet[visl]
    # Large scale: stay inside the sealed solid, with a margin for its
    # one-voxel oversize. Small scale (parts the voxels cannot resolve, such
    # as guns, pipes and greebles): stay within the part's own far side.
    # There is deliberately no minimum depth: forcing one pushed the back
    # faces of small parts out through their far side as shards.
    d_min = wall * 0.02
    d_fat = np.clip(0.6 * (np.minimum(t, 1e9) - voxel * 0.5), 0.0, depth)
    d_own = np.where(np.isfinite(t_self), 0.45 * t_self, 0.0)
    d = np.maximum(d_fat, np.minimum(d_own, voxel * 2.0))
    # ... and never past the next surface behind it. The sealed solid has
    # narrow gaps closed (engine vanes, panel stacks), so on its own it would
    # let a back face run straight through the gap and the neighbouring parts
    d = np.minimum(d, np.where(np.isfinite(t_self), d_own, np.inf))
    d = np.maximum(d, d_min)
    # ... except where the next surface behind is another part facing back
    # at this one (a panel laid over the hull, a skin over an inner skin).
    # Stopping half way left an open slot under a skin thinner than one
    # print layer, and the slicer printed it as blotches and outlines. Run
    # the plate through the slot and a little into that part instead.
    f_hit = np.where(t_face >= 0, t_face, 0)
    # Only across thin gaps: a wider gap prints as a gap, and a plate run
    # across it hung down from the sheet's open edges like a curtain and
    # hid the parts underneath (400i canopy trim, v0.11.1)
    bridge_max = depth * 2.5
    if mm_per_unit > 0.0:
        bridge_max = min(bridge_max, BRIDGE_MAX_MM / mm_per_unit)
    bridge = (np.isfinite(t_self) & (t_face >= 0) & (t_look > 0.3)
              & (t_self <= bridge_max))
    bridge_in = (BRIDGE_MM / mm_per_unit if mm_per_unit > 0.0
                 else voxel * 0.1)
    d = np.where(bridge, np.maximum(d, t_self + bridge_in), d)
    info["bridged"] = int((bridge & sheet[visl]).sum())
    # A skin with nothing close behind it: a hull over a hollow interior or
    # a canopy. Nothing sealed is behind it, so the plate stayed as thin as
    # the game skin (0.02 mm on the MOLE's top hull, v0.11.1) and the slicer
    # dropped it. Give it the minimum wall inward, never more than 0.45 of
    # the way to the next face behind (its own far side included).
    w_in = np.minimum(wall, np.where(np.isfinite(t_self), 0.45 * t_self, np.inf))
    # Two panes of separate parts (the MOLE's canopy: outer and inner glass
    # 0.035 mm apart). Separate shells may cross, so the outer pane's plate
    # may run through the inner one, as long as the room behind that is
    # inside the ship (a ray on from there hits something) and not the
    # outside (it gets away), and stops short of the next thing behind.
    pane = (sheet[visl] & np.isfinite(t_self) & (t_face >= 0)
            & (t_look < -0.3) & (t_self < wall))
    pane[pane] = fisl[t_face[pane]] != visl[pane]
    pi = np.flatnonzero(pane)
    info["panes_through"] = 0
    if len(pi):
        t2 = _first_hit(src, V[pi] - N[pi] * t_self[pi, None], N[pi],
                        depth * 1e4)
        # ... and only from the outer pane: it sees more open sky outward
        # than inward (from the inner pane it is the other way round, and its
        # plate came out through the outer glass). A single ray straight out
        # was not enough: next to the MOLE's side pods it hit the pod, and
        # the outer hull panels there stayed 0.2 mm thick (v0.11.2b).
        _bm = bmesh.new()
        _bm.from_mesh(src)
        sky_tree = BVHTree.FromBMesh(_bm)
        _bm.free()
        s_out = _open_sky(sky_tree, V[pi], N[pi], 0.0)
        s_in = _open_sky(sky_tree, V[pi], -N[pi], t_self[pi] * 1.5 + wall * 0.1)
        inside = np.isfinite(t2) & (s_out > s_in)
        w2 = np.minimum(wall, t_self[pi] + 0.45 * np.where(inside, t2, 0.0))
        w_in[pi[inside]] = w2[inside]
        info["panes_through"] = int(inside.sum())
    thick = sheet[visl] & (w_in > d)
    # Outside skins only: more open sky outward than inward. A face that
    # looks into the ship (the inner canopy pane, a light's inner shell)
    # whose ray in missed everything at a fold or edge had its wall pushed
    # out through the glass in front of it (shards, MOLE v0.11.2). Judged
    # over a half sphere of rays, not one straight out, which hit the side
    # pods and left the MOLE's hull panels beside them unprintable.
    ti = np.flatnonzero(thick)
    if len(ti):
        if 'sky_tree' not in locals():
            _bm = bmesh.new()
            _bm.from_mesh(src)
            sky_tree = BVHTree.FromBMesh(_bm)
            _bm.free()
        s_out = _open_sky(sky_tree, V[ti], N[ti], 0.0)
        s_in = _open_sky(sky_tree, V[ti], -N[ti], wall * 1.5)
        # ... or shut in on both sides with nothing behind it within reach
        # (a skin inside a closed bay): no side can be seen from outside,
        # so the wall can go either way; inward keeps it off its neighbours.
        # These were left as thin as the game skin (MOLE v0.11.6)
        shut = (s_out < 0.05) & (s_in < 0.05) & ~np.isfinite(t_self[ti])
        thick[ti[~((s_out > s_in) | shut)]] = False
    d = np.where(thick, w_in, d)
    info["walls_added"] = int(thick.sum())
    # Thin closed parts: a panel modelled as a closed slab 0.16 mm thick over
    # a gap in the hull (the MOLE's side panels). Closed parts get no plate,
    # so it stayed 0.16 mm and the slicer dropped it. Move its back face
    # (the side that sees no sky) further back to the minimum wall, never
    # more than 0.45 of the way to the next thing behind it. The front face
    # does not move, and no faces are added.
    info["slabs_thickened"] = 0
    slab_done = np.zeros(n_isl, dtype=bool)
    # Only panels: thinner than half the wall (thicker parts print with
    # Arachne) and big enough to be a panel, not a greeble (thickening every
    # small thin part moved 0.75% of the MOLE's visible surface)
    thin_c = (closed & ~flat & (2.0 * ivol < 0.5 * iarea * wall)
              & (iarea >= 25.0 * wall * wall))
    if thin_c.any():
        fsel = np.flatnonzero(thin_c[fisl])
        p0 = V[lv[ls[fsel]]]
        fn_ = np.cross(V[lv[ls[fsel] + 1]] - p0, V[lv[ls[fsel] + 2]] - p0)
        fa_ = np.linalg.norm(fn_, axis=1)
        fn_ /= np.maximum(fa_, 1e-30)[:, None]
        cen = np.add.reduceat(V[lv], ls)[fsel] / lt[fsel, None]
        if 'sky_tree' not in locals():
            _bm = bmesh.new()
            _bm.from_mesh(src)
            sky_tree = BVHTree.FromBMesh(_bm)
            _bm.free()
        sky = _open_sky(sky_tree, cen + fn_ * 1e-4, fn_, 0.0, n_dir=12)
        fi_ = fisl[fsel]
        front = sky > 0.25
        F = np.zeros((n_isl, 3))
        np.add.at(F, fi_[front], fn_[front] * fa_[front, None])
        F /= np.maximum(np.linalg.norm(F, axis=1), 1e-30)[:, None]
        has_f = np.zeros(n_isl, dtype=bool)
        has_f[fi_[front]] = True
        dotF = np.einsum("ij,ij->i", fn_, F[fi_])
        back = has_f[fi_] & (sky < 0.1) & (dotF < -0.5)
        # ... and hidden: a ray straight out from it hits something
        bi = np.flatnonzero(back)
        if len(bi):
            t_bo = _first_hit(src, cen[bi], -fn_[bi], wall * 1e4)
            back[bi[~np.isfinite(t_bo)]] = False
        # back points: on a back face and on no face that faces forward
        fwd = np.zeros(nv, dtype=bool)
        onb = np.zeros(nv, dtype=bool)
        lvs = lv[np.flatnonzero(np.repeat(thin_c[fisl], lt))]
        if len(fsel):
            lpos = np.repeat(np.arange(len(fsel)), lt[fsel])
            onb[lvs[back[lpos]]] = True
            fwd[lvs[dotF[lpos] > 0.5]] = True
            bv = np.flatnonzero(onb & ~fwd)
            if len(bv):
                Fv = F[visl[bv]]
                # the slab's own thickness (twice its volume over its area)
                t_loc = (2.0 * ivol / np.maximum(iarea, 1e-30))[visl[bv]]
                t_b = _first_hit(src, V[bv], Fv, wall * 20.0)
                mv = np.maximum(wall - t_loc, 0.0)
                mv = np.minimum(mv, np.where(np.isfinite(t_b), 0.45 * t_b, mv))
                V_out = V.copy()
                V_out[bv] -= Fv * mv[:, None]
                slab_done[np.unique(visl[bv[mv > 0]])] = True
                info["slabs_thickened"] = int(len(np.unique(visl[bv[mv > 0]])))
    # Thin details: a part whose two sides face away from each other closer
    # than the slicer can print (a fin or trim modelled as one thin shell,
    # 0.02-0.2 mm on the MOLE). Thickening inward cannot help, as the other
    # side is right there; grow both sides outward by half the shortfall
    # instead. Each side measures it on its own, so together they reach the
    # minimum. Not slabs whose back face was already moved above.
    info["thin_grown"] = 0
    if min_feature_mm > 0.0 and mm_per_unit > 0.0:
        g_min = min_feature_mm / mm_per_unit
        # (sides that meet at an angle count too: a plate whose two sides
        # were 0.03 mm apart at 70 degrees was skipped, MOLE top)
        own = (np.isfinite(t_self) & (t_face >= 0) & (t_look < -0.3)
               & (t_self < g_min) & ~slab_done[visl])
        oi = np.flatnonzero(own)
        other = fisl[t_face[oi]] != visl[oi]
        # Two parts back to back count when the far one has open air behind
        # it (a roof or belly plate made of two sheets, MOLE underside);
        # with the ship behind it they are a panel stack and stay
        if other.any():
            ob_ = oi[other]
            t2o = _first_hit(src, V[ob_] - N[ob_] * (t_self[ob_, None] + 2e-4),
                             N[ob_], depth * 1e4)
            own[ob_[np.isfinite(t2o)]] = False
        # ... and only parts that are big next to their thickness (a fin, a
        # vane, a strip of trim). A small greeble grown on every side
        # swelled into the hull under it, and the fuse cut both
        g_mn = np.full((n_isl, 3), np.inf)
        g_mx = np.full((n_isl, 3), -np.inf)
        np.minimum.at(g_mn, visl, V)
        np.maximum.at(g_mx, visl, V)
        g_ext = np.where(np.isfinite(g_mx - g_mn), g_mx - g_mn, 0.0)
        g_big = np.sort(g_ext, axis=1)[:, 1] >= 10.0 * g_min
        own &= g_big[visl]
        gi = np.flatnonzero(own)
        # ... and not inside the hidden core: those parts are dropped as
        # hidden later, and growing them out of it kept them (+200,000
        # triangles on the MOLE)
        if len(gi) and len(core.polygons):
            gi = gi[~_inside_solid(core, V[gi])]
        if len(gi):
            if V_out is V:
                V_out = V.copy()
            # ... never more than 0.45 of the way to the next thing in
            # front: growing into a neighbour made the fuse cut both and
            # added triangles
            grow = 0.5 * (g_min - t_self[gi])
            _ga, _gb, _gk = _loop_edges(lv, ls, lt, nv)
            gi, grow = _smooth_moves(gi, grow, _ga, _gb, nv)
            t_fr = _first_hit(src, V[gi], -N[gi], g_min)
            grow = np.minimum(grow, np.where(np.isfinite(t_fr), 0.45 * t_fr, grow))
            V_out[gi] += N[gi] * grow[:, None]
            info["thin_grown"] = int((grow > 0).sum())
    # small sheets get shallow plates
    i_mn = np.full((n_isl, 3), np.inf)
    i_mx = np.full((n_isl, 3), -np.inf)
    np.minimum.at(i_mn, visl, V)
    np.maximum.at(i_mx, visl, V)
    i_size = np.linalg.norm(np.where(np.isfinite(i_mx - i_mn), i_mx - i_mn, 0.0), axis=1)
    d = np.minimum(d, np.maximum(0.25 * i_size[visl], d_min))
    # no sudden jumps between neighbouring points: a deep point next to a
    # shallow one made the back face a spike that came out through the
    # part's own front as a shard (400i canopy trim, v0.11.1)
    if PLATE_SLOPE > 0.0:
        ea, eb, _k = _loop_edges(lv, ls, lt, nv)
        elen = np.linalg.norm(V[ea] - V[eb], axis=1) * PLATE_SLOPE
        for _ in range(12):
            lim = np.full(nv, np.inf)
            np.minimum.at(lim, ea, d[eb] + elen)
            np.minimum.at(lim, eb, d[ea] + elen)
            dn = np.maximum(np.minimum(d, lim), d_min)
            if np.array_equal(dn, d):
                break
            d = dn
    info["plate_depth"] = float(np.median(d[v_sheet])) if v_sheet.any() else 0.0
    info["plate_depth_pct"] = [float(x) for x in np.percentile(d[v_sheet], [5, 25, 75, 95])] if v_sheet.any() else []
    inner_of = np.cumsum(v_sheet) - 1 + nv
    V_in = (V - N * d[:, None])[v_sheet]
    f_sheet = sheet[fisl]
    l_sheet = np.repeat(f_sheet, lt)
    # reversed copies of the sheet faces, on the inner vertices
    lt_b = lt[f_sheet]
    ls_b = np.concatenate([[0], np.cumsum(lt_b)[:-1]]).astype(np.int64) \
        if len(lt_b) else np.zeros(0, dtype=np.int64)
    lv_b = inner_of[lv[l_sheet]]
    k = np.arange(len(lv_b)) - np.repeat(ls_b, lt_b)
    lv_b = lv_b[np.repeat(ls_b + lt_b - 1, lt_b) - k]
    # rim quads along the boundary edges
    a, b, _key = _loop_edges(lv, ls, lt, nv)
    rim = boundary & l_sheet
    ra, rb = a[rim], b[rim]
    lv_r = np.stack([rb, ra, inner_of[ra], inner_of[rb]], axis=1).ravel()
    n_rim = int(rim.sum())

    A_V = np.concatenate([V_out, V_in])
    A_lv = np.concatenate([lv, lv_b, lv_r])
    A_lt = np.concatenate([lt, lt_b, np.full(n_rim, 4, dtype=lt.dtype)])
    A_ls = np.concatenate([[0], np.cumsum(A_lt)[:-1]]).astype(np.int64)
    A_fisl = np.concatenate([fisl, fisl[f_sheet], lisl[rim]])
    A_fmat = np.concatenate([fmat, fmat[f_sheet], np.repeat(fmat, lt)[rim]])

    # every shell must now be watertight; whatever is not goes to the fallback
    A_lisl = np.repeat(A_fisl, A_lt)
    bnd2, pair2 = _edge_state(A_lv, A_ls, A_lt, len(A_V))
    isl_bad |= np.bincount(A_lisl, weights=~pair2, minlength=n_isl) > 0
    # double-sided sheets have no volume to add; the booster covers them
    good_f = ~isl_bad[A_fisl] & ~flat[A_fisl]
    # shells completely inside the hidden core add nothing to the print
    info["hidden_shells"] = 0
    info["hidden_faces"] = 0
    if drop_hidden and not union and len(core.polygons):
        cand_v = np.zeros(len(A_V), dtype=bool)
        cand_v[A_lv[np.repeat(good_f, A_lt)]] = True
        vidx = np.flatnonzero(cand_v)
        inside = np.zeros(len(A_V), dtype=bool)
        inside[vidx] = _inside_solid(core, A_V[vidx])
        A_visl = np.zeros(len(A_V), dtype=np.int64)
        A_visl[A_lv] = A_lisl
        n_out = np.bincount(A_visl[vidx], weights=~inside[vidx], minlength=n_isl)
        n_all = np.bincount(A_visl[vidx], minlength=n_isl)
        hidden = (n_all > 0) & (n_out == 0)
        info["hidden_shells"] = int(hidden.sum())
        info["hidden_faces"] = int((hidden[A_fisl] & good_f).sum())
        good_f &= ~hidden[A_fisl]

    info["closed"] = int((closed & ~isl_bad).sum())
    info["plates"] = int((sheet & ~isl_bad).sum())
    info["remeshed"] = int(isl_bad.sum())
    info["flat"] = int((flat & ~isl_bad).sum())
    face_isl_bad = isl_bad[fisl]
    info["remeshed_face_pct"] = 100.0 * float(face_isl_bad.mean()) if nf else 0.0
    info["orig_faces"] = nf

    prog.stage("thickening thin parts",
               "one long pass, no finer progress" if boost_on else "off")
    # -- 4. booster for thin parts + fallback skin --------------------------------------
    operands = []
    info["booster_faces"] = 0
    if thicken and wall * 0.5 > voxel * 1.05:
        boost = build_booster(context, solid, voxel, seal, wall * 0.5)
        info["booster_faces"] = len(boost.polygons)
        if len(boost.polygons):
            operands.append(boost)
        else:
            bpy.data.meshes.remove(boost)
    bpy.data.meshes.remove(solid)
    n_voxel_ops = len(operands)
    info["core_faces"] = len(core.polygons)
    cV, clv, cls_, clt = mesh_arrays(core)
    info["core_volume"] = float(_face_volumes(
        cV, clv.astype(np.int64), cls_.astype(np.int64), clt)[0].sum())
    if face_isl_bad.any():
        bV, blv, bls, _blt = _take_faces(V, lv, ls, lt, face_isl_bad)
        bad_me = mesh_from_arrays("spp_bad", bV, blv, bls)
        operands.append(build_skin(context, bad_me, voxel, wall * 0.5))
        bpy.data.meshes.remove(bad_me)
        n_voxel_ops += 1
    bpy.data.meshes.remove(src)

    prog.stage("union into one solid", "packing" if union else "off")
    # -- 5. union ------------------------------------------------------------
    grp = _pack_islands(A_fisl[good_f], A_V, A_lv[np.repeat(good_f, A_lt)],
                        A_lt[good_f], n_isl, ORIG_GROUPS_MAX) if union else None
    result = None
    shell_ids = None
    info["union"] = "off"
    if union and grp is None:
        info["union"] = "skipped (too many overlapping parts)"
    if grp is not None:
        n_grp = int(grp.max()) + 1 if len(grp) else 0
        info["groups"] = n_grp
        fg = grp[A_fisl]
        for g in range(n_grp):
            gV, glv, gls, _glt = _take_faces(A_V, A_lv, A_ls, A_lt, good_f & (fg == g))
            operands.append(mesh_from_arrays(f"spp_group_{g}", gV, glv, gls))
        res = None
        try:
            # pairwise, small with small, then merge upward: every face is
            # handled about log2(n) times instead of n times, and the
            # memory needed stays far below one all-in-one union
            level = [(core, False)] + [(me, False) for me in operands]
            n_merge, k_merge = len(level) - 1, 0
            prog.sub(0, n_merge, "merge")
            while len(level) > 1:
                level.sort(key=lambda it: len(it[0].polygons))
                nxt = []
                for i in range(0, len(level) - 1, 2):
                    (m_a, own_a), (m_b, own_b) = level[i], level[i + 1]
                    nxt.append((_union(context, m_b, [m_a]), True))
                    k_merge += 1
                    prog.sub(k_merge, n_merge, "merge")
                    for m_x, own in ((m_a, own_a), (m_b, own_b)):
                        if own:
                            bpy.data.meshes.remove(m_x)
                if len(level) % 2:
                    nxt.append(level[-1])
                level = nxt
            res = level[0][0]
        except Exception as ex:             # noqa: BLE001 - report, then fall back
            info["union"] = f"failed ({ex})"
            res = None
        if res is not None:
            prog.stage("finishing", "cleaning the union")
            result, rep = _clean_union(context, res, name, wall ** 3)
            bpy.data.meshes.remove(res)
            info["union_report"] = rep
            if log is not None:
                log.append(rep)
            if rep["open_edges"] or rep["volume"] < info["core_volume"] * 0.999:
                bpy.data.meshes.remove(result)
                result = None
                info["union"] = (f"failed ({rep['open_edges']} open edges "
                                 f"after the union)")
            else:
                info["union"] = "ok"
    if prog.names[prog.i] != "finishing":
        prog.stage("finishing")
    if result is None:
        # overlapping closed shells, joined into one object
        cV, clv, cls_, clt = mesh_arrays(core)
        parts = [(cV.astype(np.float64), clv.astype(np.int64), clt)]
        for me in operands[:n_voxel_ops]:
            sV, slv, _sls, slt = mesh_arrays(me)
            parts.append((sV.astype(np.float64), slv.astype(np.int64), slt))
        gV, glv, _gls, glt = _take_faces(A_V, A_lv, A_ls, A_lt, good_f)
        parts.append((gV, glv, glt))
        Vs, LVs, LTs, base = [], [], [], 0
        shell_ids = []
        face_mat = []
        for k, (pV, plv, plt) in enumerate(parts):
            Vs.append(pV)
            LVs.append(plv + base)
            LTs.append(plt)
            base += len(pV)
            # voxel parts get shell numbers after the ship's own pieces
            last = k == len(parts) - 1
            shell_ids.append(A_fisl[good_f] if last
                             else np.full(len(plt), n_isl + k, dtype=np.int64))
            face_mat.append(A_fmat[good_f] if last
                            else np.full(len(plt), -1, dtype=np.int64))
        shell_ids = np.concatenate(shell_ids)
        face_mat = np.concatenate(face_mat)
        LT = np.concatenate(LTs)
        LS = np.concatenate([[0], np.cumsum(LT)[:-1]])
        if fuse:
            allV, info["nudged"] = np.concatenate(Vs), 0
        else:
            allV, info["nudged"] = _separate_coincident(np.concatenate(Vs),
                                                        ORIG_JITTER)
        result = mesh_from_arrays(name, allV, np.concatenate(LVs), LS)
    for me in operands:
        bpy.data.meshes.remove(me)
    bpy.data.meshes.remove(core)
    result.calc_loop_triangles()
    info["tris_built"] = len(result.loop_triangles)
    info["buried_shells"] = 0
    info["buried_faces"] = 0
    info["simplify"] = None
    if shell_ids is not None and (drop_hidden or simplify_tol > 0.0):
        prog.stage("finding hidden faces", f"{len(result.polygons):,} faces")
        hV, hlv, _hls, hlt = mesh_arrays(result)
        hV = hV.astype(np.float64)
        cen, nrm, size = _face_geometry(result, hV)
        buried = _buried_faces(_polys_tree(hV, hlv.astype(np.int64), hlt),
                               cen, nrm, size * BURY_EPS)
        info["buried_pct"] = 100.0 * float(buried.mean()) if len(buried) else 0.0
        if drop_hidden:
            # the hidden core (shell n_isl) is never dropped
            result, keep, info["buried_shells"], info["buried_faces"] = \
                _drop_buried_shells(result, shell_ids, buried, [n_isl],
                                    cen, nrm, size)
            if keep is not None:
                shell_ids, buried = shell_ids[keep], buried[keep]
                face_mat = face_mat[keep]
        if simplify_tol > 0.0:
            prog.stage("simplifying")
            result, shell_ids, info["simplify"] = _simplify_safely(
                context, result, shell_ids, face_mat, buried, simplify_tol,
                simplify_tol * (1.0 if fuse else SIMPLIFY_HIDDEN), prog)
            face_mat = info["simplify"].pop("face_mat", face_mat)
    info["faces_before_reduce"] = len(result.polygons)
    do_fuse = fuse and shell_ids is not None
    info["reduce_skipped"] = do_fuse and reduce_angle > 0.0
    if reduce_angle > 0.0 and not do_fuse:
        prog.stage("merging flat faces")
        if shell_ids is None:
            shell_ids = np.zeros(len(result.polygons), dtype=np.int64)
        result, info["reduce_put_back"] = _reduce_safely(
            context, result, shell_ids, reduce_angle)
    info["fuse"] = None
    if core_full is not None and not do_fuse:
        bpy.data.meshes.remove(core_full)
        core_full = None
    if do_fuse:
        prog.stage("fusing into one solid", f"{len(result.polygons):,} faces")
        fused, fmat_out, info["fuse"] = _fuse_shells(result, shell_ids,
                                                     face_mat, prog,
                                                     mm_per_unit, core_full,
                                                     voxel, -(seal + voxel),
                                                     clear * 0.5 + voxel)
        if core_full is not None:
            bpy.data.meshes.remove(core_full)
            core_full = None
        if fused is not None:
            bpy.data.meshes.remove(result)
            result = fused
            a = result.attributes.new("spp_mat", "INT", "FACE")
            a.data.foreach_set("value", np.ascontiguousarray(fmat_out,
                                                             dtype=np.int32))
    # Thin spots on the finished solid: wherever it is thinner than the
    # thinnest detail straight in from the surface, move the surface out
    # by half the shortfall, at most THIN_PUSH_MAX_MM, and never more than
    # 0.45 of the way to the next surface in front. Both sides of a thin
    # part do this, so together they reach the minimum. The walls inside
    # could not get there on folded parts and next to tight gaps (MOLE rear,
    # side panels, belly; v0.11.9). The outside moves only at these spots.
    info["thin_pushed"] = 0
    if min_feature_mm > 0.0 and mm_per_unit > 0.0 and len(result.vertices):
        # the longest part of this stage on big ships (Guardian rc2: 10+
        # min after the join); shown so the time left can follow it
        if do_fuse:
            prog.phase(0.40, "finding thin spots")
        g_min = min_feature_mm / mm_per_unit
        push_max = THIN_PUSH_MAX_MM / mm_per_unit
        info["thin_split"] = _split_thin_faces(result, g_min,
                                               THIN_SPLIT_MM / mm_per_unit)
        nvr = len(result.vertices)
        total = np.zeros(nvr)
        cand = np.arange(nvr)
        # how far each point may go: the game's own surface at most
        # THIN_PUSH_MAX_MM; backs the build added behind single-sided
        # panels the whole minimum, as nothing of the game's look moves
        ftol = FLAT_TOL_MM / mm_per_unit
        on_game = _game_side_points(result, V, lv, ls, lt, ftol)
        cap = np.where(on_game, push_max, g_min)
        g_hid = max(g_min, THIN_HIDDEN_MM / mm_per_unit)
        _pv0 = np.empty(nvr * 3)
        result.vertices.foreach_get("co", _pv0)
        tiny_cap = _tiny_caps(_pv0.reshape(-1, 3),
                              tiny_boxes.get("boxes") if tiny_boxes else None,
                              2.0 * g_min, tiny_boxes)
        info["tiny_points"] = int(np.isfinite(tiny_cap).sum())
        del _pv0
        seen_v = np.ones(nvr, dtype=bool)        # filled in the first round
        seen_f = np.ones(len(result.polygons), dtype=bool)
        # the game's level flat panels (roof plates, wing tops) stay where
        # they are: the push moved each point by its own amount, so a flat
        # roof came out gently wavy and the slicer cut its left and right
        # halves into different layers (400i roof, v0.11.11). The parts
        # behind them are still pushed.
        fpanel, fnu, fpn, _fpd, _fpa, _fpc, _fpl = _flat_panels(
            V, lv, ls, lt, ftol, FLAT_MIN_MM2 / mm_per_unit ** 2)
        info["flat_panels"] = len(fpn)
        lock = _level_panel_points(result, V, lv, ls, lt, fpanel, fnu, fpn,
                                   ftol)
        info["flat_points"] = int(lock.sum())
        cand = cand[~lock]
        # faces wholly on a locked panel: the point behind one pushes the
        # whole shortfall (up to THIN_PUSH_MAX_MM), not half of it
        _rv, rlv, rls, rlt = mesh_arrays(result)
        rlf = np.repeat(np.arange(len(rls)), rlt)
        lock_f = np.bincount(rlf, weights=~lock[rlv], minlength=len(rls)) == 0
        # a few rounds: on folded parts one round measured along the corner
        # direction left the faces still thin across (MOLE rear, v0.11.9)
        for _round in range(3):
            if do_fuse:
                # round 1 also works out which side of each wall shows
                # and takes ~80% of the time (Guardian rc2b: 13.5 / 1.6
                # / 1.7 min)
                prog.phase((0.45, 0.88, 0.94)[_round],
                           f"thickening thin spots, round {_round + 1} of 3")
            pv = np.empty(nvr * 3)
            result.vertices.foreach_get("co", pv)
            pv = pv.reshape(-1, 3)
            pn = np.empty(nvr * 3)
            result.vertices.foreach_get("normal", pn)
            pn = pn.reshape(-1, 3)
            ci = cand[np.linalg.norm(pn[cand], axis=1) > 0.5]
            t_in, f_in, _d = _first_hit(result, pv[ci], pn[ci], g_hid,
                                        faces=True)
            if _round == 0:
                # which side of a thin wall can be seen from outside: a
                # side inside the ship (the hull's inner face behind the
                # MOLE's rear grille) takes the whole shortfall and the
                # wall is made thicker there, as nothing of the look moves.
                # 0.4 mm walls with a hollow behind were still dropped by
                # the slicer (MOLE rear, v0.11.13)
                _bm = bmesh.new()
                _bm.from_mesh(result)
                v_tree = BVHTree.FromBMesh(_bm)
                _bm.free()
                pre = ci[t_in < g_hid]
                seen_v[pre] = _open_sky(v_tree, pv[pre] + pn[pre] * 2e-4,
                                        pn[pre], 0.0, n_dir=8) > 0.02
                fq = np.unique(f_in[(t_in < g_hid) & (f_in >= 0)])
                if len(fq):
                    _np = len(result.polygons)
                    fc = np.empty(_np * 3)
                    result.polygons.foreach_get("center", fc)
                    fc = fc.reshape(-1, 3)[fq]
                    fnr = np.empty(_np * 3)
                    result.polygons.foreach_get("normal", fnr)
                    fnr = fnr.reshape(-1, 3)[fq]
                    seen_f[fq] = _open_sky(v_tree, fc + fnr * 2e-4, fnr, 0.0,
                                           n_dir=8) > 0.02
                del v_tree
            hid_me = ~seen_v[ci]
            hid_far = (f_in >= 0) & ~seen_f[np.maximum(f_in, 0)]
            tgt = np.where(hid_me | hid_far, g_hid, g_min)
            th = t_in < tgt
            thin, t_in, f_in, tgt = ci[th], t_in[th], f_in[th], tgt[th]
            hid_me, hid_far = hid_me[th], hid_far[th]
            capx = np.where(hid_me, g_hid, cap[thin])
            left = capx - total[thin]
            keep = left > push_max * 0.05
            thin, t_in, left, f_in, tgt = thin[keep], t_in[keep], left[keep], f_in[keep], tgt[keep]
            hid_me, hid_far = hid_me[keep], hid_far[keep]
            if not len(thin):
                break
            share = np.where((f_in >= 0) & lock_f[np.maximum(f_in, 0)], 1.0, 0.5)
            # the hidden side takes the whole shortfall to THIN_HIDDEN_MM;
            # a seen side moves as before (half the shortfall to g_min):
            # keeping it still when its partner looked hidden left walls
            # in recesses thin (400i, v0.11.14a)
            share = np.where(hid_me, 1.0, share)
            tgt = np.where(hid_me, tgt, g_min)
            mv = np.minimum(np.maximum(share * (tgt - t_in), 0.0), left)
            if _round == 0:
                evs = np.empty(len(result.edges) * 2, np.int64)
                result.edges.foreach_get("vertices", evs)
                eu, ev = evs[0::2], evs[1::2]
            need = np.zeros(nvr)
            need[thin] = mv
            mi, mv = _smooth_moves(thin, mv, eu, ev, nvr)
            # taper every move out over the faces around it so no face tilts
            # more than THIN_SLOPE_DEG: the split faces are only ~0.15 mm
            # across, and neighbours moving 0.1 mm apart tilted them 30-40
            # degrees (Titan engine housings, v0.11.15)
            mi, mv = _slope_lift(mi, mv, eu, ev, pv,
                                 np.tan(np.radians(THIN_SLOPE_DEG)))
            mv[lock[mi]] = 0.0
            if _round == 0:
                # hidden sides first: the seen side of a wall moves only if
                # it is still thin once the side inside the ship has been
                # thickened. Both moving at once bent the Titan's engine
                # housings, nozzles and gun fairings (v0.11.14)
                mv[seen_v[mi]] = 0.0
            capm = np.where(seen_v[mi], cap[mi], g_hid)
            # parts too small to print grow at most their own size
            capm = np.minimum(capm, tiny_cap[mi])
            mv = np.minimum(mv, np.maximum(capm - total[mi], 0.0))
            t_fr = _first_hit(result, pv[mi], -pn[mi], capm.max() / 0.45)
            mv0 = mv.copy()
            mv = np.minimum(mv, np.where(np.isfinite(t_fr), 0.45 * t_fr, mv))
            # where a cap or the gap in front cut a move, taper the cut out
            # over the moving points around it the same way, so a capped
            # point does not leave a pit among its neighbours
            part = ~lock[mi]
            if _round == 0:
                part &= ~seen_v[mi]
            info["push_cut_%d" % _round] = int((mv < mv0 - push_max * 0.1).sum())
            mv_full = mv
            mv = _slope_lower(mi, mv, part, eu, ev, pv,
                              np.tan(np.radians(THIN_SLOPE_DEG)))
            # only the look matters for the taper: points inside the ship
            # keep their whole move (tapering them too left the MOLE and
            # A1 printing worse, v0.11.16b)
            mv = np.where(seen_v[mi], mv, mv_full)
            # a really thin wall keeps its own move even where the taper
            # would cut it: tapered, the 400i's side intake rim stayed too
            # thin to print (v0.11.16c)
            deep = need[mi] > push_max * THIN_KEEP_FRAC
            mv = np.where(deep, np.maximum(mv, np.minimum(need[mi], mv_full)), mv)
            # ease the points around a kept move up to it, so the kept
            # move does not leave a step: steps there froze Bambu Studio
            # slicing the MOLE (v0.11.16)
            mv = _slope_lift_capped(mi, mv, np.where(seen_v[mi] & part, mv_full, mv),
                                    eu, ev, pv, np.tan(np.radians(THIN_SLOPE_DEG)))
            pv[mi] += pn[mi] * mv[:, None]
            total[mi] += mv
            result.vertices.foreach_set("co", pv.ravel())
            result.update()
            cand = thin
        info["thin_pushed"] = int((total > 0).sum())
    if mm_per_unit > 0.0 and len(result.vertices):
        info["floating"] = _fix_floating(result, mm_per_unit)
    if seam_gap_mm > 0.0 and mm_per_unit > 0.0 and len(result.vertices):
        t_s = time.time()
        fill = joint_fill_mesh(context, result, seam_gap_mm / mm_per_unit)
        info["seam_pieces"] = 1 if len(fill.polygons) else 0
        info["seam_faces"] = append_mesh(result, fill) if len(fill.polygons) else 0
        if info["seam_faces"]:
            # mark the fill shell, so the step 9 wall check can leave it out
            fa = result.attributes.get(FILL_ATTR) or \
                result.attributes.new(FILL_ATTR, "BOOLEAN", "FACE")
            fv = np.zeros(len(result.polygons), dtype=bool)
            fv[len(result.polygons) - info["seam_faces"]:] = True
            fa.data.foreach_set("value", fv)
        bpy.data.meshes.remove(fill)
        info["seam_s"] = round(time.time() - t_s, 1)
    result.name = name
    fV, flv, fls, flt = mesh_arrays(result)
    _fb, fpaired = _edge_state(flv.astype(np.int64), fls.astype(np.int64),
                               flt, len(fV))
    info["bad_edges"] = int((~fpaired).sum())
    result.calc_loop_triangles()
    info["tris_final"] = len(result.loop_triangles)
    try:                    # looks only: smooth shading with sharp edges kept
        result.polygons.foreach_set(
            "use_smooth", np.ones(len(result.polygons), dtype=bool))
        result.set_sharp_from_angle(angle=0.6)
        if mm_per_unit > 0.0:
            _unsharp_slivers(result, SLIVER_MM / mm_per_unit)
    except Exception:       # noqa: BLE001
        pass
    return result, info


SEAM_VOXELS = 8        # voxels across the widest seam: coarser ones see narrow slits as solid already


def seam_fill_mesh(context, me, gap, voxel=0.0):
    """Pieces that fill every seam or slit narrower than 'gap' (scene units)
    flush with the surface around it, as closed shells that reach a little
    into the model, so the slicer merges them. A seam narrower than one
    printed line cannot be printed: the slicer squeezes a wall in on each
    side and leaves a ragged, broken groove (Titan rear door and panel
    lines, v0.11.21). The model is closed by 'gap / 2' (grown, then shrunk
    back), the closed shape is lowered one voxel under the surface, and
    what it holds outside the model is the fill. Returns (mesh or None,
    number of pieces)."""
    voxel = voxel or gap / SEAM_VOXELS
    r = gap * 0.5
    e = voxel           # the fill's top stays this far under the surface
    d = voxel           # ... and reaches this far into the model
    band = int(np.ceil((r + e + d) / voxel)) + 3

    def build(ng, geo):
        a = ng.nodes.new("GeometryNodeMeshToSDFGrid")
        ng.links.new(geo, a.inputs["Mesh"])
        a.inputs["Voxel Size"].default_value = voxel
        a.inputs["Band Width"].default_value = band
        grow = ng.nodes.new("GeometryNodeSDFGridOffset")
        ng.links.new(a.outputs[0], grow.inputs["Grid"])
        grow.inputs["Distance"].default_value = r
        back = ng.nodes.new("GeometryNodeSDFGridOffset")
        ng.links.new(grow.outputs[0], back.inputs["Grid"])
        back.inputs["Distance"].default_value = -(r + e)
        inner = ng.nodes.new("GeometryNodeSDFGridOffset")
        ng.links.new(a.outputs[0], inner.inputs["Grid"])
        inner.inputs["Distance"].default_value = -d
        diff = ng.nodes.new("GeometryNodeSDFGridBoolean")
        diff.operation = "DIFFERENCE"
        ng.links.new(back.outputs[0], diff.inputs["Grid 1"])
        ng.links.new(inner.outputs[0], diff.inputs["Grid 2"])
        c = ng.nodes.new("GeometryNodeGridToMesh")
        ng.links.new(diff.outputs[0], c.inputs["Grid"])
        c.inputs["Threshold"].default_value = 0.0
        c.inputs["Adaptivity"].default_value = 0.0
        return c.outputs[0]

    fill = eval_nodes(context, me, build)
    if not len(fill.polygons):
        bpy.data.meshes.remove(fill)
        return None, 0
    # pieces smaller than a voxel are noise along the surface
    _V, _lv, _ls, _lt, isl, vols = island_volumes(fill)
    keep_isl = np.flatnonzero(vols > voxel ** 3 * 2.0)
    keep = np.isin(isl, keep_isl)
    if not keep.all():
        bm = bmesh.new()
        bm.from_mesh(fill)
        bm.faces.ensure_lookup_table()
        bmesh.ops.delete(bm, geom=[f for f, k in zip(bm.faces, keep) if not k],
                         context="FACES")
        bm.to_mesh(fill)
        bm.free()
    return (fill if len(fill.polygons) else None), int(len(keep_isl))


JOINT_VOXELS = 6       # voxels across the widest gap the joint fill closes


def joint_fill_mesh(context, me, gap, voxel=0.0, adaptivity=0.3):
    """A closed copy of the model in which every gap, notch and pocket
    narrower than 'gap' (scene units) is filled: the model grown by gap/2
    and shrunk back, then lowered a little under the surface. Added to the
    model as an extra shell, the slicer merges the two, so the fill shows
    only where the model had a narrow gap: where two parts meet (Titan tail
    fins on the hull: a notch with hollow pockets behind it, v0.11.21),
    door edges and panel lines narrower than 'gap'. Everywhere else the
    copy sits just under the model's own surface. Returns the mesh."""
    voxel = voxel or gap / JOINT_VOXELS
    r = gap * 0.5
    e = voxel * 0.5
    band = int(np.ceil((r + e) / voxel)) + 4

    def build(ng, geo):
        a = ng.nodes.new("GeometryNodeMeshToSDFGrid")
        ng.links.new(geo, a.inputs["Mesh"])
        a.inputs["Voxel Size"].default_value = voxel
        a.inputs["Band Width"].default_value = band
        grow = ng.nodes.new("GeometryNodeSDFGridOffset")
        ng.links.new(a.outputs[0], grow.inputs["Grid"])
        grow.inputs["Distance"].default_value = r
        back = ng.nodes.new("GeometryNodeSDFGridOffset")
        ng.links.new(grow.outputs[0], back.inputs["Grid"])
        back.inputs["Distance"].default_value = -(r + e)
        c = ng.nodes.new("GeometryNodeGridToMesh")
        ng.links.new(back.outputs[0], c.inputs["Grid"])
        c.inputs["Threshold"].default_value = 0.0
        c.inputs["Adaptivity"].default_value = adaptivity
        return c.outputs[0]

    return eval_nodes(context, me, build)


def append_mesh(dst, src, mat_value=-1):
    """Add the faces of 'src' to 'dst' as separate shells; the face
    attribute spp_mat of the new faces is set to 'mat_value' (= add-on
    made, coloured like its neighbours in step 10)."""
    bm = bmesh.new()
    bm.from_mesh(dst)
    n0 = len(bm.faces)
    bm.from_mesh(src)
    bm.to_mesh(dst)
    bm.free()
    a = dst.attributes.get("spp_mat")
    if a is not None and a.domain == "FACE":
        vals = np.empty(len(dst.polygons), dtype=np.int32)
        a.data.foreach_get("value", vals)
        vals[n0:] = mat_value
        a.data.foreach_set("value", vals)
    dst.update()
    return len(dst.polygons) - n0


SLIVER_MM = 0.01      # triangles thinner than this never mark sharp edges
FLOAT_TOUCH_MM = 0.01  # pieces closer than this to the ship count as attached
FLOAT_SNAP_MM = 0.3    # game pieces up to this far off the ship are moved onto it
FLOAT_OVERLAP_MM = 0.05  # ...and sunk this far into it, so the slicer merges them
FLOAT_DROP_MAX_MM = 2.0  # visible game pieces further off are dropped up to this size
FLOAT_SPECK_MM = 1.0    # loose pieces smaller than this are dropped, not moved (they
                        # print as a blob, and a moved speck still reads as loose)


def _vertex_islands(nv, ev):
    """Connected pieces by vertex: label per vertex (0..n-1)."""
    lab = np.arange(nv)
    while True:
        m = np.minimum(lab[ev[:, 0]], lab[ev[:, 1]])
        old = lab.copy()
        np.minimum.at(lab, ev[:, 0], m)
        np.minimum.at(lab, ev[:, 1], m)
        lab = lab[lab]
        lab = lab[lab]
        if np.array_equal(lab, old):
            break
    _u, lab = np.unique(lab, return_inverse=True)
    return lab.ravel()


def _fix_floating(me, mm_per_unit):
    """No loose pieces in the print (Chris, 27 Nov 2026). Every piece not
    joined to the main body is: dropped when it is only hidden fill (the
    voxel core, spp_mat -1, left in chunks by the open-gap clearing); dropped
    when it cannot be seen from outside (inside the model, e.g. the Cutlass
    tractor beam); moved onto the ship when it is a game part at most
    FLOAT_SNAP_MM away; otherwise dropped. Returns a summary."""
    import bmesh
    nv = len(me.vertices)
    ev = np.empty(len(me.edges) * 2, np.int64)
    me.edges.foreach_get("vertices", ev)
    ev = ev.reshape(-1, 2)
    lab = _vertex_islands(nv, ev)
    cnt = np.bincount(lab)
    out = {"pieces": int(len(cnt)), "fill": 0, "inside": 0, "moved": 0,
           "dropped": 0, "specks": 0, "dropped_list": []}
    if len(cnt) < 2:
        return out
    main = int(cnt.argmax())
    V = np.empty(nv * 3)
    me.vertices.foreach_get("co", V)
    V = V.reshape(-1, 3)
    nf = len(me.polygons)
    ls = np.empty(nf, np.int64)
    me.polygons.foreach_get("loop_start", ls)
    lv = np.empty(len(me.loops), np.int64)
    me.loops.foreach_get("vertex_index", lv)
    flab = lab[lv[ls]]
    fmat = np.full(nf, -1, np.int64)
    if me.attributes.get("spp_mat") is not None:
        me.attributes["spp_mat"].data.foreach_get("value", fmat)
    fc = np.empty(nf * 3)
    me.polygons.foreach_get("center", fc)
    fc = fc.reshape(-1, 3)
    fn = np.empty(nf * 3)
    me.polygons.foreach_get("normal", fn)
    fn = fn.reshape(-1, 3)
    me.calc_loop_triangles()
    tv = np.empty(len(me.loop_triangles) * 3, np.int64)
    me.loop_triangles.foreach_get("vertices", tv)
    tv = tv.reshape(-1, 3)
    on_main = lab[tv[:, 0]] == main
    t_main = BVHTree.FromPolygons(V.tolist(), tv[on_main].tolist(), all_triangles=True)
    t_all = BVHTree.FromPolygons(V.tolist(), tv.tolist(), all_triangles=True)
    touch = FLOAT_TOUCH_MM / mm_per_unit
    snap = FLOAT_SNAP_MM / mm_per_unit
    sink = FLOAT_OVERLAP_MM / mm_per_unit
    order = np.argsort(lab, kind="stable")
    starts = np.concatenate([[0], np.cumsum(cnt)])
    fsort = np.argsort(flab, kind="stable")
    fcnt = np.bincount(flab, minlength=len(cnt))
    fstart = np.concatenate([[0], np.cumsum(fcnt)])
    drop_v = np.zeros(nv, bool)
    for i in range(len(cnt)):
        if i == main:
            continue
        vi = order[starts[i]:starts[i + 1]]
        fi = fsort[fstart[i]:fstart[i + 1]]
        P = V[vi]
        # nearest point of the main body (sampled vertices of the piece)
        best = (np.inf, None, None)
        for q in P[:: max(1, len(P) // 200)]:
            h = t_main.find_nearest(Vector(q))
            if h[0] is not None and h[3] < best[0]:
                best = (h[3], Vector(q), h[0])
        gap = best[0]
        if gap <= touch:
            continue                      # touching (corners moved 2 microns apart)
        size = float(np.ptp(P, axis=0).max()) * mm_per_unit
        if len(fi) and np.all(fmat[fi] < 0):
            drop_v[vi] = True
            out["fill"] += 1
            continue
        if size < FLOAT_SPECK_MM:
            drop_v[vi] = True
            out["specks"] += 1
            out["dropped_list"].append({"why": "speck", "size_mm": round(size, 2),
                                        "gap_mm": round(gap * mm_per_unit, 3),
                                        "at": [round(float(x), 3) for x in P.mean(0)]})
            continue
        pick = fi[:: max(1, len(fi) // 40)]
        sky = _open_sky(t_all, fc[pick] + fn[pick] * 2e-4, fn[pick], 0.0, n_dir=8)
        if not len(pick) or sky.max() <= 0.02:
            drop_v[vi] = True
            out["inside"] += 1
            out["dropped_list"].append({"why": "inside", "size_mm": round(size, 2),
                                        "gap_mm": round(gap * mm_per_unit, 3),
                                        "at": [round(float(x), 3) for x in P.mean(0)]})
            continue
        if gap <= snap and best[1] is not None:
            d = best[2] - best[1]
            L = d.length
            if L > 0:
                V[vi] += np.array(d / L) * (L + sink)
                out["moved"] += 1
                continue
        if size > FLOAT_DROP_MAX_MM:
            # a big visible game part: never silently dropped, reported
            out.setdefault("kept_far", []).append(
                {"size_mm": round(size, 2), "gap_mm": round(gap * mm_per_unit, 3),
                 "at": [round(float(x), 3) for x in P.mean(0)]})
            continue
        drop_v[vi] = True
        out["dropped"] += 1
        out["dropped_list"].append({"why": "too far", "size_mm": round(size, 2),
                                    "gap_mm": round(gap * mm_per_unit, 3),
                                    "at": [round(float(x), 3) for x in P.mean(0)]})
    if out["moved"]:
        me.vertices.foreach_set("co", V.ravel())
        me.update()
    if drop_v.any():
        bm = bmesh.new()
        bm.from_mesh(me)
        bm.verts.ensure_lookup_table()
        bmesh.ops.delete(bm, geom=[bm.verts[j] for j in np.flatnonzero(drop_v)],
                         context="VERTS")
        bm.to_mesh(me)
        bm.free()
        me.update()
    return out


def _unsharp_slivers(me, h_min):
    """The fuse cuts faces along every line where two parts met, leaving
    needle-thin triangles (well under 0.01 mm across) along those lines.
    Their normals point any which way, so 'sharp from angle' marked the
    lines as sharp edges, which drew panel outlines on flat areas in the
    viewport (looks only: they are far too thin to print). Clear the sharp
    mark on every edge of such a triangle."""
    att = me.attributes.get("sharp_edge")
    if att is None or not len(me.polygons):
        return
    V, lv, _ls, lt = mesh_arrays(me)
    V = V.astype(np.float64)
    lv = lv.astype(np.int64)
    tri = lt == 3
    if not tri.any():
        return
    first = np.concatenate([[0], np.cumsum(lt)[:-1]])[tri]
    a, b, c = V[lv[first]], V[lv[first + 1]], V[lv[first + 2]]
    ar = np.linalg.norm(np.cross(b - a, c - a), axis=1)
    ln = np.maximum.reduce([np.linalg.norm(b - a, axis=1),
                            np.linalg.norm(c - b, axis=1),
                            np.linalg.norm(a - c, axis=1)])
    thin = np.zeros(len(lt), dtype=bool)
    thin[np.flatnonzero(tri)] = ar / np.maximum(ln, 1e-30) < h_min
    le = np.empty(len(me.loops), dtype=np.int32)
    me.loops.foreach_get("edge_index", le)
    edges = np.unique(le[np.repeat(thin, lt)])
    sh = np.empty(len(me.edges), dtype=bool)
    att.data.foreach_get("value", sh)
    sh[edges] = False
    att.data.foreach_set("value", sh)


def step_manifold_original(context, work, objs):
    p = context.scene.spp
    mn, mx = world_bounds(objs)
    length = float((mx - mn).max())
    voxel = length / p.manifold_res
    seal = p.manifold_seal_mm / 1000.0 * 0.5
    num = print_numbers(p, objs)
    wall = max(num["wall_mm"] / num["mm_per_unit"], voxel * 2.0)
    thicken = p.manifold_wall_mode != "NONE"
    mc = cat_collection(work, "MANIFOLD")
    clear_collection(mc)
    t0 = time.time()
    open_depth = 0.0
    if p.orig_open_gaps:
        open_depth = (p.orig_open_depth_mm / 1000.0
                      if p.orig_open_depth_mm > 0.0 else seal * 6.0)
    simplify_mm = 0.0
    if p.orig_simplify:
        simplify_mm = (p.orig_simplify_mm if p.orig_simplify_mm > 0.0
                       else num["detail_mm"] * 0.5)
    name = "Whole ship - original geometry"
    me, info = build_original(context, objs, name, voxel, wall, seal,
                              thicken=thicken, union=p.orig_union,
                              drop_hidden=p.orig_drop_hidden,
                              core_depth=p.orig_core_depth_mm / 1000.0,
                              open_depth=open_depth,
                              reduce_angle=np.radians(p.orig_reduce_deg)
                              if p.orig_reduce else 0.0,
                              simplify_tol=simplify_mm / num["mm_per_unit"],
                              fuse=p.orig_fuse and not p.orig_union,
                              mm_per_unit=num["mm_per_unit"],
                              min_feature_mm=p.orig_min_feature_mm,
                              tiny_mode=p.orig_tiny_parts,
                              seam_gap_mm=p.orig_fill_seams_mm)
    ob = bpy.data.objects.new(name, me)
    ob["spp_manifold"] = True
    ob["spp_original"] = True
    fz = info.get("fuse")
    fused = bool(fz) and "tris_out" in fz
    ob["spp_unioned"] = info["union"] == "ok" or fused
    if fused:
        # step 10 reads each face's game material from 'spp_mat'
        ob["spp_mat_names"] = _material_names(objs)
    mc.objects.link(ob)
    show_only(context, work, "MANIFOLD")
    msg = (f"Manifold (original geometry): {info['tris_final']:,} triangles "
           f"({info['tris_built']:,} before hidden parts, simplifying and "
           f"flat merging), {info['bad_edges']} edges not shared by exactly "
           f"two faces, {len(me.polygons):,} faces "
           f"(the ship had {info['orig_faces']:,}), "
           f"{info['closed']:,} closed parts kept as they are, "
           f"{info['plates']:,} open skins given a back face "
           f"(typically {info['plate_depth'] * 1000:.0f} mm deep at ship "
           f"scale), "
           f"{info['remeshed']:,} parts remeshed on their own "
           f"({info['remeshed_face_pct']:.1f}% of the faces)")
    if info.get("tiny_dropped"):
        msg += (f", {info['tiny_dropped']:,} parts too small to print left "
                "out")
    elif info.get("tiny_points"):
        msg += (", parts too small to print kept at their own size")
    fl = info.get("floating")
    if fl and (fl["fill"] or fl["inside"] or fl["moved"] or fl["dropped"]
               or fl.get("specks") or fl.get("kept_far")):
        msg += (f", loose pieces: {fl['fill']:,} fill chunks and "
                f"{fl['inside']:,} pieces inside the model removed, "
                f"{fl['moved']:,} moved onto the hull, {fl['dropped']:,} small "
                f"far pieces and {fl.get('specks', 0):,} specks under "
                f"{FLOAT_SPECK_MM:g} mm dropped")
        if fl.get("kept_far"):
            msg += (f", WARNING: {len(fl['kept_far'])} large pieces still "
                    "float (see the report)")
    if info["hidden_shells"]:
        msg += (f", {info['hidden_shells']:,} parts hidden inside the core "
                f"left out ({info['hidden_faces']:,} faces)")
    if info["buried_shells"]:
        msg += (f", {info['buried_shells']:,} parts hidden inside other "
                f"parts left out ({info['buried_faces']:,} faces)")
    sr = info.get("simplify")
    if sr:
        msg += (f", simplified within {simplify_mm:.2f} mm on the print: "
                f"{sr.get('shells', 0):,} of {sr.get('shells_total', 0):,} "
                f"parts, {sr['tris_before']:,} triangles down to "
                f"{sr['tris_after']:,}")
    if info["faces_before_reduce"] != len(me.polygons):
        msg += (f", flat areas merged: {info['faces_before_reduce']:,} "
                f"faces down to {len(me.polygons):,}")
    if info["booster_faces"]:
        msg += (", parts under the min wall wrapped in a voxel booster "
                f"({info['booster_faces']:,} faces)")
    msg += f", {info['filled_cavities']} cavities filled by the hidden core"
    if info.get("seam_pieces"):
        msg += (f", joints and gaps narrower than {p.orig_fill_seams_mm:g} mm "
                f"filled ({info.get('seam_faces', 0):,} faces added as a hidden "
                f"shell, {info.get('seam_s', 0):.0f}s)")
    if info.get("open_depth", 0.0) > 0.0:
        msg += (f", fill cleared from open gaps up to "
                f"{info['open_depth'] * 1000:.0f} mm deep")
    if fused:
        msg += (f" | Fused into one solid in seconds: {fz['tris_in']:,} "
                f"triangles of overlapping parts became {fz['tris_out']:,}. "
                f"Every face keeps its own game material, so step 10 "
                f"colours it exactly")
        if fz["rejected"]:
            msg += (f". {fz['rejected']:,} parts could not be fused and were "
                    f"left out ({fz['rejected_tris']:,} triangles)")
        if info.get("reduce_skipped"):
            msg += ". 'Reduce faces' was skipped (not used when fusing)"
        inn = fz.get("inner") or {}
        if inn.get("pockets") or inn.get("inner_parts"):
            msg += (f". Filled {inn['pockets']:,} sealed air pockets and "
                    f"removed {inn['inner_parts']:,} loose parts inside them "
                    f"({inn['tris_removed']:,} triangles), so the slicer "
                    f"prints no hidden walls")
        if fz.get("corners_moved"):
            msg += (f". {fz['corners_moved']:,} touching corners moved "
                    f"{SLICER_PUSH_MM * 1000:.0f} microns apart so the "
                    f"slicer sees no non-manifold edges")
        if fz.get("corners_still_shared"):
            msg += (f". WARNING: {fz['corners_still_shared']:,} corners "
                    f"still meet; Bambu may report a few bad edges")
    elif fz and "error" in fz:
        msg += (f" | WARNING: not fused ({fz['error']}). Use 'Install "
                f"Manifold Library' in the step 7 box, or untick 'Fuse'. "
                f"The model was left as closed shells that overlap")
    elif info["union"] == "ok":
        msg += " | Union: one watertight solid, 0 non-manifold edges"
    elif info["union"] == "off":
        msg += (" | The model is closed shells that overlap; slicers merge "
                "them when slicing. Step 9 cannot measure it")
    else:
        msg += (f" | WARNING: union {info['union']}. The model was left as "
                f"closed shells that overlap; slicers merge them when "
                f"slicing, but step 9 cannot measure it")
    return msg + f" | {time.time() - t0:.0f}s"


def step_manifold(context, work):
    p = context.scene.spp
    if p.auto7_on_build and build_groups(work, p)[0]:
        auto = step_auto7(context, work).split(" | ")[0]
        auto = auto.replace(". Run 7. Make Manifold to build with them", "")
        return auto + " | " + _step_manifold(context, work)
    return _step_manifold(context, work)


def _step_manifold(context, work):
    p = context.scene.spp
    hull, weap = build_groups(work, p)
    objs = hull + weap
    if not objs:
        return "Manifold: nothing to build - run the earlier steps first"
    if p.manifold_method == "ORIGINAL":
        return step_manifold_original(context, work, objs)
    mn, mx = world_bounds(objs)
    length = float((mx - mn).max())
    voxel = length / p.manifold_res
    seal = p.manifold_seal_mm / 1000.0 * 0.5
    half = voxel
    wall_note = "walls not thickened"
    thin_only = p.manifold_wall_mode == "THIN"
    if p.manifold_wall_mode != "NONE":
        num = print_numbers(p, objs)
        half = max(voxel, num["wall_mm"] * 0.5 / num["mm_per_unit"])
        wall_note = (("thin parts thickened" if thin_only else
                      "all surfaces thickened") +
                     f" to min wall {half * 2000:.0f} mm at ship scale "
                     f"({half * 2 * num['mm_per_unit']:.2f} mm on a "
                     f"{p.target_length_mm:.0f} mm print)")
    mc = cat_collection(work, "MANIFOLD")
    clear_collection(mc)
    t0 = time.time()
    name = "Whole ship - manifold"
    # typical seconds per stage (Spirit A1 at resolution 1500)
    prog = Progress(context, "Step 7, remesh", [
        ("sealing gaps and filling the inside", 40),
        ("thickening and meshing", 190 if thin_only else 40),
        ("finishing", 5)])
    try:
        me, rep = build_solid(context, objs, name, voxel, half, seal, 0.0, 0.0,
                              1.0, thin_only=thin_only, prog=prog)
    finally:
        prog.end()
    ob = bpy.data.objects.new(name, me)
    ob["spp_manifold"] = True
    mc.objects.link(ob)
    show_only(context, work, "MANIFOLD")
    return (f"Manifold: {rep['faces']:,} faces, {rep['bad_edges']} non-manifold "
            f"edges, {rep['parts']} separate parts, {rep['filled_cavities']} "
            f"cavities filled, detail {voxel * 1000:.0f} mm at ship scale, "
            f"{wall_note}, {time.time() - t0:.0f}s")


def step_build(context, work):
    p = context.scene.spp
    hull, weap = build_groups(work, p)
    if not hull and not weap:
        return "Build: nothing to build - run the earlier steps first"
    num = print_numbers(p, hull + weap)
    if p.pieces == "ONE":
        groups = [("Whole ship", hull + weap)]
    else:
        groups = [("Hull", hull), ("Weapons", weap)]
    pc = cat_collection(work, "PRINT")
    clear_collection(pc)
    hollow = p.fill_mode == "HOLLOW"
    mode = "hollow" if hollow else "solid"
    u = 1.0 / num["mm_per_unit"]            # scene units per print mm
    msgs = []
    for gname, objs in groups:
        if not objs:
            continue
        name = f"PRINT {gname} - {mode}"
        t0 = time.time()
        me, rep = build_solid(
            context, objs, name, num["detail_mm"] * u, num["wall_mm"] * 0.5 * u,
            p.seal_gap_mm * 0.5 * u, p.hollow_wall_mm * u if hollow else 0.0,
            p.simplify, num["mm_per_unit"], thin_only=p.thin_only)
        ob = bpy.data.objects.new(name, me)
        ob["spp_print_name"] = name
        ob["spp_mm_per_unit"] = num["mm_per_unit"]
        pc.objects.link(ob)
        msgs.append(
            f"{name}: {rep['faces']:,} faces, {rep['bad_edges']} non-manifold "
            f"edges, {rep['parts']} separate parts, {rep['cm3']:.0f} cm3, "
            f"{rep['filled_cavities']} cavities filled, {time.time() - t0:.0f}s")
        # measure the result instead of trusting the construction
        res = measure_walls(ob, num["mm_per_unit"], num["wall_mm"], num["line_mm"])
        if res:
            msgs.append(wall_message(name, res, not hollow))
    show_only(context, work, "PRINT")
    head = (f"Print at {p.target_length_mm:.0f} mm (1:{1000.0 / num['mm_per_unit']:.0f}), "
            f"min wall {num['wall_mm']:.2f} mm "
            f"({'thin parts only' if p.thin_only else 'all surfaces'} thickened), "
            f"detail {num['detail_mm']:.2f} mm")
    return " | ".join([head] + msgs)


class SPP_OT_manifold(_WorkOp, bpy.types.Operator):
    bl_idname = "spp.make_manifold"
    bl_label = "7. Make Manifold (Detailed)"
    bl_description = ("Fuse all kept objects into one watertight, detailed solid "
                      "at ship scale, by remeshing or from the original geometry")
    step = staticmethod(step_manifold)


class SPP_OT_export_manifold(bpy.types.Operator):
    bl_idname = "spp.export_manifold_stl"
    bl_label = "Export Step 7 STL (print scale, mm)"
    bl_description = ("Export the step 7 model as an STL scaled to the step 8 "
                      "print length, in millimetres")
    directory: bpy.props.StringProperty(subtype="DIR_PATH")

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        import os
        work = need_work(self, context)
        if work is None:
            return {"CANCELLED"}
        p = context.scene.spp
        mc = cat_collection(work, "MANIFOLD", create=False)
        objs = [o for o in mc.objects if o.type == "MESH"] if mc else []
        hull, weap = build_groups(work, p)
        if not objs or not (hull or weap):
            self.report({"ERROR"}, "No step 7 model - run step 7 first")
            return {"CANCELLED"}
        show_only(context, work, "MANIFOLD")
        mm = print_numbers(p, hull + weap)["mm_per_unit"]
        ship = re.sub(r"[^A-Za-z0-9]+", "_", work.name.replace("SPP Work - ", "")).strip("_")
        done = []
        for o in objs:
            for s in context.selected_objects:
                s.select_set(False)
            o.select_set(True)
            context.view_layer.objects.active = o
            fn = re.sub(r"[^A-Za-z0-9]+", "_", o.name)
            path = os.path.join(self.directory, f"{ship}_{fn}.stl")
            bpy.ops.wm.stl_export(filepath=path, export_selected_objects=True,
                                  global_scale=mm)
            _tag_stl(path, ship, p.fingerprint_on, p.tag_on)
            done.append(os.path.basename(path))
        return _finish(self, context, "Exported " + ", ".join(done))


class SPP_OT_build(_WorkOp, bpy.types.Operator):
    bl_idname = "spp.build_solid"
    bl_label = "8. Build Printable Model"
    bl_description = ("Build a watertight model from the kept objects using the "
                      "print settings. Rebuilding replaces the previous print model")
    step = staticmethod(step_build)


class SPP_OT_find_seal7(_WorkOp, bpy.types.Operator):
    bl_idname = "spp.find_seal7"
    bl_label = "Find Minimum Seal"
    bl_description = ("Test-fill the ship at a series of seal values with the "
                      "current step 7 settings and set 'Seal gaps' to the "
                      "smallest one that still fills the inside, so the most "
                      "detail is kept. Takes about as long as two builds")
    step = staticmethod(step_find_seal7)


class SPP_OT_find_res7(_WorkOp, bpy.types.Operator):
    bl_idname = "spp.find_res7"
    bl_label = "Find Minimum Resolution"
    bl_description = ("Original geometry: test-build the hidden core at lower "
                      "and lower resolutions and set 'Resolution' to the "
                      "lowest that still fills the inside, can still thicken "
                      "thin parts, and shows no more core in the gaps than a "
                      "fine core. Remesh: set it to the lowest whose detail "
                      "still shows on the print. Uses the current Seal gaps, "
                      "so find the seal first. Takes a few minutes")
    step = staticmethod(step_find_res7)


class SPP_OT_find_reduce7(_WorkOp, bpy.types.Operator):
    bl_idname = "spp.find_reduce7"
    bl_label = "Find Best Reduce"
    bl_description = ("Try 'Reduce faces' at a series of angles on the ship's "
                      "own faces and measure how far the surface moves. Turns "
                      "'Reduce faces' on and sets 'Flat within' to the largest "
                      "angle whose change stays under half the step 8 detail "
                      "size on the print, so it cannot show. Under a minute")
    step = staticmethod(step_find_reduce7)


class SPP_OT_auto7(_WorkOp, bpy.types.Operator):
    bl_idname = "spp.auto7"
    bl_label = "Auto Settings"
    bl_description = ("Run Find Min Seal, Find Min Resolution and (Original "
                      "geometry) Find Best Reduce in turn and keep their "
                      "results. Seal and resolution affect each other, so "
                      "they are repeated until both settle. Does not build "
                      "the model. Can take 10 minutes or more")
    step = staticmethod(step_auto7)


class SPP_OT_use_recommended_size(bpy.types.Operator):
    bl_idname = "spp.use_recommended_size"
    bl_label = "Use Recommended Size"
    bl_description = ("Set 'Print length' to the recommended size: the "
                      "smallest at which nearly all parts (gun barrels, "
                      "gimbals, aerials) print at their own shape instead "
                      "of being grown")
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        p = context.scene.spp
        hull, weap = (build_groups(p.work, p) if p.work else ([], []))
        rec = recommend_print_size(hull + weap, p.orig_min_feature_mm)
        if rec is None:
            self.report({"WARNING"}, "No ship parts found")
            return {"CANCELLED"}
        p.target_length_mm = rec["length_mm"]
        self.report({"INFO"}, f"Print length set to {rec['length_mm']:.0f} mm")
        return {"FINISHED"}


class SPP_OT_find_seal8(_WorkOp, bpy.types.Operator):
    bl_idname = "spp.find_seal8"
    bl_label = "Find Minimum Seal"
    bl_description = ("Test-fill the ship at a series of seal values with the "
                      "current step 8 settings and set 'Seal gaps' to the "
                      "smallest one that still fills the inside, so the most "
                      "detail is kept. Takes about as long as two builds")
    step = staticmethod(step_find_seal8)


class SPP_OT_install_manifold(bpy.types.Operator):
    bl_idname = "spp.install_manifold"
    bl_label = "Install Manifold Library"
    bl_description = ("Download the free manifold3d library (about 1 MB, "
                      "needs internet) into Blender's own scripts/modules "
                      "folder. Step 7 uses it for 'Fuse into one solid'")

    def execute(self, context):
        import importlib
        import subprocess
        import sys
        target = bpy.utils.user_resource("SCRIPTS", path="modules",
                                         create=True)
        r = subprocess.run([sys.executable, "-m", "pip", "install",
                            "--target", target, "--no-deps", "--upgrade",
                            MANIFOLD_PIN], capture_output=True, text=True)
        if target not in sys.path:
            sys.path.append(target)
        importlib.invalidate_caches()
        if _manifold_module() is None:
            tail = (r.stderr or r.stdout or "").strip().splitlines()[-3:]
            self.report({"ERROR"}, "Could not install the manifold library: "
                        + " / ".join(tail))
            return {"CANCELLED"}
        self.report({"INFO"}, f"Manifold library installed in {target}")
        return {"FINISHED"}


class SPP_OT_check(_WorkOp, bpy.types.Operator):
    bl_idname = "spp.check_walls"
    bl_label = "9. Check Wall Thickness (Heatmap)"
    bl_description = ("Measure wall thickness against the step 8 printer "
                      "settings and show it as a heatmap. Checks the selected "
                      "active object (any mesh, for example the step 7 manifold, "
                      "converted to print scale); with nothing selected it checks "
                      "the print models. Does not rebuild")
    step = staticmethod(step_check)


class SPP_OT_slice_check(_WorkOp, bpy.types.Operator):
    bl_idname = "spp.slice_check"
    bl_label = "11. Slicer Check (Bambu Studio)"
    bl_description = ("Slice the model in Bambu Studio (no window opens), read "
                      "the G-code back and mark the faces that will not print "
                      "in pink, selected. Checks the selected active object "
                      "(for example the step 7 model, at print scale, or a "
                      "model coloured in step 10); with nothing selected it "
                      "checks the print models")
    step = staticmethod(step_slice_check)


class SPP_OT_slice_file_check(bpy.types.Operator):
    bl_idname = "spp.slice_file_check"
    bl_label = "Check My Bambu Slice"
    bl_description = ("Read a slice you made in Bambu Studio with your own "
                      "settings (File > Export > Export plate sliced file, "
                      ".gcode.3mf, or a .gcode) and mark on the model what it "
                      "does not print (pink) and what starts in mid-air (red). "
                      "Set the print position above to the slice's 'Rotate "
                      "(absolute)' values first. Checks the selected active "
                      "object, otherwise the print model")
    bl_options = {"REGISTER", "UNDO"}
    filepath: bpy.props.StringProperty(subtype="FILE_PATH")
    filter_glob: bpy.props.StringProperty(default="*.3mf;*.gcode",
                                          options={"HIDDEN"})

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        work = need_work(self, context)
        if work is None:
            return {"CANCELLED"}
        if context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        try:
            msg = step_slice_file(context, work, self.filepath)
        except Exception as e:
            self.report({"ERROR"}, f"Slice file check: {e}")
            return {"CANCELLED"}
        return _finish(self, context, msg)


class SPP_OT_export_bambu_project(bpy.types.Operator):
    bl_idname = "spp.export_bambu_project"
    bl_label = "Export Bambu Project (.3mf)"
    bl_description = ("Save the model as a Bambu Studio project, turned to the "
                      "print position above and standing in the middle of the "
                      "plate, with your Bambu presets, Arachne walls (if "
                      "ticked) and narrow seams closed on every layer, so door "
                      "edges and narrow panel lines print flush. Open it in "
                      "Bambu Studio and slice. Exports the selected active "
                      "object, otherwise the print model")
    bl_options = {"REGISTER"}
    filepath: bpy.props.StringProperty(subtype="FILE_PATH")
    filter_glob: bpy.props.StringProperty(default="*.3mf", options={"HIDDEN"})

    def invoke(self, context, event):
        if not self.filepath:
            self.filepath = "ship.3mf"
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        p = context.scene.spp
        work = need_work(self, context)
        if work is None:
            return {"CANCELLED"}
        if context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        exe = find_bambu(p.slicer_path)
        if exe is None:
            self.report({"ERROR"}, "Bambu Studio not found - set its path under 11")
            return {"CANCELLED"}
        cur = bambu_current_presets()
        printer = p.slicer_printer or cur[0]
        process = p.slicer_process or cur[1]
        filament = p.slicer_filament or cur[2]
        target = check_target(context)
        if target is None:
            pc = cat_collection(work, "PRINT", create=False)
            prints = [o for o in pc.objects if o.type == "MESH"] if pc else []
            if len(prints) != 1:
                self.report({"ERROR"}, "Select the model to export")
                return {"CANCELLED"}
            target = prints[0]
        path = self.filepath if self.filepath.lower().endswith(".3mf") else self.filepath + ".3mf"
        try:
            res = export_bambu_project(
                target, _model_mm(target, p, work), bpy.path.abspath(path), exe,
                printer, process, filament, p.slicer_tilt_x, p.slicer_tilt_y,
                p.slicer_tilt_z, arachne=p.slicer_arachne,
                close_seams_mm=p.slicer_close_seams_mm,
                stamp=({"size_mm": p.stamp_size_mm} if p.stamp_on else None),
                tag=p.tag_on, fingerprint=p.fingerprint_on,
                ship_name=re.sub(r"[^A-Za-z0-9 _-]+", "", work.name.replace("SPP Work - ", "")).strip(),
                log=lambda m: print("Ship Print Prep: Bambu project:", m))
        except Exception as e:
            self.report({"ERROR"}, f"Bambu project: {e}")
            return {"CANCELLED"}
        msg = (f"Bambu project saved: {res['path']} ({res['size_mm'][0]:.0f} x "
               f"{res['size_mm'][1]:.0f} x {res['size_mm'][2]:.0f} mm, {process}"
               + (", " + ", ".join(res["changed"]) if res["changed"] else "") + ")")
        return _finish(self, context, msg)


# Some settings are hidden; a key combination over the 3D View shows or
# hides them for this Blender session.
_MARK_OPTIONS_SHOWN = False
_addon_keymaps = []


class SPP_OT_toggle_mark_options(bpy.types.Operator):
    bl_idname = "spp.toggle_mark_options"
    bl_label = "Ship Print Prep: more options"
    bl_options = {"INTERNAL"}

    def execute(self, context):
        global _MARK_OPTIONS_SHOWN
        _MARK_OPTIONS_SHOWN = not _MARK_OPTIONS_SHOWN
        for win in context.window_manager.windows:
            for area in win.screen.areas:
                if area.type == "VIEW_3D":
                    area.tag_redraw()
        return {"FINISHED"}


class SPP_OT_check_fingerprint(bpy.types.Operator):
    bl_idname = "spp.check_fingerprint"
    bl_label = "Check a File for the Fingerprint"
    bl_description = ("Look for the Ship Print Prep tag and fingerprint in an "
                      "STL, OBJ or 3MF file")
    bl_options = {"INTERNAL"}
    filepath: bpy.props.StringProperty(subtype="FILE_PATH")
    filter_glob: bpy.props.StringProperty(default="*.stl;*.obj;*.3mf", options={"HIDDEN"})

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        import os
        try:
            r = check_file_fingerprint(self.filepath)
        except Exception as e:      # noqa: BLE001 - shown to the user
            self.report({"ERROR"}, f"Could not read {os.path.basename(self.filepath)}: {e}")
            return {"CANCELLED"}
        msg = (f"{os.path.basename(self.filepath)}: {r['verdict']} "
               f"({r['share'] * 100:.0f}% of {r['vertices']:,} points; "
               f"about 14% is chance), tag: {r['tag'] or 'none'}")
        print("Ship Print Prep:", msg)
        self.report({"INFO"}, msg)
        return {"FINISHED"}


class SPP_OT_import_bambu_position(bpy.types.Operator):
    bl_idname = "spp.import_bambu_position"
    bl_label = "Import from Bambu Project"
    bl_description = ("Read the print position (rotation) from a Bambu "
                      "Studio project (.3mf) saved with the model turned "
                      "the way you will print it, for example after Bambu's "
                      "Auto orient. Takes the biggest model in the project. "
                      "You can also type the three 'Rotate (absolute)' "
                      "numbers from Bambu straight into X, Y and Z")
    bl_options = {"REGISTER", "UNDO"}
    filepath: bpy.props.StringProperty(subtype="FILE_PATH")
    filter_glob: bpy.props.StringProperty(default="*.3mf", options={"HIDDEN"})

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        try:
            (x, y, z), name, n = read_bambu_position(self.filepath)
        except Exception as e:
            self.report({"ERROR"}, f"Could not read the Bambu project: {e}")
            return {"CANCELLED"}
        p = context.scene.spp
        p.slicer_tilt_x, p.slicer_tilt_y, p.slicer_tilt_z = x, y, z
        msg = (f"Print position from '{name}': X {x:g}, Y {y:g}, Z {z:g} "
               "degrees" + (f" (biggest of {n} models)" if n > 1 else ""))
        return _finish(self, context, msg)


class SPP_OT_reset_print_position(bpy.types.Operator):
    bl_idname = "spp.reset_print_position"
    bl_label = "Reset Print Position"
    bl_description = "Set the print position back to 0, 0, 0 (as in Blender)"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        p = context.scene.spp
        p.slicer_tilt_x = p.slicer_tilt_y = p.slicer_tilt_z = 0.0
        return {"FINISHED"}


class SPP_OT_toggle_view(bpy.types.Operator):
    bl_idname = "spp.toggle_view"
    bl_label = "Show / Hide"
    bl_description = ("Switch the viewport to these colours (slicer check: "
                      "pink = does not print, and those faces are selected "
                      "again; walls: the thickness heatmap) and back to normal")
    mode: bpy.props.EnumProperty(items=[("SLICE", "Slicer check", ""),
                                        ("WALLS", "Wall heatmap", "")])

    def execute(self, context):
        on = not view_is_on(context, self.mode)
        if on and not view_objects(context, self.mode):
            self.report({"WARNING"}, "Nothing to show yet - run the check first")
            return {"CANCELLED"}
        set_view(context, self.mode, on)
        return {"FINISHED"}


class SPP_OT_heatmap_off(bpy.types.Operator):
    bl_idname = "spp.heatmap_off"
    bl_label = "Hide Heatmap"
    bl_description = "Switch the 3D viewports back to normal colours"

    def execute(self, context):
        show_heatmap(context, False)
        return {"FINISHED"}


class SPP_OT_colors(_WorkOp, bpy.types.Operator):
    bl_idname = "spp.color_model"
    bl_label = "10. Colour Model"
    bl_description = ("Paint the model chosen under '10. Model' (step 8 print "
                      "model, step 7 detailed model or the selected object) "
                      "with the filament of the nearest original surface, "
                      "using the colour groups below. Run again after "
                      "rebuilding or after changing a filament number")
    step = staticmethod(step_colors)


class SPP_OT_scan_colors(bpy.types.Operator):
    bl_idname = "spp.scan_colors"
    bl_label = "Find Colour Groups"
    bl_description = ("Group the kept objects' materials (by game paint slot "
                      "and the colour their shaders show, or by name) and "
                      "hand out filaments again. To print a paint slot in "
                      "another colour, change its filament number or that "
                      "filament's colour. Resets the filament numbers below")
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        work = need_work(self, context)
        if work is None:
            return {"CANCELLED"}
        return _finish(self, context, scan_color_groups(work, context.scene.spp))


class SPP_OT_export_obj(bpy.types.Operator):
    bl_idname = "spp.export_obj"
    bl_label = "Export Coloured OBJ (print scale, mm)"
    bl_description = ("Export the coloured model chosen under '10. Model' as "
                      "OBJ + MTL files scaled to the step 8 print length in "
                      "millimetres. Bambu Studio reads the colours on import "
                      "and lets you map them to AMS filaments")
    directory: bpy.props.StringProperty(subtype="DIR_PATH")

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        import os
        work = need_work(self, context)
        if work is None:
            return {"CANCELLED"}
        p = context.scene.spp
        objs = color_targets(context, work, p)
        if not objs:
            self.report({"ERROR"}, "Colours: " + color_target_missing(p))
            return {"CANCELLED"}
        if not all(o.get("spp_colored") for o in objs):
            self.report({"ERROR"}, "This model is not coloured yet - run "
                                   "step 10 on it first")
            return {"CANCELLED"}
        hull, weap = build_groups(work, p)
        ship_mm = print_numbers(p, hull + weap)["mm_per_unit"] \
            if (hull or weap) else 1.0
        if p.color_target == "MANIFOLD":
            show_only(context, work, "MANIFOLD")
        elif p.color_target == "PRINT":
            show_only(context, work, "PRINT")
        context.view_layer.update()
        ship = re.sub(r"[^A-Za-z0-9]+", "_", work.name.replace("SPP Work - ", "")).strip("_")
        done = []
        for o in objs:
            for s in context.selected_objects:
                s.select_set(False)
            o.select_set(True)
            context.view_layer.objects.active = o
            fn = re.sub(r"[^A-Za-z0-9]+", "_", str(o.get("spp_print_name", o.name)))
            path = os.path.join(self.directory, f"{ship}_{fn}_colour.obj")
            bpy.ops.wm.obj_export(
                filepath=path, export_selected_objects=True,
                global_scale=float(o.get("spp_mm_per_unit", ship_mm)),
                forward_axis="Y", up_axis="Z", export_materials=True,
                export_normals=False, export_uv=False,
                export_triangulated_mesh=True)
            _tag_obj(path, ship, p.fingerprint_on, p.tag_on)
            done.append(os.path.basename(path))
        return _finish(self, context, "Exported " + ", ".join(done))


class SPP_OT_export(bpy.types.Operator):
    bl_idname = "spp.export_stl"
    bl_label = "Export STL (print scale, mm)"
    bl_description = "Export the visible print models as STL files scaled to millimetres"
    directory: bpy.props.StringProperty(subtype="DIR_PATH")

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        import os
        work = need_work(self, context)
        if work is None:
            return {"CANCELLED"}
        pc = cat_collection(work, "PRINT", create=False)
        objs = list(pc.objects) if pc else []
        if not objs:
            self.report({"ERROR"}, "No print model - run step 8 first")
            return {"CANCELLED"}
        ship = re.sub(r"[^A-Za-z0-9]+", "_", work.name.replace("SPP Work - ", "")).strip("_")
        done = []
        for o in objs:
            for s in context.selected_objects:
                s.select_set(False)
            o.select_set(True)
            context.view_layer.objects.active = o
            fn = re.sub(r"[^A-Za-z0-9]+", "_", str(o.get("spp_print_name", o.name)))
            path = os.path.join(self.directory, f"{ship}_{fn}.stl")
            bpy.ops.wm.stl_export(filepath=path, export_selected_objects=True,
                                  global_scale=float(o.get("spp_mm_per_unit", 1.0)))
            p = context.scene.spp
            _tag_stl(path, ship, p.fingerprint_on, p.tag_on)
            done.append(os.path.basename(path))
        return _finish(self, context, "Exported " + ", ".join(done))



HELP7_REMESH = (
    "Resolution: how many little cubes span",
    "the ship. The whole surface is rebuilt",
    "from them, so it IS the detail. Higher =",
    "sharper, slower, heavier.",
    "Seal gaps: gaps narrower than this are",
    "bridged so the inside fills solid. Too",
    "low = hollow skin that leaks; too high",
    "= vents and panel lines fill in.",
    "Find Min Resolution: the lowest",
    "value whose detail still shows on the",
    "print (the step 8 detail size).",
    "Auto: runs seal and resolution for",
    "you until both settle.",
)
HELP7_ORIGINAL = (
    "The surface you see is the game's own",
    "faces. Behind them sits a hidden solid",
    "'core' that makes the model watertight.",
    "Core resolution: how fine that core is.",
    "It does not change the visible surface,",
    "only the bottom of sealed gaps. Lower =",
    "much faster. Too low: narrow grooves",
    "stay filled, thin parts cannot be",
    "thickened.",
    "Seal gaps: gaps narrower than this are",
    "bridged so the inside fills solid. Too",
    "low = hollow skin that leaks; too high",
    "= more grooves get filled (the core",
    "shows at their bottom).",
    "Find Min Resolution: test-builds the",
    "core at lower values and keeps the",
    "lowest that still fills, still thickens",
    "and shows no more core than a fine one.",
    "Run Find Min Seal first, then this.",
    "Auto: runs seal, resolution and Find",
    "Best (reduce faces) for you, repeating",
    "seal and resolution until both settle.",
)

def _draw_recommended(box, p, objs, button=True):
    rec = recommend_print_size(objs, p.orig_min_feature_mm)
    if rec is None:
        return
    col = box.column(align=True)
    col.label(text=f"Recommended print length: {rec['length_mm']:.0f} mm or more",
              icon="INFO")
    small = int((rec["needs"] > p.target_length_mm + 1e-6).sum())
    if small:
        col.label(text=f"At {p.target_length_mm:.0f} mm, {small:,} parts are "
                       "too small to print at their own shape")
    else:
        col.label(text="At this length every part prints at its own shape")
    if button and p.target_length_mm < rec["length_mm"] - 0.5:
        col.operator("spp.use_recommended_size", icon="FULLSCREEN_ENTER")


class SPP_PT_panel(bpy.types.Panel):
    bl_label = "Ship Print Prep"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Ship Prep"

    def draw(self, context):
        p = context.scene.spp
        if p.error_pending:
            box = self.layout.box()
            box.alert = True
            box.label(text="Something went wrong in the last step", icon="ERROR")
            row = box.row(align=True)
            row.operator("spp.copy_error_report", icon="COPYDOWN")
            row.operator("spp.open_issues", icon="URL")
            row.operator("spp.dismiss_error", text="", icon="X")
        self.layout.row().prop(p, "ui_mode", expand=True)
        if p.ui_mode == "SIMPLE":
            self.draw_simple(context)
        else:
            self.draw_advanced(context)

    def draw_simple(self, context):
        p = context.scene.spp
        l = self.layout
        l.prop(p, "source")
        if p.work:
            l.label(text=p.work.name, icon="OUTLINER_COLLECTION")
        hull, weap = (build_groups(p.work, p) if p.work else ([], []))

        box = l.box()
        box.label(text="Steps 1-6 run automatically")
        row = box.row(align=True)
        row.prop(p, "ship_pose_clip")
        row.operator("spp.pick_ship_pose", text="", icon="VIEWZOOM")
        row.operator("spp.cargo_pose", text="", icon="PACKAGE")
        if p.ship_pose_clip:
            box.prop(p, "ship_pose_frame")
        box.prop(p, "gear_pose")
        if hasattr(p, "drop_shut_in_gear") and _gear_pose(p) == "UP":
            box.prop(p, "drop_shut_in_gear")
        box.row().prop(p, "simple_route", expand=True)
        box.prop(p, "target_length_mm")
        if hull or weap:
            _draw_recommended(box, p, hull + weap)
        if p.simple_route == "MANIFOLD":
            box.row().prop(p, "manifold_method", expand=True)
            if (p.manifold_method == "ORIGINAL" and p.orig_fuse
                    and _manifold_module() is None):
                box.label(text="Fusing needs the manifold library",
                          icon="ERROR")
                box.operator("spp.install_manifold", icon="IMPORT")
            box.prop(p, "auto7_on_build")
            if p.auto7_on_build:
                box.prop(p, "auto7_max_min")
        else:
            box.row().prop(p, "printer_type", expand=True)
            if p.printer_type == "FDM":
                box.prop(p, "nozzle_mm")
            else:
                box.prop(p, "resin_min_wall_mm")
            box.row().prop(p, "fill_mode", expand=True)
            box.row().prop(p, "pieces", expand=True)
        row = box.row()
        row.scale_y = 1.6
        row.operator("spp.simple_make", icon="PLAY")
        col = box.column(align=True)
        col.label(text="While it runs: progress is in the status")
        col.label(text="bar and in Window > Toggle System Console.")
        box.operator("spp.export_manifold_stl" if p.simple_route == "MANIFOLD"
                     else "spp.export_stl", icon="EXPORT")

        box = l.box()
        box.label(text="10. Colours (multi-filament)")
        box.prop(p, "n_filaments")
        box.prop(p, "color_from")
        box.operator("spp.scan_colors", icon="VIEWZOOM")
        if len(p.color_groups):
            col = box.column(align=True)
            for i, fl in enumerate(p.filaments[:p.n_filaments]):
                col.prop(fl, "color", text=f"Filament {i + 1}")
            col = box.column(align=True)
            col.label(text="Ship area, group, filament number:")
            for g in p.color_groups:
                row = col.row(align=True)
                if p.color_from == "SHADER":
                    sw = row.row(align=True)
                    sw.enabled = False
                    sw.scale_x = 0.3
                    sw.prop(g, "color", text="")
                row.label(text=f"{g.area_pct:.0f}%  {g.name}")
                sub = row.row(align=True)
                sub.alert = g.filament > p.n_filaments
                sub.scale_x = 0.45
                sub.prop(g, "filament", text="")
        box.operator("spp.color_model", icon="BRUSH_DATA")
        box.operator("spp.export_obj", icon="EXPORT")

        if p.last_report:
            box = l.box()
            box.label(text="Last report")
            for part in p.last_report.split(" | "):
                col = box.column(align=True)
                words, line = part.split(" "), ""
                for wd in words:
                    if len(line) + len(wd) > 42:
                        col.label(text=line)
                        line = wd
                    else:
                        line = (line + " " + wd).strip()
                if line:
                    col.label(text=line)

    def draw_advanced(self, context):
        p = context.scene.spp
        l = self.layout
        l.prop(p, "source")
        if p.work:
            l.label(text=p.work.name, icon="OUTLINER_COLLECTION")
        l.operator("spp.run_all", icon="PLAY")

        def step(box, prop, op):
            row = box.row(align=True)
            row.prop(p, prop)
            row.operator(op)

        l.label(text="Tick = included in Run Ticked Steps")
        box = l.box()
        box.label(text="1-3. Prepare")
        step(box, "do_prepare", "spp.prepare")
        row = box.row(align=True)
        row.prop(p, "ship_pose_clip")
        row.operator("spp.pick_ship_pose", text="", icon="VIEWZOOM")
        row.operator("spp.cargo_pose", text="", icon="PACKAGE")
        if p.ship_pose_clip:
            box.prop(p, "ship_pose_frame")
        box.prop(p, "gear_pose")
        if _gear_pose(p) == "UP":
            box.prop(p, "drop_shut_in_gear")
        step(box, "do_empties", "spp.clear_empties")
        step(box, "do_hidden", "spp.remove_hidden")

        box = l.box()
        box.label(text="4. Sort objects")
        step(box, "do_sort", "spp.sort_objects")
        box.prop(p, "remove_ladders")
        box.prop(p, "remove_bays")
        box.prop(p, "remove_components")
        box.prop(p, "leave_out_re")
        box.prop(p, "gear_out_re")
        box.prop(p, "keep_re")
        row = box.row()
        row.prop(p, "show_rules", text="4. Sorting rules", emboss=False,
                 icon="TRIA_DOWN" if p.show_rules else "TRIA_RIGHT")
        if p.show_rules:
            for prop in ("gear_asset_re", "internal_asset_re", "internal_mat_re",
                         "component_asset_re", "damage_name_re", "damage_mat_re",
                         "weapon_asset_re", "ladder_name_re", "bay_name_re"):
                box.prop(p, prop)

        box = l.box()
        box.label(text="5. Geometry cleaning")
        step(box, "do_geometry", "spp.clean_geometry")
        box.prop(p, "use_decal_group")
        box.prop(p, "use_decal_material")
        if p.use_decal_material:
            box.prop(p, "use_material_data")
            if p.use_material_data:
                box.prop(p, "sb_data_dir")
            box.prop(p, "decal_mat_re")
            box.prop(p, "decal_check_re")
            box.prop(p, "decal_under_mm")
            box.prop(p, "decal_nokeep_re")
            box.prop(p, "remove_damage_faces")
        box.prop(p, "remove_overlays")
        if p.remove_overlays:
            box.prop(p, "overlay_tol_mm")
            box.prop(p, "overlay_max_faces")

        box = l.box()
        box.label(text="6. Modifiers")
        step(box, "do_modifiers", "spp.finalize_modifiers")
        box.prop(p, "apply_weld")

        hull, weap = (build_groups(p.work, p) if p.work else ([], []))
        box = l.box()
        box.label(text="7. Manifold (detailed, ship scale)")
        step(box, "do_manifold", "spp.make_manifold")
        box.row().prop(p, "manifold_method", expand=True)
        if p.manifold_method == "ORIGINAL":
            box.prop(p, "orig_fuse")
            if p.orig_fuse and _manifold_module() is None:
                box.label(text="Fusing needs the manifold library",
                          icon="ERROR")
                box.operator("spp.install_manifold", icon="IMPORT")
            box.prop(p, "orig_union")
            box.prop(p, "orig_core_depth_mm")
            box.prop(p, "orig_min_feature_mm")
            box.prop(p, "orig_fill_seams_mm")
            box.prop(p, "orig_tiny_parts")
            if hull or weap:
                _draw_recommended(box, p, hull + weap, button=False)
            box.prop(p, "orig_open_gaps")
            if p.orig_open_gaps:
                box.prop(p, "orig_open_depth_mm")
            box.prop(p, "orig_drop_hidden")
            box.prop(p, "orig_simplify")
            if p.orig_simplify:
                box.prop(p, "orig_simplify_mm")
            row = box.row(align=True)
            row.prop(p, "orig_reduce")
            row.operator("spp.find_reduce7", text="Find Best",
                         icon="VIEWZOOM")
            if p.orig_reduce:
                box.prop(p, "orig_reduce_deg")
        orig = p.manifold_method == "ORIGINAL"
        box.prop(p, "manifold_res",
                 text="Core resolution" if orig else "Resolution")
        box.prop(p, "manifold_seal_mm")
        row = box.row(align=True)
        row.operator("spp.find_seal7", text="Find Min Seal", icon="VIEWZOOM")
        row.operator("spp.find_res7", text="Find Min Resolution",
                     icon="VIEWZOOM")
        fusing7 = orig and p.orig_fuse and not p.orig_union
        box.prop(p, "auto7_on_build",
                 text=("Auto-tune seal, resolution + reduce before building"
                       if orig and not fusing7 else
                       "Auto-tune seal + resolution before building"))
        if p.auto7_on_build:
            box.prop(p, "auto7_max_min")
        row = box.row()
        row.prop(p, "show_help7", emboss=False, icon="QUESTION")
        if p.show_help7:
            col = box.column(align=True)
            for line in (HELP7_ORIGINAL if orig else HELP7_REMESH):
                col.label(text=line)
        box.prop(p, "manifold_wall_mode")
        if hull or weap:
            num7 = print_numbers(p, hull + weap)
            k = num7["mm_per_unit"] / 1000.0      # print mm per ship mm
            vox_mm = num7["length"] / p.manifold_res * 1000.0
            col = box.column(align=True)
            col.label(text=("Core detail " if orig else "Detail ") +
                           f"{vox_mm:.0f} mm at ship scale "
                           f"= {vox_mm * k:.2f} mm on the print")
            col.label(text=f"Seal {p.manifold_seal_mm:.0f} mm at ship scale "
                           f"= {p.manifold_seal_mm * k:.2f} mm on the print")
            wall7 = max(vox_mm * 2.0, num7["wall_mm"] / k) \
                if p.manifold_wall_mode != "NONE" else vox_mm * 2.0
            col.label(text=f"Min wall {wall7:.0f} mm at ship scale "
                           f"= {wall7 * k:.2f} mm on the print")
            if p.manifold_seal_mm * k < 0.5 and not p.auto7_on_build:
                warn = box.column(align=True)
                warn.alert = True
                warn.label(text="Seal is under 0.5 mm on the print:", icon="ERROR")
                warn.label(text="the inside will probably not fill.")
            if orig:
                col = box.column(align=True)
                col.label(text="Detail above is the hidden core only;")
                col.label(text="the visible surface is the game mesh.")
        col = box.column(align=True)
        col.label(text="While it runs: progress is in the status")
        col.label(text="bar and in Window > Toggle System Console.")
        box.operator("spp.export_manifold_stl", icon="EXPORT")

        box = l.box()
        box.label(text="8. Printable model")
        step(box, "do_build", "spp.build_solid")
        box.row().prop(p, "printer_type", expand=True)
        if p.printer_type == "FDM":
            box.prop(p, "nozzle_mm")
            box.prop(p, "line_width_mm")
            box.prop(p, "min_perimeters")
        else:
            box.prop(p, "resin_min_wall_mm")
            box.prop(p, "resin_pixel_mm")
        box.prop(p, "target_length_mm")
        if hull or weap:
            num = print_numbers(p, hull + weap)
            box.label(text=f"Scale 1:{1000.0 / num['mm_per_unit']:.0f}   "
                           f"min wall {num['wall_mm']:.2f} mm   "
                           f"detail {num['detail_mm']:.2f} mm")
            _draw_recommended(box, p, hull + weap)
        box.row().prop(p, "fill_mode", expand=True)
        if p.fill_mode == "HOLLOW":
            box.prop(p, "hollow_wall_mm")
        box.row().prop(p, "pieces", expand=True)
        box.prop(p, "seal_gap_mm")
        box.operator("spp.find_seal8", icon="VIEWZOOM")
        if p.fill_mode == "SOLID" and p.seal_gap_mm < 0.2:
            col = box.column(align=True)
            col.alert = True
            col.label(text="Seal gaps is near 0: the inside is", icon="ERROR")
            col.label(text="only filled if the hull has no openings.")
            col.label(text="Otherwise the model is a thin skin.")
        box.prop(p, "thin_only")
        box.prop(p, "detail_mm")
        box.prop(p, "simplify")
        box.operator("spp.export_stl", icon="EXPORT")

        box = l.box()
        box.label(text="9. Wall thickness check")
        step(box, "do_check", "spp.check_walls")
        on = view_is_on(context, "WALLS")
        box.operator("spp.toggle_view", icon="HIDE_ON" if on else "HIDE_OFF",
                     text="Back to Normal Colours" if on else "Show Heatmap"
                     ).mode = "WALLS"
        tgt = check_target(context)
        box.label(text="Will check: " + (tgt.name if tgt else "print models"),
                  icon="RESTRICT_SELECT_OFF")
        pc = cat_collection(p.work, "PRINT", create=False) if p.work else None
        shown = list(pc.objects) if pc else []
        act = context.view_layer.objects.active
        if act is not None and act not in shown:
            shown.append(act)
        for o in shown:
            if "spp_wall_wall_mm" not in o:
                continue
            wall, line = o["spp_wall_wall_mm"], o["spp_wall_line_mm"]
            col = box.column(align=True)
            col.label(text=str(o.get("spp_print_name", o.name)))
            col.label(text=f"Thinnest {o['spp_wall_thinnest_mm']:.2f} mm, "
                           f"typical {o['spp_wall_typical_mm']:.2f} mm")
            col.label(text=f"Red, under {line:.2f} mm (one line): "
                           f"{o['spp_wall_under_line_pct']:.1f}%")
            col.label(text=f"Red + orange, under {wall:.2f} mm: "
                           f"{o['spp_wall_under_wall_pct']:.1f}%")
            col.label(text=f"Yellow: under {wall * 2:.2f} mm, thin but prints")
            is_solid = ("spp_print_name" in o and "hollow" not in
                        str(o["spp_print_name"])) or o.get("spp_manifold")
            if is_solid and o["spp_wall_skin_pct"] > 30.0:
                warn = box.column(align=True)
                warn.alert = True
                warn.label(text=f"{o['spp_wall_skin_pct']:.0f}% is thin skin: the", icon="ERROR")
                warn.label(text="inside was not filled. Raise")
                warn.label(text=("'7. Seal gaps up to'" if o.get("spp_manifold")
                                 else "'8. Seal gaps up to'") + " and rebuild.")

        box = l.box()
        box.label(text="10. Colours (multi-filament)")
        step(box, "do_colors", "spp.color_model")
        box.prop(p, "color_target")
        box.prop(p, "n_filaments")
        box.prop(p, "color_from")
        box.operator("spp.scan_colors", icon="VIEWZOOM")
        if len(p.color_groups):
            col = box.column(align=True)
            for i, fl in enumerate(p.filaments[:p.n_filaments]):
                col.prop(fl, "color", text=f"Filament {i + 1}")
            col = box.column(align=True)
            col.label(text="Ship area, group, filament number:")
            for g in p.color_groups:
                row = col.row(align=True)
                if p.color_from == "SHADER":
                    sw = row.row(align=True)
                    sw.enabled = False
                    sw.scale_x = 0.3
                    sw.prop(g, "color", text="")
                row.label(text=f"{g.area_pct:.0f}%  {g.name}")
                sub = row.row(align=True)
                sub.alert = g.filament > p.n_filaments
                sub.scale_x = 0.45
                sub.prop(g, "filament", text="")
        box.operator("spp.export_obj", icon="EXPORT")

        box = l.box()
        box.label(text="11. Slicer check (Bambu Studio)")
        box.operator("spp.slice_check", icon="MOD_LINEART")
        box.operator("spp.slice_file_check", icon="FILE_TICK")
        box.operator("spp.export_bambu_project", icon="EXPORT")
        on = view_is_on(context, "SLICE")
        box.operator("spp.toggle_view", icon="HIDE_ON" if on else "HIDE_OFF",
                     text="Back to Normal Colours" if on else "Show Slicer View"
                     ).mode = "SLICE"
        if on:
            box.label(text="Pink = does not print, red = starts in mid-air.")
            box.label(text="Tab into Edit Mode:")
            box.label(text="those faces are selected.")
        box.prop(p, "slicer_path")
        cur = bambu_current_presets()
        for prop, now in (("slicer_printer", cur[0]), ("slicer_process", cur[1]),
                          ("slicer_filament", cur[2])):
            box.prop(p, prop)
            if not getattr(p, prop) and now:
                box.label(text="   now: " + now)
        row = box.row()
        row.prop(p, "slicer_arachne")
        box.prop(p, "slicer_close_seams_mm")
        if _MARK_OPTIONS_SHOWN:
            row = box.row()
            row.prop(p, "stamp_on")
            if p.stamp_on:
                row.prop(p, "stamp_size_mm")
            row = box.row()
            row.prop(p, "tag_on")
            row.prop(p, "fingerprint_on")
            box.operator("spp.check_fingerprint", icon="VIEWZOOM")
        _draw_print_position(box, p)
        box.prop(p, "slicer_tol_mm")
        tgt = check_target(context)
        box.label(text="Will check: " + (tgt.name if tgt else "print models"),
                  icon="RESTRICT_SELECT_OFF")
        if tgt is not None and "spp_slice_unprinted_pct" in tgt:
            col = box.column(align=True)
            col.label(text=f"Pink, does not print: "
                           f"{tgt['spp_slice_unprinted_pct']:.2f}% of the surface")
            col.label(text=f"{tgt['spp_slice_faces']:,} faces in "
                           f"{tgt['spp_slice_places']} places (selected)")
            col.label(text=f"Sliced with {tgt['spp_slice_process']}")

        l.operator("spp.purge_removed", icon="TRASH")
        if p.last_report:
            box = l.box()
            box.label(text="Last report")
            for part in p.last_report.split(" | "):
                col = box.column(align=True)
                words, line = part.split(" "), ""
                for wd in words:
                    if len(line) + len(wd) > 42:
                        col.label(text=line)
                        line = wd
                    else:
                        line = (line + " " + wd).strip()
                if line:
                    col.label(text=line)


classes = (
    SPP_ColorGroup, SPP_Filament, SPP_Props, SPP_OT_prepare, SPP_OT_empties, SPP_OT_hidden, SPP_OT_sort,
    SPP_OT_geometry, SPP_OT_modifiers, SPP_OT_run_all, SPP_OT_simple_make, SPP_OT_purge, SPP_OT_manifold, SPP_OT_export_manifold, SPP_OT_build,
    SPP_OT_find_seal7, SPP_OT_find_seal8, SPP_OT_use_recommended_size, SPP_OT_find_res7,
    SPP_OT_find_reduce7, SPP_OT_auto7, SPP_OT_install_manifold,
    SPP_OT_check, SPP_OT_slice_check, SPP_OT_slice_file_check,
    SPP_OT_export_bambu_project, SPP_OT_toggle_mark_options, SPP_OT_check_fingerprint,
    SPP_OT_import_bambu_position,
    SPP_OT_reset_print_position, SPP_OT_toggle_view, SPP_OT_heatmap_off, SPP_OT_colors, SPP_OT_scan_colors,
    SPP_OT_export_obj, SPP_OT_export,
    SPP_OT_copy_error_report, SPP_OT_open_issues, SPP_OT_dismiss_error,
    SPP_OT_pick_ship_pose, SPP_OT_cargo_pose,
    SPP_PT_panel,
)


def register():
    for c in classes:
        if issubclass(c, bpy.types.Operator) and hasattr(c, "execute") \
                and c.bl_idname.startswith("spp.") and c not in (
                    SPP_OT_copy_error_report, SPP_OT_open_issues,
                    SPP_OT_dismiss_error, SPP_OT_pick_ship_pose,
                    SPP_OT_cargo_pose):
            _guard_execute(c)
        bpy.utils.register_class(c)
    bpy.types.Scene.spp = bpy.props.PointerProperty(type=SPP_Props)
    kc = bpy.context.window_manager.keyconfigs.addon
    if kc is not None:
        km = kc.keymaps.new(name="3D View", space_type="VIEW_3D")
        kmi = km.keymap_items.new("spp.toggle_mark_options", "M", "PRESS",
                                  ctrl=True, alt=True, shift=True)
        _addon_keymaps.append((km, kmi))


def unregister():
    try:
        p = bpy.context.scene.spp
        if p.print_preview:
            remove_print_preview()
    except Exception:
        pass
    for km, kmi in _addon_keymaps:
        try:
            km.keymap_items.remove(kmi)
        except Exception:
            pass
    _addon_keymaps.clear()
    del bpy.types.Scene.spp
    for c in reversed(classes):
        bpy.utils.unregister_class(c)


if __name__ == "__main__":
    register()
