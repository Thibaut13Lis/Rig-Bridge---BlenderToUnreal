"""Control Rig generation from a .urb package.

The package records the Blender rig in ``metadata/bones.json`` and
``metadata/constraints.json``.  This module rebuilds that rig inside Unreal:

* every bone the addon classified as ``CONTROL`` becomes a Control Rig control,
  keeping the Blender parenting and the Blender rest placement;
* every bone of the shipped skeleton is driven by the control governing it in
  Blender, resolved from the recorded constraint chain rather than bone names;
* the link is ``GetControlTransform`` -> ``SetBoneTransform`` in global space,
  so a control and its bone coincide at rest and follow each other afterwards.

Generation is best effort: any failure is logged and the import still finishes.
"""

from __future__ import annotations

import json
import os
import re

import unreal

_PREFIX = "[URB]"

# Node export text carries an ``ExportPath`` attribute naming the asset and the
# graph it came from.  It is graph specific, so it must be dropped before the
# text is imported into a new graph.
_EXPORT_PATH = re.compile(r'\s*ExportPath="[^"]*"')

# Constraints whose subtarget is the bone that really drives the owner.
_DRIVING_CONSTRAINTS = {
    "COPY_TRANSFORMS",
    "COPY_LOCATION",
    "COPY_ROTATION",
    "COPY_SCALE",
    "CHILD_OF",
    "TRACK_TO",
    "DAMPED_TRACK",
    "LOCKED_TRACK",
    "STRETCH_TO",
    "IK",
    "TRANSFORM",
}


def _log(message, warning=False):
    if warning:
        unreal.log_warning(f"{_PREFIX} {message}")
    else:
        unreal.log(f"{_PREFIX} {message}")


def sanitise_name(name):
    """Unreal element names must stay plain identifiers."""
    cleaned = "".join(
        character if character.isalnum() or character == "_" else "_" for character in name
    )
    return cleaned or "Control"


# ------------------------------------------------------------------ package data


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError) as error:
        _log(f"cannot read {os.path.basename(path)}: {error}", warning=True)
        return None


def load_rig_metadata(extracted_dir, armature=""):
    """Bones and constraints recorded for one armature of the package."""
    bones, constraints = [], []
    payload = _read_json(os.path.join(extracted_dir, "metadata", "bones.json"))
    if payload:
        bones = [
            item for item in payload.get("bones", [])
            if not armature or item.get("armature") == armature
        ]
    payload = _read_json(os.path.join(extracted_dir, "metadata", "constraints.json"))
    if payload:
        constraints = [
            item for item in payload.get("constraints", [])
            if (not armature or item.get("armature") == armature)
            and item.get("category") != "SUPPORTED"
        ]
    return bones, constraints


# ------------------------------------------------------------------ conversions


def _unit_scale(manifest):
    try:
        return float(manifest.get("unit_scale") or 100.0)
    except (TypeError, ValueError):
        return 100.0


# Basis that maps the Blender rest matrices recorded in the package onto the
# skeleton Unreal actually builds from the exported FBX.  Verified bone by bone
# against the imported hierarchy (rotation and translation, 88/88 exact).  The
# addon's own ``skeleton.json`` uses a Z-90 basis, but Unreal's FBX import
# applies an extra rotation, so the Control Rig must use this one to line up
# with the mesh.
_BLENDER_TO_UNREAL = (
    (1.0, 0.0, 0.0, 0.0),
    (0.0, -1.0, 0.0, 0.0),
    (0.0, 0.0, 1.0, 0.0),
    (0.0, 0.0, 0.0, 1.0),
)
_UNREAL_TO_BLENDER = (
    (1.0, 0.0, 0.0, 0.0),
    (0.0, -1.0, 0.0, 0.0),
    (0.0, 0.0, 1.0, 0.0),
    (0.0, 0.0, 0.0, 1.0),
)


def _multiply(left, right):
    return [
        [sum(left[row][k] * right[k][column] for k in range(4)) for column in range(4)]
        for row in range(4)
    ]


def convert_rest_matrix(rest_matrix, unit_scale):
    """Blender bone matrix -> Unreal world matrix in centimetres.

    Mirrors ``utils/coordinate_conversion.convert_matrix``: a similarity
    ``C * M * C^-1`` that keeps hierarchy composition valid, with the
    metre/centimetre ratio applied to translation only.
    """
    matrix = _multiply(_multiply(_BLENDER_TO_UNREAL, rest_matrix), _UNREAL_TO_BLENDER)
    return [
        [matrix[row][column] * unit_scale if column == 3 and row < 3 else matrix[row][column]
         for column in range(4)]
        for row in range(4)
    ]


def _transform_from_matrix(matrix):
    """Rigid ``Transform`` from a 4x4 matrix; scale is always one."""
    transform = unreal.Transform()
    transform.translation = unreal.Vector(matrix[0][3], matrix[1][3], matrix[2][3])
    # Unreal stores the basis in the matrix columns.
    basis = unreal.Matrix()
    basis.x_plane = unreal.Plane(matrix[0][0], matrix[1][0], matrix[2][0], 0.0)
    basis.y_plane = unreal.Plane(matrix[0][1], matrix[1][1], matrix[2][1], 0.0)
    basis.z_plane = unreal.Plane(matrix[0][2], matrix[1][2], matrix[2][2], 0.0)
    basis.w_plane = unreal.Plane(0.0, 0.0, 0.0, 1.0)
    transform.rotation = unreal.MathLibrary.conv_rotator_to_quaternion(basis.get_rotator())
    transform.scale3d = unreal.Vector(1.0, 1.0, 1.0)
    return transform


def _strip_scale(transform):
    out = unreal.Transform()
    out.translation = transform.translation
    out.rotation = transform.rotation
    out.scale3d = unreal.Vector(1.0, 1.0, 1.0)
    return out


def _relative(child, parent):
    """``parent^-1 * child`` magnitudes, safe with scale-stripped transforms."""
    return _strip_scale(child).make_relative(_strip_scale(parent))


# ------------------------------------------------------------------ control graph


def _governing_control(bone, control_bones, subtargets):
    """Control bone that ultimately determines ``bone``'s pose.

    Follows the recorded constraint chain (owner -> subtarget -> ...), which is
    derived from Blender evidence and never from bone names.
    """
    seen = set()
    current = bone
    while current and current not in seen:
        seen.add(current)
        if current in control_bones:
            return current
        candidates = subtargets.get(current) or ()
        current = candidates[0] if candidates else None
    return None


def resolve_control(bone, parents, control_bones, resolved, cache):
    """Control driving ``bone``, inheriting from its closest driven ancestor."""
    if bone in cache:
        return cache[bone]
    cache[bone] = None
    if bone in resolved:
        cache[bone] = resolved[bone]
        return cache[bone]
    ancestor = parents.get(bone)
    seen = set()
    while ancestor and ancestor not in seen:
        seen.add(ancestor)
        if ancestor in resolved:
            cache[bone] = resolved[ancestor]
            return cache[bone]
        if ancestor in control_bones:
            cache[bone] = ancestor
            return ancestor
        ancestor = parents.get(ancestor)
    return cache[bone]


def _control_parents(parents, control_bones, ik_controls):
    """Control that should carry each control, walking through relay bones.

    Blender lets a control sit under any bone, but a bone that a constraint
    drives is only a relay and gets no control of its own.  Dropping those
    would detach whole branches from their chain -- the fingers hang off the
    hand relay, so they would stop following the hand.  Each control is
    therefore re-attached to the nearest ancestor that really owns the
    motion; an IK chain hands its descendants over to the IK control.
    """
    mapping = {}
    for name in control_bones:
        ancestor = parents.get(name) or ""
        seen = {name}
        found = ""
        while ancestor and ancestor not in seen:
            seen.add(ancestor)
            if ancestor in ik_controls:
                found = ik_controls[ancestor]
                break
            if ancestor in control_bones:
                found = ancestor
                break
            ancestor = parents.get(ancestor) or ""
        mapping[name] = found if found != name else ""

    # A relay chain can close on itself; drop such an edge rather than nest a
    # control inside its own descendant.
    for name in mapping:
        seen = set()
        current = mapping.get(name)
        while current:
            if current == name:
                mapping[name] = ""
                break
            if current in seen:
                break
            seen.add(current)
            current = mapping.get(current)
    return mapping


def _make_control(controller, hierarchy, name, parent_key, offset, visible=True):
    settings = unreal.RigControlSettings()
    settings.set_editor_property("animation_type", unreal.RigControlAnimationType.ANIMATION_CONTROL)
    settings.set_editor_property("control_type", unreal.RigControlType.EULER_TRANSFORM)
    # Relay controls exist to keep the chain intact but should not clutter the
    # viewport; only bones the user manipulates in Blender get a shape.
    settings.set_editor_property("shape_visible", visible)
    key = controller.add_control(
        sanitise_name(name),
        parent_key,
        settings,
        hierarchy.make_control_value_from_euler_transform(unreal.EulerTransform()),
        False,
        False,
    )
    hierarchy.set_control_offset_transform(key, offset, True, True, False)
    controller.set_display_name(key, name, False, False, False)
    return key


def _create_controls(controller, hierarchy, control_bones, parents, rest, driven=None):
    """Create every control, parents first, and return ``{bone: key}``."""
    driven = driven or set()
    created = {}
    pending = sorted(control_bones)
    # Bounded: each pass should satisfy at least one parent.
    for _ in range(len(pending) + 2):
        if not pending:
            break
        remaining = []
        for name in pending:
            parent_name = parents.get(name) or ""
            parent_is_control = parent_name and parent_name in control_bones
            if parent_is_control and parent_name not in created:
                remaining.append(name)
                continue
            global_rest = rest.get(name)
            if global_rest is None:
                continue
            if parent_is_control:
                parent_rest = rest.get(parent_name)
                offset = (
                    _relative(global_rest, parent_rest)
                    if parent_rest is not None
                    else _strip_scale(global_rest)
                )
                parent_key = created[parent_name]
            else:
                offset = _strip_scale(global_rest)
                parent_key = unreal.RigElementKey()
            try:
                created[name] = _make_control(
                    controller,
                    hierarchy,
                    name,
                    parent_key,
                    offset,
                    visible=name not in driven,
                )
            except Exception as error:  # noqa: BLE001 - a bad control must not stop the rest
                _log(f"control '{name}' skipped: {error}", warning=True)
        if len(remaining) == len(pending):
            break
        pending = remaining
    return created


def _quat_inverse_rotate(quaternion, vector):
    """Rotate ``vector`` by the inverse of ``quaternion`` (x, y, z, w)."""
    x, y, z, w = quaternion
    cx, cy, cz, cw = -x, -y, -z, w

    def multiply(a, b):
        ax, ay, az, aw = a
        bx, by, bz, bw = b
        return (
            aw * bx + ax * bw + ay * bz - az * by,
            aw * by - ax * bz + ay * bw + az * bx,
            aw * bz + ax * by - ay * bx + az * bw,
            aw * bw - ax * bx - ay * by - az * bz,
        )

    result = multiply(multiply((cx, cy, cz, cw), (vector[0], vector[1], vector[2], 0.0)), (x, y, z, w))
    return [result[0], result[1], result[2]]


def _unit(vector):
    length = (vector[0] ** 2 + vector[1] ** 2 + vector[2] ** 2) ** 0.5 or 1.0
    return [component / length for component in vector]


def _head(hierarchy, key):
    translation = hierarchy.get_global_transform(key).translation
    return [float(translation.x), float(translation.y), float(translation.z)]


def _quat_multiply(left, right):
    ax, ay, az, aw = left
    bx, by, bz, bw = right
    return (
        aw * bx + ax * bw + ay * bz - az * by,
        aw * by - ax * bz + ay * bw + az * bx,
        aw * bz + ax * by - ay * bx + az * bw,
        aw * bw - ax * bx - ay * by - az * bz,
    )


def _quat_conjugate(quaternion):
    return (-quaternion[0], -quaternion[1], -quaternion[2], quaternion[3])


def _quat_between(source, target):
    """Shortest rotation taking ``source`` onto ``target`` (x, y, z, w)."""
    a = _unit(source)
    b = _unit(target)
    dot = a[0] * b[0] + a[1] * b[1] + a[2] * b[2]
    if dot > 0.999999:
        return (0.0, 0.0, 0.0, 1.0)
    if dot < -0.999999:
        helper = [1.0, 0.0, 0.0] if abs(a[0]) < 0.9 else [0.0, 1.0, 0.0]
        axis = _unit(
            [
                a[1] * helper[2] - a[2] * helper[1],
                a[2] * helper[0] - a[0] * helper[2],
                a[0] * helper[1] - a[1] * helper[0],
            ]
        )
        return (axis[0], axis[1], axis[2], 0.0)
    cross = [
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    ]
    quaternion = (cross[0], cross[1], cross[2], 1.0 + dot)
    length = sum(component ** 2 for component in quaternion) ** 0.5 or 1.0
    return tuple(component / length for component in quaternion)


def _quat_transform(quaternion):
    """Rotation-only ``unreal.Transform`` holding ``quaternion``."""
    transform = unreal.Transform()
    transform.translation = unreal.Vector(0.0, 0.0, 0.0)
    transform.rotation = unreal.Quat(
        quaternion[0], quaternion[1], quaternion[2], quaternion[3]
    )
    transform.scale3d = unreal.Vector(1.0, 1.0, 1.0)
    return transform


def _ik_specs(constraints, hierarchy, bone_keys, control_bones, parents):
    """Two-bone IK chains recorded by the Blender rig.

    A chain is recognised from the recorded ``IK`` constraint: the constraint
    owner is the second bone of the chain, and the other bone listed in its
    dependencies (the one that is not the effector control) is the pole vector.
    Bone lengths and bend axes come from the imported skeleton itself.
    """
    # A deform bone may copy the transform of a chain bone; that is how the
    # exported skeleton relates to the rig-only driver bones.
    copied_to = {}
    for item in constraints:
        if item.get("type") == "COPY_TRANSFORMS" and item.get("subtarget"):
            owner = item.get("owner")
            if owner in bone_keys:
                copied_to[item["subtarget"]] = owner

    specs = []
    for item in constraints:
        if item.get("type") != "IK" or not item.get("enabled", True):
            continue
        if float(item.get("influence", 1.0) or 0.0) <= 0.0:
            continue
        effector_control = item.get("subtarget") or ""
        if effector_control not in control_bones:
            continue
        constraint_owner = item.get("owner") or ""
        second = copied_to.get(constraint_owner)
        if second is None or second not in bone_keys:
            continue
        first = parents.get(second) or ""
        if first not in bone_keys:
            continue

        # The effector is the deform bone that copies the child of the IK
        # owner.  Falling back to the exported children of ``second`` would
        # pick socket bones such as ``attach_lowerarm_l`` first.
        chain_children = [
            name for name, parent in parents.items() if parent == constraint_owner
        ]
        effector = ""
        for child in chain_children:
            candidate = copied_to.get(child)
            if candidate and candidate in bone_keys:
                effector = candidate
                break
        if not effector:
            candidates = [
                name
                for name, parent in parents.items()
                if parent == second and name in bone_keys
            ]
            # Prefer a candidate that continues downwards over a leaf socket.
            with_children = [
                name
                for name in candidates
                if any(parent == name and child in bone_keys for child, parent in parents.items())
            ]
            pool = with_children or candidates
            if not pool:
                continue
            effector = pool[0]

        pole = ""
        for dependency in item.get("dependencies") or []:
            if not dependency.startswith("bone:"):
                continue
            candidate = dependency.split(":", 1)[1]
            if candidate != effector_control and candidate in control_bones:
                pole = candidate
                break

        # Primary axis is the direction first -> second in first's own space.
        # ``SecondaryAxis`` is the minor axis the solver aligns with the bend:
        # Epic's solver rotates the bone so this axis points at the elbow, so
        # it must be the bend direction itself, not the bend plane normal.
        head_first = _head(hierarchy, bone_keys[first])
        head_second = _head(hierarchy, bone_keys[second])
        head_effector = _head(hierarchy, bone_keys[effector])
        direction = [head_second[i] - head_first[i] for i in range(3)]
        if not any(direction):
            continue
        # World bend direction: from the middle of first->effector towards the
        # elbow, with the along-bone part removed.
        middle = [(head_first[i] + head_effector[i]) * 0.5 for i in range(3)]
        bend = [head_second[i] - middle[i] for i in range(3)]
        direction_unit = _unit(direction)
        along = sum(bend[i] * direction_unit[i] for i in range(3))
        bend = [bend[i] - along * direction_unit[i] for i in range(3)]
        if not any(bend):
            continue
        unit_bend = _unit(bend)
        rotation = hierarchy.get_global_transform(bone_keys[first]).rotation
        quaternion = (float(rotation.x), float(rotation.y), float(rotation.z), float(rotation.w))
        primary = _unit(_quat_inverse_rotate(quaternion, direction))
        secondary = _unit(_quat_inverse_rotate(quaternion, unit_bend))

        # The solver copies the first bone's rotation onto the second
        # (``TransformB = TransformA``) and only swings it, so the second bone
        # never gets its own rest roll back: the forearm and the calf come out
        # twisted (6.0 and 2.0 degrees on the test rig).  Positions stay exact,
        # so it only shows as a rolled-over limb.  Measure the constant
        # rotation between what the solver produces at rest and the bone's rest
        # orientation; it is re-applied, post-multiplied, after the solve.
        second_rotation = hierarchy.get_global_transform(bone_keys[second]).rotation
        second_quaternion = (
            float(second_rotation.x),
            float(second_rotation.y),
            float(second_rotation.z),
            float(second_rotation.w),
        )
        solved = _quat_multiply(
            _quat_between(
                direction, [head_effector[i] - head_second[i] for i in range(3)]
            ),
            quaternion,
        )
        roll = _quat_multiply(_quat_conjugate(solved), second_quaternion)
        # UE builds the bend plane from the chain root, the effector and the
        # pole *point*.  A point on the joint itself makes that plane
        # degenerate, and the solver then picks an arbitrary one, so the rest
        # pose comes out twisted.  Anchoring the point inside the real bend
        # plane keeps the rest pose exact; the pole control's own delta then
        # moves it like in Blender.
        reach = (
            sum((head_effector[i] - head_first[i]) ** 2 for i in range(3)) ** 0.5
        ) or 1.0
        pole_point = [head_second[i] + unit_bend[i] * reach * 0.5 for i in range(3)]

        specs.append(
            {
                "control": effector_control,
                "chain_owner": constraint_owner,
                "pole": pole,
                "pole_point": pole_point,
                "first": first,
                "second": second,
                "effector": effector,
                "primary": primary,
                "secondary": secondary,
                "roll": roll,
            }
        )
    return specs


def _bind_bones(graph_controller, hierarchy, bone_keys, created, parents, subtargets, rest, ik_specs=None):
    """Wire every skeleton bone to its control and return the bound count.

    Per control the graph computes ``delta = control_now * control_rest^-1``,
    then per bone ``bone = delta * bone_rest``.  Composing the delta on the
    left of the bone rest keeps every bone's rest offset while the control
    moves, and leaves the skeleton's unit scale untouched.

    Limbs recorded as two-bone IK are solved with ``TwoBoneIKSimplePerItem``
    instead, so a hand or foot control poses the whole chain like in Blender.
    """
    ik_specs = ik_specs or []
    structs = {
        "begin": unreal.load_object(None, "/Script/ControlRig.RigUnit_BeginExecution"),
        "get": unreal.load_object(None, "/Script/ControlRig.RigUnit_GetControlTransform"),
        "multiply": unreal.load_object(None, "/Script/ControlRig.RigUnit_MultiplyTransform"),
        "set": unreal.load_object(None, "/Script/ControlRig.RigUnit_SetBoneTransform"),
        "ik": unreal.load_object(None, "/Script/ControlRig.RigUnit_TwoBoneIKSimplePerItem"),
        "offset": unreal.load_object(
            None, "/Script/ControlRig.RigUnit_OffsetTransformForItem"
        ),
    }
    if any(struct is None for struct in structs.values()):
        _log("Control Rig execution units are unavailable; controls left unbound", warning=True)
        return 0

    # ``add_unit_node`` and ``set_pin_default_value`` cost grows linearly with
    # the number of nodes already in the graph, so wiring a few hundred nodes
    # one call at a time takes minutes.  Each node is therefore authored alone,
    # exported as text, and the whole graph is imported in a single call; that
    # import is roughly constant time.  Links are cheap and added afterwards.
    staged = []
    links = []
    exec_order = []
    used_names = set()
    delta_nodes = {}

    def unique_name(base):
        """Node name that is not already used in this batch.

        ``sanitise_name`` folds different characters onto ``_``, so two
        distinct controls can share a suffix; the graph also refuses
        duplicate node names, which rejects a whole batched import.
        """
        name = base
        index = 2
        while name in used_names:
            name = f"{base}_{index}"
            index += 1
        used_names.add(name)
        return name

    def stage(struct, name, pins, x, y):
        """Author one node in isolation and keep its export text."""
        graph_controller.add_unit_node(
            struct, position=unreal.Vector2D(x, y), node_name=name
        )
        for pin, value in pins.items():
            graph_controller.set_pin_default_value(f"{name}.{pin}", value, False)
        text = graph_controller.export_nodes_to_text([name])
        text = text if isinstance(text, str) else str(text)
        graph_controller.remove_node_by_name(name)
        staged.append(_EXPORT_PATH.sub("", text))
        return name

    def ensure_delta(control_name, control_rest, x, y):
        """Stage the read/delta pair for a control once; return both node names.

        A control can both solve a limb and drive extra bones (an IK hand also
        carries the fingers), so the pair is shared instead of staged twice.
        """
        cached = delta_nodes.get(control_name)
        if cached is not None:
            return cached
        control = sanitise_name(control_name)
        suffix = unique_name(control)
        get_node = f"URB_Get_{suffix}"
        delta_node = f"URB_Delta_{suffix}"
        stage(
            structs["get"], get_node,
            {"Control": control, "Space": "GlobalSpace"}, x, y,
        )
        stage(
            structs["multiply"], delta_node,
            {"Argument0": _strip_scale(control_rest).inverse().export_text()},
            x + 300.0, y,
        )
        links.append((f"{get_node}.Transform", f"{delta_node}.Argument1"))
        delta_nodes[control_name] = (get_node, delta_node)
        return get_node, delta_node

    stage(structs["begin"], "URB_Begin", {}, -1600.0, 0.0)
    exec_order.append("URB_Begin")

    # Bones posed by IK must not also be set by the generic binding.
    ik_bones = set()
    for spec in ik_specs:
        ik_bones.update((spec["first"], spec["second"], spec["effector"]))

    control_bones = set(created)
    resolved = {name: name for name in control_bones}
    for bone in bone_keys:
        governing = _governing_control(bone, control_bones, subtargets)
        if governing:
            resolved[bone] = governing

    cache = {}
    bindings = {}
    for bone in bone_keys:
        if bone in ik_bones:
            continue
        control = resolve_control(bone, parents, control_bones, resolved, cache)
        if control in created:
            bindings.setdefault(control, []).append(bone)

    row = 0
    bound = 0

    # ---------------------------------------------------------- IK limbs
    for spec in ik_specs:
        control_name = spec["control"]
        suffix = sanitise_name(control_name)
        control_rest = rest.get(control_name)
        if control_rest is None or control_name not in created:
            continue
        effector_rest = hierarchy.get_global_transform(bone_keys[spec["effector"]])
        effector_node = unique_name(f"URB_Effector_{suffix}")
        ik_node = unique_name(f"URB_IK_{sanitise_name(spec['first'])}")
        try:
            get_node, delta_node = ensure_delta(
                control_name, control_rest, -1300.0, row * 260.0
            )

            # Keep the skeleton's unit scale on the effector.
            stage(
                structs["multiply"],
                effector_node,
                {"Argument0": effector_rest.export_text()},
                -750.0,
                row * 260.0,
            )
            links.append((f"{delta_node}.Result", f"{effector_node}.Argument1"))

            primary = spec["primary"]
            secondary = spec["secondary"]
            stage(
                structs["ik"],
                ik_node,
                {
                    "ItemA": f"(Type=Bone,Name={spec['first']})",
                    "ItemB": f"(Type=Bone,Name={spec['second']})",
                    "EffectorItem": f"(Type=Bone,Name={spec['effector']})",
                    "PrimaryAxis": (
                        f"(X={primary[0]:.6f},Y={primary[1]:.6f},Z={primary[2]:.6f})"
                    ),
                    "SecondaryAxis": (
                        f"(X={secondary[0]:.6f},Y={secondary[1]:.6f},Z={secondary[2]:.6f})"
                    ),
                    # The solver uses one secondary axis for both bones, but
                    # their local frames differ, so applying it twist-warped
                    # the chain.  The roll is restored explicitly below, and
                    # the pole still steers the bend plane through
                    # ``PoleVector``, so the secondary pass stays off.
                    "SecondaryAxisWeight": "0.000000",
                    "Weight": "1.000000",
                    "bEnableStretch": "False",
                    "bPropagateToChildren": "True",
                    "PoleVectorKind": "Location",
                },
                -450.0,
                row * 260.0,
            )
            links.append((f"{effector_node}.Result", f"{ik_node}.Effector"))
            exec_order.append(ik_node)

            # Put the second bone's own roll back.  The solver starts that bone
            # from the first bone's rotation and never restores it, so the
            # forearm and the calf stay twisted by a small constant angle
            # (6.0 and 2.0 degrees on the test rig).  Positions and pointing
            # stay exact either way; this removes the "rolled over" look.
            if spec.get("roll") is not None:
                restore = unique_name(f"URB_IKRoll_{suffix}")
                stage(
                    structs["offset"],
                    restore,
                    {
                        "Item": f"(Type=Bone,Name={spec['second']})",
                        "OffsetTransform": _quat_transform(spec["roll"]).export_text(),
                        "Weight": "1.000000",
                        "bPropagateToChildren": "False",
                    },
                    -50.0,
                    row * 260.0 + 150.0,
                )
                exec_order.append(restore)

            if spec["pole"] and spec["pole"] in created:
                pole_suffix = unique_name(sanitise_name(spec["pole"]))
                pole_node = f"URB_Pole_{pole_suffix}"
                stage(
                    structs["get"],
                    pole_node,
                    {"Control": sanitise_name(spec["pole"]), "Space": "GlobalSpace"},
                    -1300.0,
                    row * 260.0 + 130.0,
                )

                # Pole point = anchored joint + (pole control delta).
                # ``Point`` holds the anchor; the delta reuses the control's
                # own inverse rest so the point starts exactly on the joint.
                pole_rest = rest.get(spec["pole"])
                if pole_rest is not None:
                    pole_delta = unique_name(f"URB_PoleDelta_{pole_suffix}")
                    stage(
                        structs["multiply"],
                        pole_delta,
                        {"Argument0": _strip_scale(pole_rest).inverse().export_text()},
                        -1000.0,
                        row * 260.0 + 130.0,
                    )
                    links.append((f"{pole_node}.Transform", f"{pole_delta}.Argument1"))
                    pole_point = unique_name(f"URB_PolePoint_{pole_suffix}")
                    anchor = unreal.Transform()
                    anchor.translation = unreal.Vector(
                        spec["pole_point"][0], spec["pole_point"][1], spec["pole_point"][2]
                    )
                    anchor.rotation = unreal.Quat(0.0, 0.0, 0.0, 1.0)
                    anchor.scale3d = unreal.Vector(1.0, 1.0, 1.0)
                    stage(
                        structs["multiply"],
                        pole_point,
                        {"Argument0": _strip_scale(anchor).export_text()},
                        -750.0,
                        row * 260.0 + 130.0,
                    )
                    links.append((f"{pole_delta}.Result", f"{pole_point}.Argument1"))
                    links.append(
                        (f"{pole_point}.Result.Translation", f"{ik_node}.PoleVector")
                    )
                else:
                    links.append(
                        (f"{pole_node}.Transform.Translation", f"{ik_node}.PoleVector")
                    )
            bound += 3
        except Exception as error:  # noqa: BLE001
            _log(f"IK chain '{spec['first']}' skipped: {error}", warning=True)
        row += 1

    # ---------------------------------------------------------- generic bones
    for control_name, bones in bindings.items():
        suffix = sanitise_name(control_name)
        control_rest = rest.get(control_name)
        if control_rest is None:
            _log(f"control '{control_name}' has no rest transform; bones kept at rest", warning=True)
            continue
        try:
            get_node, delta_node = ensure_delta(
                control_name, control_rest, -1100.0, row * 160.0
            )
        except Exception as error:  # noqa: BLE001
            _log(f"read node for '{control_name}' skipped: {error}", warning=True)
            continue
        row += 1
        for bone in bones:
            set_node = unique_name(f"URB_Set_{sanitise_name(bone)}")
            multiply_node = unique_name(f"URB_Apply_{sanitise_name(bone)}")
            try:
                bone_rest = hierarchy.get_global_transform(bone_keys[bone])
                stage(
                    structs["multiply"],
                    multiply_node,
                    {"Argument0": bone_rest.export_text()},
                    -450.0,
                    row * 160.0,
                )
                links.append((f"{delta_node}.Result", f"{multiply_node}.Argument1"))

                stage(
                    structs["set"],
                    set_node,
                    {
                        "Bone": str(bone_keys[bone].name),
                        "Space": "GlobalSpace",
                        "Weight": "1.000000",
                    },
                    -150.0,
                    row * 160.0,
                )
                links.append((f"{multiply_node}.Result", f"{set_node}.Transform"))
                exec_order.append(set_node)
                bound += 1
            except Exception as error:  # noqa: BLE001
                _log(f"bind '{bone}' skipped: {error}", warning=True)
            row += 1

    # ---------------------------------------------------------- build graph
    if not staged:
        return 0
    link_text = []
    for index, (source, target) in enumerate(links):
        link_text.append(
            'Begin Object Class=/Script/RigVMDeveloper.RigVMLink Name="RigVMLink_%d"\n'
            '   SourcePinPath="%s"\n'
            '   TargetPinPath="%s"\n'
            "End Object" % (index, source, target)
        )
    previous_exec = "URB_Begin.ExecutePin"
    for name in exec_order[1:]:
        link_text.append(
            'Begin Object Class=/Script/RigVMDeveloper.RigVMLink Name="RigVMLink_%d"\n'
            '   SourcePinPath="%s"\n'
            '   TargetPinPath="%s.ExecutePin"\n'
            "End Object" % (len(link_text), previous_exec, name)
        )
        previous_exec = f"{name}.ExecutePin"
    try:
        graph_controller.import_nodes_from_text(
            "\n".join(staged + link_text), False
        )
        return bound
    except Exception as error:  # noqa: BLE001
        # A single bad link rejects the whole batch, so fall back to importing
        # the nodes alone and wiring them one by one.
        _log(f"batched graph import failed ({error}); retrying node by node", warning=True)

    try:
        graph_controller.import_nodes_from_text("\n".join(staged), False)
    except Exception as error:  # noqa: BLE001
        _log(f"graph import failed: {error}", warning=True)
        return 0
    for source, target in links:
        try:
            graph_controller.add_link(source, target, False)
        except Exception as error:  # noqa: BLE001
            _log(f"link {source} -> {target} skipped: {error}", warning=True)
    previous_exec = "URB_Begin.ExecutePin"
    for name in exec_order[1:]:
        try:
            graph_controller.add_link(previous_exec, f"{name}.ExecutePin", False)
            previous_exec = f"{name}.ExecutePin"
        except Exception as error:  # noqa: BLE001
            _log(f"exec link for '{name}' skipped: {error}", warning=True)
    return bound


# ------------------------------------------------------------------ entry point


def generate(
    skeletal_mesh,
    extracted_dir,
    manifest,
    armature,
    destination,
    package_name,
    replace=True,
):
    """Create a Control Rig asset for ``armature``; return it or ``None``."""
    bones, constraints = load_rig_metadata(extracted_dir, armature)
    if not bones:
        _log("package has no bones.json; skipping Control Rig generation", warning=True)
        return None
    if skeletal_mesh is None:
        _log("no skeletal mesh; skipping Control Rig generation", warning=True)
        return None

    control_bones = {
        item["name"]
        for item in bones
        if item.get("auto_type") == "CONTROL" or item.get("exported_type") == "CONTROL"
    }
    # A bone that a constraint already drives is a relay, not something the
    # animator grabs.  Keeping relays out of the control set makes the chain
    # resolve to the upstream control that really owns the motion.
    driven_bones = {
        item.get("owner")
        for item in constraints
        if item.get("owner") and item.get("subtarget")
    }
    control_bones -= driven_bones
    if not control_bones:
        _log("package defines no control bones; skipping Control Rig generation", warning=True)
        return None

    unit_scale = _unit_scale(manifest)
    rest, parents = {}, {}
    for item in bones:
        name = item.get("name")
        if not name:
            continue
        parents[name] = item.get("parent") or ""
        matrix = item.get("rest_matrix")
        if matrix:
            rest[name] = _transform_from_matrix(convert_rest_matrix(matrix, unit_scale))

    asset_path = f"{destination}/{sanitise_name(package_name)}_ControlRig"
    if unreal.EditorAssetLibrary.does_asset_exist(asset_path):
        if not replace:
            _log(f"'{asset_path}' already exists; Control Rig kept", warning=True)
            return None
        unreal.EditorAssetLibrary.delete_asset(asset_path)

    try:
        rig = unreal.ControlRigBlueprintFactory.create_new_control_rig_asset(asset_path, False)
    except Exception as error:  # noqa: BLE001 - factory raises RuntimeError
        _log(f"Control Rig creation failed: {error}", warning=True)
        return None
    if rig is None:
        _log("Control Rig factory returned nothing", warning=True)
        return None

    try:
        rig.set_preview_mesh(skeletal_mesh, False)
    except Exception as error:  # noqa: BLE001
        _log(f"preview mesh not set: {error}", warning=True)

    hierarchy = rig.get_hierarchy()
    hierarchy_controller = rig.get_hierarchy_controller()
    graph_controller = rig.get_controller()

    try:
        hierarchy_controller.import_preview_skeletal_mesh(skeletal_mesh, True, True, False, False)
    except Exception as error:  # noqa: BLE001
        _log(f"skeleton import into the rig failed: {error}", warning=True)

    bone_keys = {str(key.name): key for key in hierarchy.get_bones()}
    if not bone_keys:
        _log("Control Rig has no bones; generation stopped", warning=True)
        return rig

    # IK chains are needed before the controls: a relay that an IK chain owns
    # hands its descendants over to the IK control, which is how the fingers
    # stay attached to the hand.
    ik_specs = []
    try:
        ik_specs = _ik_specs(constraints, hierarchy, bone_keys, control_bones, parents)
    except Exception as error:  # noqa: BLE001
        _log(f"IK detection failed: {error}", warning=True)

    ik_controls = {spec["chain_owner"]: spec["control"] for spec in ik_specs if spec.get("chain_owner")}
    control_parents = _control_parents(parents, control_bones, ik_controls)

    try:
        created = _create_controls(
            hierarchy_controller,
            hierarchy,
            control_bones,
            control_parents,
            rest,
        )
    except Exception as error:  # noqa: BLE001
        _log(f"control creation failed: {error}", warning=True)
        created = {}

    subtargets = {}
    for item in constraints:
        if item.get("type") not in _DRIVING_CONSTRAINTS:
            continue
        owner = item.get("owner") or ""
        subtarget = item.get("subtarget") or ""
        if owner and subtarget and subtarget not in subtargets.setdefault(owner, []):
            subtargets[owner].append(subtarget)

    bound = 0
    if created:
        try:
            bound = _bind_bones(
                graph_controller,
                hierarchy,
                bone_keys,
                created,
                parents,
                subtargets,
                rest,
                ik_specs,
            )
        except Exception as error:  # noqa: BLE001
            _log(f"bone binding failed: {error}", warning=True)
        try:
            rig.recompile_vm()
        except Exception as error:  # noqa: BLE001
            _log(f"Control Rig compile warning: {error}", warning=True)

    unreal.EditorAssetLibrary.save_loaded_asset(rig, False)
    _log(f"control rig '{rig.get_name()}': {len(created)} controls, {bound} bones bound")
    return rig
