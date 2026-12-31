import bisect
import os
import bpy
from mathutils import Matrix, Quaternion, Vector

from ..classes.cmf import CMF, MAGIC as CMF_MAGIC, Track
from ..classes.kpk import KPK, MAGICS as KPK_MAGICS
from ..classes.pack import Pack
from ..exporters.skeleton_export import HIPS_LIFT, node_name, vanilla_hips_top
from ..ui.progress import run_to_end
from ..util import BONE_AXES, BONE_AXES_ROTATION, TO_BONE_AXES_ROTATION, Y_UP_TO_Z_UP, is_motion_collection, log, rest_local


LINEAR = bpy.types.Keyframe.bl_rna.properties['interpolation'].enum_items['LINEAR'].value


# The name is checked on the raw header so filtered-out motions are never parsed.
def motions_from_pack(pack: Pack, name_filter: str = "") -> list[CMF]:
    motions = []
    for file in pack.files:
        if file.raw_content_bytes[:4] not in KPK_MAGICS:
            continue
        for kpk_file in KPK.from_bytes(file.raw_content_bytes).all_files():
            data = kpk_file.data
            if data[:3] == CMF_MAGIC and name_filter.lower() in data[12:76].split(b'\x00')[0].decode('utf-8', errors='replace').lower():
                motions.append(CMF.from_bytes(data))
    return motions


# Version 3 motions name their joints, matched case-sensitively as the game does; older ones rely on the CJF joint order.
def bones_for_joints(amt_obj, cmf: CMF) -> list:
    if cmf.joint_names:
        bones = {node_name(b.name): b for b in amt_obj.pose.bones}
        return [bones.get(name) for name in cmf.joint_names]
    bones = {b.bone.replicant_joint_index: b for b in amt_obj.pose.bones if b.bone.replicant_joint_index >= 0}
    return [bones.get(k) for k in range(len(cmf.rotations))]


# owner is the pose bone the curves move, or amt_obj itself
def add_curves(action, amt_obj, owner, prop: str, frames: list[int], values: list) -> None:
    data_path = prop if owner == amt_obj else f'pose.bones["{bpy.utils.escape_identifier(owner.name)}"].{prop}'
    for i in range(len(values[0])):
        # Blender 5.0 replaced Action.fcurves with slot-aware F-curve creation.
        if hasattr(action, "fcurves"):
            fcurve = action.fcurves.new(data_path, index=i, action_group=owner.name)
        else:
            fcurve = action.fcurve_ensure_for_datablock(amt_obj, data_path, index=i, group_name=owner.name)
        fcurve.keyframe_points.add(len(frames))
        fcurve.keyframe_points.foreach_set("co", [c for frame, value in zip(frames, values) for c in (frame, value[i])])
        fcurve.keyframe_points.foreach_set("interpolation", [LINEAR] * len(frames))
        fcurve.update()


def game_quaternion(value) -> Quaternion:
    x, y, z, w = value
    return Quaternion((w, x, y, z)).normalized()


def rotation_at(track, frame: int) -> Quaternion:
    if not track:
        return Quaternion()
    i = bisect.bisect_left(track.frames, frame)
    if i == len(track.frames):
        return game_quaternion(track.values[-1])
    if i == 0 or track.frames[i] == frame:
        return game_quaternion(track.values[i])
    a, b = track.frames[i - 1], track.frames[i]
    return game_quaternion(track.values[i - 1]).slerp(game_quaternion(track.values[i]), (frame - a) / (b - a))


def position_at(track, frame: int) -> Vector:
    i = bisect.bisect_left(track.frames, frame)
    if i == len(track.frames):
        return Vector(track.values[-1])
    if i == 0 or track.frames[i] == frame:
        return Vector(track.values[i])
    a, b = track.frames[i - 1], track.frames[i]
    return Vector(track.values[i - 1]).lerp(Vector(track.values[i]), (frame - a) / (b - a))


# The track that lowers the Hips Offset, see add_hips_offset
def hips_lift_track(cmf: CMF | None) -> Track | None:
    if cmf is None or HIPS_LIFT[0] not in cmf.joint_names:
        return None
    joint = cmf.joint_names.index(HIPS_LIFT[0])
    return cmf.rotations[joint] if cmf.plays(joint) else None


# Moves the hips by the part of offset that lift_track takes away
def shift_hips(positions: Track | None, rest: Vector, offset: Vector, lift_track: Track) -> Track:
    frames = sorted({*lift_track.frames, *(positions.frames if positions else ())})
    values = []
    for frame in frames:
        left = (rotation_at(lift_track, frame) @ Vector((0, 1, 0))).y
        values.append(tuple((position_at(positions, frame) if positions else rest) + offset * (1 - left)))
    return Track(frames=frames, values=values)


def is_constant(track) -> bool:
    first = track.values[0]
    return all(abs(a - b) <= 1e-4 for value in track.values for a, b in zip(value, first))


# A motion's header places the whole skeleton in the scene. Keying that on the object keeps it out of the exported bones.
def add_placement(action, amt_obj, cmf: CMF) -> None:
    placement = Matrix.LocRotScale(Vector(cmf.position), game_quaternion(cmf.rotation), Vector(cmf.scale))
    parent = amt_obj.parent.matrix_world @ amt_obj.matrix_parent_inverse if amt_obj.parent else Matrix.Identity(4)
    location, rotation, scale = (parent.inverted() @ Y_UP_TO_Z_UP @ placement).decompose()
    for prop, value in (("location", location), ("rotation_quaternion", rotation), ("scale", scale)):
        add_curves(action, amt_obj, amt_obj, prop, [0], [value])


# CMF tracks hold game local transforms; a pose bone's basis is relative to its rest local transform, in bone axes:
# basis = BONE_AXES^-1 @ rest^-1 @ local @ BONE_AXES, which splits into separate rotation, location and scale keys.
# Additive motions (flag bit 0) hold an offset the game multiplies onto the base motion's local transform from the left:
# local = offset @ base. Their positions are not plain offsets: a key equals position - offset_rotation @ position.
def build_action(amt_obj, cmf: CMF, drop_constant_locations: bool = False, hips_offset: bool = False, scene_placement: bool = False):
    additive = bool(cmf.flags & 1)
    action = bpy.data.actions.new(cmf.name)
    action.use_fake_user = True
    action.use_frame_range = True
    action.frame_start = 0
    action.frame_end = max(cmf.frame_count - 1, 1)
    # Blender only creates F-curves for an action that is assigned.
    amt_obj.animation_data.action = action

    # An additive motion plays on top of one that is already placed
    if scene_placement and not additive:
        add_placement(action, amt_obj, cmf)

    # With a HipsOffset the game keys the hips from their vanilla offset, not from the Blender rest
    hips_name, hips_rest = (hips_offset and not additive and vanilla_hips_top(amt_obj)) or (None, None)
    lift_track = hips_lift_track(cmf)
    missing = skipped = 0
    for joint, pose_bone in enumerate(bones_for_joints(amt_obj, cmf)):
        if pose_bone is None:
            missing += not cmf.joint_names or cmf.joint_names[joint] not in HIPS_LIFT
            continue
        played = cmf.plays(joint)
        skipped += not played and any((cmf.rotations[joint], cmf.positions[joint], cmf.scales[joint]))
        rest_position, rest_rotation = rest_local(pose_bone.bone)
        rest_rotation_inverse = rest_rotation.inverted()
        to_basis = TO_BONE_AXES_ROTATION @ rest_rotation_inverse
        if node_name(pose_bone.name) == hips_name:
            rest_position = hips_rest

        rotations = cmf.rotations[joint] if played else None
        if rotations:
            keys = []
            for value in rotations.values:
                local = game_quaternion(value) @ rest_rotation if additive else game_quaternion(value)
                key = to_basis @ local @ BONE_AXES_ROTATION
                # Keep neighbouring keys in the same hemisphere so interpolation takes the short way round.
                if keys and keys[-1].dot(key) < 0:
                    key.negate()
                keys.append(key)
            add_curves(action, amt_obj, pose_bone, "rotation_quaternion", rotations.frames, keys)
        else:
            # A joint without a track stays at rest; keying that keeps another action's pose from lingering.
            add_curves(action, amt_obj, pose_bone, "rotation_quaternion", [0], [Quaternion()])

        positions = cmf.positions[joint] if played else None
        # Constant locations are usually just the rest offset; dropping them lets edited bone lengths show.
        # Additive positions depend on their rotations, so they are kept.
        if drop_constant_locations and positions and not additive and pose_bone.parent and is_constant(positions):
            positions = None
        if lift_track and node_name(pose_bone.name) == hips_name:
            positions = shift_hips(positions, hips_rest, hips_rest - rest_local(pose_bone.bone)[0], lift_track)
        if positions:
            if additive:
                local = [rotation_at(rotations, f) @ rest_position + Vector(p) for f, p in zip(positions.frames, positions.values)]
            else:
                local = [Vector(p) for p in positions.values]
            keys = [to_basis @ (p - rest_position) for p in local]
            add_curves(action, amt_obj, pose_bone, "location", positions.frames, keys)
        else:
            add_curves(action, amt_obj, pose_bone, "location", [0], [Vector()])

        scales = cmf.scales[joint] if played else None
        if scales:
            keys = [(BONE_AXES.inverted() @ Matrix.Diagonal((*s, 1)) @ BONE_AXES).to_scale() for s in scales.values]
            add_curves(action, amt_obj, pose_bone, "scale", scales.frames, keys)
        else:
            add_curves(action, amt_obj, pose_bone, "scale", [0], [Vector((1, 1, 1))])

    if missing:
        log.w(f"{cmf.name}: {missing} of {len(cmf.rotations)} joints have no bone in {amt_obj.name}")
    if skipped:
        log.i(f"{cmf.name}: {skipped} tracks are masked off or past track 256, so the game ignores them; imported at rest")
    return action


def full_match(amt_obj, cmf: CMF) -> bool:
    if cmf.joint_names:
        bones = {node_name(b.name) for b in amt_obj.pose.bones}
        return all(name in bones or name in HIPS_LIFT for name in cmf.joint_names)
    # Motions can leave out a skeleton's last joints.
    return 0 < len(cmf.rotations) <= joint_count(amt_obj)


def joint_count(amt_obj) -> int:
    return sum(1 for b in amt_obj.data.bones if b.replicant_joint_index >= 0)


def motion_collection(pack_path: str):
    for collection in bpy.context.scene.collection.children:
        if collection.replicant_original_pack == pack_path and is_motion_collection(collection):
            return collection
    collection = bpy.data.collections.new(os.path.basename(pack_path))
    collection.replicant_original_pack = pack_path
    collection.replicant_export = True
    bpy.context.scene.collection.children.link(collection)
    return collection


def main(pack_path: str, armatures: list, active, name_filter: str = "", drop_constant_locations: bool = False, hips_offset: bool = False, scene_placement: bool = False) -> list:
    return run_to_end(main_steps(pack_path, armatures, active, name_filter, drop_constant_locations, hips_offset, scene_placement))


def main_steps(pack_path: str, armatures: list, active, name_filter: str = "", drop_constant_locations: bool = False, hips_offset: bool = False, scene_placement: bool = False):
    file_name = os.path.basename(pack_path)
    yield 0.0, f"{file_name}: reading"
    log.i(f"Parsing Motion PACK file... {pack_path}")
    motions = motions_from_pack(Pack.from_file(pack_path), name_filter)

    armatures = sorted(set(armatures), key=lambda a: a.name)
    chosen = []
    for cmf in motions:
        matches = [a for a in armatures if full_match(a, cmf)]
        if not matches:
            log.w(f"{cmf.name}: fits no selected armature; imported onto {active.name} for viewing only")
            chosen.append((cmf, active, False))
            continue
        # Version 1 motions fit any larger skeleton, so the closest joint count wins.
        amt_obj = active if active in matches else min(matches, key=lambda a: abs(joint_count(a) - len(cmf.rotations)))
        if len(matches) > 1 and amt_obj is not active:
            log.w(f"{cmf.name}: fits {', '.join(a.name for a in matches)}; imported onto {amt_obj.name}")
        chosen.append((cmf, amt_obj, not cmf.flags & 1))

    # Importing a motion twice would leave two actions that export to one name
    collection = motion_collection(pack_path) if any(tagged for _, _, tagged in chosen) else None
    if collection:
        imported = {node_name(a.name) for a in bpy.data.actions if a.replicant_motion_pack == collection}
        for cmf, _, tagged in chosen:
            if tagged and cmf.name in imported:
                log.w(f"{cmf.name}: already imported; delete the action to import it again")
        chosen = [c for c in chosen if not (c[2] and c[0].name in imported)]

    receiving = list(dict.fromkeys(amt_obj for _, amt_obj, _ in chosen))
    log.i(f"Building {len(chosen)} actions for {', '.join(a.name for a in receiving) or 'no armature'}...")
    for amt_obj in receiving:
        for pose_bone in amt_obj.pose.bones:
            pose_bone.rotation_mode = 'QUATERNION'
        if scene_placement:
            amt_obj.rotation_mode = 'QUATERNION'
        if amt_obj.animation_data is None:
            amt_obj.animation_data_create()

    first_actions = {}
    actions = []
    for done, (cmf, amt_obj, tagged) in enumerate(chosen):
        yield done / len(chosen), f"{file_name}: motion {done + 1} of {len(chosen)}"
        action = build_action(amt_obj, cmf, drop_constant_locations, hips_offset, scene_placement)
        action.use_cyclic = bool(cmf.flags & 2)
        if tagged:
            action.replicant_motion_pack = collection
            if amt_obj.name not in collection.objects:
                collection.objects.link(amt_obj)
        first_actions.setdefault(amt_obj, action)
        actions.append(action)
    for amt_obj, action in first_actions.items():
        amt_obj.animation_data.action = action
    log.i(f"Imported {len(actions)} motions")
    return actions
