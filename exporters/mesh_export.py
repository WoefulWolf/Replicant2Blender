from itertools import chain
import os
import numpy as np
import bpy, bmesh, time
from dataclasses import dataclass, field
from bpy.types import Collection, Material, Mesh, Object
from contextlib import contextmanager

from ..classes.mesh_asset import ImportedMaterial, tpGxMeshAssetV2
from ..classes.mesh_asset import MeshMaterial as MeshAssetMaterial
from ..classes.mesh_asset import Mesh as MeshAssetMesh
from ..classes.mesh_data import BonesBuffer, ColorsBuffer, NormalsBuffer, PositionsBuffer, UVsBuffer, WeightsBuffer
from ..classes.common import DataOffset, Import, VertexBufferType
from ..classes.mesh_head import MaterialGroup, tpGxMeshHead
from ..classes.mesh_head import Material as MeshHeadMaterial
from ..classes.pack import Pack, PackFile
from ..classes.asset_package import tpXonAssetHeader
from ..classes.cjf import MAX_JOINTS
from ..ui.progress import run_to_end
from ..util import fnv1, get_collection_objects, get_export_collections, log
from ..operators.triangulate import triangulate_mesh
from ..operators.rip_mesh_uv_islands import rip_mesh_uv_islands
from ..operators.apply_modifiers import apply_modifiers
from ..operators.limit_bones import limit_bones
from ..operators.normalize_weights import normalize_weights
from .skeleton_export import HIPS_OFFSET, add_hips_offset, build_cjf, build_mesh_head_skeleton, cjf_target

def get_all_layer_collections_recursive(layer_collection):
    """Recursively get all layer collections including nested ones."""
    yield layer_collection
    for child in layer_collection.children:
        yield from get_all_layer_collections_recursive(child)

@contextmanager
def temporary_mesh_duplicates(objects: list[Object]):
    """
    Context manager that creates temporary duplicates of mesh objects for non-destructive preprocessing.
    Ensures cleanup happens even if an exception occurs.

    Yields a mapping from original objects to their duplicates.
    """
    temp_collection = None
    duplicates = {}
    original_names = {}
    original_visibility = {}
    original_active_name = bpy.context.view_layer.objects.active.name if bpy.context.view_layer.objects.active else None
    original_selection_names = [obj.name for obj in bpy.context.selected_objects]
    excluded_collections = {}
    collection_visibility_state = {}

    try:
        # Create temporary collection (no need to hide - it will be deleted before user sees it)
        temp_collection = bpy.data.collections.new("__TEMP_EXPORT__")
        bpy.context.scene.collection.children.link(temp_collection)

        # Temporarily include all excluded collections and make them visible so objects can be selected
        view_layer = bpy.context.view_layer
        for layer_col in get_all_layer_collections_recursive(view_layer.layer_collection):
            col = layer_col.collection

            # Store exclude state and only set to False if actually excluded
            if layer_col.exclude:
                excluded_collections[layer_col.name] = True
                layer_col.exclude = False

            # Store all visibility states
            collection_visibility_state[layer_col.name] = {
                'layer_hide_viewport': layer_col.hide_viewport,
                'collection_hide_viewport': col.hide_viewport,
                'collection_hide_render': col.hide_render,
                'collection_hide_select': col.hide_select,
            }

            # Make collections fully visible
            layer_col.hide_viewport = False
            col.hide_viewport = False
            col.hide_render = False
            col.hide_select = False

        # Duplicate each object using Blender's duplicate operator for proper deep copy
        for obj in objects:
            if obj.type != 'MESH':
                continue

            # Store original name and visibility state
            original_name = obj.name
            original_names[obj] = original_name
            original_visibility[obj] = {
                'hide_viewport': obj.hide_viewport,
                'hide_select': obj.hide_select,
                'hide_render': obj.hide_render,
                'hide_get': obj.hide_get()
            }

            # Make object visible so it can be duplicated
            obj.hide_viewport = False
            obj.hide_select = False
            obj.hide_set(False)

            # Select only this object and make it active
            bpy.ops.object.select_all(action='DESELECT')
            obj.select_set(True)
            bpy.context.view_layer.objects.active = obj

            # Duplicate using Blender's operator (ensures proper deep copy)
            bpy.ops.object.duplicate(linked=False)

            # The duplicate is now the active selected object
            duplicate = bpy.context.active_object

            # Move duplicate to temporary collection and remove from others
            for col in duplicate.users_collection:
                col.objects.unlink(duplicate)
            temp_collection.objects.link(duplicate)

            # Rename original to avoid name collision
            temp_original_name = f"__ORIGINAL__{original_name}"
            obj.name = temp_original_name

            # Set duplicate name to original name
            duplicate.name = original_name

            duplicates[obj] = duplicate

        yield duplicates

    finally:
        try:
            # Step 1: Remove duplicates FIRST (before restoring names)
            for duplicate in duplicates.values():
                try:
                    # Store references before deletion
                    mesh_data = duplicate.data if hasattr(duplicate, 'data') else None
                    dup_name = duplicate.name if duplicate.name in bpy.data.objects else None

                    # Remove mesh data
                    if mesh_data and mesh_data.name in bpy.data.meshes:
                        bpy.data.meshes.remove(mesh_data, do_unlink=True)

                    # Remove object
                    if dup_name:
                        bpy.data.objects.remove(duplicate, do_unlink=True)
                except (ReferenceError, AttributeError):
                    # Object/data was already deleted, skip
                    pass

            # Remove temporary collection
            if temp_collection and temp_collection.name in bpy.data.collections:
                bpy.data.collections.remove(temp_collection, do_unlink=True)

            # Step 2: Now restore original object names and visibility (after duplicates are deleted)
            for obj, original_name in original_names.items():
                try:
                    # Check if object still exists and is valid
                    if obj.name in bpy.data.objects:
                        obj.name = original_name

                        # Restore visibility state
                        if obj in original_visibility:
                            vis = original_visibility[obj]
                            obj.hide_viewport = vis['hide_viewport']
                            obj.hide_select = vis['hide_select']
                            obj.hide_render = vis['hide_render']
                            obj.hide_set(vis['hide_get'])
                except ReferenceError:
                    # Object was deleted, skip
                    pass

            # Step 3: Restore collection visibility states
            view_layer = bpy.context.view_layer
            for layer_col in get_all_layer_collections_recursive(view_layer.layer_collection):
                col = layer_col.collection

                # Restore all visibility states
                if layer_col.name in collection_visibility_state:
                    vis_state = collection_visibility_state[layer_col.name]
                    layer_col.hide_viewport = vis_state['layer_hide_viewport']
                    col.hide_viewport = vis_state['collection_hide_viewport']
                    col.hide_render = vis_state['collection_hide_render']
                    col.hide_select = vis_state['collection_hide_select']

                # Restore exclude state
                if layer_col.name in excluded_collections:
                    layer_col.exclude = True

            # Step 4: Restore original selection and active object using names
            bpy.ops.object.select_all(action='DESELECT')
            for obj_name in original_selection_names:
                if obj_name in bpy.data.objects:
                    bpy.data.objects[obj_name].select_set(True)
            if original_active_name and original_active_name in bpy.data.objects:
                bpy.context.view_layer.objects.active = bpy.data.objects[original_active_name]

            log.d("Cleaned up temporary duplicates")
        except Exception as e:
            log.e(f"Error during cleanup: {e}")
            # Even if cleanup fails, we don't raise - best effort cleanup

def preprocess_mesh_for_export(obj: Object):
    """
    Apply preprocessing steps to a mesh object for export.
    This should only be called on temporary duplicates, not original objects.
    """
    if obj.type != 'MESH':
        return

    log.d(f"Preprocessing {obj.name}...")

    # Get the Blender context
    context = bpy.context

    if context.scene.replicant_preprocessing_steps.apply_modifiers:
        success, message, mod_count = apply_modifiers(obj, context)
        if mod_count == 0:
            log.d(f"  No modifiers to apply")
        elif success:
            log.d(f"  {message}")
        else:
            log.w(f"  {message}")

    if context.scene.replicant_preprocessing_steps.limit_bones:
        success, message, vg_count = limit_bones(obj, context)
        if vg_count == 0:
            log.d(f"  No vertex groups to limit")
        elif success:
            log.d(f"  {message}")
        else:
            log.w(f"  {message}")

    if context.scene.replicant_preprocessing_steps.normalize_weights:
        success, message, vg_count = normalize_weights(obj, context)
        if vg_count == 0:
            log.d(f"  No vertex groups to normalize")
        elif success:
            log.d(f"  {message}")
        else:
            log.w(f"  {message}")

    if context.scene.replicant_preprocessing_steps.rip_mesh_uv_islands:
        success, message, seam_count = rip_mesh_uv_islands(obj, context)
        if seam_count == 0:
            log.d(f"  Mesh UV islands already ripped")
        elif success:
            log.d(f"  {message}")
        else:
            log.w(f"  Failed to rip {obj.name} by UV islands: {message}")

    if context.scene.replicant_preprocessing_steps.triangulate:
        success, message, face_count = triangulate_mesh(obj, context)
        if face_count == 0:
            log.d(f"  Mesh already triangulated")
        elif success:
            log.d(f"  {message}")
        else:
            log.w(f"  Failed to triangulate {obj.name}: {message}")

    # Always strip loose vertices/edges.
    verts_before = len(obj.data.vertices)
    bm = bmesh.new()
    try:
        bm.from_mesh(obj.data)
        loose_edges = [e for e in bm.edges if not e.link_faces]
        if loose_edges:
            bmesh.ops.delete(bm, geom=loose_edges, context='EDGES')
        loose_verts = [v for v in bm.verts if not v.link_edges]
        if loose_verts:
            bmesh.ops.delete(bm, geom=loose_verts, context='VERTS')
        bm.to_mesh(obj.data)
    finally:
        bm.free()
    removed = verts_before - len(obj.data.vertices)
    if removed > 0:
        log.d(f"  Removed {removed} loose vertex/vertices")

def export(operator):
    return run_to_end(export_steps(operator))

def export_steps(operator):
    directory: str = operator.directory
    scene = bpy.context.scene

    export_collections = get_export_collections()
    if not export_collections:
        operator.report({'ERROR'}, "No collections selected for export")
        return {'CANCELLED'}

    start = time.perf_counter()

    packs: list[tuple[str, Pack]] = []

    # Collect all objects that will be exported
    all_objects_to_export = []
    for root, collections in export_collections.items():
        original_pack_path = root.replicant_original_pack
        if not original_pack_path:
            operator.report({'ERROR'}, "No original mesh PACK file specified")
            return {'CANCELLED'}

        pack = Pack.from_file(original_pack_path)
        for file_data in pack.files_data:
            file: PackFile = pack.files[file_data.file_index]
            if file_data.mesh_data is None:
                continue
            b_objs = get_collection_objects(collections, file.name)
            all_objects_to_export.extend(b_objs)

    # Create temporary duplicates and preprocess them
    yield 0.0, "Duplicating meshes"
    log.i("Creating temporary duplicates for safe exporting...")
    with temporary_mesh_duplicates(all_objects_to_export) as duplicates_map:

        # Preprocess all duplicates.
        log.i("Preprocessing meshes...")
        for n, duplicate in enumerate(duplicates_map.values()):
            yield 0.05 + 0.25 * n / len(duplicates_map), f"Preprocessing {duplicate.name}"
            preprocess_mesh_for_export(duplicate)
        log.i("Exporting preprocessed meshes...")
        exported = 0

        # Now perform the actual export using the duplicates
        for root, collections in export_collections.items():
            # Get the original mesh pack path
            original_pack_path = root.replicant_original_pack

            if not original_pack_path:
                operator.report({'ERROR'}, "No original mesh PACK file specified")
                return {'CANCELLED'}

            filepath = os.path.join(directory, root.name)

            log.i(f"Opening original PACK: {original_pack_path}")

            pack = Pack.from_file(original_pack_path)
            pack.imports.clear()

            asset_header: tpXonAssetHeader = pack.asset_packages[0].content.asset_data
            asset_header.imports.clear()
            mesh_asset: tpGxMeshAssetV2 = asset_header.assets[0].asset_content
            mesh_asset.meshes.clear()
            mesh_asset.imported_materials.clear()

            armatures = [o for o in root.all_objects if o.type == 'ARMATURE']
            empties = [o for o in root.all_objects if o.type == 'EMPTY']

            dropped_file_indices: set[int] = set()
            for file_data in pack.files_data:
                file: PackFile = pack.files[file_data.file_index]
                mesh_head: tpGxMeshHead = file.content.asset_data
                mesh_data = file_data.mesh_data
                if mesh_data is None:
                    continue

                # Get original objects
                b_objs_original = get_collection_objects(collections, file.name)
                log.d(f"Found {len(b_objs_original)} objects to export to {file.name}")

                # No enabled objects for this slot — drop it from the output pack entirely
                if len(b_objs_original) == 0:
                    log.d(f"No enabled objects for {file.name}, dropping from output pack")
                    dropped_file_indices.add(file_data.file_index)
                    continue

                # Map to duplicates
                b_objs = [duplicates_map[obj] for obj in b_objs_original if obj in duplicates_map]

                # Bones and nodes come from the armature and empties; a pack with neither keeps its own.
                bone_indices = None
                armature = next((m.object for o in b_objs_original for m in o.modifiers if m.type == 'ARMATURE' and m.object), None)
                if armature is not None or empties:
                    used_bone_names = {o.vertex_groups[g.group].name for o in b_objs for v in o.data.vertices for g in v.groups if g.weight > 0}
                    bone_indices = build_mesh_head_skeleton(mesh_head, armature, used_bone_names, empties)

                # Update mesh asset using original objects (for material references)
                update_mesh_asset(mesh_asset, file.name, b_objs_original, collections)

                # Get max weights per material across all objects
                material_max_weights = {}
                for b_obj in b_objs:
                    mesh = b_obj.data
                    for mat_index, slot in enumerate(b_obj.material_slots):
                        if not slot.material:
                            continue
                        mat_name = slot.material.name
                        verts_with_mat = {v for poly in mesh.polygons if poly.material_index == mat_index for v in poly.vertices}
                        if verts_with_mat:
                            max_weights = max((len(mesh.vertices[v].groups) for v in verts_with_mat), default=0)
                            # Update global max for this material
                            if mat_name not in material_max_weights:
                                material_max_weights[mat_name] = max_weights
                            else:
                                material_max_weights[mat_name] = max(material_max_weights[mat_name], max_weights)

                # Collect all necessary data
                mesh_head.materials.clear()
                materials: list[str] = []
                for b_obj in b_objs:
                    for material in b_obj.data.materials:
                        if material is None:
                            continue
                        if material.name in materials:
                            continue
                        # Skip materials that no polygon actually uses.
                        if material.name not in material_max_weights:
                            continue
                        materials.append(material.name)
                        mesh_head.materials.append(MeshHeadMaterial(
                            name=material.name,
                            max_bone_count=material_max_weights[material.name],
                        ))
                log.d(f"Found {len(materials)} materials used.")

                material_groups = []

                log.d("Generating mesh data...")
                for i, (b_obj_original, b_obj) in enumerate(zip(b_objs_original, b_objs)):
                    yield 0.3 + 0.6 * exported / max(len(all_objects_to_export), 1), f"{root.name}: {b_obj.name}"
                    exported += 1
                    log.d(f"\t{b_obj.name}...")
                    # Update imports using original object (for material references)
                    update_imports(pack, b_obj_original)

                    # Generate vertex data from preprocessed duplicate
                    vertex_data = VertexData(b_obj, bone_indices)
                    index_data, material_group = get_loops_and_material_groups(b_obj, i, materials)
                    if index_data is None or material_group is None:
                        log.e(f"Failed to get index/material group data for {b_obj.name}")
                        operator.report({'ERROR'}, f"Failed to get index/material group data for {b_obj.name}")
                        return {'CANCELLED'}
                    material_groups.extend(material_group)

                    mesh_head.objects[i].vertex_count = len(vertex_data.positions)
                    mesh_head.objects[i].index_count = len(index_data) * 3

                    mesh_data.object_indices[i].indices = index_data

                    position_buffers: list[PositionsBuffer] = mesh_data.object_vertex_buffers[i].get_buffers_of_type(VertexBufferType.POSITION)
                    if len(position_buffers) != 0:
                        position_buffers[0].positions = vertex_data.positions
                    else:
                        log.w(f"{file.name}'s object {i} has no vertex position buffer, skipping!")
                    normals_buffers: list[NormalsBuffer] = mesh_data.object_vertex_buffers[i].get_buffers_of_type(VertexBufferType.NORMAL)
                    if len(normals_buffers) != 0:
                        normals_buffers[0].normals = vertex_data.normals
                    else:
                        log.w(f"{file.name}'s object {i} has no vertex normal buffer, skipping!")
                    tangents_buffers: list[NormalsBuffer] = mesh_data.object_vertex_buffers[i].get_buffers_of_type(VertexBufferType.TANGENT)
                    if len(tangents_buffers) != 0:
                        tangents_buffers[0].tangents = vertex_data.tangents
                    else:
                        log.w(f"{file.name}'s object {i} has no vertex tangent buffer, skipping!")
                    uvs_buffers: list[UVsBuffer] = mesh_data.object_vertex_buffers[i].get_buffers_of_type(VertexBufferType.UV)
                    if len(uvs_buffers) > len(vertex_data.uv_maps):
                        log.e(f"{b_obj.name} doesn't have enough UV maps! Export will very likely be broken! (Expected {len(uvs_buffers)} UV maps)")
                    for j in range(len(uvs_buffers)):
                        if j >= len(vertex_data.uv_maps):
                            break
                        uvs_buffers[j].uvs = vertex_data.uv_maps[j]
                    if len(uvs_buffers) == 0:
                        log.w(f"{file.name}'s object {i} has no vertex UV buffer, skipping!")
                    colors_buffers: list[ColorsBuffer] = mesh_data.object_vertex_buffers[i].get_buffers_of_type(VertexBufferType.COLOR)
                    if len(colors_buffers) > len(vertex_data.vertex_colors):
                        log.e(f"{b_obj.name} doesn't have enough vertex color layers! Export will very likely be broken! (Expected {len(colors_buffers)} vertex color layers)")
                    for j in range(len(colors_buffers)):
                        if j >= len(vertex_data.vertex_colors):
                            break
                        colors_buffers[j].colors = vertex_data.vertex_colors[j]
                    if len(colors_buffers) == 0:
                        log.w(f"{file.name}'s object {i} has no vertex colour buffer, skipping!")
                    bones_buffers: list[BonesBuffer] = mesh_data.object_vertex_buffers[i].get_buffers_of_type(VertexBufferType.BONES)
                    if len(bones_buffers) != 0:
                        bones_buffers[0].bones = vertex_data.bones
                    else:
                        log.w(f"{file.name}'s object {i} has no vertex bones buffer, skipping!")
                    weights_buffers: list[WeightsBuffer] = mesh_data.object_vertex_buffers[i].get_buffers_of_type(VertexBufferType.WEIGHTS)
                    if len(weights_buffers) != 0:
                        weights_buffers[0].weights = vertex_data.weights
                    else:
                        log.w(f"{file.name}'s object {i} has no vertex weights buffer, skipping!")

                mesh_head.material_groups = material_groups

                # Recompute the mesh-level AABB as the union of every material group's bbox.
                # The original from disk is stale once the user has reshaped the mesh, which can
                # cause the engine to cull the model when the camera is outside the old bounds.
                if material_groups:
                    bbox_min = (
                        min(mg.bounding_box_coord1[0] for mg in material_groups),
                        min(mg.bounding_box_coord1[1] for mg in material_groups),
                        min(mg.bounding_box_coord1[2] for mg in material_groups),
                    )
                    bbox_max = (
                        max(mg.bounding_box_coord2[0] for mg in material_groups),
                        max(mg.bounding_box_coord2[1] for mg in material_groups),
                        max(mg.bounding_box_coord2[2] for mg in material_groups),
                    )
                    mesh_head.bounding_box_coord1 = bbox_min
                    mesh_head.bounding_box_coord2 = bbox_max

            for armature in armatures:
                target = cjf_target(armature)
                if target is None:
                    log.i(f"{armature.name} is not in a <file>.cjf(s) collection, so no CJF is written for it; its bones only go into the mesh bone lists.")
                    continue
                cjf_collection, cjf_file, cjf_name = target
                if not cjf_collection.replicant_export:
                    log.d(f"{cjf_collection.name} is not enabled, keeping the original {cjf_file}")
                    continue
                if sum(o.type == 'ARMATURE' for o in cjf_collection.objects) != 1:
                    log.w(f"{cjf_collection.name} must hold exactly one armature, so its CJF is not written.")
                    continue
                log.d(f"Generating CJF {cjf_file} from {armature.name}...")
                cjf = build_cjf(armature, cjf_name)
                pack_file = next((f for f in pack.files if f.name == cjf_file), None)
                if scene.replicant_hips_offset and add_hips_offset(cjf, pack_file.cjf if pack_file is not None else None):
                    log.i(f"  {cjf_name}: hip height moved into {HIPS_OFFSET}")
                log.d(f"  {cjf_name}: {len(cjf.joint_names)} joints, flag {cjf.flag}")
                if len(cjf.joint_names) > MAX_JOINTS:
                    operator.report({'ERROR'}, f"{armature.name} has {len(cjf.joint_names)} bones; the game takes at most {MAX_JOINTS}")
                    return {'CANCELLED'}
                if pack_file is not None:
                    pack_file.cjf = cjf
                else:
                    log.d(f"  {cjf_file} is new, adding it to the PACK")
                    pack.files.append(PackFile(name_hash=fnv1(cjf_file), name=cjf_file, content=None,
                                               data_offset=DataOffset(0, False), raw_content_bytes=b"", cjf=cjf))

            # Remove dropped slots from pack.files and renumber remaining file_data.file_index
            if dropped_file_indices:
                pack.files_data = [fd for fd in pack.files_data if fd.file_index not in dropped_file_indices]
                new_files = []
                old_to_new: dict[int, int] = {}
                for old_idx, pack_file in enumerate(pack.files):
                    if old_idx in dropped_file_indices:
                        continue
                    old_to_new[old_idx] = len(new_files)
                    new_files.append(pack_file)
                pack.files = new_files
                for fd in pack.files_data:
                    fd.file_index = old_to_new[fd.file_index]
                log.d(f"Dropped {len(dropped_file_indices)} empty slot(s) from output pack")

            packs.append((filepath, pack))
            log.d(f"Generated mesh data for {root.name}")

    gen_end = time.perf_counter()
    log.d(f"Finished generating data in {gen_end - start:.4f} seconds.")
    log.d("Writing new PACK file(s)...")
    write_start = time.perf_counter()
    for n, (filepath, pack) in enumerate(packs):
        yield 0.9 + 0.1 * n / len(packs), f"Writing {os.path.basename(filepath)}"
        pack.to_file(filepath)
        log.d(f"Finished writing {filepath}...")
    end = time.perf_counter()
    log.d(f"Finished writing {len(packs)} PACK(s) in {end - write_start:.4f} seconds.")
    log.i(f"Total export time: {end - start:.4f} seconds!")
    return {'FINISHED'}

@dataclass
class VertexData:
    positions: list[tuple[float, float, float]] = field(default_factory=list)
    normals: list[tuple[float, float, float]] = field(default_factory=list)
    tangents: list[tuple[float, float, float]] = field(default_factory=list)
    uv_maps: list[list[tuple[float, float]]] = field(default_factory=list)
    vertex_colors: list[list[tuple[float, float, float, float]]] = field(default_factory=list)
    bones: list[list[int]] = field(default_factory=list)
    weights: list[list[float]] = field(default_factory=list)

    def __init__(self, obj, bone_indices: dict[str, int] | None = None):
        if obj.type != 'MESH':
            log.e("Object is not a mesh")
            return

        mesh = obj.data

        # Ensure mesh has tangents calculated
        mesh.calc_tangents()

        uv_layers = mesh.uv_layers
        color_layers = mesh.vertex_colors

        # Get armature for bone index mapping
        armature = None
        for modifier in obj.modifiers:
            if modifier.type == 'ARMATURE':
                armature = modifier.object
                break

        # Build vertex group name to bone index mapping
        vg_to_bone_idx = {}
        if bone_indices is not None or armature:
            bone_names = bone_indices if bone_indices is not None else {bone.name: i for i, bone in enumerate(armature.data.bones)}
            for vg in obj.vertex_groups:
                if vg.name in bone_names:
                    vg_to_bone_idx[vg.index] = bone_names[vg.name]

        num_verts = len(mesh.vertices)
        num_loops = len(mesh.loops)

        # Bulk-extract vertex positions
        positions_flat = np.empty(num_verts * 3, dtype=np.float32)
        mesh.vertices.foreach_get('co', positions_flat)
        positions_arr = positions_flat.reshape(num_verts, 3)

        # Bulk-extract loop attributes
        loop_vert_indices = np.empty(num_loops, dtype=np.int32)
        mesh.loops.foreach_get('vertex_index', loop_vert_indices)

        loop_normals_flat = np.empty(num_loops * 3, dtype=np.float32)
        mesh.loops.foreach_get('normal', loop_normals_flat)
        loop_normals = loop_normals_flat.reshape(num_loops, 3)

        loop_tangents_flat = np.empty(num_loops * 3, dtype=np.float32)
        mesh.loops.foreach_get('tangent', loop_tangents_flat)
        loop_tangents = loop_tangents_flat.reshape(num_loops, 3)

        loop_bitangent_signs = np.empty(num_loops, dtype=np.float32)
        mesh.loops.foreach_get('bitangent_sign', loop_bitangent_signs)

        uvs_per_layer = []
        for uv_layer in uv_layers:
            uvs_flat = np.empty(num_loops * 2, dtype=np.float32)
            uv_layer.data.foreach_get('uv', uvs_flat)
            uvs_per_layer.append(uvs_flat.reshape(num_loops, 2))

        colors_per_layer = []
        for color_layer in color_layers:
            colors_flat = np.empty(num_loops * 4, dtype=np.float32)
            color_layer.data.foreach_get('color', colors_flat)
            colors_per_layer.append(colors_flat.reshape(num_loops, 4))

        # For each vertex used in any loop, find the smallest loop index referencing it.
        # np.unique returns sorted unique values + index of first occurrence — matches the
        # original "skip if already seen" semantics applied during a polygon-order walk.
        unique_verts, first_loop_per_vert = np.unique(loop_vert_indices, return_index=True)

        out_positions = positions_arr[unique_verts]
        out_normals = loop_normals[first_loop_per_vert]
        out_tangents4 = np.concatenate(
            [loop_tangents[first_loop_per_vert], loop_bitangent_signs[first_loop_per_vert, None]],
            axis=1,
        )
        out_uvs = [uvs[first_loop_per_vert] for uvs in uvs_per_layer]
        out_colors = [c[first_loop_per_vert] for c in colors_per_layer]

        # Per-vertex bone/weight assembly (no foreach_get equivalent for vertex_groups)
        out_bones: list[list[int]] = []
        out_weights: list[list[float]] = []
        has_unassigned_vertices = False

        for vert_index in unique_verts:
            vert = mesh.vertices[int(vert_index)]
            bone_weights: list[tuple[int, float]] = []
            for g in vert.groups:
                if g.group in vg_to_bone_idx:
                    bone_weights.append((vg_to_bone_idx[g.group], g.weight))

            bone_weights.sort(key=lambda x: x[1], reverse=True)
            bone_weights = bone_weights[:4]

            vertex_bones: list[int] = [0, 0, 0, 0]
            vertex_weights: list[float] = []
            for i, (bone_idx, weight) in enumerate(bone_weights):
                vertex_bones[i] = bone_idx
                vertex_weights.append(weight)

            out_bones.append(vertex_bones)
            total_weight = sum(vertex_weights)
            if total_weight == 0:
                has_unassigned_vertices = True
                out_weights.append([])
            else:
                out_weights.append([w / total_weight for w in vertex_weights])

        if has_unassigned_vertices:
            log.e(f"Cannot generate complete weights for {obj.name}! Some vertices are unassigned!")

        self.positions = [tuple(p) for p in out_positions.tolist()]
        self.normals = [tuple(n) for n in out_normals.tolist()]
        self.tangents = [tuple(t) for t in out_tangents4.tolist()]
        self.uv_maps = [[tuple(uv) for uv in layer.tolist()] for layer in out_uvs]
        self.vertex_colors = [[tuple(c) for c in layer.tolist()] for layer in out_colors]
        self.bones = out_bones
        self.weights = out_weights

def get_loops_and_material_groups(obj: Object, obj_index: int, materials: list[str]) -> tuple[list[tuple[int, int, int]], list[MaterialGroup]] | tuple[None, None]:
    if obj.type != 'MESH':
        log.e("Object is not a mesh")
        return None

    mesh: Mesh = obj.data

    # Calculate loop triangles (automatically triangulates the mesh)
    mesh.calc_loop_triangles()

    # Group triangles by material index
    material_groups = {}

    for tri in mesh.loop_triangles:
        mat_index = tri.material_index
        if mat_index not in material_groups:
            material_groups[mat_index] = []

        # Get vertex indices for this triangle
        vertices = tuple(tri.vertices)
        material_groups[mat_index].append(vertices)

    # Initialize
    loops: list[tuple[int, int, int]] = []
    material_offsets: dict[str, tuple[int, int]] = {}

    current_index = 0

    # Sort by material index and add to loops in order
    for mat_index in sorted(material_groups.keys()):
        # Get material name
        if mat_index < len(obj.material_slots) and obj.material_slots[mat_index].material:
            mat_name = obj.material_slots[mat_index].material.name
        else:
            mat_name = f"Material_{mat_index}"

        triangles = material_groups[mat_index]
        loop_count = len(triangles)
        index_count = loop_count * 3

        # Store offset (start_index, index_count)
        material_offsets[mat_name] = (current_index, index_count)

        # Add loops
        loops.extend(triangles)

        current_index += index_count

    indices = list(chain.from_iterable(loops))

    material_groups = []
    for material, (start, count) in material_offsets.items():
        object_index = obj_index
        material_index = materials.index(material)
        index_start = start
        index_count = count
        group_indices = indices[start:start+count]
        coords = np.array([mesh.vertices[i].co for i in group_indices])
        bbox_min = tuple(coords.min(axis=0).tolist())
        bbox_max = tuple(coords.max(axis=0).tolist())
        material_groups.append(MaterialGroup(
            obj_index,
            material_index,
            index_start,
            index_count,
            bbox_min,
            bbox_max
        ))


    return loops, material_groups

def update_imports(pack: Pack, obj: Object):
    asset_header: tpXonAssetHeader = pack.asset_packages[0].content.asset_data
    pack_import_paths = [p.path for p in pack.imports]
    asset_import_paths = [p.path for p in asset_header.imports]
    for material in obj.data.materials:
        if material.replicant_pack_path != "":
            new_import = Import(path=material.replicant_pack_path,)
            if material.replicant_pack_path not in asset_import_paths:
                asset_header.imports.append(new_import)
            if material.replicant_pack_path not in pack_import_paths:
                pack.imports.append(new_import)
            
def update_mesh_asset(mesh_asset: tpGxMeshAssetV2, name: str, objects: list[Object], collections: list[Collection]):
    imported_materials = set([(m.name, m.path) for m in mesh_asset.imported_materials])

    mesh = MeshAssetMesh(name)
    added_materials = set()
    for obj in objects:
        for mat in obj.data.materials:
            if mat.name not in added_materials:
                mesh.materials.append(MeshAssetMaterial(mat.name))
                added_materials.add(mat.name)
            if (mat.name, mat.replicant_pack_path) in imported_materials:
                continue
            mesh_asset.imported_materials.append(ImportedMaterial(
                mat.name,
                mat.replicant_pack_path
            ))
            imported_materials.add((mat.name, mat.replicant_pack_path))
    for col in collections:
        if name == col.name:
            mesh.lod_distance = col.replicant_lod_distance
            break
    mesh_asset.meshes.append(mesh)
    return