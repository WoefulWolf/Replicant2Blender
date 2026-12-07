import bpy
from bpy.props import IntProperty


class BONE_PT_replicant_joint(bpy.types.Panel):
    bl_label: str = "NieR Replicant ver.1.2247... Joint"
    bl_idname: str = "BONE_PT_replicant_joint"
    bl_space_type = 'PROPERTIES'
    bl_region_type = 'WINDOW'
    bl_context: str = "bone"

    @classmethod
    def poll(cls, context):
        return context.bone is not None

    def draw(self, context):
        self.layout.prop(context.bone, "replicant_joint_index")


def register():
    bpy.types.Bone.replicant_joint_index = IntProperty(
        name="Joint Index",
        description="Position of this joint in the CJF, which motions refer to. -1 for bones added in Blender",
        default=-1,
        min=-1,
    )
    bpy.types.Armature.replicant_cjf_flag = IntProperty(
        name="CJF Flag",
        description="CJF header flag of unknown meaning; 1 in a few book and gimmick skeletons",
        default=0,
        min=0,
        max=65535,
    )
    bpy.utils.register_class(BONE_PT_replicant_joint)


def unregister():
    bpy.utils.unregister_class(BONE_PT_replicant_joint)
    del bpy.types.Armature.replicant_cjf_flag
    del bpy.types.Bone.replicant_joint_index
