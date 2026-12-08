![Replicant2Blender](https://i.imgur.com/jbwzCYB.png)

## CURRENTLY IN ALPHA:
* Not all DXGI texture formats have been identified yet, so if you find any broken textures or textures failing to extract, please let me know! 
* Please let me know of any other issues too (contact me here with an issue or on the [NieR:Modding Discord Server](https://discord.gg/7F76ZVv)).

## What does support right now?
* Character meshes.
* Weapon meshes.
* World/Map meshes.
* Honestly, any mesh pack I could find. (Let me know if you find one that doesn't work!)
* **Animations!** ***Yay!***
* Automatic texture extraction, conversion & material node setup.
* Multiple UV maps.
* Vertex groups.
* Armatures.
* Materials.
* Extracting textures.

## Installation Instructions:
1. Install [Blender](https://www.blender.org/) (also available on Steam).
2. Download this repository as a ZIP (Green button labelled "Code" near the top-right, `Download ZIP`).
3. Launch Blender.
4. Go to `Edit > Preferences`.
5. Go to the `Add-ons` section and press `Install...` near the top-right.
6. Select the ZIP you downloaded in step 2 and press `Install Add-on`.
7. Check the tickbox next to `Import-Export: Replicant2Blender (NieR Replicant ver.1.2247... Mesh Pack Importer)`.

## Usage:
### Meshes, Armatures, Materials and Textures
* `File > Import > NieR Replicant Mesh Pack(s)`
* Select a mesh PACK (usually prefixed with `msh_`) or PACK containing textures (if you wish to extract them).
* Have fun!

### Animations
* Select the character's armature(s) and use `File > Import > NieR Replicant Motion Pack(s)`
* Select a motion PACK (most are in `motion/`, prefixed with `mot_`). Use the name filter to import only a few motions.
* Edited bone lengths? Tick `Drop Constant Locations` so the motions follow your armature instead of the original bone lengths.
* Additive motions (`add` in the name) are shown on top of the rest pose. To see them as in-game, put them in an NLA strip set to `Combine` above the motion they belong to.

### Exporting Stuff
See the `NieR Replicant ver.1.2247... Export` panel in the `Output Properties` tab (the printer icon :P).

## How do I get extracted mesh packs?
https://github.com/yretenai/kaine/releases

## Extra Credits
* Kerilk for structure reversing help.
* yretenai for `kaine` tool and other help.
