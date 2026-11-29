# Universal Rig Bridge

A Blender add-on that analyses a rig, bakes what Blender evaluates, and exports
Unreal-ready assets as a single compressed `.urb` package. The rig itself is
never rebuilt in Unreal: constraints, drivers and control bones are evaluated in
Blender, and only the resulting skeleton, animation samples and skinned meshes
are exported.

Supported target: **Blender 5.0+** with the bundled FBX exporter,
**Unreal Engine 5.4 – 5.8** (5.8 tested).

## Install

1. Zip the `UniversalRigBridge` folder (the folder, not the repository — a
   ready-made archive is in `dist/`).
2. In Blender: **Edit › Preferences › Add-ons › Install…**, pick the zip.
3. Enable **Universal Rig Bridge**.
4. In the 3D viewport press `N` and open the **UNIVERSAL RIG BRIDGE** tab.

## Workflow

1. **Project Settings** — set the project name, export folder and target engine
   version. Defaults are Unreal 5.8, Unreal Compatible axes, URB Package format
   and automatic unit scale (metres → centimetres).
2. **Rig Analysis** — run **Analyze Rig**. The add-on inspects armatures,
   constraints, drivers, meshes, weights and animations, then reports problems.
3. **Bone Hierarchy** — review how bones were classified. Classification uses
   evidence (deform flag, vertex weights, hierarchy, constraints, targets), not
   names. A manual classification changes metadata only.
4. **Constraint Analysis** — each constraint is `SUPPORTED` (no runtime effect
   left), `BAKED` (evaluated into samples) or `UNSUPPORTED` (cannot be
   guaranteed). Baking is not assumed from the constraint type; the dependency
   graph is evaluated.
5. **Animation Manager** — pick clips, ranges and sampling. Actions (including
   layered actions with multiple slots), NLA strips and the scene range are all
   discovered automatically.
6. **Export** — writes the package and a validation report.

Nothing in the scene is modified: actions, weights, modifiers, selection,
frame, active action/slot and NLA mute states are restored even if the bake
fails.

## Sampling modes

| Mode | Behaviour |
| --- | --- |
| Every Frame | One sample per scene frame. Most accurate, largest files. |
| Custom FPS | Resamples at a fixed rate while preserving the clip's real duration. |
| Frame Interval | One sample every *N* frames, evenly spaced. |
| Adaptive | Keeps only the keys needed to stay inside the translation/rotation/scale tolerances, then reports the measured error. |

Exported timestamps always describe real seconds, so a clip sampled at 15 fps
has the same duration as the same clip sampled at 30 fps.

## Package contents

```
manifest.json                     package identity, contents, unit scale, axes
skeleton.json                     reference skeleton(s) in Unreal space
animations/*.urbanim              binary baked animation
animations/animations_index.json  human-readable clip index
meshes/*.fbx                      skinned meshes with the armature
metadata/bones.json               classification and rest data per bone
metadata/constraints.json         constraint categories, reasons, dependencies
metadata/drivers.json             driver summary
metadata/rig_analysis.json        full analysis payload
validation/export_report.json     issues, weight checks, export notes
```

### Skeleton and animation convention

Bone locals are stored **parent-relative to the nearest exported ancestor** — the
same rule Unreal uses when composing `Local * ParentComponentSpace`. If a
non-deform control bone is dropped, its deform children are re-parented in the
export so animation tracks and the skeleton always agree.

Rotations are quaternions ordered `w, x, y, z`. Translations are in centimetres
when **Unreal Compatible** is selected, with `X_unreal = -Y_blender`,
`Y_unreal = X_blender` and shared `Z`.

### `.urbanim` binary layout

All values little-endian.

| Field | Type |
| --- | --- |
| magic `URBANIM\0` | 8 bytes |
| version, flags | u16, u16 |
| header size, bone count, sample count | u32 ×3 |
| fps, start frame, end frame | f32 ×3 |
| header JSON length | u32 |
| header JSON | UTF-8 (timestamps, source frames, bone order, source) |
| bone table | length-prefixed UTF-8 names |
| samples | `sample_count × bone_count × 10 × f32` (T3, Q4, S3) |
| root motion | u8 flag, then `sample_count × 10 × f32` |

`tools/urb_inspect.py` is a dependency-free reference decoder:

```
python tools/urb_inspect.py MyProject.urb
python tools/urb_inspect.py MyProject.urb --animation Walk --frames 3
```

It also runs through Blender's Python if CPython is unavailable:

```
blender.exe -b --python tools/urb_inspect.py -- MyProject.urb
```

## Importing in Unreal

The repository ships an **editor Python plugin** that consumes a `.urb` package
directly — no C++ build, no manual FBX drag-and-drop, no re-authoring of control
rigs.

### Install the plugin

Copy the whole folder into your project:

```
unreal/UniversalRigBridgeImporter/  ->  <YourProject>/Plugins/UniversalRigBridgeImporter/
```

Restart the editor and confirm **Universal Rig Bridge Importer** is enabled under
*Edit > Plugins > Scripting*. The plugin only ships Content, so enabling it is
enough; nothing needs compiling.

### Import a package (menu)

Once the plugin is enabled, **Tools > Universal Rig Bridge** holds two entries:

- **Import .urb Package...** — opens a window right away. Type or paste the
  package path, or use **Browse...**; the window previews the contents and
  validation report as soon as the path is valid, and **Import** stays disabled
  until then. Choose the destination folder, then press Import.
- **Inspect .urb Package...** — the same report, without creating any asset.

Both entries are registered by the plugin's `Content/Python/init_unreal.py` at
editor startup, so nothing has to be typed.

The window is pumped by the editor's own tick instead of owning the main thread,
so Unreal keeps responding while it is open. The package path field is there for
the same reason: the Windows file dialog is modal, so **Browse...** is only used
when you click it. The dialogs use the Windows common
file dialog and a small review window; the bundled interpreter already ships
with everything they need.

> `.urb` is a package, not an Unreal asset format, so dragging it into the
> Content Browser does nothing. Use the menu entries above.

After importing, the result window lists every created clip with its verification
error (`1.00e-06 cm` means the engine reproduces the package exactly). Clips that
were skipped because they already exist are reported as *Skipped*, not as a
failure.

If a window cannot open, `urb_tool` locates the engine's bundled Tcl scripts by
absolute path (the editor reports a relative `sys.prefix`, so Tk otherwise fails
with "Can't find a usable init.tcl") and falls back to a native Windows message
box when Tk is genuinely unavailable.

### Import from Python

The same work is available from the editor's Python console (*Window > Developer
Tools > Output Log*, switch the input mode to **Python**):

```python
import urb_importer
urb_importer.import_package(r"D:/Exports/MyProject.urb")

# or with options
urb_importer.import_package(
    r"D:/Exports/MyProject.urb",
    destination="/Game/Characters/Hero",
    replace=True,
)
```

The importer unpacks the package, imports the FBX as a skeletal mesh, creates one
`AnimSequence` per `.urbanim` clip on that skeleton, and sets up root motion when
the clip carries it. It returns a summary dict with the created asset paths.

`urb_tool.run_import(path, destination, replace=True, verify=True)` wraps the
same call and returns `(ok, message)` including verification, which is what the
menu uses.

For unattended runs (CI, asset cooking) use the script commandlet — this is how
the plugin is verified here:

```
UnrealEditor-Cmd.exe <Project>.uproject -run=pythonscript -script=<script>.py ^
  -unattended -nopause -nosplash -nullrhi -stdout
```

`LogPython:` lines in `Saved/Logs/*.log` carry the importer output.

### Verify the import

`urb_verify` re-reads the package and compares it with what the engine evaluates,
independently of how the importer distributed tracks:

```python
import urb_verify
urb_verify.verify(
    "/Game/Characters/Hero/Hero",       # skeletal mesh asset
    "/Game/Characters/Hero/Walk",       # animation sequence asset
    r"D:/Exports/Hero.urb",
)
```

For a package with several clips, pass the clip name as the fourth argument so
the matching `.urbanim` is compared rather than whichever one comes first:

```python
urb_verify.verify(mesh_path, "/Game/Characters/Hero/Run", package, "Run")
```

It checks every bone on every frame (world position and rotation), the clip
length against the package duration, and that root motion extraction starts at
identity and returns the authored displacement. The report is logged as
`[URB] verify OK` or `[URB] verify FAILED`.

### What the importer handles for you

- **Unit scale.** Unreal keeps bone-local translations in metres with the
  ×100 difference on the skeleton's root bone, while the package stores
  centimetres. The importer derives the factor from the imported rest pose
  instead of hardcoding 100, so either FBX scale works.
- **Bone names.** Unreal sanitises dots on FBX import (`upper_arm.L` becomes
  `upper_arm_L`); matching is case- and punctuation-insensitive.
- **Frame count.** `SetNumberOfFrames` takes *intervals*, so a 24-key clip is
  written as 23 — passing 24 produced 25 keys and stretched the clip.
- **Root motion on the component bone.** Unreal extracts root motion from
  skeletal bone 0 only, and the FBX payload puts the Blender armature object
  there. The importer writes the animated root onto that bone and holds the
  authored root bone at its first pose, so the `150 cm` / `45°` delta is
  extracted exactly once (verified across all 24 frames to `8.6e-05 cm`).
- **Clips without root motion.** Those carry no delta block and no root bone
  name; the importer writes a plain per-bone pose and leaves root motion off.
- **Several clips on one rig.** Each `.urbanim` becomes its own `AnimSequence`
  on the same skeleton, so one package can ship a whole animation set.
- **Several rigs in one package.** Every clip records the armature it was baked
  from, and the manifest maps each FBX to that armature. Clips are bound to the
  skeleton of their own rig instead of the first one found.
- **Re-importing.** `replace=False` skips assets that already exist instead of
  failing; `replace=True` (the default) rebuilds them.

## Root motion

Root motion is extracted as a delta relative to the first sample and stored in a
separate block. When **Keep In Pose** is off, the extracted channels are removed
from the root's pose track so Unreal does not apply the displacement twice;
channels you did not extract stay animated in the pose. The package records that
choice (`root_motion_removed_from_pose`) and the importer rebuilds the animated
root from the delta block in that case, so both settings import correctly.

## Tests

```
blender.exe -b --factory-startup --python tests/test_addon.py
blender.exe -b --factory-startup --python tests/test_units.py
blender.exe -b --factory-startup --python tests/test_scene.py
```

`test_addon.py` builds a skinned rig with an IK chain and a `LIMIT_ROTATION`
constraint, analyses it, exports a package, decodes the animation and checks that
the exported locals reconstruct the evaluated pose. It also asserts the baked
spine track actually carries the constraint-clamped motion (0 → 10° → 0 → 10°), so
a silently static bone cannot pass. `test_units.py` covers axis conversion,
coordinate composition, sampling rates, adaptive error bounds, root motion, NLA
export and the standalone decoder. `test_scene.py` covers shared actions across
rigs, per-rig export, deform-only reparenting, object-transform baking,
root-motion-free packages, multi-rig package routing and error handling.

`unreal/UniversalRigBridgeImporter/Content/Python/urb_verify.py` is the Unreal-side
regression check described above; it is run from an editor commandlet.

## Architecture

```
UniversalRigBridge/
  core/       rig, bone, constraint, dependency, animation, mesh analysis
  baking/     sampling, baking orchestration, root motion, drivers
  exporters/  skeleton, animation, binary codec, metadata, package assembly
  utils/      coordinates, matrices, files, naming, logging
  ui/         panels, operators

unreal/UniversalRigBridgeImporter/
  Content/Python/urb_importer.py   reads .urb, imports FBX + AnimSequences
  Content/Python/urb_verify.py     compares an import against its package
  Content/Python/urb_tool.py       Tools menu, file dialog, review window
  Content/Python/init_unreal.py    registers the menu at editor startup
```

Analysis produces plain Python dictionaries; the UI caches them in scene
properties, and the exporter consumes the same data, so what the panels show is
what gets written.
