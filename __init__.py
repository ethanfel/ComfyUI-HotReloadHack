"""
"""

import os
import sys
import ast
import time
import atexit
import hashlib
import logging
import threading
import importlib
import importlib.util
import asyncio
import inspect
from collections import defaultdict

from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler
from aiohttp import web

import folder_paths
from nodes import load_custom_node
from comfy_execution import caching

# ==============================================================================
# === GLOBALS ===
# ==============================================================================

# Set of class_types whose code was reloaded and whose cached results must be
# invalidated on the next Comfy execution that uses them.
RELOADED_CLASS_TYPES: set[str] = set()
CUSTOM_NODE_ROOT: list[str] = folder_paths.folder_names_and_paths["custom_nodes"][0]  # Custom Node root directory list.

# Lock + state guarding RELOADED_CLASS_TYPES and the per-prompt invalidation
# bookkeeping. RELOADED_CLASS_TYPES is mutated from the watchdog thread (during
# reload) and read/cleared from the main event loop (during cache set_prompt),
# so all access goes through this lock.
_invalidation_lock: threading.Lock = threading.Lock()
_invalidation_state: dict = {"dynprompt_id": None, "busted": set()}

# Set of modules to exclude from reloading.
EXCLUDE_MODULES: set[str] = {'ComfyUI-Manager', 'ComfyUI-HotReloadHack', 'rgthree-comfy'}
if (HOTRELOAD_EXCLUDE := os.getenv("HOTRELOAD_EXCLUDE", None)) is not None:
    EXCLUDE_MODULES.update(x for x in HOTRELOAD_EXCLUDE.split(',') if x)

# Set of modules to observe exclusively for changes.
HOTRELOAD_OBSERVE_ONLY: set[str] = set(x for x in os.getenv("HOTRELOAD_OBSERVE_ONLY", '').split(',') if x)

# File extensions to watch for changes.
HOTRELOAD_EXTENSIONS: set[str] = set(x.strip() for x in os.getenv("HOTRELOAD_EXTENSIONS", '.py,.json,.yaml').split(',') if x)

# Whether to use the file dependency graph to narrow which node types re-run.
# When disabled, every node in a changed repo re-runs (legacy behaviour).
HOTRELOAD_DEPGRAPH: bool = os.getenv("HOTRELOAD_DEPGRAPH", "1").strip().lower() not in ("0", "false", "no", "off")

# Time to wait before reloading after detecting a file change, default is 1.0 second.
try:
    DEBOUNCE_TIME: float = float(os.getenv("HOTRELOAD_DEBOUNCE_TIME", 1.0))
except ValueError:
    DEBOUNCE_TIME = 1.0

# ==============================================================================
# === SUPPORT FUNCTIONS ===
# ==============================================================================

def hash_file(file_path: str) -> str:
    """
    Computes the MD5 hash of a file's contents.

    :param file_path: The path to the file.
    :return: The MD5 hash as a hexadecimal string, or None if an error occurs.
    """
    try:
        with open(file_path, 'rb') as f:
            return hashlib.md5(f.read()).hexdigest()
    except Exception as e:
        logging.error(f"Error reading file {file_path}: {e}")
        return None

def is_hidden_file_windows(file_path: str) -> bool:
    """
    Check if a given file or directory is hidden on Windows.

    :param file_path: Path to the file or directory.
    :return: True if the file or directory is hidden, False otherwise.
    """
    try:
        import ctypes
        attribute = ctypes.windll.kernel32.GetFileAttributesW(file_path)
        if attribute == -1:
            return False
        return attribute & 0x2 != 0  # FILE_ATTRIBUTE_HIDDEN is 0x2
    except Exception as e:
        logging.error(f"Error checking if file is hidden on Windows: {e}")
        return False

def is_hidden_file(file_path: str) -> bool:
    """
    Check if a given file or any of its parent directories is hidden.

    Works across all major operating systems (Windows, Linux, macOS).

    :param file_path: Path to the file or directory to check.
    :return: True if the file or any parent directory is hidden, False otherwise.
    """
    file_path = os.path.abspath(file_path)

    # Windows-specific hidden file check
    if sys.platform.startswith('win'):
        while file_path and file_path != os.path.dirname(file_path):
            if is_hidden_file_windows(file_path):
                return True
            file_path = os.path.dirname(file_path)
    else:
        # Unix-like systems check
        while file_path and file_path != os.path.dirname(file_path):
            if os.path.basename(file_path).startswith('.'):
                return True
            file_path = os.path.dirname(file_path)

    return False

def dfs(item_list, searches: set) -> bool:
    """
    Performs a depth-first search to find items in a (possibly nested) container.

    :param item_list: The container to search through.
    :param searches: The set of search items to look for.
    :return: True if any search item is found, False otherwise.
    """
    for item in item_list:
        if isinstance(item, (frozenset, tuple)) and dfs(item, searches):
            return True
        elif item in searches:
            return True
    return False

# ==============================================================================
# === FILE DEPENDENCY GRAPH ===
# ==============================================================================
# Maps changed source files to the node class_types they affect, so that only
# the nodes whose code actually changed (or that import changed code) re-run,
# instead of every node in the repository.

def _norm(path: str) -> str:
    """Normalise a path for reliable comparison (resolve symlinks + case)."""
    try:
        return os.path.normcase(os.path.realpath(path))
    except Exception:
        return os.path.normcase(os.path.abspath(path))

def _source_file(cls) -> str:
    """Return the normalised source file that defines a class, or None."""
    try:
        src = inspect.getsourcefile(cls) or inspect.getfile(cls)
        return _norm(src) if src else None
    except Exception:
        return None

def _iter_py_files(root: str):
    """Yield every ``.py`` file under ``root`` (skipping hidden directories)."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith('.')]
        for fn in filenames:
            if fn.endswith('.py'):
                yield os.path.join(dirpath, fn)

def _module_file_candidates(base_dir: str, parts: list[str]) -> list[str]:
    """Candidate files a dotted module path could resolve to (module or package)."""
    p = os.path.join(base_dir, *parts) if parts else base_dir
    return [p + '.py', os.path.join(p, '__init__.py')]

def _resolve_import(repo_dir: str, top_pkg: str, current_file: str, node) -> list[str]:
    """
    Resolve a single ``import``/``from ... import`` AST node to repo-local files.

    Handles relative imports (the common, reliable case) and best-effort
    absolute imports that reference the repository's top-level package name.
    Only files that actually exist inside the repo are returned.
    """
    candidates: list[str] = []

    if isinstance(node, ast.ImportFrom):
        if node.level and node.level > 0:
            # Relative import: walk up `level - 1` directories from the file.
            base = os.path.dirname(current_file)
            for _ in range(node.level - 1):
                base = os.path.dirname(base)
            mod_parts = node.module.split('.') if node.module else []
            candidates.extend(_module_file_candidates(base, mod_parts))
            # `from .pkg import name` -> name may itself be a submodule.
            sub_base = os.path.join(base, *mod_parts) if mod_parts else base
            for alias in node.names:
                if alias.name != '*':
                    candidates.extend(_module_file_candidates(sub_base, [alias.name]))
        elif node.module:
            parts = node.module.split('.')
            if parts and parts[0] == top_pkg:
                candidates.extend(_module_file_candidates(repo_dir, parts[1:]))
                sub_base = os.path.join(repo_dir, *parts[1:]) if parts[1:] else repo_dir
                for alias in node.names:
                    if alias.name != '*':
                        candidates.extend(_module_file_candidates(sub_base, [alias.name]))
    elif isinstance(node, ast.Import):
        for alias in node.names:
            parts = alias.name.split('.')
            if parts and parts[0] == top_pkg:
                candidates.extend(_module_file_candidates(repo_dir, parts[1:]))

    return [c for c in candidates if os.path.isfile(c)]

def build_reverse_import_graph(repo_dir: str) -> dict:
    """
    Build a reverse import graph for a repository.

    :return: ``{imported_file -> {files that import it}}`` with normalised paths.
    """
    repo_dir = os.path.realpath(repo_dir)
    top_pkg = os.path.basename(repo_dir)
    reverse: defaultdict[str, set] = defaultdict(set)
    for current in _iter_py_files(repo_dir):
        try:
            with open(current, 'r', encoding='utf-8') as f:
                tree = ast.parse(f.read(), filename=current)
        except Exception:
            # Unparseable file (e.g. mid-edit syntax error); skip its edges.
            continue
        importer = _norm(current)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for target in _resolve_import(repo_dir, top_pkg, current, node):
                    reverse[_norm(target)].add(importer)
    return reverse

def _transitive_importers(changed_file: str, reverse: dict) -> set:
    """Every file that imports ``changed_file`` directly or transitively."""
    seen: set = set()
    stack = [changed_file]
    while stack:
        current = stack.pop()
        for importer in reverse.get(current, ()):  # type: ignore[union-attr]
            if importer not in seen:
                seen.add(importer)
                stack.append(importer)
    return seen

# ==============================================================================
# === CLASS DEFINITION ===
# ==============================================================================

class DebouncedHotReloader(FileSystemEventHandler):
    """Hot reloader with debouncing mechanism to reload modules on file changes."""

    def __init__(self, delay: float = 1.0):
        """
        Initialize the DebouncedHotReloader.

        :param delay: Delay in seconds before reloading modules after detecting a change.
        """
        self.__delay: float = delay
        self.__last_modified: defaultdict[str, float] = defaultdict(float)
        self.__reload_timers: dict[str, threading.Timer] = {}
        self.__hashes: dict[str, str] = {}
        self.__mtimes: dict[str, float] = {}
        self.__pending_files: defaultdict[str, set] = defaultdict(set)
        self.__lock: threading.Lock = threading.Lock()

    def _select_impacted_types(self, module_name: str, module_dir: str, is_single_file: bool,
                               changed_files: set, repo_types: list, type_to_file: dict) -> set:
        """
        Decide which node ``class_type``s should be invalidated for this reload.

        Uses the file dependency graph to narrow the set to only the nodes whose
        defining file changed (or that transitively import a changed file). Falls
        back to the whole repository whenever the change can't be analysed safely,
        so it never invalidates *less* than the legacy behaviour.
        """
        all_types = set(repo_types)
        if not HOTRELOAD_DEPGRAPH or not changed_files or is_single_file:
            return all_types
        # Only python changes can be reasoned about via the import graph.
        if any(not str(c).endswith('.py') for c in changed_files):
            return all_types

        try:
            reverse = build_reverse_import_graph(module_dir)
        except Exception:
            logging.exception("[ComfyUI-HotReloadHack] dependency graph build failed; reloading whole repo")
            return all_types

        impacted: set = set()
        for changed in changed_files:
            changed_norm = _norm(changed)
            defined = {ct for ct, src in type_to_file.items() if src == changed_norm}
            importers = _transitive_importers(changed_norm, reverse)
            importer_types = {ct for ct, src in type_to_file.items() if src in importers}
            if not defined and not importers:
                # Changed file maps to no node and nothing imports it that we can
                # see -> be conservative and reload the whole repo.
                logging.info(f"[ComfyUI-HotReloadHack] {os.path.basename(str(changed))} not mapped to a node; "
                             f"reloading all of {module_name}")
                return all_types
            impacted |= defined | importer_types

        impacted &= all_types
        if not impacted:
            return all_types
        if impacted != all_types:
            logging.info(f"[ComfyUI-HotReloadHack] {module_name}: dependency graph narrowed reload to "
                         f"{len(impacted)}/{len(all_types)} node type(s)")
        return impacted

    async def __reload(self, module_name: str, changed_files: set = None) -> web.Response:
        """
        Reloads all relevant modules and marks affected node types for cache invalidation.

        :param module_name: The name of the module to reload.
        :param changed_files: The set of files that changed (used for the dependency graph).
        :return: A web response indicating success or failure.
        """
        with self.__lock:
            # Match the package and its submodules precisely; a plain substring
            # match would also evict unrelated repos (e.g. "Foo" vs "Foo-Extra").
            reload_modules: list[str] = [
                mod_name for mod_name in list(sys.modules.keys())
                if mod_name == module_name or mod_name.startswith(module_name + ".")
            ]

            # Unload the module and its submodules, keeping a snapshot so we can
            # restore a working state if the fresh import fails.
            removed: dict[str, object] = {}
            for reload_mod in reload_modules:
                removed[reload_mod] = sys.modules.pop(reload_mod, None)

            module_dir: str = os.path.join(CUSTOM_NODE_ROOT[0], module_name)
            is_single_file: bool = os.path.isfile(module_dir)
            if is_single_file:
                # Single-file custom node (e.g. trainlatent2rgb.py)
                module_path_init = module_dir
            else:
                # Package-style custom node with __init__.py
                module_path_init = os.path.join(module_dir, '__init__.py')
            spec = importlib.util.spec_from_file_location(module_name, module_path_init)
            module = importlib.util.module_from_spec(spec)

            repo_types: list[str] = []      # every class_type defined by the repo
            type_to_file: dict[str, str] = {}  # class_type -> normalised source file

            try:
                sys.modules[module_name] = module
                spec.loader.exec_module(module)
                # V1 node definition
                if hasattr(module, 'NODE_CLASS_MAPPINGS') and module.NODE_CLASS_MAPPINGS is not None:
                    for key, cls in module.NODE_CLASS_MAPPINGS.items():
                        repo_types.append(key)
                        src = _source_file(cls)
                        if src:
                            type_to_file[key] = src
                # V3 Extension Definition
                elif hasattr(module, 'comfy_entrypoint'):
                    entrypoint = getattr(module, 'comfy_entrypoint')
                    if callable(entrypoint):
                        if inspect.iscoroutinefunction(entrypoint):
                            extension = await entrypoint()
                        else:
                            extension = entrypoint()
                        node_list = await extension.get_node_list()
                        for node_cls in node_list:
                            schema = node_cls.GET_SCHEMA()
                            repo_types.append(schema.node_id)
                            src = _source_file(node_cls)
                            if src:
                                type_to_file[schema.node_id] = src
                else:
                    logging.warning(f"Module {module_name} has neither NODE_CLASS_MAPPINGS nor comfy_entrypoint; cache invalidation skipped.")
            except Exception as e:
                logging.error(f"Failed to reload module {module_name}: {e}")
                # Restore the previously working modules so the repo keeps running.
                sys.modules.pop(module_name, None)
                for name, mod in removed.items():
                    if mod is not None:
                        sys.modules[name] = mod
                return web.Response(text='FAILED')

            impacted = self._select_impacted_types(
                module_name, module_dir, is_single_file, changed_files or set(),
                repo_types, type_to_file)
            with _invalidation_lock:
                RELOADED_CLASS_TYPES.update(impacted)

            await load_custom_node(module_dir)
            return web.Response(text='OK')

    def _process(self, file_path: str):
        """Filter a changed file and, if relevant, schedule a debounced reload."""
        # Filter out temporary files created by editors (VS Code, etc.)
        file_name: str = os.path.basename(file_path)
        if file_name.startswith('.') or file_name.endswith(('.tmp', '.swp', '~')) or file_name.startswith('~'):
            return

        if not any(ext == '*' for ext in HOTRELOAD_EXTENSIONS):
            if not any(file_path.endswith(ext) for ext in HOTRELOAD_EXTENSIONS):
                return

        if is_hidden_file(file_path):
            return

        relative_path: str = os.path.relpath(file_path, CUSTOM_NODE_ROOT[0])
        root_dir: str = relative_path.split(os.path.sep)[0]

        if HOTRELOAD_OBSERVE_ONLY and root_dir not in HOTRELOAD_OBSERVE_ONLY:
            return
        elif root_dir in EXCLUDE_MODULES:
            return

        # Quick mtime check to filter out metadata-only changes (common on Windows)
        try:
            current_mtime: float = os.path.getmtime(file_path)
        except OSError:
            # File might not exist anymore
            return

        if current_mtime == self.__mtimes.get(file_path):
            # mtime unchanged, skip hashing
            return

        current_hash: str = hash_file(file_path)
        if current_hash is None:
            # File might not exist anymore (intermediate state during save)
            return

        if current_hash == self.__hashes.get(file_path):
            # Content hasn't changed, just update mtime cache
            self.__mtimes[file_path] = current_mtime
            logging.debug(f"File {file_path} triggered event but content hasn't changed. Ignoring.")
            return

        self.__mtimes[file_path] = current_mtime
        self.__hashes[file_path] = current_hash
        with self.__lock:
            self.__pending_files[root_dir].add(file_path)
        self.schedule_reload(root_dir)

    def on_modified(self, event):
        """Handles file modification events."""
        if event.is_directory:
            return
        self._process(event.src_path)

    def on_created(self, event):
        """Handles file creation events (new files, new repos)."""
        if event.is_directory:
            return
        self._process(event.src_path)

    def on_moved(self, event):
        """Handles file move/rename events (e.g. editor atomic saves)."""
        if event.is_directory:
            return
        # Atomic saves write a temp file then rename it onto the target; the
        # final content lives at dest_path, which on_modified never sees.
        self._process(event.dest_path)

    def schedule_reload(self, module_name: str):
        """
        Schedules a reload of the given module after a delay.

        :param module_name: The name of the module to reload.
        """
        current_time: float = time.time()
        self.__last_modified[module_name] = current_time

        with self.__lock:
            if module_name in self.__reload_timers:
                self.__reload_timers[module_name].cancel()

            timer = threading.Timer(self.__delay, self.check_and_reload, args=[module_name, current_time])
            self.__reload_timers[module_name] = timer
            timer.start()

    def check_and_reload(self, module_name: str, scheduled_time: float):
        """
        Checks the timestamp and reloads the module if needed.

        :param module_name: The name of the module to check.
        :param scheduled_time: The scheduled time for the reload.
        """
        with self.__lock:
            if self.__last_modified[module_name] != scheduled_time:
                return
            changed_files = self.__pending_files.pop(module_name, set())

        try:
            response = _run_reload(self.__reload(module_name, changed_files))
            if response.text == 'OK':
                logging.info(f'[ComfyUI-HotReloadHack] Reloaded module {module_name}')
            else:
                logging.warning(f'[ComfyUI-HotReloadHack] Failed to reload module {module_name}')
        except Exception as e:
            logging.exception(f"[ComfyUI-HotReloadHack] {e}")

def _get_server_loop():
    """Return the running ComfyUI server event loop, if available."""
    try:
        import server
        instance = getattr(server.PromptServer, 'instance', None)
        loop = getattr(instance, 'loop', None) if instance is not None else None
        if loop is not None and loop.is_running():
            return loop
    except Exception:
        pass
    return None

def _run_reload(coro):
    """
    Run a reload coroutine.

    Prefer scheduling onto the running server event loop so the reload is
    serialised with prompt execution (avoids mutating sys.modules / the node
    registry while a prompt is mid-flight). Fall back to a private loop when the
    server loop isn't available (e.g. during startup).
    """
    loop = _get_server_loop()
    if loop is not None:
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        return future.result(timeout=300)
    return asyncio.run(coro)

class HotReloaderService:
    """Service to manage the hot reloading of modules."""

    def __init__(self, delay: float = 1.0):
        """
        Initialize the HotReloaderService.

        :param delay: Delay in seconds before reloading modules after detecting a change.
        """
        self.__observer: Observer = None
        self.__reloader: DebouncedHotReloader = DebouncedHotReloader(delay)

    def start(self):
        """Start observing for file changes."""
        self.__observer = Observer()
        self.__observer.schedule(self.__reloader, CUSTOM_NODE_ROOT[0], recursive=True)
        self.__observer.start()

    def stop(self):
        """Stop observing for file changes."""
        if self.__observer:
            self.__observer.stop()
            self.__observer.join()

# ==============================================================================
# === MONKEY PATCHING ===
# ==============================================================================

def _bust_cache(cache, dynprompt):
    """
    Invalidate cache entries for reloaded node types on a single cache instance.

    Invalidation is keyed on the dynprompt identity so that each reloaded type
    busts exactly the first prompt that actually uses it (across every cache in
    that prompt) and is then dropped. This replaces the old fixed countdown,
    which assumed a specific number of caches and caused reloaded nodes to
    re-execute on two consecutive prompts.
    """
    with _invalidation_lock:
        dpid = id(dynprompt)
        if dpid != _invalidation_state["dynprompt_id"]:
            # A new prompt arrived: finalise the types busted by the previous one.
            for class_type in _invalidation_state["busted"]:
                RELOADED_CLASS_TYPES.discard(class_type)
            _invalidation_state["busted"].clear()
            _invalidation_state["dynprompt_id"] = dpid

        if not RELOADED_CLASS_TYPES:
            return

        cache_key_set = getattr(cache, 'cache_key_set', None)
        if cache_key_set is None:
            return

        found_keys = [key for key, item_list in list(cache_key_set.keys.items())
                      if dfs(item_list, RELOADED_CLASS_TYPES)]

        for key in found_keys:
            # subcache_keys stores (node_id, class_type) for both key classes.
            sub = cache_key_set.subcache_keys.get(key)
            class_type = sub[1] if isinstance(sub, (tuple, list)) and len(sub) >= 2 else None
            data_key = cache_key_set.get_data_key(key)
            if data_key is not None and data_key in cache.cache:
                del cache.cache[data_key]
            if class_type is not None:
                _invalidation_state["busted"].add(class_type)

def monkeypatch():
    """Apply necessary monkey patches for hot reloading."""

    def make_set_prompt(original):
        if inspect.iscoroutinefunction(original):
            async def set_prompt(self, dynprompt, node_ids, is_changed_cache):
                try:
                    _bust_cache(self, dynprompt)
                except Exception:
                    logging.exception("[ComfyUI-HotReloadHack] cache invalidation failed")
                return await original(self, dynprompt, node_ids, is_changed_cache)
        else:
            def set_prompt(self, dynprompt, node_ids, is_changed_cache):
                try:
                    _bust_cache(self, dynprompt)
                except Exception:
                    logging.exception("[ComfyUI-HotReloadHack] cache invalidation failed")
                return original(self, dynprompt, node_ids, is_changed_cache)
        return set_prompt

    # Patch every cache class that can back the gatekeeping "outputs" cache so
    # hot reload works under classic, LRU and the (default) RAM-pressure caches.
    # HierarchicalCache inherits set_prompt from BasicCache; LRUCache overrides
    # it and RAMPressureCache inherits the LRUCache version. We deliberately do
    # NOT patch BasicCache itself (that would double-invalidate via super()).
    targets = []
    if hasattr(caching, 'HierarchicalCache'):
        targets.append((caching.HierarchicalCache, caching.BasicCache.set_prompt))
    if hasattr(caching, 'LRUCache'):
        targets.append((caching.LRUCache, caching.LRUCache.set_prompt))

    for cls, original in targets:
        if getattr(cls.set_prompt, '_hotreload_patched', False):
            continue
        patched = make_set_prompt(original)
        patched._hotreload_patched = True
        cls.set_prompt = patched

def setup():
    """Sets up the hot reload system."""
    logging.info("[ComfyUI-HotReloadHack] Monkey patching comfy_execution.caching cache classes")
    monkeypatch()
    logging.info("[ComfyUI-HotReloadHack] Starting Hot Reloader")
    hot_reloader_service = HotReloaderService(delay=DEBOUNCE_TIME)
    atexit.register(hot_reloader_service.stop)
    hot_reloader_service.start()

setup()

NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}
