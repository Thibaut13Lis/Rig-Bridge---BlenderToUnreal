"""Universal Rig Bridge — Unreal package importer.

Reads a ``.urb`` package written by the Blender add-on and imports it into the
project:

* ``meshes/*.fbx``  ->  skeletal mesh assets (via the editor's FBX import)
* ``animations/*.urbanim``  ->  ``UAnimSequence`` assets bound to that skeleton
* ``manifest.json`` / ``skeleton.json``  ->  validation against the imported mesh

Usage (from the Unreal Editor Python console or a commandlet)::

    import urb_importer
    urb_importer.import_package(r"D:/Exports/MyProject.urb")

    # or with options
    urb_importer.import_package(
        r"D:/Exports/MyProject.urb",
        destination="/Game/Characters/Hero",
        replace=True,
    )

Everything runs through reflected editor APIs, so the plugin needs no C++ build.
"""

from __future__ import annotations

import json
import os
import struct
import tempfile
import zipfile
from dataclasses import dataclass, field

try:  # The decoder is importable outside the editor for package inspection.
    import unreal
except ImportError:  # pragma: no cover - only hit when running plain Python.
    unreal = None

URBANIM_MAGIC = b"URBANIM\0"
URBANIM_HEADER = struct.Struct("<8sHHIIIIfffI")
URBANIM_SAMPLE = struct.Struct("<10f")


class UrbImportError(RuntimeError):
    pass


# --------------------------------------------------------------------- reading


@dataclass
class UrbAnimation:
    """One decoded .urbanim clip."""

    name: str
    fps: float
    start_frame: float
    end_frame: float
    bone_order: list
    samples: list  # list[dict[bone, (loc, quat_wxyz, scale)]]
    root_motion: list = field(default_factory=list)
    root_motion_bone: str = ""
    root_motion_removed_from_pose: bool = False
    timestamps: list = field(default_factory=list)
    source: str = ""
    armature: str = ""

    @property
    def duration_seconds(self):
        if len(self.timestamps) > 1:
            return float(self.timestamps[-1]) - float(self.timestamps[0])
        return (self.end_frame - self.start_frame) / max(1e-6, self.fps)

    @property
    def has_root_motion(self):
        return bool(self.root_motion)

    @property
    def sparse_bones(self):
        """True when some samples lack a bone listed in the bone table.

        A track with missing samples cannot be written as a full key array, so
        the importer has to either pad it or refuse the clip.
        """
        expected = set(self.bone_order)
        for sample in self.samples:
            if set(sample) != expected:
                return True
        return False


def read_urbanim(data):
    """Decode one .urbanim payload. Mirrors tools/urb_inspect.py."""
    if len(data) < URBANIM_HEADER.size:
        raise UrbImportError("animation payload is shorter than its header")
    (magic, version, _flags, header_size, bone_count, sample_count,
     json_length, fps, start_frame, end_frame, _reserved) = URBANIM_HEADER.unpack_from(data, 0)
    if magic != URBANIM_MAGIC:
        raise UrbImportError("not a .urbanim payload (bad magic)")
    if version != 1:
        raise UrbImportError(f"unsupported .urbanim version {version}")

    offset = header_size
    embedded = struct.unpack_from("<I", data, offset)[0]
    offset += 4
    if embedded != json_length:
        raise UrbImportError(f"header length mismatch: {embedded} != {json_length}")
    header = json.loads(data[offset:offset + json_length].decode("utf-8"))
    offset += json_length

    bone_order = []
    for _ in range(bone_count):
        length = struct.unpack_from("<I", data, offset)[0]
        offset += 4
        bone_order.append(data[offset:offset + length].decode("utf-8"))
        offset += length

    samples = []
    for _ in range(sample_count):
        frame = {}
        for bone in bone_order:
            values = URBANIM_SAMPLE.unpack_from(data, offset)
            offset += URBANIM_SAMPLE.size
            frame[bone] = (values[0:3], values[3:7], values[7:10])
        samples.append(frame)

    root_motion = []
    if offset < len(data):
        present = data[offset]
        offset += 1
        if present:
            for _ in range(sample_count):
                values = URBANIM_SAMPLE.unpack_from(data, offset)
                offset += URBANIM_SAMPLE.size
                root_motion.append((values[0:3], values[3:7], values[7:10]))

    if offset != len(data):
        raise UrbImportError(
            f"decoder consumed {offset} of {len(data)} bytes; the file may be truncated"
        )

    return UrbAnimation(
        name=header.get("name") or "Animation",
        fps=float(fps),
        start_frame=float(start_frame),
        end_frame=float(end_frame),
        bone_order=bone_order,
        samples=samples,
        root_motion=root_motion,
        root_motion_bone=header.get("root_motion_bone") or "",
        root_motion_removed_from_pose=bool(header.get("root_motion_removed_from_pose", False)),
        timestamps=list(header.get("timestamps") or []),
        source=header.get("source", ""),
        armature=header.get("armature", ""),
    )


@dataclass
class UrbPackage:
    path: str
    manifest: dict
    skeleton: dict
    animations: list
    mesh_entries: list

    @property
    def package_name(self):
        return self.manifest.get("package_name") or os.path.splitext(os.path.basename(self.path))[0]


def read_package(package_path):
    """Open a .urb package and decode it without touching the editor."""
    if not os.path.isfile(package_path):
        raise UrbImportError(f"package not found: {package_path}")
    try:
        with zipfile.ZipFile(package_path) as archive:
            names = set(archive.namelist())
            if "manifest.json" not in names:
                raise UrbImportError("package has no manifest.json")
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
            skeleton = {}
            if "skeleton.json" in names:
                skeleton = json.loads(archive.read("skeleton.json").decode("utf-8"))
            animations = []
            for entry in sorted(names):
                if entry.startswith("animations/") and entry.endswith(".urbanim"):
                    animations.append(read_urbanim(archive.read(entry)))
            meshes = sorted(name for name in names if name.startswith("meshes/") and name.endswith(".fbx"))
    except zipfile.BadZipFile as error:
        raise UrbImportError(f"package is not a valid archive: {error}") from error
    return UrbPackage(
        path=package_path,
        manifest=manifest,
        skeleton=skeleton,
        animations=animations,
        mesh_entries=meshes,
    )


# ------------------------------------------------------------------- importing


def _extract(package_path, destination):
    """Extract the package into a scratch folder and return its path."""
    with zipfile.ZipFile(package_path) as archive:
        archive.extractall(destination)
    return destination


def _log(message, warning=False):
    if warning:
        unreal.log_warning(f"[URB] {message}")
    else:
        unreal.log(f"[URB] {message}")


def _bone_names_of(mesh):
    """Bone names of a skeletal mesh in the order Unreal stores them.

    ``USkeleton`` does not expose a bone-name array to Python; the reference
    pose does, and it is in skeleton index order.
    """
    skeleton = mesh.skeleton
    if skeleton is None:
        raise UrbImportError(f"skeletal mesh {mesh.get_name()} has no skeleton")
    names = list(skeleton.get_reference_pose().get_bone_names())
    if not names:
        raise UrbImportError(f"skeleton {skeleton.get_name()} exposes no bones")
    return [str(name) for name in names]


def _normalize_bone_name(name):
    """Unreal sanitises bone names on FBX import: ``upper_arm.L`` -> ``upper_arm_L``.

    Any character that is not a letter, digit or underscore becomes an
    underscore, which is what the FBX importer does to Blender's dotted names.
    """
    cleaned = "".join(
        character if character.isalnum() or character == "_" else "_" for character in name
    )
    return cleaned.casefold()


def _find_bone_order(skeleton_bones, animation):
    """Map package bone names onto the skeleton, preserving hierarchy order.

    Matching is case- and punctuation-insensitive so Blender's ``.L``/``.R``
    suffixes still line up with Unreal's sanitised bone names.
    """
    lookup = {}
    for name in skeleton_bones:
        lookup.setdefault(_normalize_bone_name(name), name)
    ordered = []
    missing = []
    for bone in animation.bone_order:
        resolved = lookup.get(_normalize_bone_name(bone))
        if resolved is None:
            missing.append(bone)
        else:
            ordered.append((bone, resolved))
    return ordered, missing


def _pose_scale(skeleton_bones, reference_pose, animation, ordered):
    """Factor between the package's centimetres and the skeleton's local units.

    The package stores every translation in centimetres, but Unreal keeps bone
    local translations in the skeleton's own units and expresses the
    metre/centimetre difference through a scale on the root bone.  Deriving the
    factor from the rest pose keeps the importer correct whether the FBX was
    exported at 1 or 100 units per bone.
    """
    for bone, target in ordered:
        if bone not in animation.samples[0]:
            continue
        package_location = animation.samples[0][bone][0]
        length = max(abs(component) for component in package_location)
        if length < 1e-6:
            continue
        rest = reference_pose.get_bone_pose(unreal.Name(target)).translation
        rest_length = max(abs(rest.x), abs(rest.y), abs(rest.z))
        if rest_length < 1e-9:
            continue
        return rest_length / length
    return 1.0


def _make_track_data(animation, ordered, scale=1.0):
    """Convert package samples to Unreal's per-bone key arrays.

    Unreal stores a bone track as three parallel arrays (position, quaternion,
    scale), all indexed by key.  Rotations only need re-ordering from
    (w, x, y, z) to (x, y, z, w); positions are converted to the skeleton's
    local unit so they match the rest pose the mesh was imported with.
    """
    positions = {bone: [] for bone, _name in ordered}
    rotations = {bone: [] for bone, _name in ordered}
    scales = {bone: [] for bone, _name in ordered}
    for sample in animation.samples:
        for bone, _name in ordered:
            location, rotation, scale_xyz = sample[bone]
            positions[bone].append(
                unreal.Vector(
                    location[0] * scale, location[1] * scale, location[2] * scale
                )
            )
            rotations[bone].append(
                unreal.Quat(rotation[1], rotation[2], rotation[3], rotation[0])
            )
            scales[bone].append(unreal.Vector(scale_xyz[0], scale_xyz[1], scale_xyz[2]))
    return positions, rotations, scales


def _quat_unreal(rotation_wxyz):
    return unreal.Quat(rotation_wxyz[1], rotation_wxyz[2], rotation_wxyz[3], rotation_wxyz[0])


def _root_motion_keys(reference, root_keys):
    """Bone-0 keys that carry the authored root motion exactly.

    Unreal extracts root motion from skeletal index 0, and the FBX payload puts
    the armature object there.  Bone 0's local transform *is* the component
    transform, so writing ``rest * (R_i * R_0^-1)`` — the root bone's own
    per-frame delta relative to its first pose — reproduces the motion without
    counting the authored root track twice.  ``root_keys`` holds the already
    unit-converted root positions, rotations and scales.
    """
    positions, rotations, scales = root_keys

    def transform_at(index):
        value = unreal.Transform()
        value.translation = positions[index]
        value.rotation = rotations[index]
        value.scale3d = scales[index]
        return value

    first_inverse = unreal.MathLibrary.invert_transform(transform_at(0))
    keys = []
    for index in range(len(positions)):
        delta = unreal.MathLibrary.compose_transforms(
            first_inverse, transform_at(index)
        )
        keys.append(unreal.MathLibrary.compose_transforms(delta, reference))
    return keys


def _root_motion_delta_keys(animation, reference, pose_scale, root_keys):
    """Bone-0 keys built from the package's stored delta.

    Used when the exporter removed root motion from the pose, so the root track
    is static and the animated values only exist in the separate root-motion
    block.  That block stores ``T_0^-1 * T_i``, so the root's true transform is
    ``T_0 * D_i`` and the component key reproducing it while the authored root
    stays frozen at ``T_0`` is ``P_0 * (T_0 * D_i * T_0^-1)``.

    ``compose_transforms(a, b)`` evaluates ``b`` after ``a``, i.e. returns
    ``b * a``, so each step below is written in that order.
    """
    positions, rotations, scales = root_keys

    def root_at(index):
        value = unreal.Transform()
        value.translation = positions[index]
        value.rotation = rotations[index]
        value.scale3d = scales[index]
        return value

    first = root_at(0)
    first_inverse = unreal.MathLibrary.invert_transform(first)
    keys = []
    for location, rotation, motion_scale in animation.root_motion:
        delta = unreal.Transform()
        delta.translation = unreal.Vector(
            location[0] * pose_scale, location[1] * pose_scale, location[2] * pose_scale
        )
        delta.rotation = _quat_unreal(rotation)
        delta.scale3d = unreal.Vector(motion_scale[0], motion_scale[1], motion_scale[2])
        # T_0 * D_i * T_0^-1 : apply T_0^-1, then D_i, then T_0.
        conjugated = unreal.MathLibrary.compose_transforms(first_inverse, delta)
        conjugated = unreal.MathLibrary.compose_transforms(conjugated, first)
        keys.append(unreal.MathLibrary.compose_transforms(conjugated, reference))
    return keys


def _root_motion_target(animation, ordered, skeleton_bones):
    """Skeleton bone whose track Unreal will read as the animation root.

    Returns ``(package_bone, skeleton_bone)``.  Normally the authored root bone
    is already index 0.  When the FBX payload added an armature bone in front of
    it, the root motion is written onto that index-0 bone instead, because the
    engine ignores any other bone for extraction.
    """
    if not animation.has_root_motion or not ordered:
        return "", ""
    package_bone = animation.root_motion_bone or ordered[0][0]
    resolved = next(
        (target for bone, target in ordered if bone == package_bone), ordered[0][1]
    )
    if not skeleton_bones or resolved == skeleton_bones[0]:
        return package_bone, resolved
    return package_bone, skeleton_bones[0]


def _controller_for(sequence):
    """Controller matching the sequence's data model.

    UE 5.8 builds an ``AnimSequence`` with an ``AnimationSequencerDataModel``,
    which only ``UAnimSequencerController`` can drive.  Casting the generic
    ``UAnimDataController`` onto it is a hard engine crash, so ask the sequence
    for its own controller instead of constructing one.
    """
    controller = sequence.get_editor_property("controller")
    if controller is None:
        raise UrbImportError("animation sequence exposes no data controller")
    return controller


def _title(text):
    """FText for the undo bracket."""
    try:
        return unreal.Text(text)
    except TypeError:
        return unreal.Text().from_string(text)


def _apply_root_motion(sequence, animation, root_bone, lock_forced=True):
    """Enable root motion extraction on the sequence.

    The lock type decides what the first frame means for extraction; REF_POSE
    keeps the rig's own rest pose, which matches the Blender authoring.  The
    lock is also forced so a user re-import cannot leave it half-configured.
    """
    if not animation.has_root_motion or not root_bone:
        return
    try:
        sequence.set_editor_property("enable_root_motion", True)
        sequence.set_editor_property("root_motion_root_lock", unreal.RootMotionRootLock.REF_POSE)
        if lock_forced:
            unreal.AnimationLibrary.set_is_root_motion_lock_forced(sequence, True)
    except Exception as error:  # Property names differ between engine versions.
        _log(f"root motion configuration skipped: {error}", warning=True)
        return
    _log(f"'{animation.name}': root motion enabled on '{root_bone}'")


def _import_meshes(package, extracted, destination, replace):
    imported = []
    for entry in package.mesh_entries:
        fbx_path = os.path.join(extracted, entry.replace("/", os.sep))
        if not os.path.isfile(fbx_path):
            _log(f"missing mesh payload {entry}", warning=True)
            continue
        # Skipping up front avoids Interchange reporting a failed import when the
        # same mesh is already in place and replacement was disabled.
        asset_name = os.path.splitext(os.path.basename(entry))[0]
        if not replace and unreal.EditorAssetLibrary.does_asset_exist(
            f"{destination}/{asset_name}"
        ):
            _log(f"mesh '{asset_name}' already exists; skipped (replace disabled)", warning=True)
            continue
        task = unreal.AssetImportTask()
        task.set_editor_property("filename", fbx_path)
        task.set_editor_property("destination_path", destination)
        task.set_editor_property("automated", True)
        task.set_editor_property("replace_existing", bool(replace))
        task.set_editor_property("save", True)
        options = unreal.FbxImportUI()
        options.set_editor_property("import_mesh", True)
        options.set_editor_property("import_as_skeletal", True)
        options.set_editor_property("import_animations", False)
        options.set_editor_property("import_materials", False)
        options.set_editor_property("import_textures", False)
        task.set_editor_property("options", options)
        unreal.AssetToolsHelpers.get_asset_tools().import_asset_tasks([task])
        created = list(task.get_editor_property("imported_object_paths") or [])
        if not created:
            # A package can list a mesh whose FBX holds no geometry (an export
            # that silently failed in Blender).  Say so: otherwise the package
            # looks imported while the rig has no mesh to animate.
            _log(
                f"'{entry}' produced no geometry; the FBX payload is empty. "
                "Re-export the package from Blender.",
                warning=True,
            )
            continue
        imported.extend(created)
        _log(f"imported mesh {entry}")
    return imported


def _find_skeletal_mesh(package, destination, armature=""):
    """Skeletal mesh asset that belongs to ``armature``.

    A package can contain several rigs, each with its own FBX.  The manifest
    names the mesh objects and the armature they were exported from, so the
    right asset can be picked instead of the first one found.
    """
    registry = unreal.AssetRegistryHelpers.get_asset_registry()
    assets = registry.get_assets_by_path(destination, recursive=True)
    meshes = [asset for asset in assets if asset.asset_class_path.asset_name == "SkeletalMesh"]

    wanted = []
    for record in package.manifest.get("meshes", []) or []:
        if armature and record.get("armature") not in ("", armature):
            continue
        entry = record.get("file", "")
        if entry:
            # Unreal names the asset after the FBX file, not after the mesh.
            wanted.append(os.path.splitext(os.path.basename(entry))[0])
        if record.get("armature"):
            wanted.append(record["armature"])
        if record.get("name"):
            wanted.append(record["name"])
    if not wanted:
        wanted = [
            record.get("armature", "")
            for record in package.skeleton.get("skeletons", [])
            if not armature or record.get("armature") == armature
        ]
        wanted = [name for name in wanted if name]

    for name in wanted:
        for asset in meshes:
            if asset.asset_name == name:
                mesh = asset.get_asset()
                if mesh is not None:
                    return mesh
    # FBX/Interchange can rename the asset; fall back to a prefix match.
    for name in wanted:
        for asset in meshes:
            mesh = asset.get_asset()
            if mesh is not None and name in mesh.get_name():
                return mesh

    if len(meshes) == 1:
        return meshes[0].get_asset()
    if meshes:
        _log(
            f"{len(meshes)} skeletal meshes found"
            + (f" for armature '{armature}'" if armature else "")
            + "; using the first",
            warning=True,
        )
        return meshes[0].get_asset()
    return None


def _mesh_for_armature(package, destination, armature, cache):
    """Mesh asset for one armature, memoised across the package's clips."""
    key = armature or ""
    if key in cache:
        return cache[key]
    mesh = _find_skeletal_mesh(package, destination, armature)
    cache[key] = mesh
    return mesh


def _import_animations(package, mesh, destination, replace, mesh_for_armature=None):
    """Create one AnimSequence per clip on the skeleton of that clip's rig."""
    created = []
    mesh_for_armature = mesh_for_armature or (lambda armature: mesh)
    default_bones = _bone_names_of(mesh)
    bone_cache = {"": default_bones}
    for animation in package.animations:
        target_mesh = mesh_for_armature(animation.armature) or mesh
        cache_key = animation.armature or ""
        if cache_key not in bone_cache:
            bone_cache[cache_key] = _bone_names_of(target_mesh)
        skeleton_bones = bone_cache[cache_key]
        skeleton = target_mesh.skeleton
        ordered, missing = _find_bone_order(skeleton_bones, animation)
        if missing:
            _log(
                f"'{animation.name}': {len(missing)} track(s) not in the skeleton "
                f"and will be skipped: {', '.join(missing[:6])}",
                warning=True,
            )
        if not ordered:
            _log(f"'{animation.name}' skipped: no matching bones", warning=True)
            continue

        asset_name = _sanitize_asset_name(animation.name)
        asset_path = f"{destination}/{asset_name}"
        existing = unreal.EditorAssetLibrary.does_asset_exist(asset_path)
        if existing and not replace:
            _log(f"'{asset_name}' already exists; skipped (replace disabled)", warning=True)
            continue
        if existing:
            unreal.EditorAssetLibrary.delete_asset(asset_path)

        factory = unreal.AnimSequenceFactory()
        factory.set_editor_property("target_skeleton", skeleton)
        tools = unreal.AssetToolsHelpers.get_asset_tools()
        sequence = tools.create_asset(asset_name, destination, unreal.AnimSequence, factory)
        if sequence is None:
            _log(f"could not create animation asset '{asset_name}'", warning=True)
            continue

        controller = _controller_for(sequence)
        fps = max(1.0, float(animation.fps or 30.0))
        key_count = len(animation.samples)
        # Unreal's frame count is a number of *intervals*; a clip with N keys
        # spans N-1 intervals.  Passing N produces N+1 keys and stretches the
        # clip by one frame, so the last pose would arrive late.
        interval_count = max(0, key_count - 1)
        controller.open_bracket(_title(f"Import {asset_name}"))
        controller.set_frame_rate(unreal.FrameRate(int(round(fps)), 1))
        controller.set_number_of_frames(unreal.FrameNumber(interval_count))

        reference_pose = skeleton.get_reference_pose()
        # The package is in centimetres; the imported skeleton may keep bone
        # locals in metres, with the 100x difference on the root bone's scale.
        # Derive the factor from the rest pose instead of assuming either unit.
        pose_scale = _pose_scale(skeleton_bones, reference_pose, animation, ordered)
        positions, rotations, scales = _make_track_data(animation, ordered, pose_scale)
        root_package, root_target = _root_motion_target(animation, ordered, skeleton_bones)
        root_reference = ""
        root_handled = False
        # Packages exported without root motion have no root track at all; only
        # look the keys up when there is one to place.
        if root_target:
            root_reference = next(
                (target for bone, target in ordered if bone == root_package), ""
            )
            root_keys = (positions[root_package], rotations[root_package], scales[root_package])

        # Root motion is extracted from skeletal index 0 only, and the engine
        # looks at the *first* track in the data model.  The FBX payload often
        # inserts an armature bone at index 0, so that bone's track has to be
        # created before anything else and carry the authored root motion; the
        # authored root's own track is then frozen so the motion is not applied
        # twice.
        if root_target and root_target != root_reference:
            reference = reference_pose.get_bone_pose(unreal.Name(root_target))
            if animation.root_motion_removed_from_pose:
                keys = _root_motion_delta_keys(animation, reference, pose_scale, root_keys)
            else:
                keys = _root_motion_keys(reference, root_keys)
            controller.add_bone_curve(unreal.Name(root_target))
            controller.set_bone_track_keys(
                unreal.Name(root_target),
                [key.translation for key in keys],
                [key.rotation for key in keys],
                [key.scale3d for key in keys],
            )
            # Hold the authored root at its first pose; its motion now lives on
            # the component bone that Unreal actually reads.
            controller.add_bone_curve(unreal.Name(root_reference))
            controller.set_bone_track_keys(
                unreal.Name(root_reference),
                [root_keys[0][0]] * key_count,
                [root_keys[1][0]] * key_count,
                [root_keys[2][0]] * key_count,
            )
            root_handled = True
        elif root_target and animation.root_motion_removed_from_pose:
            # The root bone already is index 0; rebuild its animated track from
            # the stored delta because the exported pose is static.
            reference = reference_pose.get_bone_pose(unreal.Name(root_target))
            keys = _root_motion_delta_keys(animation, reference, pose_scale, root_keys)
            controller.add_bone_curve(unreal.Name(root_target))
            controller.set_bone_track_keys(
                unreal.Name(root_target),
                [key.translation for key in keys],
                [key.rotation for key in keys],
                [key.scale3d for key in keys],
            )
            root_handled = True

        for bone, target in ordered:
            if root_handled and target in (root_target, root_reference):
                continue
            controller.add_bone_curve(unreal.Name(target))
            controller.set_bone_track_keys(
                unreal.Name(target),
                positions[bone],
                rotations[bone],
                scales[bone],
            )
        controller.close_bracket()

        _apply_root_motion(sequence, animation, root_target or root_reference)
        unreal.EditorAssetLibrary.save_loaded_asset(sequence)
        created.append(sequence)
        _log(
            f"imported '{asset_name}': {key_count} keys, {len(ordered)} bones, "
            f"{animation.duration_seconds:.3f}s at {fps:g} fps"
        )
    return created


def _sanitize_asset_name(name):
    cleaned = "".join(character if character.isalnum() or character in "_-" else "_" for character in name)
    cleaned = cleaned.strip("_") or "Animation"
    if cleaned[0].isdigit():
        cleaned = "A_" + cleaned
    return cleaned


def _generate_control_rigs(package, extracted, destination, replace, cache):
    """Create one Control Rig per rig recorded in the package."""
    try:
        from . import urb_controlrig
    except ImportError:
        try:
            import urb_controlrig
        except ImportError as error:
            _log(f"Control Rig module unavailable: {error}", warning=True)
            return []
    rigs = []
    seen = set()
    for record in package.skeleton.get("skeletons", []) or []:
        armature = record.get("armature") or ""
        key = armature or ""
        if key in seen:
            continue
        seen.add(key)
        mesh = _mesh_for_armature(package, destination, armature, cache)
        if mesh is None:
            continue
        # Several armatures can resolve to the same mesh when only one FBX
        # payload exists; one Control Rig per mesh is enough.
        mesh_key = mesh.get_path_name()
        if mesh_key in seen:
            continue
        seen.add(mesh_key)
        name = f"{package.package_name}_{armature}" if armature else package.package_name
        try:
            rig = urb_controlrig.generate(
                mesh,
                extracted,
                package.manifest,
                armature,
                destination,
                name,
                replace,
            )
        except Exception as error:  # noqa: BLE001 - never fail the import
            _log(f"Control Rig generation failed: {error}", warning=True)
            rig = None
        if rig is not None:
            rigs.append(rig.get_name())
    if rigs:
        _log(f"control rigs: {', '.join(rigs)}")
    return rigs


def import_package(package_path, destination="/Game/UniversalRigBridge", replace=True, control_rig=True):
    """Import a .urb package. Returns a summary dictionary."""
    package = read_package(package_path)
    destination = destination.rstrip("/")
    scratch = tempfile.mkdtemp(prefix="urb-import-")
    try:
        extracted = _extract(package_path, scratch)
        meshes = _import_meshes(package, extracted, destination, replace)
        cache = {}
        mesh = _mesh_for_armature(package, destination, "", cache)
        if mesh is None:
            raise UrbImportError(
                f"no skeletal mesh found in {destination}; import the FBX payload first"
            )
        animations = _import_animations(
            package,
            mesh,
            destination,
            replace,
            mesh_for_armature=lambda armature: _mesh_for_armature(
                package, destination, armature, cache
            ),
        )
        skeletons = []
        for sequence in animations:
            skeleton = sequence.get_skeleton()
            if skeleton is not None and skeleton.get_name() not in skeletons:
                skeletons.append(skeleton.get_name())
        # A package without animations still has a rig, and the caller needs to
        # know which skeleton received the mesh.  Collect them from the meshes.
        if not skeletons:
            for armature_name in package.skeleton.get("skeletons", []) or []:
                candidate = _mesh_for_armature(
                    package, destination, armature_name.get("armature", ""), cache
                )
                skeleton = candidate.skeleton if candidate is not None else None
                if skeleton is not None and skeleton.get_name() not in skeletons:
                    skeletons.append(skeleton.get_name())
        result = {
            "package": package_path,
            "destination": destination,
            "skeleton": mesh.skeleton.get_name() if mesh.skeleton else "",
            "skeletons": skeletons,
            "meshes": meshes,
            "animations": [sequence.get_name() for sequence in animations],
            "control_rigs": [],
        }
        if control_rig:
            result["control_rigs"] = _generate_control_rigs(
                package, extracted, destination, replace, cache
            )
        _log(
            f"imported '{package.package_name}': {len(animations)} animation(s), "
            f"target skeleton {', '.join(skeletons) or result['skeleton']}"
        )
        return result
    finally:
        import shutil

        shutil.rmtree(scratch, ignore_errors=True)


if __name__ == "__main__":
    import sys

    arguments = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    if not arguments:
        raise SystemExit("usage: urb_importer.py <package.urb> [destination]")
    target = arguments[0]
    folder = arguments[1] if len(arguments) > 1 else "/Game/UniversalRigBridge"
    import_package(target, folder)
