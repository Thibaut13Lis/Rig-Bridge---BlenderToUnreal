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

The repository ships an **editor plugin** that consumes a `.urb` package
directly — no manual FBX drag-and-drop, no re-authoring of control rigs.

### Install the plugin

Copy the whole folder into your project:

```
unreal/UniversalRigBridgeImporter/  ->  <YourProject>/Plugins/UniversalRigBridgeImporter/
```

The plugin contains an editor **C++ module**, so the project has to be compiled
once after the first install: open `<Project>.sln`, or run
`Build.bat <Project>Editor Win64 Development -Project=<Project>.uproject`.
A Blueprint-only project gets the module compiled the first time it is opened
(the editor offers to rebuild). After that, **Edit > Plugins > Animation >
Universal Rig Bridge Importer** should be enabled.

> The module is needed for one specific reason: Unreal decides whether a dropped
> file is acceptable by asking every `UFactory` which extensions it declares.
> Python cannot add to that list, which is why a pure-Python plugin can only
> offer a menu.

### Drag a package into the Content Browser

Drop `MyProject.urb` onto a Content Browser folder. Unreal accepts the
extension, calls the import, and creates:

```
<Destination>/MyProject.urb            (record asset: source path, contents)
<Destination>/MyProject/               (everything the package contains)
    MyProject_Armature_Skeleton
    MyProject_Armature                 (skeletal mesh)
    A_Idle, B_Jump                     (one AnimSequence per clip)
```

Assets are created in a folder named after the package, so a drop never scatters
assets into a shared folder. Drop it again with *Replace Existing* on and the
same assets are overwritten.

The record asset lists the source path, the destination, the skeletons that
received animations, every created asset, and `ImportSucceeded`.

### Import a package (menu)

**Tools > Universal Rig Bridge** holds two entries:

- **Import .urb Package...** — asks for a package with the native Windows file
  dialog, imports it into `/Game/UniversalRigBridge`, and reports every clip
  with its verification error.
- **Inspect .urb Package...** — the contents and validation report, without
  creating any asset.

Both are registered by `Content/Python/init_unreal.py` at editor startup. They
use native Windows dialogs only: Tk is deliberately avoided because its event
loop fights the editor's own and has crashed the editor from inside the Python
process (`Abort signal received`).

After importing, the result window lists every created clip with its verification
error (`1.00e-06 cm` means the engine reproduces the package exactly). Clips that
were skipped because they already exist are reported as *Skipped*, not as a
failure. A mesh whose FBX holds no geometry is reported as a warning instead of
failing silently — see *Troubleshooting*.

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

### Control Rig

Each imported rig also gets a Control Rig asset that reproduces the Blender
control rig, so the skeleton can be posed in Unreal the way it is posed in
Blender.

- **Controls** are the bones the addon classified as controls, placed at their
  Blender rest position with the Blender parenting. Bones that a constraint
  drives are relays, not animator handles, so they are left out.
- **Control parenting walks through the relays** instead of stopping at them. A
  control whose Blender parent is a relay is attached to the nearest ancestor
  that is a real control, and a chain owned by an IK constraint hands its
  descendants to that IK control. Without this, the fingers hang off the hand
  relay, so releasing the relay would leave them at the origin: they would no
  longer follow the hand control. With it, the fingers stay under the IK hand
  and a bent finger still moves only itself.
- **No hand-holding.** The rig is generated from the package metadata
  (`metadata/bones.json` and `metadata/constraints.json`), never from bone
  names.
- **Bones follow controls** through `delta = control × control_rest⁻¹`, then
  `bone = delta × bone_rest`, so the rest pose is exact and the skeleton's unit
  scale is preserved.
- **Limbs** recorded as two-bone IK keep solving as IK: a hand or foot control
  moves the whole chain. The pole control steers the bend plane.
- **Limb roll is restored after the solve.** Unreal's two-bone solver starts the
  second bone from the first bone's rotation and never gives it its own rest
  roll back, so the forearm and the calf come out twisted (6° and 2° on the test
  rig) even though positions are exact. The generator measures that constant
  offset and re-applies it with an `OffsetTransform`, post-multiplied and without
  propagating to children, so the hinge axis matches the rest pose in every pose.
- **Several rigs in one package** each get their own Control Rig, one per
  skeletal mesh.

Generation is best effort: a package without control bones, or a rig that
cannot be built, is imported without a Control Rig and the import still
succeeds. The import report lists the rigs under `Control Rigs:`.

The graph is authored node by node in isolation and imported in one batch,
including its links, because Unreal's graph API slows down as the graph grows
(a single link costs ~120 ms at 300 nodes). That keeps rig generation around
27 s for a 77-control rig; most of an import is Unreal's own FBX build.

## Troubleshooting

**Unreal says `Unknown extension 'urb'`.** The plugin's C++ module is not loaded.
Enable the plugin and rebuild the project; a Python-only plugin cannot make
Unreal accept a new extension.

**The drop creates only the record asset, no mesh.** The package lists a mesh
whose FBX contains no geometry. `urb_inspect` shows the mesh entries; the
importer logs *"produced no geometry; the FBX payload is empty"*. Re-export from
Blender. This used to happen silently when a mesh was hidden in the viewport —
Blender's FBX exporter drops hidden objects and still reports success. The
exporter now unhides objects for the duration of the export, restores their
state afterwards, and raises an error instead of writing an empty FBX.

**No animations in a package.** The manifest lists `"animations": []`, which
means nothing was selected in **Animation Manager** at export time. Clips are
exported only when they are ticked in that panel.

**A clip animates a bone the skeleton does not have.** Unreal's FBX import
sanitises bone names (`upper_arm.L` becomes `upper_arm_L`), and the importer
matches on the sanitised form. Bones that still cannot be matched are listed in
a warning and their tracks are skipped, so the rest of the clip still applies.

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
  UniversalRigBridgeImporter.uplugin   plugin descriptor (editor module)
  Source/UniversalRigBridgeImporter/   native factory that claims .urb
  Content/Python/urb_importer.py       reads .urb, imports FBX + AnimSequences
  Content/Python/urb_controlrig.py     builds the Control Rig from package metadata
  Content/Python/urb_verify.py         compares an import against its package
  Content/Python/urb_tool.py           Tools menu, file dialog, result report
  Content/Python/init_unreal.py        registers the menu at editor startup
```

Analysis produces plain Python dictionaries; the UI caches them in scene
properties, and the exporter consumes the same data, so what the panels show is
what gets written.
