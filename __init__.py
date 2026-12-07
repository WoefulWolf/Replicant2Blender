import bpy
import os
from bpy_extras.io_utils import ExportHelper,ImportHelper
from bpy.types import Operator, OperatorFileListElement

from .importers import motion_import, pack_import, skeleton_import
from .classes.pack import Pack
from .exporters import pack_export, archive_export
from .ui import output, material, armature
from .operators import rip_mesh_uv_islands, triangulate, apply_modifiers, limit_bones, normalize_weights, open_url
from .util import log, show_blender_system_console

class ImportReplicantMeshPack(bpy.types.Operator, ImportHelper):
    '''Import NieR Replicant Mesh Pack File(s)'''
    bl_idname = "import_scene.replicant_mesh_pack"
    bl_label = "Import File(s)"
    bl_options = {'PRESET', "REGISTER", "UNDO"}
    files : bpy.props.CollectionProperty(name="File Path", type=OperatorFileListElement)
    directory: bpy.props.StringProperty(subtype='DIR_PATH')
    extract_textures: bpy.props.BoolProperty(name="Extract Textures", description="This automatically extracts and tries to convert textures to PNG/TIF", default=True)
    construct_materials: bpy.props.BoolProperty(name="Construct Materials", description="This automatically sets up materials with the appropriate textures (Requires the user to have extracted the textures at least once before)", default=True)
    only_extract_textures: bpy.props.BoolProperty(name="Only Extract Textures", description="This can be used to simply extract the textures from a PACK containing some, nothing else will be done", default=False)

    def execute(self, context):
        directory = self.directory
        show_blender_system_console()
        bpy.context.scene.render.fps = 60
        bpy.context.scene.frame_end = 600
        options = (self.extract_textures, self.construct_materials)
        for file_elem in self.files:
            filepath = os.path.join(directory, file_elem.name)
            if os.path.isfile(filepath):
                if self.only_extract_textures:
                    pack_import.only_extract_textures(filepath, __name__)
                    continue
                pack = Pack.from_file(filepath)
                if skeleton_import.pack_needs_external_skeleton(pack):
                    ImportReplicantSkeleton.pending.append((filepath, pack, options))
                else:
                    pack_import.main(filepath, *options, __name__, pack=pack)
        if ImportReplicantSkeleton.pending:
            bpy.ops.import_scene.replicant_skeleton('INVOKE_DEFAULT')
        else:
            pack_import.clear_import_lists()
        return {"FINISHED"}

class ImportReplicantSkeleton(bpy.types.Operator):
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
        pack_import.main(filepath, *options, __name__, pack=pack, skeleton_path=bpy.path.abspath(self.skeleton_path) or None)
        self._next()
        return {"FINISHED"}

    def cancel(self, context):
        self.pending.pop(0)
        self._next()

    def _next(self):
        if self.pending:
            bpy.ops.import_scene.replicant_skeleton('INVOKE_DEFAULT')
        else:
            pack_import.clear_import_lists()

class ImportReplicantMotionPack(bpy.types.Operator, ImportHelper):
    '''Import the motions in NieR Replicant Motion Pack File(s) as actions on the active armature'''
    bl_idname = "import_scene.replicant_motion_pack"
    bl_label = "Import Motion(s)"
    bl_options = {'PRESET', "REGISTER", "UNDO"}
    files : bpy.props.CollectionProperty(name="File Path", type=OperatorFileListElement)
    directory: bpy.props.StringProperty(subtype='DIR_PATH')
    name_filter: bpy.props.StringProperty(name="Name Filter", description="Only import motions whose name contains this text (a PACK can hold over a thousand motions)", default="")

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and context.active_object.type == 'ARMATURE'

    def execute(self, context):
        show_blender_system_console()
        bpy.context.scene.render.fps = 60
        for file_elem in self.files:
            filepath = os.path.join(self.directory, file_elem.name)
            if os.path.isfile(filepath):
                motion_import.main(filepath, context.active_object, self.name_filter)
        return {"FINISHED"}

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
    log.d("Registered")

def unregister():
    log.d("Unregistering...")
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
