"""Verify a .urb import inside Unreal against the package's own data.

Run from the Unreal editor's Python console (or a ``pythonscript`` commandlet)
after ``urb_importer.import_package`` has imported a package::

    import urb_verify
    urb_verify.verify(
        "/Game/Hero/Hero",              # skeletal mesh asset path
        "/Game/Hero/Walk",              # animation sequence asset path
        "D:/Exports/Hero.urb",          # the package it came from
    )

The check is deliberately independent of *how* the importer distributed tracks.
It reconstructs, straight from the package, the world transform every bone
should have on every frame — the authored root motion applied once, on top of
the bake's per-bone locals — and compares that with the world transforms the
engine evaluates from the imported sequence.

That catches the failures a key count cannot: root motion applied twice,
centimetres vs metres, or a track written onto the wrong bone.

The module only runs inside Unreal; ``unreal`` is imported at call time so the
file can still be imported elsewhere for linting.
"""

from __future__ import annotations

import os
import sys

POSITION_TOLERANCE_CM = 0.05
ROTATION_TOLERANCE = 1e-3
LENGTH_TOLERANCE = 1e-3


def _identity():
    import unreal

    value = unreal.Transform()
    value.translation = unreal.Vector(0, 0, 0)
    value.rotation = unreal.Quat(0, 0, 0, 1)
    value.scale3d = unreal.Vector(1, 1, 1)
    return value


def _quat_error(first, second):
    """1 - |dot|: 0 for identical or sign-flipped rotations."""
    dot = abs(
        first.x * second.x
        + first.y * second.y
        + first.z * second.z
        + first.w * second.w
    )
    return 1.0 - min(1.0, dot)


def _world_of(sequence, parents, identity, frame, bone):
    """World transform Unreal evaluates for ``bone`` on ``frame``."""
    import unreal

    chain = []
    node = bone
    while node:
        chain.append(node)
        node = parents.get(node, "")
    transform = identity
    for node in reversed(chain):
        if not node:
            continue
        local = unreal.AnimationLibrary.get_bone_pose_for_frame(
            sequence, unreal.Name(node), frame, False
        )
        transform = unreal.MathLibrary.compose_transforms(local, transform)
    return transform


def verify(mesh_path, sequence_path, package_path, animation_name=""):
    """Compare an imported sequence against its package. Returns a report dict.

    ``animation_name`` picks the clip inside a multi-clip package; it defaults to
    the first animation, and the sequence's own name is used as a fallback so the
    right clip is checked even when the package order changes.
    """
    import unreal

    importer_dir = os.path.dirname(os.path.abspath(__file__))
    if importer_dir not in sys.path:
        sys.path.insert(0, importer_dir)
    import urb_importer

    package = urb_importer.read_package(package_path)
    if not package.animations:
        raise RuntimeError(f"{package_path} contains no animation clips to verify")
    animation = None
    for candidate in package.animations:
        if animation_name and candidate.name == animation_name:
            animation = candidate
            break
    if animation is None:
        sequence_stem = os.path.basename(sequence_path).rsplit(".", 1)[0]
        for candidate in package.animations:
            if candidate.name == sequence_stem:
                animation = candidate
                break
    if animation is None:
        if len(package.animations) > 1 and not animation_name:
            raise RuntimeError(
                f"{package_path} contains {len(package.animations)} clips; "
                "pass animation_name to verify one of them"
            )
        animation = package.animations[0]
    mesh = unreal.load_asset(mesh_path)
    sequence = unreal.load_asset(sequence_path)
    if mesh is None:
        raise RuntimeError(f"skeletal mesh not found: {mesh_path}")
    if sequence is None:
        raise RuntimeError(f"animation sequence not found: {sequence_path}")

    skeleton = mesh.skeleton
    reference_pose = skeleton.get_reference_pose()
    skeleton_bones = [str(name) for name in reference_pose.get_bone_names()]
    ordered, _missing = urb_importer._find_bone_order(skeleton_bones, animation)
    pose_scale = urb_importer._pose_scale(skeleton_bones, reference_pose, animation, ordered)
    positions, rotations, scales = urb_importer._make_track_data(
        animation, ordered, pose_scale
    )

    # Patch the pose scale into the reconstruction helper.
    resolved = dict(ordered)
    by_package = [package_bone for package_bone, _ in ordered]
    bone0 = skeleton_bones[0] if skeleton_bones else resolved[by_package[0]]
    rest0 = reference_pose.get_bone_pose(unreal.Name(bone0))

    def sample_local(package_bone, frame):
        location, rotation, scale = animation.samples[frame][package_bone]
        value = unreal.Transform()
        value.translation = unreal.Vector(
            location[0] * pose_scale, location[1] * pose_scale, location[2] * pose_scale
        )
        value.rotation = unreal.Quat(rotation[1], rotation[2], rotation[3], rotation[0])
        value.scale3d = unreal.Vector(scale[0], scale[1], scale[2])
        return value

    root_package = animation.root_motion_bone or by_package[0]
    if animation.root_motion_removed_from_pose and animation.root_motion:
        authored_root = []
        for location, rotation, motion_scale in animation.root_motion:
            delta = unreal.Transform()
            delta.translation = unreal.Vector(
                location[0] * pose_scale, location[1] * pose_scale, location[2] * pose_scale
            )
            delta.rotation = unreal.Quat(rotation[1], rotation[2], rotation[3], rotation[0])
            delta.scale3d = unreal.Vector(motion_scale[0], motion_scale[1], motion_scale[2])
            authored_root.append(
                unreal.MathLibrary.compose_transforms(delta, sample_local(root_package, 0))
            )
    else:
        authored_root = [sample_local(root_package, frame) for frame in range(len(animation.samples))]

    # Engine-side hierarchy (skeleton parents) mapped back to package bones.
    # A root bone's parent comes back as ``Name("None")``, which is truthy and
    # would otherwise be looked up as a real bone.
    engine_parents = {}
    for name in skeleton_bones:
        parent = str(mesh.get_bone_parent(unreal.Name(name)))
        engine_parents[name] = "" if parent in ("", "None") else parent
    package_parent = {}
    for index, package_bone in enumerate(by_package):
        package_parent[package_bone] = by_package[index - 1] if index else ""

    identity = _identity()
    worst_position = 0.0
    worst_rotation = 0.0
    worst_at = ""
    checked = 0
    for frame in range(len(animation.samples)):
        # Expected: P0 * T_i, then each bone's own baked local.
        worlds = {root_package: unreal.MathLibrary.compose_transforms(authored_root[frame], rest0)}
        for package_bone in by_package:
            if package_bone == root_package:
                continue
            parent = package_parent[package_bone]
            worlds[package_bone] = unreal.MathLibrary.compose_transforms(
                sample_local(package_bone, frame), worlds[parent]
            )

        for package_bone in by_package:
            if package_bone == root_package:
                continue
            engine_world = _world_of(
                sequence, engine_parents, identity, frame, resolved[package_bone]
            )
            want = worlds[package_bone].translation
            got = engine_world.translation
            error = max(abs(got.x - want.x), abs(got.y - want.y), abs(got.z - want.z))
            rotation_error = _quat_error(engine_world.rotation, worlds[package_bone].rotation)
            checked += 1
            if error > worst_position:
                worst_position = error
                worst_at = f"{package_bone}@{frame}"
            worst_rotation = max(worst_rotation, rotation_error)

    model = sequence.get_editor_property("data_model_interface")
    expected_length = animation.duration_seconds
    actual_length = model.get_play_length()
    length_error = abs(actual_length - expected_length)

    root_motion = {}
    identity_error = 0.0
    if animation.has_root_motion:
        first = unreal.AnimationLibrary.extract_root_track_transform(sequence, 0.0)
        last = unreal.AnimationLibrary.extract_root_track_transform(sequence, actual_length)
        identity_error = max(
            abs(first.translation.x),
            abs(first.translation.y),
            abs(first.translation.z),
            _quat_error(first.rotation, unreal.Quat(0, 0, 0, 1)),
        )
        root_motion = {
            "enabled": unreal.AnimationLibrary.is_root_motion_enabled(sequence),
            "loop_start_is_identity": identity_error <= ROTATION_TOLERANCE,
            "first_translation": [
                round(first.translation.x, 4),
                round(first.translation.y, 4),
                round(first.translation.z, 4),
            ],
            "last_translation": [
                round(last.translation.x, 4),
                round(last.translation.y, 4),
                round(last.translation.z, 4),
            ],
        }

    ok = (
        worst_position <= POSITION_TOLERANCE_CM
        and worst_rotation <= ROTATION_TOLERANCE
        and length_error <= LENGTH_TOLERANCE
        and identity_error <= ROTATION_TOLERANCE
    )
    report = {
        "ok": ok,
        "sequence": sequence.get_name(),
        "keys": model.get_number_of_keys(),
        "frames": model.get_number_of_frames(),
        "play_length": round(actual_length, 6),
        "expected_length": round(expected_length, 6),
        "length_error": round(length_error, 6),
        "poses_checked": checked,
        "worst_position_error_cm": round(worst_position, 6),
        "worst_rotation_error": round(worst_rotation, 8),
        "worst_at": worst_at,
        "root_motion": root_motion,
    }
    unreal.log(f"[URB] verify {'OK' if ok else 'FAILED'}: {report}")
    return report
