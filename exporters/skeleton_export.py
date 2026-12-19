import os
import re

import bpy
from mathutils import Matrix, Vector

from ..classes.cjf import CJF
from ..classes.pack import Pack
from ..classes.mesh_head import Bone, Node, tpGxMeshHead
from ..util import Y_UP_TO_Z_UP, cjf_file_name, joint_world, matrix_from_cjf, matrix_to_cjf

# Blender appends ".001" etc. when a name is already taken (e.g. a second pack's RootNode).
_BLENDER_SUFFIX = re.compile(r"\.\d{3}$")

HIPS = "HipsBone"
HIPS_OFFSET = "HipsOffset"


def node_name(blender_name: str) -> str:
    return _BLENDER_SUFFIX.sub("", blender_name)


def cjf_target(amt_obj) -> tuple | None:
    collection = next((c for c in amt_obj.users_collection if cjf_file_name(c)), None)
    return (collection, cjf_file_name(collection), node_name(amt_obj.name)) if collection else None


# Motions most likely address joints by index, so imported joints keep theirs and new bones go last.
def joints_in_order(amt_obj) -> list:
    seen = set()
    known, added = [], []
    for bone in amt_obj.data.bones:
        index = bone.replicant_joint_index
        # A duplicated bone copies its index; only the first keeps it.
        if index >= 0 and index not in seen:
            seen.add(index)
            known.append(bone)
        else:
            added.append(bone)
    return sorted(known, key=lambda b: b.replicant_joint_index) + added


# Matches the game's lengths: distance to the first child, or for leaves the offset from the parent.
def _length(bone, children: list) -> float:
    head = joint_world(bone).to_translation()
    if children:
        return (joint_world(children[0]).to_translation() - head).length
    if bone.parent:
        return (head - joint_world(bone.parent).to_translation()).length
    return 0.0


def _ritter_sphere(points: list[Vector]) -> tuple[Vector, float]:
    if not points:
        return Vector((0, 0, 0)), 0.0
    x = points[0]
    y = max(points, key=lambda p: (p - x).length)
    z = max(points, key=lambda p: (p - y).length)
    center, radius = (y + z) / 2, (y - z).length / 2
    for p in points:
        d = (p - center).length
        if d > radius:
            new_radius = (radius + d) / 2
            center = center + (p - center) * ((new_radius - radius) / d)
            radius = new_radius
    return center, radius


def build_cjf(amt_obj, name: str) -> CJF:
    bones = joints_in_order(amt_obj)
    index = {b.name: i for i, b in enumerate(bones)}
    parents = [index[b.parent.name] if b.parent else -1 for b in bones]
    children = [[c for c in range(len(bones)) if parents[c] == k] for k in range(len(bones))]

    first_children = [kids[0] if kids else -1 for kids in children]
    next_siblings = [-1] * len(bones)
    for kids in children:
        for a, b in zip(kids, kids[1:]):
            next_siblings[a] = b

    worlds = [joint_world(b) for b in bones]
    local_transforms = []
    for k, world in enumerate(worlds):
        local = worlds[parents[k]].inverted() @ world if parents[k] >= 0 else world
        loc, rot, scale = local.decompose()
        local_transforms.append((rot.x, rot.y, rot.z, rot.w, loc.x, loc.y, loc.z, 0.0, scale.x, scale.y, scale.z, 0.0))

    points = [w.to_translation() for w in worlds]
    center, radius = _ritter_sphere(points)
    bounds = (*(min((p[i] for p in points), default=0.0) for i in range(3)),
              *(max((p[i] for p in points), default=0.0) for i in range(3)), *center, radius)

    return CJF(
        name=name,
        flag=amt_obj.data.replicant_cjf_flag,
        bounds=bounds,
        joint_names=[b.name for b in bones],
        lengths=[_length(b, [bones[c] for c in children[k]]) for k, b in enumerate(bones)],
        parents=parents,
        first_children=first_children,
        next_siblings=next_siblings,
        matrices=[tuple(matrix_to_cjf(w)) for w in worlds],
        inverse_matrices=[tuple(matrix_to_cjf(w.inverted())) for w in worlds],
        local_transforms=local_transforms,
    )


# The joint carrying the hip height: HipsBone or its ancestor right under N_ALL (Root on N_ALL > Root > Hip > HipsBone).
def hips_top(names: list[str], parents: list[int]) -> int | None:
    if HIPS not in names:
        return None
    j = names.index(HIPS)
    while parents[j] >= 0 and parents[parents[j]] >= 0 and names[parents[j]] != HIPS_OFFSET:
        j = parents[j]
    return j if parents[j] >= 0 else None


# Motions key the hip height as an absolute position, so longer legs end up in the ground. The hips_top joint gets its
# offset from original (the CJF being replaced) back and the difference goes into a HipsOffset joint above it, which
# no motion animates. Returns whether the CJF has a HipsOffset afterwards.
def add_hips_offset(cjf: CJF, original: CJF | None) -> bool:
    hips = hips_top(cjf.joint_names, cjf.parents)
    if original is None or hips is None or cjf.joint_names[hips] not in original.joint_names:
        return False
    offset_joint = cjf.parents[hips] if cjf.joint_names[cjf.parents[hips]] == HIPS_OFFSET else None
    parent = cjf.parents[offset_joint if offset_joint is not None else hips]
    vanilla = Vector(original.local_transforms[original.joint_names.index(cjf.joint_names[hips])][4:7])
    parent_world = matrix_from_cjf(cjf.matrices[parent])
    hips_world = matrix_from_cjf(cjf.matrices[hips])
    offset = (parent_world.inverted() @ hips_world).to_translation() - vanilla
    if offset_joint is None:
        if offset.length < 1e-4:
            return False
        offset_joint = len(cjf.joint_names)
        cjf.joint_names.append(HIPS_OFFSET)
        cjf.parents.append(parent)
        cjf.lengths.append(0.0)
        cjf.matrices.append(())
        cjf.inverse_matrices.append(())
        cjf.local_transforms.append(())
        # Swap HipsOffset in for the hip joint among its parent's children
        if cjf.first_children[parent] == hips:
            cjf.first_children[parent] = offset_joint
        else:
            sibling = cjf.first_children[parent]
            while cjf.next_siblings[sibling] != hips:
                sibling = cjf.next_siblings[sibling]
            cjf.next_siblings[sibling] = offset_joint
        cjf.next_siblings.append(cjf.next_siblings[hips])
        cjf.next_siblings[hips] = -1
        cjf.first_children.append(hips)
        cjf.parents[hips] = offset_joint

    offset_world = parent_world @ Matrix.Translation(offset)
    cjf.lengths[offset_joint] = offset.length
    cjf.matrices[offset_joint] = tuple(matrix_to_cjf(offset_world))
    cjf.inverse_matrices[offset_joint] = tuple(matrix_to_cjf(offset_world.inverted()))
    cjf.local_transforms[offset_joint] = (0.0, 0.0, 0.0, 1.0, *offset, 0.0, 1.0, 1.0, 1.0, 0.0)
    loc, rot, scale = (offset_world.inverted() @ hips_world).decompose()
    cjf.local_transforms[hips] = (rot.x, rot.y, rot.z, rot.w, loc.x, loc.y, loc.z, 0.0, scale.x, scale.y, scale.z, 0.0)
    return True


_vanilla_hips_cache: dict[tuple, tuple[str, Vector] | None] = {}


# Name and local position of the hips_top joint in the original mesh PACK's CJF, which motions key against once the
# skeleton has a HipsOffset.
def vanilla_hips_top(amt_obj) -> tuple[str, Vector] | None:
    if HIPS not in amt_obj.data.bones:
        return None
    target = cjf_target(amt_obj)
    if target is None:
        return None
    collection, cjf_file, _ = target
    root = next((c for c in bpy.data.collections if c.children.get(collection.name) == collection), None)
    path = bpy.path.abspath(root.replicant_original_pack) if root else ""
    if not os.path.isfile(path):
        return None
    key = (os.path.normcase(os.path.abspath(path)), os.path.getmtime(path), cjf_file)
    if key not in _vanilla_hips_cache:
        cjf = next((f.cjf for f in Pack.from_file(path).files if f.name == cjf_file and f.cjf), None)
        hips = hips_top(cjf.joint_names, cjf.parents) if cjf else None
        _vanilla_hips_cache[key] = (cjf.joint_names[hips], Vector(cjf.local_transforms[hips][4:7])) if hips is not None else None
    return _vanilla_hips_cache[key]


def build_nodes(empties: list, amt_obj) -> list[Node]:
    bones = joints_in_order(amt_obj) if amt_obj else []
    holder = amt_obj.parent if amt_obj and amt_obj.parent in empties else None

    def parent_of(item):
        if item in bones:
            return item.parent if item.parent else holder
        if item.parent in empties:
            return item.parent
        if amt_obj and item.parent == amt_obj and item.parent_type == 'BONE' and item.parent_bone in amt_obj.data.bones:
            return amt_obj.data.bones[item.parent_bone]
        return None

    def game_world(item) -> Matrix:
        return joint_world(item) if item in bones else Y_UP_TO_Z_UP.inverted() @ item.matrix_world

    items = list(empties) + bones
    parents = [parent_of(i) for i in items]

    ordered = []

    def visit(k):
        ordered.append(k)
        for c, parent in enumerate(parents):
            if parent is not None and parent == items[k]:
                visit(c)

    for k, parent in enumerate(parents):
        if parent is None:
            visit(k)

    position = {k: n for n, k in enumerate(ordered)}
    nodes = []
    for k in ordered:
        item, parent = items[k], parents[k]
        world = game_world(item)
        local = game_world(parent).inverted() @ world if parent is not None else world
        loc, rot, scale = local.decompose()
        nodes.append(Node(
            name=item.name if item in bones else node_name(item.name),
            parent_index=position[items.index(parent)] if parent is not None else -1,
            rotation=(rot.x, rot.y, rot.z, rot.w),
            scale=tuple(scale),
            position=tuple(loc),
        ))
    return nodes


def build_mesh_head_skeleton(head: tpGxMeshHead, amt_obj, used_bone_names: set[str], empties: list) -> dict[str, int]:
    head.nodes = build_nodes(empties, amt_obj)
    head.bones = []
    if amt_obj is None:
        return {}

    bones = joints_in_order(amt_obj)
    # With a CJF the game pairs mesh bone i with CJF joint i (node index -1), so every joint is listed in CJF order;
    # without one it finds each bone through its same-named node, so only the used bones are needed.
    has_cjf = cjf_target(amt_obj) is not None
    node_indices = {node.name: i for i, node in enumerate(head.nodes)}
    for bone in bones:
        if not has_cjf and bone.name not in used_bone_names:
            continue
        world = joint_world(bone)
        head.bones.append(Bone(
            name=bone.name,
            node_index=-1 if has_cjf else node_indices[bone.name],
            length=_length(bone, [c for c in bones if c.parent == bone]),
            bind_matrix=[list(row) for row in world],
            inverse_bind_matrix=[list(row) for row in world.inverted()],
        ))
    return {b.name: i for i, b in enumerate(head.bones)}
