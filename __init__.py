import bpy
import os
from bpy_extras.io_utils import ExportHelper,ImportHelper
from bpy.types import Operator, OperatorFileListElement

from .importers import motion_import, pack_import, skeleton_import
from .classes.pack import Pack
from .exporters import pack_export, archive_export
from .ui import output, material, armature, action
from .operators import rip_mesh_uv_islands, triangulate, apply_modifiers, limit_bones, normalize_weights, open_url
from .ui.progress import ProgressOperator
from .util import log, show_blender_system_console

class ImportReplicantMeshPack(ProgressOperator, bpy.types.Operator, ImportHelper):
    '''Import NieR Replicant Mesh Pack File(s)'''
    bl_idname = "import_scene.replicant_mesh_pack"
    bl_label = "Import File(s)"
    bl_options = {'PRESET', "REGISTER", "UNDO"}
    files : bpy.props.CollectionProperty(name="File Path", type=OperatorFileListElement)
    directory: bpy.props.StringProperty(subtype='DIR_PATH')
    extract_textures: bpy.props.BoolProperty(name="Extract Textures", description="This automatically extracts and tries to convert textures to PNG/TIF", default=True)
    construct_materials: bpy.props.BoolProperty(name="Construct Materials", description="This automatically sets up materials with the appropriate textures (Requires the user to have extracted the textures at least once before)", default=True)
    only_extract_textures: bpy.props.BoolProperty(name="Only Extract Textures", description="This can be used to simply extract the textures from a PACK containing some, nothing else will be done", default=False)
    skip_lods: bpy.props.BoolProperty(name="Skip LOD Meshes", description="Only import the full-detail mesh, not its lower-detail versions (e.g. nier013.lod1.rmesh). Exporting then leaves those versions out of the PACK", default=False)

    def execute(self, context):
        directory = self.directory
        show_blender_system_console()
        bpy.context.scene.render.fps = 60
        bpy.context.scene.frame_end = 600
        options = dict(do_extract_textures=self.extract_textures, do_construct_materials=self.construct_materials, skip_lods=self.skip_lods)
        paths = [p for p in (os.path.join(directory, f.name) for f in self.files) if os.path.isfile(p)]
        return self.run_steps(context, self.import_steps(paths, options), self.open_skeleton_dialogs)

    def import_steps(self, paths: list[str], options: dict):
        for filepath in paths:
            if self.only_extract_textures:
                yield from pack_import.only_extract_textures(filepath, __name__)
                continue
            yield 0.0, f"{os.path.basename(filepath)}: reading"
            pack = Pack.from_file(filepath)
            if skeleton_import.pack_needs_external_skeleton(pack):
                ImportReplicantSkeleton.pending.append((filepath, pack, options))
            else:
                yield from pack_import.main_steps(filepath, addon_name=__name__, pack=pack, **options)

    def open_skeleton_dialogs(self, context):
        if self.cancelled:
            ImportReplicantSkeleton.pending.clear()
        if ImportReplicantSkeleton.pending:
            bpy.ops.import_scene.replicant_skeleton('INVOKE_DEFAULT')
        else:
            pack_import.clear_import_lists()

class ImportReplicantSkeleton(ProgressOperator, bpy.types.Operator):
    """Pick the file holding the skeleton of a mesh PACK that has no CJF of its own"""
    bl_idname = "import_scene.replicant_skeleton"
    bl_label = "Select Skeleton"
    bl_options = {"REGISTER", "UNDO"}
    skeleton_path: bpy.props.StringProperty(name="Skeleton", subtype='FILE_PATH')

    # (pack path, parsed pack, import options) still waiting for this dialog
    pending: list = []

    def invoke(self, context, event):
        pack_path = self.pending[0][0]
        self.expected = skeleton_import.find_external_skeleton(pack_path)
        self.skeleton_path = self.expected if self.expected and os.path.isfile(self.expected) else ""
        return context.window_manager.invoke_props_dialog(self, width=600)

    def draw(self, context):
        layout = self.layout
        layout.label(text=f"{os.path.basename(self.pending[0][0])} has no skeleton (CJF) of its own.")
        if self.expected is None:
            layout.label(text="No snow/chara/parts file links it to one; you can still pick a file holding a CJF.")
        elif os.path.isfile(self.expected):
            layout.label(text=f"Its skeleton is in: {self.expected}")
        else:
            layout.label(text=f"Its skeleton should be in (not found): {self.expected}")
        layout.prop(self, "skeleton_path")
        layout.label(text="Leave empty to build the skeleton from the mesh instead. Cancel skips this PACK.")

    def execute(self, context):
        filepath, pack, options = self.pending.pop(0)
        steps = pack_import.main_steps(filepath, addon_name=__name__, pack=pack, skeleton_path=bpy.path.abspath(self.skeleton_path) or None, **options)
        return self.run_steps(context, steps, self._after_import)

    def cancel(self, context):
        self.pending.pop(0)
        self._next()

    def _after_import(self, context):
        if self.cancelled:
            self.pending.clear()
        self._next()

    def _next(self):
        if self.pending:
            bpy.ops.import_scene.replicant_skeleton('INVOKE_DEFAULT')
        else:
            pack_import.clear_import_lists()

class ImportReplicantMotionPack(ProgressOperator, bpy.types.Operator, ImportHelper):
    '''Import the motions in NieR Replicant Motion Pack File(s) as actions on the best-fitting selected armature'''
    bl_idname = "import_scene.replicant_motion_pack"
    bl_label = "Import Motion(s)"
    bl_options = {'PRESET', "REGISTER", "UNDO"}
    files : bpy.props.CollectionProperty(name="File Path", type=OperatorFileListElement)
    directory: bpy.props.StringProperty(subtype='DIR_PATH')
    name_filter: bpy.props.StringProperty(name="Name Filter", description="Only import motions whose name contains this text (a PACK can hold over a thousand motions)", default="")
    drop_constant_locations: bpy.props.BoolProperty(name="Drop Constant Locations", description="Leave out location keys that never change in a motion. Most motions only repeat each bone's rest offset there; without them the bones follow the armature, so edited bone lengths show in Blender and in-game after export", default=False)
    hips_offset: bpy.props.BoolProperty(name="Match Hips Offset Export", description="Enable if this character is exported with Hips Offset, so the hips show at the height they will have in game", default=False)
    scene_placement: bpy.props.BoolProperty(name="Apply Scene Placement", description="Move each object to where its motion places it in the scene, allows cutscenes to line up. Does not affect exports", default=False)

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and context.active_object.type == 'ARMATURE'

    def invoke(self, context, event):
        self.hips_offset = context.scene.replicant_hips_offset
        return super().invoke(context, event)

    def execute(self, context):
        show_blender_system_console()
        bpy.context.scene.render.fps = 60
        armatures = [o for o in context.selected_objects if o.type == 'ARMATURE'] + [context.active_object]
        paths = [p for p in (os.path.join(self.directory, f.name) for f in self.files) if os.path.isfile(p)]
        return self.run_steps(context, self.import_steps(paths, armatures, context.active_object))

    def import_steps(self, paths: list[str], armatures: list, active):
        for path in paths:
            yield from motion_import.main_steps(path, armatures, active, self.name_filter, self.drop_constant_locations, self.hips_offset, self.scene_placement)

class Replicant2BlenderPreferences(bpy.types.AddonPreferences):
    bl_idname = __package__
    assets_path : bpy.props.StringProperty(options={'HIDDEN'})

    def draw(self, context):
        layout = self.layout
        layout.label(text="Path To Assets Folder:")
        row = layout.row()
        row.prop(self, "assets_path", text="")
            

# Registration
def replicant_import_mesh_pack(self, context):
    self.layout.operator(ImportReplicantMeshPack.bl_idname, text="NieR Replicant Mesh Pack(s)")

def replicant_import_motion_pack(self, context):
    self.layout.operator(ImportReplicantMotionPack.bl_idname, text="NieR Replicant Motion Pack(s)")

def register():
    log.d("Registering...")
    bpy.utils.register_class(ImportReplicantMeshPack)
    bpy.utils.register_class(ImportReplicantSkeleton)
    bpy.types.TOPBAR_MT_file_import.append(replicant_import_mesh_pack)
    bpy.utils.register_class(ImportReplicantMotionPack)
    bpy.types.TOPBAR_MT_file_import.append(replicant_import_motion_pack)
    bpy.utils.register_class(Replicant2BlenderPreferences)
    pack_export.register()
    archive_export.register()
    triangulate.register()
    rip_mesh_uv_islands.register()
    apply_modifiers.register()
    limit_bones.register()
    normalize_weights.register()
    open_url.register()
    output.register()
    material.register()
    armature.register()
    action.register()
    log.d("Registered")

def unregister():
    log.d("Unregistering...")
    action.unregister()
    armature.unregister()
    material.unregister()
    output.unregister()
    open_url.unregister()
    normalize_weights.unregister()
    limit_bones.unregister()
    apply_modifiers.unregister()
    rip_mesh_uv_islands.unregister()
    triangulate.unregister()
    archive_export.unregister()
    pack_export.unregister()
    bpy.utils.unregister_class(Replicant2BlenderPreferences)
    bpy.types.TOPBAR_MT_file_import.remove(replicant_import_motion_pack)
    bpy.utils.unregister_class(ImportReplicantMotionPack)
    bpy.types.TOPBAR_MT_file_import.remove(replicant_import_mesh_pack)
    bpy.utils.unregister_class(ImportReplicantSkeleton)
    bpy.utils.unregister_class(ImportReplicantMeshPack)
    log.d("Unregistered")

if __name__ == '__main__':
    register()
