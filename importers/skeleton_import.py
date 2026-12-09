import os
import statistics
from dataclasses import dataclass

import bpy
from mathutils import Matrix, Quaternion, Vector

from ..classes.cjf import CJF, MAGIC as CJF_MAGIC
from ..classes.common import Import
from ..classes.mesh_head import tpGxMeshHead
from ..classes.pack import Pack, PackHeader
from ..exporters.mesh_export import get_all_layer_collections_recursive
from ..util import BONE_AXES, Y_UP_TO_Z_UP, joint_world, log, matrix_from_cjf


@dataclass
class Joint:
    name: str
    parent: int
    world: Matrix
    length: float
    joint_index: int


def matrix_from_rows(flat) -> Matrix:
    return Matrix([flat[0:4], flat[4:8], flat[8:12], flat[12:16]])


def without_scale(m: Matrix) -> Matrix:
    loc, rot, _ = m.decompose()
    return Matrix.LocRotScale(loc, rot, None)


def pack_needs_external_skeleton(pack: Pack) -> bool:
    has_bones = any(f.content and f.content.asset_type == "tpGxMeshHead" and f.content.asset_data.bones for f in pack.files)
    return has_bones and not any(f.cjf for f in pack.files)


# A mesh PACK without a CJF gets its skeleton from the legacy model PACK that a
# snow/chara/parts/parts_*_model PACK imports alongside it.
def find_external_skeleton(pack_path: str) -> str | None:
    root = os.path.dirname(os.path.abspath(pack_path))
    while not os.path.isdir(os.path.join(root, "snow", "chara", "parts")):
        parent = os.path.dirname(root)
        if parent == root:
            return None
        root = parent

    mesh_import = os.path.relpath(os.path.abspath(pack_path), root).replace("\\", "/")
    mesh_import = mesh_import.removesuffix(".xap")
    parts_dir = os.path.join(root, "snow", "chara", "parts")
    for filename in os.listdir(parts_dir):
        if not filename.startswith("parts_"):
            continue
        with open(os.path.join(parts_dir, filename), "rb") as f:
            try:
                header = PackHeader.from_stream(f)
                f.seek(header.imports_offset)
                paths = [Import.from_stream(f).path for _ in range(header.imports_count)]
            except Exception:
                continue
        if mesh_import not in paths:
            continue
        for path in paths:
            if path.endswith("_mdvl"):
                full = os.path.join(root, *path.split("/"))
                return full + ".xap" if not os.path.isfile(full) and os.path.isfile(full + ".xap") else full
    return None


def read_cjf_from_file(path: str) -> CJF:
    with open(path, "rb") as f:
        data = f.read()
    start = data.find(CJF_MAGIC)
    if start < 0:
        raise ValueError(f"No CJF found in {path}")
    return CJF.from_bytes(data[start:])


def _joints_from_cjf(cjf: CJF, heads: list[tpGxMeshHead], respell: bool) -> list[Joint]:
    # Legacy CJFs use upper-case joint names, so those bones take the mesh head's spelling. A pack's own CJF keeps its
    # spelling even where the mesh head differs (kaine020 "head"): motions find joints by exact name, meshes don't.
    spelled = {b.name.upper(): b.name for h in heads for b in h.bones} if respell else {}
    if respell:
        spelled.update({n.name.upper(): n.name for h in heads for n in h.nodes if n.name.upper() not in spelled})
    return [Joint(name=spelled.get(name.upper(), name), parent=cjf.parents[k],
                  world=matrix_from_cjf(cjf.matrices[k]), length=cjf.lengths[k], joint_index=k)
            for k, name in enumerate(cjf.joint_names)]


def _joints_from_mesh_heads(heads: list[tpGxMeshHead]) -> list[Joint]:
    bones = {}
    for head in heads:
        for bone in head.bones:
            bones.setdefault(bone.name, bone)
    names = list(bones)

    node_parent = {}
    for head in heads:
        for node in head.nodes:
            if node.name not in node_parent:
                node_parent[node.name] = head.nodes[node.parent_index].name if node.parent_index >= 0 else None

    def parent_bone(name):
        parent = node_parent.get(name)
        while parent is not None and parent not in bones:
            parent = node_parent.get(parent)
        return names.index(parent) if parent is not None else -1

    return [Joint(name=name, parent=parent_bone(name),
                  world=matrix_from_rows([v for row in bones[name].inverse_bind_matrix for v in row]).inverted(),
                  length=bones[name].length, joint_index=-1)
            for name in names]


def build_armature(name: str, collection, heads: list[tpGxMeshHead], cjf: CJF | None, respell: bool = False) -> bpy.types.Object:
    joints = _joints_from_cjf(cjf, heads, respell) if cjf else _joints_from_mesh_heads(heads)

    positive = [j.length for j in joints if j.length > 1e-6]
    min_length = 0.1 * statistics.median(positive) if positive else 0.01

    amt = bpy.data.armatures.new(name)
    amt_obj = bpy.data.objects.new(name, amt)
    collection.objects.link(amt_obj)
    amt_obj.matrix_world = Y_UP_TO_Z_UP
    if cjf:
        amt.replicant_cjf_flag = cjf.flag

    bpy.context.view_layer.objects.active = amt_obj
    bpy.ops.object.mode_set(mode='EDIT')
    edit_bones = []
    for joint in joints:
        edit_bone = amt.edit_bones.new(joint.name)
        joint.name = edit_bone.name
        edit_bone.head = (0, 0, 0)
        # Very short bones would lose their direction to float32 head/tail precision.
        edit_bone.tail = (0, max(joint.length, min_length), 0)
        edit_bone.matrix = without_scale(joint.world) @ BONE_AXES
        edit_bones.append(edit_bone)
    for joint, edit_bone in zip(joints, edit_bones):
        if joint.parent >= 0:
            edit_bone.parent = edit_bones[joint.parent]
    bpy.ops.object.mode_set(mode='OBJECT')

    for joint in joints:
        amt.bones[joint.name].replicant_joint_index = joint.joint_index

    log.i(f"Built armature {amt_obj.name} with {len(joints)} bones")
    return amt_obj


# The game pairs mesh bones with joints case-insensitively.
def bone_spelling(amt_obj) -> dict[str, str]:
    return {b.name.upper(): b.name for b in amt_obj.data.bones}


def armature_covers(amt_obj, head: tpGxMeshHead) -> bool:
    spelling = bone_spelling(amt_obj)
    return all(b.name.upper() in spelling for b in head.bones)


def node_local_matrix(node) -> Matrix:
    x, y, z, w = node.rotation
    return Matrix.LocRotScale(Vector(node.position), Quaternion((w, x, y, z)), Vector(node.scale))


def build_node_empties(collection, heads: list[tpGxMeshHead], amt_obj) -> None:
    bones = amt_obj.data.bones if amt_obj else {}
    # A joint's node may be spelled differently from its bone
    spelling = bone_spelling(amt_obj) if amt_obj else {}

    def is_bone(name):
        return name is not None and name in bones

    nodes, parents = {}, {}
    for head in heads:
        for node in head.nodes:
            name = spelling.get(node.name.upper(), node.name)
            if name not in nodes:
                nodes[name] = node
                parent = head.nodes[node.parent_index].name if node.parent_index >= 0 else None
                parents[name] = spelling.get(parent.upper(), parent) if parent else None

    world: dict[str, Matrix] = {}

    def game_world(name) -> Matrix:
        if name not in world:
            if is_bone(name):
                world[name] = joint_world(bones[name])
            else:
                parent = parents[name]
                local = node_local_matrix(nodes[name])
                world[name] = game_world(parent) @ local if parent else local
        return world[name]

    empties = {}
    nodes_collection = None
    for name in nodes:
        # Bones already stand for their own nodes.
        if is_bone(name):
            continue
        if nodes_collection is None:
            nodes_collection = bpy.data.collections.new("Nodes")
            collection.children.link(nodes_collection)
        empty = bpy.data.objects.new(name, None)
        empty.empty_display_type = 'PLAIN_AXES'
        empty.empty_display_size = 0.05
        nodes_collection.objects.link(empty)
        empties[name] = empty

    for name, empty in empties.items():
        parent = parents[name]
        if parent in empties:
            empty.parent = empties[parent]
        elif is_bone(parent):
            empty.parent = amt_obj
            empty.parent_type = 'BONE'
            empty.parent_bone = parent
        empty.matrix_world = Y_UP_TO_Z_UP @ game_world(name)

    # Root joints hang under a node (e.g. KAINE020); parenting the armature to it keeps that link for export.
    if amt_obj:
        holder = next((parents[b.name] for b in bones if b.parent is None and parents.get(b.name) in empties), None)
        ancestor = empties.get(holder)
        while ancestor is not None and ancestor != amt_obj:
            ancestor = ancestor.parent
        if holder and ancestor is None:
            amt_obj.parent = empties[holder]
            amt_obj.matrix_world = Y_UP_TO_Z_UP

    if nodes_collection:
        layer_collection = next(lc for lc in get_all_layer_collections_recursive(bpy.context.view_layer.layer_collection)
                                if lc.collection == nodes_collection)
        layer_collection.hide_viewport = True
