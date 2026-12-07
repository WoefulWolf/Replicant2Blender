import bpy
from mathutils import Matrix, Quaternion, Vector

from ..classes.cmf import CMF, MAGIC as CMF_MAGIC
from ..classes.kpk import KPK, MAGICS as KPK_MAGICS
from ..classes.pack import Pack
from ..util import BONE_AXES, joint_world, log

BONE_AXES_ROTATION = BONE_AXES.to_quaternion()
TO_BONE_AXES_ROTATION = BONE_AXES_ROTATION.inverted()


def motions_from_pack(pack: Pack) -> list[CMF]:
    motions = []
    for file in pack.files:
        if file.raw_content_bytes[:4] not in KPK_MAGICS:
            continue
        for kpk_file in KPK.from_bytes(file.raw_content_bytes).all_files():
            if kpk_file.data[:3] == CMF_MAGIC:
                motions.append(CMF.from_bytes(kpk_file.data))
    return motions


# Version 3 motions name their joints; older ones rely on the CJF joint order.
def bones_for_joints(amt_obj, cmf: CMF) -> list:
    if cmf.joint_names:
        bones = {b.name.upper(): b for b in amt_obj.pose.bones}
        return [bones.get(name.upper()) for name in cmf.joint_names]
    bones = {b.bone.replicant_joint_index: b for b in amt_obj.pose.bones if b.bone.replicant_joint_index >= 0}
    return [bones.get(k) for k in range(len(cmf.rotations))]


def add_curves(action, amt_obj, pose_bone, prop: str, frames: list[int], values: list) -> None:
    data_path = f'pose.bones["{bpy.utils.escape_identifier(pose_bone.name)}"].{prop}'
    for i in range(len(values[0])):
        # Blender 5.0 replaced Action.fcurves with slot-aware F-curve creation.
        if hasattr(action, "fcurves"):
            fcurve = action.fcurves.new(data_path, index=i, action_group=pose_bone.name)
        else:
            fcurve = action.fcurve_ensure_for_datablock(amt_obj, data_path, index=i, group_name=pose_bone.name)
        fcurve.keyframe_points.add(len(frames))
        fcurve.keyframe_points.foreach_set("co", [c for frame, value in zip(frames, values) for c in (frame, value[i])])
        for point in fcurve.keyframe_points:
            point.interpolation = 'LINEAR'
        fcurve.update()


# CMF tracks hold game local transforms; a pose bone's basis is relative to its rest local transform, in bone axes:
# basis = BONE_AXES^-1 @ rest^-1 @ local @ BONE_AXES, which splits into separate rotation, location and scale keys.
def build_action(amt_obj, cmf: CMF):
    action = bpy.data.actions.new(cmf.name)
    action.use_fake_user = True
    action.use_frame_range = True
    action.frame_start = 0
    action.frame_end = max(cmf.frame_count - 1, 1)
    # Blender only creates F-curves for an action that is assigned.
    amt_obj.animation_data.action = action

    missing = 0
    for joint, pose_bone in enumerate(bones_for_joints(amt_obj, cmf)):
        if pose_bone is None:
            missing += 1
            continue
        bone = pose_bone.bone
        parent_world = joint_world(bone.parent) if bone.parent else Matrix.Identity(4)
        rest_position, rest_rotation, _ = (parent_world.inverted() @ joint_world(bone)).decompose()
        rest_rotation_inverse = rest_rotation.inverted()

        rotations = cmf.rotations[joint]
        if rotations:
            keys = []
            for x, y, z, w in rotations.values:
                key = TO_BONE_AXES_ROTATION @ rest_rotation_inverse @ Quaternion((w, x, y, z)).normalized() @ BONE_AXES_ROTATION
                # Keep neighbouring keys in the same hemisphere so interpolation takes the short way round.
                if keys and keys[-1].dot(key) < 0:
                    key.negate()
                keys.append(key)
            add_curves(action, amt_obj, pose_bone, "rotation_quaternion", rotations.frames, keys)
        else:
            # A joint without a track stays at rest; keying that keeps another action's pose from lingering.
            add_curves(action, amt_obj, pose_bone, "rotation_quaternion", [0], [Quaternion()])

        positions = cmf.positions[joint]
        if positions:
            keys = [TO_BONE_AXES_ROTATION @ (rest_rotation_inverse @ (Vector(p) - rest_position)) for p in positions.values]
            add_curves(action, amt_obj, pose_bone, "location", positions.frames, keys)
        else:
            add_curves(action, amt_obj, pose_bone, "location", [0], [Vector()])

        scales = cmf.scales[joint]
        if scales:
            keys = [(BONE_AXES.inverted() @ Matrix.Diagonal((*s, 1)) @ BONE_AXES).to_scale() for s in scales.values]
            add_curves(action, amt_obj, pose_bone, "scale", scales.frames, keys)
        else:
            add_curves(action, amt_obj, pose_bone, "scale", [0], [Vector((1, 1, 1))])

    if missing:
        log.w(f"{cmf.name}: {missing} of {len(cmf.rotations)} joints have no bone in {amt_obj.name}")
    return action


def main(pack_path: str, amt_obj, name_filter: str = "") -> list:
    log.i(f"Parsing Motion PACK file... {pack_path}")
    motions = [m for m in motions_from_pack(Pack.from_file(pack_path)) if name_filter.lower() in m.name.lower()]
    log.i(f"Building {len(motions)} actions for {amt_obj.name}...")

    for pose_bone in amt_obj.pose.bones:
        pose_bone.rotation_mode = 'QUATERNION'
    if amt_obj.animation_data is None:
        amt_obj.animation_data_create()
    previous_action = amt_obj.animation_data.action
    actions = [build_action(amt_obj, cmf) for cmf in motions]
    amt_obj.animation_data.action = actions[0] if actions else previous_action
    log.i(f"Imported {len(actions)} motions")
    return actions
