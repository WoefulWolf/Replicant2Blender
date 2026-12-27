import os
import struct
from array import array
import time
import bpy
from mathutils import Euler, Matrix, Quaternion, Vector

from ..classes.cmf import CMF, MAGIC as CMF_MAGIC, Track
from ..classes.kpk import KPK, MAGICS as KPK_MAGICS
from ..classes.pack import Pack, PackHeader
from .skeleton_export import HIPS, joints_in_order, node_name, vanilla_hips_top
from ..importers.motion_import import hips_lift_track, shift_hips
from ..ui.progress import run_to_end
from ..util import BONE_AXES, BONE_AXES_ROTATION, TO_BONE_AXES_ROTATION, bone_curves, get_motion_export_collections, log, pick_armature, rest_local

ROTATION_PROPERTIES = {'QUATERNION': 'rotation_quaternion', 'AXIS_ANGLE': 'rotation_axis_angle'}
# Values a pose bone has at rest, used where a channel has no curve for an index
REST_VALUES = {
    'location': (0.0, 0.0, 0.0),
    'scale': (1.0, 1.0, 1.0),
    'rotation_quaternion': (1.0, 0.0, 0.0, 0.0),
    'rotation_euler': (0.0, 0.0, 0.0),
    'rotation_axis_angle': (0.0, 0.0, 1.0, 0.0),
}
REST_TOLERANCE = 1e-5
LINEAR = bpy.types.Keyframe.bl_rna.properties['interpolation'].enum_items['LINEAR'].value


class MotionExportError(Exception):
    pass


# Names only, so the export panel doesn't parse every motion.
def read_motion_names(path: str) -> list[str] | None:
    with open(path, 'rb') as f:
        header = PackHeader.from_stream(f)
        if header.magic != b'PACK':
            return None
        for i in range(header.files_count):
            # Each file entry is 20 bytes; its content offset, at byte 12, is relative to itself
            content_offset_position = header.files_offset + 20 * i + 12
            f.seek(content_offset_position)
            content_position = content_offset_position + struct.unpack('<I', f.read(4))[0]
            f.seek(content_position)
            magic, count, _ = struct.unpack('<4sII', f.read(12))
            if magic not in KPK_MAGICS:
                continue
            names = []
            for offset in struct.unpack(f'<{count}I', f.read(4 * count)):
                f.seek(content_position + offset + 12)
                names.append(f.read(64).split(b'\x00')[0].decode('utf-8', errors='replace'))
            return names
    return None


original_names_cache: dict[tuple[str, float], list[str] | None] = {}

def original_motion_names(path: str) -> list[str] | None:
    path = bpy.path.abspath(path)
    try:
        key = (path, os.path.getmtime(path))
    except OSError:
        return None
    if key not in original_names_cache:
        try:
            original_names_cache[key] = read_motion_names(path)
        except (OSError, struct.error):
            original_names_cache[key] = None
    return original_names_cache[key]


def same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(bpy.path.abspath(a))) == os.path.normcase(os.path.abspath(bpy.path.abspath(b)))


# Per-keyframe access from Python is slow, so keys are read in bulk.
# Returns the curve, the rounded key frames, and the values of keys that sit on whole frames.
def read_keys(fcurve) -> tuple:
    co = array('f', bytes(8 * len(fcurve.keyframe_points)))
    fcurve.keyframe_points.foreach_get('co', co)
    frames, values = co[0::2], co[1::2]
    exact = {int(frame): value for frame, value in zip(frames, values) if frame == int(frame)}
    return fcurve, set(map(round, frames)), exact


def non_linear(fcurve) -> bool:
    modes = array('i', bytes(4 * len(fcurve.keyframe_points)))
    fcurve.keyframe_points.foreach_get('interpolation', modes)
    return modes.count(LINEAR) != len(modes)


def key_frames(curves: list) -> set[int]:
    return set().union(*(frames for _, frames, _ in curves))


def channel_values(curves: list, prop: str, frames: list[int]) -> list[tuple]:
    rest = REST_VALUES[prop]
    columns = [[rest[i]] * len(frames) for i in range(len(rest))]
    for fcurve, _, exact in curves:
        if fcurve.array_index < len(rest):
            columns[fcurve.array_index] = [exact[f] if f in exact else fcurve.evaluate(f) for f in frames]
    return list(zip(*columns))


def basis_rotation(pose_bone, prop: str, value: tuple) -> Quaternion:
    if prop == 'rotation_quaternion':
        return Quaternion(value).normalized()
    if prop == 'rotation_axis_angle':
        return Quaternion(Vector(value[1:]), value[0])
    return Euler(value, pose_bone.rotation_mode).to_quaternion()


# Inverse of motion_import.build_action. Location keys are relative to rest_position, the bone's rest by default.
def encode_bone(pose_bone, curves: dict[str, list], frames: list[int], start: int,
                rest_position: Vector | None = None) -> tuple[Track | None, Track | None, Track | None]:
    bone_rest_position, rest_rotation = rest_local(pose_bone.bone)
    rest_position = bone_rest_position if rest_position is None else rest_position
    rotation_prop = ROTATION_PROPERTIES.get(pose_bone.rotation_mode, 'rotation_euler')
    tracks = []
    for prop in (rotation_prop, 'location', 'scale'):
        if prop not in curves:
            tracks.append(None)
            continue
        channel_frames = sorted(key_frames(curves[prop]) & set(frames) | {frames[0], frames[-1]})
        values = channel_values(curves[prop], prop, channel_frames)
        relative_frames = [frame - start for frame in channel_frames]

        if prop == 'location':
            if all(Vector(v).length < REST_TOLERANCE for v in values):
                tracks.append(None)
                continue
            keys = [tuple(rest_position + rest_rotation @ (BONE_AXES_ROTATION @ Vector(v))) for v in values]
        elif prop == 'scale':
            if all((Vector(v) - Vector((1, 1, 1))).length < REST_TOLERANCE for v in values):
                tracks.append(None)
                continue
            keys = [tuple((BONE_AXES @ Matrix.Diagonal((*v, 1)) @ BONE_AXES.inverted()).to_scale()) for v in values]
        else:
            rotations = [basis_rotation(pose_bone, prop, v) for v in values]
            # About 1e-4 rad, a few int16 steps.
            if all(Vector((q.x, q.y, q.z)).length < 5e-5 for q in rotations):
                tracks.append(None)
                continue
            keys = []
            previous = None
            for basis in rotations:
                q = (rest_rotation @ BONE_AXES_ROTATION @ basis @ TO_BONE_AXES_ROTATION).normalized()
                # Keep neighbouring keys in the same hemisphere so the game interpolates the short way round.
                if previous is not None and previous.dot(q) < 0:
                    q.negate()
                previous = q
                keys.append(tuple(max(-32768, min(32767, round(c * 32767))) for c in (q.x, q.y, q.z, q.w)))
        tracks.append(Track(frames=relative_frames, values=keys))
    return tuple(tracks)


def encode_action(action, amt_obj, name: str, original: CMF | None) -> tuple[CMF, list[str]]:
    warnings = []
    curves = {bone_name: {prop: [read_keys(fcurve) for fcurve in fcurves] for prop, fcurves in props.items()}
              for bone_name, props in bone_curves(action).items()}
    pose_bones = {pose_bone.name: pose_bone for pose_bone in amt_obj.pose.bones}

    for bone_name, props in curves.items():
        rotation_prop = ROTATION_PROPERTIES.get(pose_bones[bone_name].rotation_mode, 'rotation_euler')
        ignored = [p for p in props if p.startswith('rotation_') and p != rotation_prop]
        if ignored:
            warnings.append(f"{bone_name}: {', '.join(ignored)} ignored, the bone uses {pose_bones[bone_name].rotation_mode} rotation")
    all_curves = [fcurve for props in curves.values() for fcurve_list in props.values() for fcurve in fcurve_list]
    if any(non_linear(fcurve) for fcurve, _, _ in all_curves):
        warnings.append("has non-linear keys; the game interpolates linearly between keys")
    if any(pose_bone.constraints for pose_bone in amt_obj.pose.bones):
        warnings.append(f"constraints on {amt_obj.name} are not exported")
    if amt_obj.animation_data and (amt_obj.animation_data.nla_tracks or amt_obj.animation_data.drivers):
        warnings.append(f"NLA tracks and drivers on {amt_obj.name} are not exported")

    # Frame range: keys are written relative to the start
    frames_used = key_frames(all_curves)
    if action.use_frame_range:
        start, end = round(action.frame_start), round(action.frame_end)
    else:
        start, end = 0, max(frames_used, default=0)
    if any(frame < start or frame > end for frame in frames_used):
        warnings.append(f"keys outside frames {start}..{end} are dropped")
    frame_count = 1 if all(frame == start for frame in frames_used) else end - start + 1
    frames = list(range(start, start + frame_count))

    # With a HipsOffset the game keys the hips from their vanilla offset, not from the Blender rest
    hips_offset = bpy.context.scene.replicant_hips_offset
    hips_name, hips_rest = (hips_offset and vanilla_hips_top(amt_obj)) or (None, None)
    if hips_offset and hips_name is None and HIPS in amt_obj.data.bones:
        warnings.append("no vanilla hip height found in the original mesh PACK, so hip keys follow the Blender rest")
    encoded = {bone_name: encode_bone(pose_bones[bone_name], props, frames, start, hips_rest if node_name(bone_name) == hips_name else None)
               for bone_name, props in curves.items()}
    # The original's lift tracks are kept, so the hip keys make up for what those take away
    lift_track = hips_lift_track(original)
    if lift_track and hips_name:
        hips_bone = next(pose_bone for pose_bone in amt_obj.pose.bones if node_name(pose_bone.name) == hips_name)
        rotations, positions, scales = encoded.get(hips_bone.name, (None, None, None))
        positions = shift_hips(positions, hips_rest, rest_local(hips_bone.bone)[0] - hips_rest, lift_track)
        encoded[hips_bone.name] = (rotations, positions, scales)
    skeleton = [bone.name for bone in joints_in_order(amt_obj)]
    animated = [bone_name for bone_name in skeleton if any(encoded.get(bone_name, (None,)))]

    # Joint list: the original's joints in order, then newly animated bones. The game reads root motion from track 0,
    # so a new motion starts with the root joint.
    joints: list[tuple[str, tuple]] = []
    kept = set()  # tracks copied from the original, which keep their mask bits
    if original:
        # The game matches names case-sensitively
        by_name = {node_name(bone_name): bone_name for bone_name in pose_bones}
        by_index = {b.bone.replicant_joint_index: b.name for b in amt_obj.pose.bones if b.bone.replicant_joint_index >= 0}
        for j in range(len(original.rotations)):
            if original.joint_names:
                joint_name = original.joint_names[j]
                bone_name = by_name.get(joint_name)
            else:
                bone_name = by_index.get(j)
                if bone_name is None:
                    raise MotionExportError(f"Action {action.name}: no bone has joint index {j}; restore it to export this version 1 motion")
                joint_name = node_name(bone_name)
            if bone_name is None:
                # A joint whose bone is gone keeps its original keys
                kept.add(j)
                joints.append((joint_name, (original.rotations[j], original.positions[j], original.scales[j])))
            else:
                joints.append((joint_name, encoded.get(bone_name, (None, None, None))))
        listed = {by_name.get(joint_name) for joint_name, _ in joints}
        added = [bone_name for bone_name in animated if bone_name not in listed]
    else:
        added = [bone_name for bone_name in skeleton[:1] if bone_name not in animated] + animated
    joints += [(node_name(bone_name), encoded.get(bone_name, (None, None, None))) for bone_name in added]

    flags = (original.flags if original else 0) & ~2 | (2 if action.use_cyclic else 0)
    # The game skips tracks whose mask bit is clear, so every track this action keys gets its bit
    joint_mask = bytearray(original.joint_mask) if original else bytearray(b'\xff' * 32)
    for j, (_, tracks) in enumerate(joints[:8 * len(joint_mask)]):
        if any(tracks) and j not in kept:
            joint_mask[j // 8] |= 1 << (j % 8)
    ignored = [joint_name for joint_name, tracks in joints[8 * len(joint_mask):] if any(tracks)]
    if ignored:
        warnings.append(f"the game plays only the first {8 * len(joint_mask)} tracks; {', '.join(ignored)} won't move")

    cmf = CMF(
        version=3,
        frame_count=frame_count,
        flags=flags,
        name=name,
        joint_mask=bytes(joint_mask),
        rotation=original.rotation if original else (0.0, 0.0, 0.0, 1.0),
        position=original.position if original else (0.0, 0.0, 0.0),
        scale=original.scale if original else (1.0, 1.0, 1.0),
        rotations=[tracks[0] for _, tracks in joints],
        positions=[tracks[1] for _, tracks in joints],
        scales=[tracks[2] for _, tracks in joints],
        joint_names=[joint_name for joint_name, _ in joints]
    )
    return cmf, warnings


def motion_names(kpk_bytes: bytes) -> list[str]:
    return [entry.data[12:76].split(b'\x00')[0].decode('utf-8', errors='replace') for entry in KPK.from_bytes(kpk_bytes).files]


def export_collection(operator, collection, directory: str):
    original_path = bpy.path.abspath(collection.replicant_original_pack)
    if not collection.replicant_original_pack:
        raise MotionExportError("No original PACK set")
    if not os.path.isfile(original_path):
        raise MotionExportError(f"Original PACK not found: {original_path}")
    output_path = os.path.join(directory, os.path.basename(original_path))
    if same_path(output_path, original_path):
        raise MotionExportError("Exporting would overwrite the original PACK; pick another folder")

    file_name = os.path.basename(original_path)
    yield 0.0, f"{file_name}: reading"
    log.i(f"{collection.name}: reading {original_path}")
    # Only the flat, unnamed motion containers the game uses are supported
    pack = Pack.from_file(original_path)
    kpk_files = [f for f in pack.files if f.raw_content_bytes[:4] in KPK_MAGICS]
    if len(kpk_files) != 1:
        raise MotionExportError("Not a motion PACK")
    kpk_bytes = kpk_files[0].raw_content_bytes
    magic, count, unknown = struct.unpack_from('<4sII', kpk_bytes)
    offsets = struct.unpack_from(f'<{count}I', kpk_bytes, 12)
    name_size = struct.unpack_from('<I', kpk_bytes, 12 + 8 * count)[0]
    entries = [entry.data for entry in KPK.from_bytes(kpk_bytes).files]
    if magic != KPK_MAGICS[0] or unknown or name_size or 0 in offsets or any(entry[:3] != CMF_MAGIC for entry in entries):
        raise MotionExportError("Unsupported motion container")

    names = motion_names(kpk_bytes)
    index = {}
    for i, name in enumerate(names):
        if name in index:
            raise MotionExportError(f"The original PACK has two motions named {name}")
        index[name] = i

    actions = {}
    for action in bpy.data.actions:
        if action.replicant_motion_pack != collection:
            continue
        name = node_name(action.name)
        if name in actions:
            raise MotionExportError(f"Actions {actions[name].name} and {action.name} both export as {name}")
        if len(name.encode('utf-8')) > 63:
            raise MotionExportError(f"Action {action.name}: name longer than 63 bytes")
        actions[name] = action

    armatures = [o for o in collection.objects if o.type == 'ARMATURE']
    replaced = appended = skipped = 0
    for done, (name, action) in enumerate(actions.items()):
        yield done / len(actions), f"{file_name}: motion {done + 1} of {len(actions)}"
        if done % 50 == 0:
            log.i(f"{collection.name}: encoding actions {done + 1}-{min(done + 50, len(actions))} of {len(actions)}")
        i = index.get(name)
        original = None
        if i is not None:
            if struct.unpack_from('<I', entries[i], 8)[0] & 1:
                operator.report({'WARNING'}, f"{action.name}: the original motion is additive, which can't be edited yet; kept unchanged")
                skipped += 1
                continue
            original = CMF.from_bytes(entries[i])
        amt_obj = pick_armature(action, armatures)
        if isinstance(amt_obj, str):
            raise MotionExportError(f"Action {action.name}: {amt_obj}")
        cmf, warnings = encode_action(action, amt_obj, name, original)
        for warning in warnings:
            operator.report({'WARNING'}, f"{action.name}: {warning}")
        if i is None:
            entries.append(cmf.to_bytes())
            names.append(name)
            appended += 1
        else:
            entries[i] = cmf.to_bytes()
            replaced += 1
    kpk_files[0].raw_content_bytes = KPK.to_bytes(entries)
    yield 1.0, f"{file_name}: writing"
    log.i(f"{collection.name}: writing {output_path}")

    # Write beside the target and check it reads back before replacing anything
    data = pack.to_bytes()
    temporary_path = output_path + ".tmp"
    with open(temporary_path, 'wb') as f:
        f.write(data)
    written = [f.raw_content_bytes for f in Pack.from_bytes(data).files if f.raw_content_bytes[:4] in KPK_MAGICS]
    if len(written) != 1 or motion_names(written[0]) != names:
        os.remove(temporary_path)
        raise MotionExportError("The written PACK did not read back as expected; nothing was written")
    os.replace(temporary_path, output_path)

    copied = len(names) - replaced - appended
    operator.report({'INFO'}, f"{os.path.basename(output_path)}: {replaced} replaced, {appended} added, {copied} copied, {skipped} skipped, {len(data) / 1e6:.1f} MB")


def export(operator) -> set:
    return run_to_end(export_steps(operator))


def export_steps(operator):
    start = time.perf_counter()
    collections = get_motion_export_collections()
    file_names = [os.path.basename(bpy.path.abspath(c.replicant_original_pack)) for c in collections]
    clashes = sorted({n for n in file_names if file_names.count(n) > 1})
    if clashes:
        operator.report({'ERROR'}, f"Several motion collections would write {', '.join(clashes)}; untick all but one")
        return {'CANCELLED'}

    written = 0
    for collection in collections:
        try:
            yield from export_collection(operator, collection, operator.directory)
            written += 1
        except MotionExportError as e:
            operator.report({'ERROR'}, f"{collection.name}: {e}")
    log.i(f"Motion export finished in {time.perf_counter() - start:.1f}s")
    return {'FINISHED'} if written else {'CANCELLED'}
