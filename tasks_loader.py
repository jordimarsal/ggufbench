import importlib.util

from . import config

_DIM_DIR = {"speed": "speed", "tools": "tools", "code": "code", "agent": "agent"}


def _load_module(path):
    spec = importlib.util.spec_from_file_location(path.stem, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _check_extra_files(task_id, extra):
    """Validates EXTRA_FILES (discriminative_tasks R2): plain names in the sandbox.

    No slashes or '..' and no reserved names (solution/test):
    an extra file can never beat the runner's files.
    """
    for name in extra:
        low = str(name).lower()
        if (not name or "/" in str(name) or "\\" in str(name)
                or str(name) in (".", "..")
                or low.startswith(("solution", "test"))):
            raise ValueError(
                f"{task_id}: EXTRA_FILES invalid (plain name required, "
                f"no solution/test): {name!r}")


def _level_of(task_id: str) -> str:
    """Level the task's ID suffix declares (hard_code_tier / discriminative_tasks):
    only code carries it — `_hard` / `_expert` end the ID, anything else is easy."""
    if task_id.endswith("_expert"):
        return "expert"
    if task_id.endswith("_hard"):
        return "hard"
    return "easy"


def _task_files(base):
    """The task constants files of a dimension: every *.py that is not a helper."""
    return sorted(p for p in base.rglob("*.py")
                  if not p.name.startswith("_") and p.name != "__init__.py")


def _lang_excluded(path, base, lang_filter) -> bool:
    """--lang: code and agent tasks live in tasks/<dim>/<lang>/, so the first path
    component is the language (tasks directly under the dimension have none)."""
    if not lang_filter:
        return False
    rel = path.relative_to(base)
    lang_part = rel.parts[0] if len(rel.parts) > 1 else None
    return bool(lang_part) and lang_part not in lang_filter


def _entry(dimension: str, mod, path, level: str) -> dict:
    """The task dict one dimension consumes (the loader reads the UPPERCASE constants)."""
    tid = getattr(mod, "ID", path.stem)
    if dimension == "tools":
        return {"id": tid, "prompt": getattr(mod, "PROMPT", ""),
                "tools": getattr(mod, "TOOLS", []), "expected": getattr(mod, "EXPECTED", None)}
    if dimension == "speed":
        return {"id": tid, "prompt": getattr(mod, "PROMPT", "")}
    if dimension == "code":
        extra = dict(getattr(mod, "EXTRA_FILES", {}) or {})
        _check_extra_files(str(tid), extra)
        return {"id": tid, "lang": getattr(mod, "LANG", "python"),
                "prompt": getattr(mod, "PROMPT", ""),
                "test_code": getattr(mod, "TEST_CODE", ""),
                "level": level, "extra_files": extra}
    return {"id": tid, "lang": getattr(mod, "LANG", "python"),
            "goal": getattr(mod, "GOAL", ""),
            "initial_files": getattr(mod, "INITIAL_FILES", {}),
            "test_file": getattr(mod, "TEST_FILE", "test_solution.py"),
            "max_turns": getattr(mod, "MAX_TURNS", 8)}


def load(dimension, lang_filter=None, level=None):
    base = config.BENCH_DIR / "tasks" / _DIM_DIR[dimension]
    out = []
    for p in _task_files(base):
        if _lang_excluded(p, base, lang_filter):
            continue
        m = _load_module(p)
        level_value = _level_of(str(getattr(m, "ID", p.stem)))
        if dimension == "code" and level and level_value != level:
            continue
        out.append(_entry(dimension, m, p, level_value))
    return out
