# ComfyUI-HotReloadHack
Hot reloading for custom node developers

This is a very hacky way to get hot reloading of custom nodes, but has worked very well on all workflows tested.

## Features
* Watches files in `ComfyUI/custom_nodes/`
* Automatically reloads new code for any repo changed
* Clears the Comfy execution cache so Comfy will rerun nodes in changed repo
* Automatically loads in new repos that you download without the need to restart ComfyUI

## Installation
After git cloning the repo into your `custom_nodes/` you only need to install watchdog.
```
python -m pip install watchdog
```

## How to Use

HotReloadHack automatically watches files in your `custom_nodes/` directory and when one changes reloads the node repo it belongs to.

It builds a file dependency graph for the changed repo so that, where possible, only the nodes whose code actually changed (or that import the changed file) re-run on the next Comfy execution — instead of every node in the repo. When a change can't be analysed safely (a non-`.py` file, an `__init__.py`, or a helper that nothing appears to import) it falls back to reloading the whole repo, so it never reloads *less* than it should. This can be disabled with `HOTRELOAD_DEPGRAPH=0`.

### Environment Variables

`HOTRELOAD_EXCLUDE`

comma separated list of module names exclude from forcing a reload.

Note: `ComfyUIManager` and `ComfyUI-HotReloadHack` are automatically excluded.

set HOTRELOAD_EXCLUDE=Jovimetrix,ComfyUIManager

`HOTRELOAD_OBSERVE_ONLY`

comma separated list of module names to be the exclusive list of modules to scan.

`HOTRELOAD_EXTENSIONS`

comma separated list of extensions. The default is to reload on `.py, .json or .yaml` file changes *only*. If you want to have it scan all extensions, use `*`.

`HOTRELOAD_DEPGRAPH`

set to `0` (or `false`/`no`/`off`) to disable the file dependency graph and always reload every node in a changed repo (the legacy behaviour). Defaults to on.

`HOTRELOAD_DEBOUNCE_TIME`

seconds to wait after a file change before reloading, to coalesce rapid saves. Defaults to `1.0`.

## Examples

![example_without_hrh](https://github.com/user-attachments/assets/7f29fd52-410d-48fe-8f1a-64b6d5e122f3)

![example_with_hrh](https://github.com/user-attachments/assets/a13f6e4f-a081-43bd-89b8-e6a98483f52f)

Thanks to [Jovi](https://github.com/Amorano) for contributing! Feel free to open a PR and contribute!

![example_with_hrh_and_jovi](https://github.com/user-attachments/assets/7171b336-7aee-480d-9e92-f1db8fe94865)
