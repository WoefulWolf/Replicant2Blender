import os
import re
from bmesh.types import BMesh

from ..classes.mesh_asset import tpGxMeshAssetV2
from ..classes.asset_package import tpXonAssetHeader
from ..classes.mesh_data import ColorsBuffer
from ..classes.common import VertexBufferType
from ..classes.mesh_data import BonesBuffer, NormalsBuffer, PositionsBuffer, UVsBuffer, WeightsBuffer, tpGxMeshData
from ..classes.mesh_head import tpGxMeshHead
from ..classes.pack import Pack, PackFile
from ..util import log
from .skeleton_import import armature_covers, bone_spelling, build_armature, build_node_empties, read_cjf_from_file

from mathutils import Vector
import bpy, bmesh, math

def build_pack_armatures(pack: Pack, pack_name: str, collection, heads: list[tpGxMeshHead], skeleton_path: str | None) -> list:
    skinned = [h for h in heads if h.bones]
    if not skinned:
        return []
    cjf_files = sorted((f for f in pack.files if f.cjf), key=lambda f: not f.name.endswith(".cjf"))
    if cjf_files:
        armatures = []
        for f in cjf_files:
            cjf_collection = bpy.data.collections.new(f.name)
            collection.children.link(cjf_collection)
            cjf_collection.replicant_export = True
            armatures.append(build_armature(f.cjf.name, cjf_collection, skinned, f.cjf))
        return armatures
    if skeleton_path:
        try:
            cjf = read_cjf_from_file(skeleton_path)
            return [build_armature(f"{os.path.basename(skeleton_path)}.{cjf.name}", collection, skinned, cjf, respell=True)]
        except Exception as e:
            log.e(f"Could not read a skeleton from {skeleton_path}, building it from the mesh instead: {e}")
    return [build_armature(f"{pack_name}.mesh", collection, skinned, None)]

# Every LOD mesh in the game is named <name>.lod<n>.rmesh.
LOD_NAME = re.compile(r'\.lod\d+\.rmesh$')


def construct_meshes(pack_path: str, pack: Pack, skeleton_path: str | None = None, skip_lods: bool = False):
    log.i("Generating Blender Objects...")

    pack_filename = os.path.basename(pack_path)
    yield 0.0, f"{pack_filename}: building skeleton"
    pack_collection = bpy.data.collections.new(pack_filename)
    pack_collection.replicant_original_pack = pack_path
    pack_collection.replicant_export = True
    
    bpy.context.scene.collection.children.link(pack_collection)

    heads = [f.content.asset_data for f in pack.files if f.content and f.content.asset_type == "tpGxMeshHead"]
    armatures = build_pack_armatures(pack, pack_filename, pack_collection, heads, skeleton_path)
    build_node_empties(pack_collection, heads, armatures[0] if armatures else None)

    mesh_files = [f for f in pack.files if f.content and f.content.asset_type == "tpGxMeshHead" and not (skip_lods and LOD_NAME.search(f.name))]
    total_objects = sum(len(f.content.asset_data.objects) for f in mesh_files)
    built = 0
    for i, file in enumerate(pack.files):
        if not any(file is f for f in mesh_files):
            continue
        mesh_file = file

        log.i(f"Generating object {mesh_file.name}")
        mesh_collection = bpy.data.collections.new(mesh_file.name)
        pack_collection.children.link(mesh_collection)
        mesh_collection.replicant_export = True

        asset_header: tpXonAssetHeader = pack.asset_packages[0].content.asset_data
        mesh_asset: tpGxMeshAssetV2 = asset_header.assets[0].asset_content
        for mesh in mesh_asset.meshes:
            if mesh.name == mesh_file.name:
                mesh_collection.replicant_lod_distance = mesh.lod_distance
                break

        mesh_bxon = mesh_file.content
        mesh_head: tpGxMeshHead = mesh_bxon.asset_data

        amt_obj = None
        if mesh_head.bones:
            amt_obj = next((a for a in armatures if armature_covers(a, mesh_head)), armatures[0])
            if not armature_covers(amt_obj, mesh_head):
                log.w(f"{mesh_file.name} uses bones missing from {amt_obj.name}; those parts will not deform.")

        # Get mesh data for this file
        mesh_data: tpGxMeshData | None = None
        for file_data in pack.files_data:
            if file_data.file_index == i and file_data.mesh_data:
                mesh_data = file_data.mesh_data
                break

        if mesh_data is None:
            continue

        # Create objects
        for k in range(len(mesh_head.objects)):
            obj_name = mesh_file.name + str(k)
            yield built / max(total_objects, 1), f"{pack_filename}: {obj_name}"
            built += 1

            b_mesh = bpy.data.meshes.new(obj_name)
            b_obj = bpy.data.objects.new(obj_name, b_mesh)

            # Removed in 4.1
            if bpy.app.version < (4, 1, 0):
                b_obj.data.use_auto_smooth = True

            vertex_buffers = mesh_data.object_vertex_buffers[k]
            index_buffer = mesh_data.object_indices[k]

            positions_buffer: PositionsBuffer = vertex_buffers.get_buffers_of_type(VertexBufferType.POSITION)[0]
            normals_buffer: NormalsBuffer = vertex_buffers.get_buffers_of_type(VertexBufferType.NORMAL)[0]

            mesh_collection.objects.link(b_obj)
            # Triangles with a repeated vertex draw nothing, but hang Blender's edit mode.
            kept_faces = [n for n, tri in enumerate(index_buffer.indices) if len(set(tri)) == 3]
            face_remap = {old: new for new, old in enumerate(kept_faces)}
            b_mesh.from_pydata(positions_buffer.positions, [], [index_buffer.indices[n] for n in kept_faces])
            b_mesh.normals_split_custom_set_from_vertices(normals_buffer.normals)
            b_mesh.update(calc_edges=True)

            # Create vertex groups for bones, spelled like the armature's so they deform
            spelling = bone_spelling(amt_obj) if amt_obj else {}
            for bone in mesh_head.bones:
                b_obj.vertex_groups.new(name=spelling.get(bone.name.upper(), bone.name))

            # Assign colors
            colors_buffers: list[ColorsBuffer] = vertex_buffers.get_buffers_of_type(VertexBufferType.COLOR)
            for m, color_buffer in enumerate(colors_buffers):
                color_layer_name = f"Color{m}"
                if color_layer_name in b_mesh.color_attributes:
                    color_layer = b_mesh.color_attributes[color_layer_name]
                else:
                    color_layer = b_mesh.color_attributes.new(
                        name=color_layer_name,
                        type='BYTE_COLOR',
                        domain='CORNER'
                    )
                colors = color_layer.data
                for loop in b_mesh.loops:
                    index = loop.vertex_index
                    colors[loop.index].color = (color_buffer.colors[index])


            # Assign weights
            used_vertex_groups = set()
            weights_buffers: list[WeightsBuffer] = vertex_buffers.get_buffers_of_type(VertexBufferType.WEIGHTS)
            bones_buffers: list[BonesBuffer] = vertex_buffers.get_buffers_of_type(VertexBufferType.BONES)
            if len(weights_buffers) > 0 and len(bones_buffers) > 0:
                weights_buffer = weights_buffers[0]
                bones_buffer = bones_buffers[0]

                for m, weight in enumerate(weights_buffer.weights):
                    # Filter out any floating point issues
                    for n, val in enumerate(weight):
                        if (val < 0.000001):
                            weight[n] = 0
                    weight = [float(n)/sum(weight) for n in weight]

                    bone_indices: list[int] = bones_buffer.bones[m]
                    for bone_index, vertex_weight in zip(bone_indices, weight):
                        if vertex_weight > 0:
                            group = b_obj.vertex_groups[bone_index]
                            group.add([m], vertex_weight, "REPLACE")
                            used_vertex_groups.add(group)
            elif len(bones_buffers) > 0:
                bones_buffer = bones_buffers[0]
                for m, bone_indices in enumerate(bones_buffer.bones):
                    # No weights buffer, assume 100% weight for the first bone
                    first_bone_group = b_obj.vertex_groups[bone_indices[0]]
                    first_bone_group.add([m], 1.0, "REPLACE")
                    used_vertex_groups.add(first_bone_group)

            unused_vertex_groups = set(b_obj.vertex_groups).difference(used_vertex_groups)
            for vg in unused_vertex_groups:
                b_obj.vertex_groups.remove(vg)

            # Assign UVs
            uv_buffers: list[UVsBuffer] = vertex_buffers.get_buffers_of_type(VertexBufferType.UV)

            b_mesh = bmesh.new()
            b_mesh.from_mesh(b_obj.data)

            uv_layers = []
            for m, uv_buffer in enumerate(uv_buffers):
                if len(uv_buffer.uvs) > 0:
                    uv_layers.append(b_mesh.loops.layers.uv.new("UVMap" + str(m)))

            if len(uv_layers) > 0:
                for face in b_mesh.faces:
                    face.material_index = 0
                    for l in face.loops:
                        for m, uv_layer in enumerate(uv_layers):
                            if len(uv_buffers[m].uvs) > 0:
                                luv = l[uv_layer]
                                idx = l.vert.index
                                luv.uv = Vector(uv_buffers[m].uvs[idx])

            # Create and assign materials
            # Use ensure_lookup_table to allow direct indexing of faces
            b_mesh.faces.ensure_lookup_table()

            for material_group_index, material_group in enumerate(mesh_head.material_groups):
                if material_group.object_index != k:
                    continue
                material = mesh_head.materials[material_group.material_index]
                b_material = bpy.data.materials.get(material.name.lower())
                if b_material is None:
                    b_material = bpy.data.materials.new(name=material.name.lower())

                if b_material.name not in b_obj.data.materials:
                    b_obj.data.materials.append(b_material)

                material_index = b_obj.data.materials.find(b_material.name)
                if material_index == -1:
                    log.e(f"Could not find material {b_material.name} in {b_obj.name}!")
                    continue

                for import_path in pack.imports:
                    if b_material.name in import_path.path:
                        b_material.replicant_pack_path = import_path.path
                        break

                # Directly index faces by their position in the bmesh
                face_start = material_group.index_start // 3
                face_end = (material_group.index_start + material_group.index_count) // 3
                for face_idx in range(face_start, face_end):
                    if face_idx in face_remap:
                        b_mesh.faces[face_remap[face_idx]].material_index = material_index

            b_mesh.to_mesh(b_obj.data)
            b_mesh.free()

            if amt_obj:
                b_obj.parent = amt_obj
                b_obj.modifiers.new("Armature", 'ARMATURE').object = amt_obj
            else:
                b_obj.rotation_euler = (math.radians(90),0,0)
    log.i("Blender object generation complete.")