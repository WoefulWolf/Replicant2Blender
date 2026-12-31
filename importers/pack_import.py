import os, bpy

from ..classes.asset_package import tpXonAssetHeader, AssetTypeHash
from .levelData_import import importLevelData
from ..classes.pack import *
from .mesh_import import construct_meshes
from .material_import import construct_materials, extract_textures, setup_texture_sampler_dxgi_data
from ..ui.progress import run_to_end, scaled
from ..util import log

imported_texture_packs = []
failed_texture_packs = []
imported_material_packs = []

def clear_import_lists():
    imported_material_packs.clear()
    imported_texture_packs.clear()
    failed_texture_packs.clear()

# Climb up to find a matching directory, then down the import path. If something doesn't match on the way down, stop.
def find_import(pack_path: str, import_path: str) -> str | None:
    def existing(*parts: str) -> str | None:
        path = os.path.join(*parts)
        return next((p for p in (path, path + ".xap") if os.path.isfile(p)), None)

    *folders, filename = import_path.split('/')
    directory = os.path.dirname(os.path.abspath(pack_path))
    beside = existing(directory, filename)
    if beside or not folders:
        return beside

    lowered = [f.lower() for f in folders]
    while True:
        name = os.path.basename(directory).lower()
        if name in lowered:
            return existing(directory, *folders[lowered.index(name) + 1:], filename)
        if os.path.isdir(os.path.join(directory, folders[0])):
            return existing(directory, *folders, filename)
        parent = os.path.dirname(directory)
        if parent == directory:
            return None
        directory = parent

def main(pack_path: str, do_extract_textures: bool, do_construct_materials: bool, addon_name: str,
         pack: Pack | None = None, skeleton_path: str | None = None, skip_lods: bool = False):
    run_to_end(main_steps(pack_path, do_extract_textures, do_construct_materials, addon_name, pack, skeleton_path, skip_lods))

def main_steps(pack_path: str, do_extract_textures: bool, do_construct_materials: bool, addon_name: str,
               pack: Pack | None = None, skeleton_path: str | None = None, skip_lods: bool = False):
    pack_directory = os.path.dirname(os.path.abspath(pack_path))
    pack_filename = os.path.basename(pack_path)
    mesh_end = 0.4 if do_extract_textures or do_construct_materials else 1.0

    # Import meshes
    if pack is None:
        yield 0.0, f"{pack_filename}: reading"
        log.i(f"Parsing Mesh PACK file... {pack_path}")
        pack = Pack.from_file(pack_path)

    yield from scaled(construct_meshes(pack_path, pack, skeleton_path, skip_lods), 0.0, mesh_end)
    # importLevelData(pack.levelData, addon_name)

    # Import materials + textures
    failed_texture_files = []
    if do_extract_textures or do_construct_materials:
        material_packs: list[tuple[str, Pack]] = []
        for import_entry in pack.imports:
            material_pack_filename = import_entry.path.split('/')[-1]
            material_pack_path = find_import(pack_path, import_entry.path)

            if material_pack_path is None:
                log.w(f"Failed to find material PACK file: {import_entry.path}")
                continue

            if (material_pack_path not in imported_material_packs):
                yield mesh_end, f"Reading {material_pack_filename}"
                log.i(f"Parsing Material PACK file... {import_entry.path}")
                material_pack = Pack.from_file(material_pack_path)
                imported_material_packs.append(material_pack_path)
                has_material = False
                for package in material_pack.asset_packages:
                    if package.content is None:
                        continue
                    bxon = package.content
                    if bxon.asset_type != "tpXonAssetHeader":
                        continue
                    asset_header: tpXonAssetHeader = bxon.asset_data
                    for asset in asset_header.assets:
                        if asset.asset_type_hash == AssetTypeHash.tpGxMaterialInstanceV2:
                            has_material = True
                            break
                    if has_material:
                        material_packs.append((material_pack_path, material_pack))
                        break
                if not has_material:
                    log.w(f"{import_entry.path} did not contain any material instances, skipping...")

        texture_packs: list[Pack] = []
        for material_pack_path, material_pack in material_packs:
            for import_entry in material_pack.imports:
                texture_pack_filename = import_entry.path.split('/')[-1]
                texture_pack_path = find_import(material_pack_path, import_entry.path)

                if texture_pack_path is None:
                    if (import_entry.path not in failed_texture_packs):
                        failed_texture_packs.append(import_entry.path)
                        log.w(f"Failed to find texture PACK import file: {import_entry.path}")
                    continue

                if (texture_pack_path not in imported_texture_packs):
                    yield mesh_end + 0.05, f"Reading {texture_pack_filename}"
                    log.i(f"Parsing Texture PACK file... {import_entry.path}")
                    texture_pack = Pack.from_file(texture_pack_path)
                    imported_texture_packs.append(texture_pack_path)
                    has_textures = False
                    for file in texture_pack.files:
                        if file.name.endswith("rtex"):
                            has_textures = True
                            texture_packs.append(texture_pack)
                            break
                    if not has_textures:
                        log.w(f"{import_entry.path} did not contain any textures, skipping...")

        if do_extract_textures:
            failed_texture_files: list[PackFile] = yield from scaled(extract_textures(pack_directory, texture_packs), 0.45, 0.85)

        if do_construct_materials:
            yield from scaled(construct_materials(pack_directory, [p for _, p in material_packs]), 0.85, 1.0)
            if len(texture_packs) > 0:
                setup_texture_sampler_dxgi_data(texture_packs)

    if len(failed_texture_files) > 0:
        report_failed_textures(failed_texture_files)
    else:
        log.i('Importing finished. ;)')

def only_extract_textures(pack_path: str, addon_name: str):
    pack_directory = os.path.dirname(os.path.abspath(pack_path))

    yield 0.0, f"{os.path.basename(pack_path)}: reading"
    texturePack = Pack.from_file(pack_path)
    failed_texture_files: list[PackFile] = yield from extract_textures(pack_directory, [texturePack])

    if len(failed_texture_files) > 0:
        report_failed_textures(failed_texture_files)
    else:
        log.i('Importing finished. ;)')

def report_failed_textures(failed_texture_files: list[PackFile]):
    log.e("Some textures failed to extract!")
    log.e("Report this issue @ https://github.com/WoefulWolf/Replicant2Blender/issues")
    log.e("Please include the unknown formats logged below and the path of the file you were trying to import.")
    for file in failed_texture_files:
        tex_head: tpGxTexHead = file.content.asset_data
        log.e(f"{file.name} {hex(tex_head.surface_format)}")