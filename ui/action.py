import bpy
from bpy.props import PointerProperty

from ..util import is_motion_collection


class DOPESHEET_PT_replicant_motion(bpy.types.Panel):
    bl_label: str = "NieR Replicant ver.1.2247... Motion"
    bl_idname: str = "DOPESHEET_PT_replicant_motion"
    bl_space_type = 'DOPESHEET_EDITOR'
    bl_region_type = 'UI'
    bl_category: str = "Action"

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.animation_data is not None and obj.animation_data.action is not None

    def draw(self, context):
        action = context.active_object.animation_data.action
        self.layout.prop(action, "replicant_motion_pack")
        self.layout.prop(action, "use_cyclic", text="Loop")


def register():
    bpy.types.Action.replicant_motion_pack = PointerProperty(
        name="Motion PACK",
        description="Motion PACK collection this action is exported into; a motion of the same name is replaced, otherwise it is added",
        type=bpy.types.Collection,
        poll=lambda self, collection: is_motion_collection(collection),
    )
    bpy.utils.register_class(DOPESHEET_PT_replicant_motion)


def unregister():
    bpy.utils.unregister_class(DOPESHEET_PT_replicant_motion)
    del bpy.types.Action.replicant_motion_pack
