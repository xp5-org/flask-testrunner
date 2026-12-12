import sys
import os
import importlib.util
import inspect
import traceback

if "/" not in sys.path:
    sys.path.insert(0, "/")

PROJECT_STEP_DISPATCH = {}
PROJECT_STEP_SCHEMAS = {}
# old function name of a step -> the action its decorator names
ACTION_ALIASES = {}
_aliases_tried = False


def _build_arg_schema(func):
    sig = inspect.signature(func)
    return {
        k: v.default if v.default is not inspect.Parameter.empty else ""
        for k, v in sig.parameters.items()
        if k not in ['kwargs', 'context', 'config']
    }


def _safe_wrap(func):
    import functools

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except Exception as e:
            tb = traceback.format_exc()
            msg = (
                f"DISPATCH ERROR in '{func.__name__}':\n"
                f"{type(e).__name__}: {e}\n\n"
                f"{tb}"
            )
            print(f"[dispatchhelper] {msg}")
            ctx = kwargs.get("context")
            if not isinstance(ctx, dict):
                ctx = next((a for a in args if isinstance(a, dict) and "abort" in a), None)
            if isinstance(ctx, dict):
                ctx["abort"] = True
            return False, msg

    for attr in vars(func):
        setattr(wrapper, attr, getattr(func, attr))

    return wrapper


def load_step_dispatch(project_path, force_reload=False):
    global PROJECT_STEP_DISPATCH, PROJECT_STEP_SCHEMAS

    print(f"\n[DEBUG] Attempting to load dispatch from: {project_path}")

    if project_path in PROJECT_STEP_DISPATCH and not force_reload:
        print(f"[DEBUG] Using cached dispatch for {project_path}")
        return PROJECT_STEP_DISPATCH[project_path]

    helper_file = os.path.join(project_path, "dispatch_functions.py")
    print(f"[DEBUG] Looking for helper file: {helper_file}")

    if not os.path.exists(helper_file):
        print(f"[DEBUG] ERROR: {helper_file} does not exist!")
        PROJECT_STEP_DISPATCH[project_path] = {}
        PROJECT_STEP_SCHEMAS[project_path] = {}
        return {}

    try:
        spec = importlib.util.spec_from_file_location(
            "project_helpers_" + os.path.basename(project_path),
            helper_file
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        print(f"[DEBUG] Successfully imported module: {module.__name__}")
    except Exception as e:
        tb = traceback.format_exc()
        print(f"[DEBUG] EXCEPTION during module load: {e}\n{tb}")
        return {}

    dispatch = {}
    for name, obj in inspect.getmembers(module):
        if inspect.isfunction(obj) and not name.startswith("_"):
            dispatch[name] = _safe_wrap(obj)
    # a step named on its decorator is registered under that name; the function name stays as a hidden alias
    for name, func in list(dispatch.items()):
        step_name = getattr(func, "_step_name", name)
        if step_name != name:
            dispatch[step_name] = func
            alias = _safe_wrap(func)
            alias._alias_of = step_name
            dispatch[name] = alias
            ACTION_ALIASES[name] = step_name

    print(f"[DEBUG] Functions found in {os.path.basename(helper_file)}: {list(dispatch.keys())}")

    schemas = {}
    for key, func in dispatch.items():
        schemas[key] = _build_arg_schema(func)

    PROJECT_STEP_DISPATCH[project_path] = dispatch
    PROJECT_STEP_SCHEMAS[project_path] = schemas
    return dispatch


def get_step_dispatch(project_path):
    return PROJECT_STEP_DISPATCH.get(project_path, {})


def get_step_schema(project_path):
    return PROJECT_STEP_SCHEMAS.get(project_path, {})

def is_alias(func):
    """True for the old-name entry of a renamed step; catalogs and pickers skip it."""
    return bool(getattr(func, "_alias_of", None))


def canonical(action):
    """The current action name for action, which may be a renamed step's old function name."""
    global _aliases_tried
    if not ACTION_ALIASES and not _aliases_tried:
        _aliases_tried = True
        try:
            import testsrcpaths
            load_step_dispatch(testsrcpaths.PYHELPERS)
        except Exception:
            pass
    return ACTION_ALIASES.get(action, action)


def same_action(action, name):
    """True when action and name are the same step, under either its old or its current name."""
    return canonical(action) == canonical(name)
