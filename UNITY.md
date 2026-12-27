# Tactics Unity archive

This branch preserves the Unity simulator. For the Python simulator and current development, see [master](https://github.com/WoodOxen/tactics/tree/master).

## Open the project

Check out `legacy/unity` with its submodules and open the `Tactics/` directory in Unity 2021.3.24f1. The build settings keep the menu and vehicle editor enabled. Check third-party packages, submodules and assets before use. The archive has been checked at the Git tree level. It has not been built or play-tested in Unity.

## Source history

All six tips are reachable through this branch's history. The integration keeps the newer Unity project layout and selects compatible changes from earlier layouts.

| Original tip | What is preserved |
| --- | --- |
| [latest](https://github.com/WoodOxen/tactics/commit/7bbeea313fe1dbb83e2d17be0d4ab030ba16e104) | Base project, already included by vehicle-dynamics |
| [vehicle-dynamics](https://github.com/WoodOxen/tactics/commit/dd423dced8ac8eb599fff9f1d4aeb84fc989bc40) | Project layout, editor, wheels, physics assets, project settings and submodule revisions |
| [document](https://github.com/WoodOxen/tactics/commit/6d03160bc965f51e0b903aa0eefc5f243412695d) | English and Chinese introductions and developer documentation |
| [waypoint](https://github.com/WoodOxen/tactics/commit/2268872fd20101f439972ce955a77ce52074c8ae) | Its final ignore rules also appear in document |
| [new_maps](https://github.com/WoodOxen/tactics/commit/26c29de481bf1d38181e3796df127a0699da192f) | RaceMap04 and RaceMap05, referenced terrains, textures, materials, minimaps and Track01–05 data |
| [dev-cppApi](https://github.com/WoodOxen/tactics/commit/c81dfd8edfe5b4fc37e9adc9f325f6aaca9b5103) | [Native control source and C# callers](Legacy/CppControl/), outside the active Unity Assets directory. Follow the commit link for the full earlier project |

The C++ reference files target the old scene and controller APIs. They are kept separate to avoid duplicate Unity components and a dependency on an old Windows DLL. Local build outputs and IDE caches from that project are excluded.

## Incomplete road resources

The maps branch used Unity 2021.3.6f1c1. Its build settings would omit the vehicle editor. The integrated branch keeps the vehicle project settings and the existing terrain at `Assets/New Terrain.asset`. RaceMap04 uses its own terrain and RaceMap05 uses `Assets/New Terrain 1.asset`.

Two referenced meshes were absent at all six branch tips. The scene files and original importer metadata are preserved. Before opening these scenes, restore the original meshes next to the corresponding `.meta` files under `Tactics/Assets/Art/Models/Road/` and check these GUIDs.

| Scene | Missing path under Road | GUID |
| --- | --- | --- |
| RaceMap04 | `RaceArea04/RaceArea04_289.obj` | `3ecdd01d8434e6b4da906b2b597b27af` |
| RaceMap05 | `RaceArea05/RaceArea05_332.obj` | `09cf5cf2ca4b23a48a9d1f4c763583d2` |

Keep both maps out of builds until their mesh references and track data have been verified in Unity. The original XML files under `Assets/Scripts/TrackData/` are archived inputs. They do not enable a new runtime controller.
