"""Scene-level tests: multiple armatures, shared actions, slots and edge cases.

Run headless:
    blender.exe -b --factory-startup --python tests/test_scene.py
"""

from __future__ import annotations

import math
import os
import sys
import tempfile
import traceback
import zipfile

import bpy
from mathutils import Euler

ADDON_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ADDON_PATH not in sys.path:
    sys.path.insert(0, ADDON_PATH)

FAILURES = []


def check(name, condition, detail=""):
    if condition:
        print(f"[PASS] {name}")
    else:
        print(f"[FAIL] {name} {detail}")
        FAILURES.append(name)


def close(a, b, tolerance=1e-5):
    return abs(a - b) <= tolerance


def make_armature(name, location=(0.0, 0.0, 0.0), bones=None):
    scene = bpy.context.scene
    armature_data = bpy.data.armatures.new(name + "Data")
    armature = bpy.data.objects.new(name, armature_data)
    armature.location = location
    scene.collection.objects.link(armature)
    bpy.context.view_layer.objects.active = armature
    bpy.ops.object.mode_set(mode="EDIT")
    for bone_name, head, tail, parent, deform in bones or [
        ("root", (0.0, 0.0, 0.0), (0.0, 0.0, 0.5), None, True),
    ]:
        bone = armature_data.edit_bones.new(bone_name)
        bone.head = head
        bone.tail = tail
        bone.use_deform = deform
        if parent:
            bone.parent = armature_data.edit_bones[parent]
    bpy.ops.object.mode_set(mode="POSE")
    for pose_bone in armature.pose.bones:
        pose_bone.rotation_mode = "QUATERNION"
    return armature


def key_rotation(armature, bone_name, frames_and_angles, action=None):
    scene = bpy.context.scene
    bpy.context.view_layer.objects.active = armature
    bpy.ops.object.mode_set(mode="POSE")
    animation_data = armature.animation_data or armature.animation_data_create()
    if action is not None:
        animation_data.action = action
    pose_bone = armature.pose.bones[bone_name]
    for frame, degrees in frames_and_angles:
        scene.frame_set(frame)
        pose_bone.rotation_quaternion = Euler((math.radians(degrees), 0.0, 0.0)).to_quaternion()
        pose_bone.keyframe_insert("rotation_quaternion", frame=frame)
    bpy.ops.object.mode_set(mode="OBJECT")


# ------------------------------------------------------------------ multi rig


def test_shared_action_per_slot():
    """One action bound to two rigs creates one slot per rig."""
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.render.fps = 30
    scene.frame_start = 1
    scene.frame_end = 10

    action = bpy.data.actions.new("Shared")
    rig_a = make_armature("RigA", (0.0, 0.0, 0.0))
    rig_b = make_armature("RigB", (3.0, 0.0, 0.0))
    key_rotation(rig_a, "root", [(1, 0.0), (10, 20.0)], action)
    key_rotation(rig_b, "root", [(1, 0.0), (10, 60.0)], action)

    slot_a = rig_a.animation_data.action_slot
    slot_b = rig_b.animation_data.action_slot
    check("two slots created", len(action.slots) == 2, str(len(action.slots)))
    check("slots are distinct", slot_a != slot_b)

    from UniversalRigBridge.core import animation_analyzer

    records = [record for record in animation_analyzer.animation_records(bpy.context) if record["source"] == "ACTION"]
    check("one clip per slot", len(records) == 2, f"{len(records)} records")
    by_slot = {record["slot_identifier"]: record for record in records}
    check("both slots discovered", set(by_slot) == {slot_a.identifier, slot_b.identifier}, str(list(by_slot)))
    for identifier, record in by_slot.items():
        # Blender derives slot identifiers as "OB" + object name for OBJECT slots.
        expected = identifier[2:] if identifier.startswith("OB") else identifier
        check(
            f"clip {identifier} knows its armature",
            record.get("armature") == expected,
            f"armature={record.get('armature')!r}",
        )


def test_export_shared_action_to_two_rigs():
    """Each clip must be baked against its own rig, not the first one found."""
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.render.fps = 30
    scene.frame_start = 1
    scene.frame_end = 10

    action = bpy.data.actions.new("Shared")
    rig_a = make_armature("RigA", (0.0, 0.0, 0.0))
    rig_b = make_armature("RigB", (3.0, 0.0, 0.0))
    key_rotation(rig_a, "root", [(1, 0.0), (10, 20.0)], action)
    key_rotation(rig_b, "root", [(1, 0.0), (10, 60.0)], action)

    import UniversalRigBridge

    UniversalRigBridge.register()
    try:
        settings = scene.urb
        settings.project.export_directory = tempfile.mkdtemp(prefix="urb-multi-")
        settings.project.project_name = "Multi"
        settings.export.export_skeletal_mesh = False
        settings.export.export_deform_only = True
        bpy.ops.urb.analyse_rig()
        check("both armatures analysed", settings.summary.armatures == 2, str(settings.summary.armatures))
        check("both clips cached", len(settings.animations) == 2, str(len(settings.animations)))
        for item in settings.animations:
            check(f"clip {item.name} targets a rig", bool(item.armature), f"armature={item.armature!r}")

        bpy.ops.urb.export_to_unreal()
        package = settings.last_package
        check("package written", os.path.exists(package), str(package))

        from UniversalRigBridge.exporters.binary_exporter import decode_animation

        with zipfile.ZipFile(package) as archive:
            clips = [name for name in archive.namelist() if name.endswith(".urbanim")]
            check("two animation files", len(clips) == 2, str(clips))
            decoded = {}
            for name in clips:
                payload = decode_animation(archive.read(name))
                decoded[payload["header"]["name"]] = payload
            skeleton = archive.read("skeleton.json").decode("utf-8")

        angles = {}
        armatures = {}
        for name, payload in decoded.items():
            # 20 vs 60 degrees about Blender X becomes rotation about Unreal Y.
            rotations = [sample["root"]["rotation"] for sample in payload["samples"]]
            angle = 2.0 * math.degrees(math.atan2(abs(rotations[-1][2]), rotations[-1][0]))
            angles[name] = round(angle, 3)
            armatures[name] = payload["header"].get("armature", "")
        check("clips carry different poses", len(set(angles.values())) == 2, str(angles))
        # The header must name the rig, otherwise a multi-rig package cannot be
        # routed to the right skeleton on import.
        check(
            "each clip names its armature",
            set(armatures.values()) == {"RigA", "RigB"},
            str(armatures),
        )
        # The absolute angle includes the bone rest basis; the authored 20 and 60
        # degrees differ by 40, and that difference must survive per-rig baking.
        difference = abs(angles["Shared [RigB]"] - angles["Shared [RigA]"])
        check("each clip keeps its own pose", close(difference, 40.0, 0.5), f"{angles} difference={difference}")
        check("both rigs in skeleton.json", skeleton.count('"armature"') >= 2, "skeleton missing a rig")
    finally:
        UniversalRigBridge.unregister()


# --------------------------------------------------------------- deform only


def test_deform_only_keeps_ancestors():
    """Dropping control bones must re-parent deform children, not orphan them."""
    bpy.ops.wm.read_factory_settings(use_empty=True)
    rig = make_armature(
        "DeformRig",
        bones=[
            ("root", (0.0, 0.0, 0.0), (0.0, 0.0, 0.2), None, False),
            ("ctrl_master", (0.0, 0.0, 0.2), (0.0, 0.0, 0.4), "root", False),
            ("hips", (0.0, 0.0, 0.4), (0.0, 0.0, 0.9), "ctrl_master", True),
            ("poler", (0.0, 1.0, 0.9), (0.0, 1.2, 0.9), "root", False),
        ],
    )
    from UniversalRigBridge.baking.animation_baker import exported_bone_order, reference_skeleton

    order = exported_bone_order(rig, deform_only=True)
    check("deform bones exported", "hips" in order, str(order))
    check("unneeded control dropped", "poler" not in order, str(order))
    check("non-deform ancestors kept", {"root", "ctrl_master"}.issubset(order), str(order))
    check("parents precede children", order.index("root") < order.index("ctrl_master") < order.index("hips"), str(order))

    references = {record["name"]: record for record in reference_skeleton(rig, order)}
    check(
        "hips parent is the nearest exported ancestor",
        references["hips"]["parent"] == "ctrl_master",
        references["hips"]["parent"],
    )


def test_deform_only_when_no_deform_bones():
    """An animation-only rig must still export something usable."""
    bpy.ops.wm.read_factory_settings(use_empty=True)
    rig = make_armature(
        "ControlOnly",
        bones=[
            ("root", (0.0, 0.0, 0.0), (0.0, 0.0, 0.2), None, False),
            ("ctrl", (0.0, 0.0, 0.2), (0.0, 0.0, 0.5), "root", False),
        ],
    )
    from UniversalRigBridge.baking.animation_baker import exported_bone_order

    order = exported_bone_order(rig, deform_only=True)
    check("falls back to full skeleton", set(order) == {"root", "ctrl"}, str(order))


# ------------------------------------------------------------------- sampling


def test_object_transform_bake():
    """A moving rig must be captured when object baking is enabled."""
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.render.fps = 30
    rig = make_armature("MovingRig")
    rig.animation_data_create()
    rig.location = (0.0, 0.0, 0.0)
    rig.keyframe_insert("location", frame=1)
    scene.frame_set(10)
    rig.location = (1.0, 0.0, 0.0)
    rig.keyframe_insert("location", frame=10)

    from UniversalRigBridge.baking import animation_baker

    bone_order = animation_baker.exported_bone_order(rig, deform_only=True)
    with_object = animation_baker.bake_clip(
        bpy.context,
        rig,
        name="Moved",
        start=1,
        end=10,
        bone_order=bone_order,
        unit_scale=100.0,
        root_motion_settings={"enabled": False, "bake_object": True},
    )
    check("object track written", len(with_object["object_transforms"]) == 10, str(len(with_object["object_transforms"])))
    check(
        "object motion captured in centimetres",
        close(with_object["object_transforms"][-1]["translation"][1], 100.0, 1e-3),
        str(with_object["object_transforms"][-1]["translation"]),
    )
    check(
        "root bone stays local",
        all(close(abs(value), 0.0, 1e-6) for value in with_object["tracks"][0]["translations"][-1]),
        str(with_object["tracks"][0]["translations"][-1]),
    )


# ------------------------------------------------------- animations off / on


def test_package_without_root_motion():
    """A clip with root motion disabled must not advertise a root track.

    The Unreal importer decides whether to write a root track from the clip, so
    the package has to say "no root" clearly: no delta block and no bone name.
    """
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.render.fps = 30
    scene.frame_start = 1
    scene.frame_end = 10
    rig = make_armature(
        "PlainRig",
        bones=[
            ("root", (0.0, 0.0, 0.0), (0.0, 0.0, 0.2), None, False),
            ("hips", (0.0, 0.0, 0.2), (0.0, 0.0, 0.6), "root", True),
        ],
    )
    key_rotation(rig, "hips", [(1, 0.0), (10, 30.0)])

    import UniversalRigBridge

    UniversalRigBridge.register()
    try:
        settings = scene.urb
        settings.project.export_directory = tempfile.mkdtemp(prefix="urb-nomotion-")
        settings.project.project_name = "NoMotion"
        settings.export.export_skeletal_mesh = False
        settings.export.export_root_motion = False
        settings.export.export_all_actions = True
        bpy.ops.urb.analyse_rig()
        for item in settings.animations:
            item.root_motion = False
        bpy.ops.urb.export_to_unreal()
        package = settings.last_package
        check("no-root-motion package written", os.path.exists(package), str(package))

        from UniversalRigBridge.exporters.binary_exporter import decode_animation

        with zipfile.ZipFile(package) as archive:
            names = [name for name in archive.namelist() if name.endswith(".urbanim")]
            check("one clip exported", len(names) == 1, str(names))
            payload = decode_animation(archive.read(names[0]))

        check("no root delta block", payload["root_motion"] is None, str(payload["root_motion"]))
        check(
            "no root bone advertised",
            payload["header"]["root_motion_bone"] == "",
            repr(payload["header"].get("root_motion_bone")),
        )
        check(
            "pose still animated",
            payload["samples"][0]["hips"]["rotation"] != payload["samples"][-1]["hips"]["rotation"],
            "hips rotation did not change",
        )

        # Cross-check the importer contract: no root target, no crash.  The
        # importer imports without the editor for package decoding.
        importer_path = os.path.join(ADDON_PATH, "unreal", "UniversalRigBridgeImporter", "Content", "Python")
        if importer_path not in sys.path:
            sys.path.insert(0, importer_path)
        import urb_importer

        decoded_package = urb_importer.read_package(package)
        animation = decoded_package.animations[0]
        ordered = [(bone, bone) for bone in animation.bone_order]
        target = urb_importer._root_motion_target(animation, ordered, ["PlainRig", "root", "hips"])
        check("importer reports no root target", target == ("", ""), str(target))
    finally:
        UniversalRigBridge.unregister()


def test_multi_rig_routing():
    """A package with two rigs must carry the rig name on every clip and mesh.

    The Unreal importer uses that name to bind each clip to its own skeleton, so
    a missing ``armature`` field silently sends every clip to the first rig.
    """
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.render.fps = 30
    scene.frame_start = 1
    scene.frame_end = 6
    rig_a = make_armature("RouteA", (0.0, 0.0, 0.0))
    rig_b = make_armature("RouteB", (2.0, 0.0, 0.0))
    key_rotation(rig_a, "root", [(1, 0.0), (6, 10.0)])
    key_rotation(rig_b, "root", [(1, 0.0), (6, 20.0)])

    for rig, offset in ((rig_a, 0.0), (rig_b, 2.0)):
        bpy.ops.mesh.primitive_cylinder_add(vertices=8, radius=0.1, depth=0.4, location=(offset, 0.0, 0.2))
        body = bpy.context.object
        body.name = rig.name + "Body"
        group = body.vertex_groups.new(name="root")
        group.add(list(range(len(body.data.vertices))), 1.0, "REPLACE")
        modifier = body.modifiers.new("Armature", "ARMATURE")
        modifier.object = rig
        body.parent = rig
        body.matrix_parent_inverse = rig.matrix_world.inverted()

    import UniversalRigBridge

    UniversalRigBridge.register()
    try:
        settings = scene.urb
        settings.project.export_directory = tempfile.mkdtemp(prefix="urb-route-")
        settings.project.project_name = "Route"
        settings.export.export_skeletal_mesh = True
        settings.export.export_deform_only = False
        settings.export.export_all_actions = True
        bpy.ops.urb.analyse_rig()
        bpy.ops.urb.export_to_unreal()
        route_package = settings.last_package
        check("multi-rig package written", os.path.exists(route_package), str(route_package))

        import urb_importer as route_importer

        route = route_importer.read_package(route_package)
        manifest_pairs = {
            (record["armature"], os.path.splitext(os.path.basename(record["file"]))[0])
            for record in route.manifest["meshes"]
        }
        check(
            "manifest maps each mesh to its rig",
            manifest_pairs == {("RouteA", "Route_RouteA"), ("RouteB", "Route_RouteB")},
            str(manifest_pairs),
        )
        check(
            "each clip is routed to a rig",
            {animation.armature for animation in route.animations} == {"RouteA", "RouteB"},
            str([animation.armature for animation in route.animations]),
        )
    finally:
        UniversalRigBridge.unregister()


def test_empty_range_and_errors():
    """Failures must raise, not silently write empty clips."""
    bpy.ops.wm.read_factory_settings(use_empty=True)
    rig = make_armature("ErrorRig")
    from UniversalRigBridge.baking import animation_baker

    bone_order = animation_baker.exported_bone_order(rig, deform_only=True)
    try:
        animation_baker.bake_clip(bpy.context, rig, name="Bad", start=10, end=1, bone_order=bone_order)
        check("inverted range rejected", False, "no error raised")
    except animation_baker.BakeError:
        check("inverted range rejected", True)

    try:
        animation_baker.bake_clip(bpy.context, rig, name="Bad", start=1, end=10, bone_order=[])
        check("empty bone order rejected", False, "no error raised")
    except animation_baker.BakeError:
        check("empty bone order rejected", True)


def main():
    tests = [
        test_shared_action_per_slot,
        test_export_shared_action_to_two_rigs,
        test_deform_only_keeps_ancestors,
        test_deform_only_when_no_deform_bones,
        test_object_transform_bake,
        test_package_without_root_motion,
        test_multi_rig_routing,
        test_empty_range_and_errors,
    ]
    for test in tests:
        try:
            test()
        except Exception:
            traceback.print_exc()
            FAILURES.append(test.__name__)
    print(f"[RESULT] {len(tests) - len(FAILURES)}/{len(tests)} test groups passed")
    if FAILURES:
        print(f"[RESULT] failures: {FAILURES}")
        sys.exit(1)


if __name__ == "__main__":
    main()
