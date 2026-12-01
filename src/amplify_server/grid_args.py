"""Extra pytest arguments for Grid runs: defined by an admin (Admin Panel → Grid), chosen per run in the Grid tab.

A definition says how one pytest option is formed and where its value comes from:

    {"flag": "-m", "label": "Markers", "kind": "choice", "style": "separate",
     "values": ["smoke", "regression"], "default": "smoke", "required": false}
    {"flag": "--lf", "label": "Only last failures", "kind": "switch", "default": false}
    {"flag": "--env", "label": "SIT environment", "kind": "toggle", "style": "separate",
     "value": "SIT", "default": true}

  kind   choice      — one of `values` (a dropdown in the Grid tab); "" = not passed, unless `required`
         switch      — the bare flag, on or off (a checkbox)
         toggle      — the flag and its configured value, on or off (a checkbox). The value may be written in the
                       flag itself — "--tracing on" (separate) or "--tracing=on" (joined) — and then the
                       definition's own `style` and `value` are ignored.
  visible            — false keeps the saved default fixed and hides the argument from New run
  report_environment — true includes the selected value in the run's reporting environment
  style  separate → `--env qa3`   joined → `--env=qa3`   (switches are always just the flag)

A run sends the coordinator [{"flag", "style", "value"}]; the runner puts the words before the "--" that precedes the
test ids. The rules below are the same in coordinator/pytest_args.py and runner/pytest_args.py: keep them identical.
Stored under "grid_pytest_args" in server_config.json; with nothing saved, runs pass no extra arguments. The options
must exist in the test repo, or pytest stops at start-up. Unless options are marked for reporting, the coordinator
copies recognized environment flags into new-run reporting metadata without validating them.
"""
from __future__ import annotations

import re

from amplify_server.server_secrets import _load_server_file, save_server_config

MAX_ARGS = 100
MAX_VALUE = 200
MAX_VALUES = 50
STYLES = ("separate", "joined", "switch")
KINDS = ("choice", "switch", "toggle")
FLAG = re.compile(r"^(-[A-Za-z]|--[A-Za-z][A-Za-z0-9_-]{0,63})$")
RESERVED = frozenset()
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_INLINE = re.compile(r"^(\S+?)(=|\s+)(.*)$", re.S)   # "--opt value" / "--opt=value": a toggle's value written in its flag
_KEY = "grid_pytest_args"

# Informational catalog of flags the Grid runner adds automatically (see src/runner/runner_client.py).
# Displayed in the Admin Panel under the Reserved section; never auto-saved into grid_pytest_args.
RUNNER_RESERVED_DEFAULTS = [
    {
        "flag": "-v",
        "aliases": ["-v", "-q"],
        "default_passed": "-v",
        "description": "Verbose pytest output",
        "override": {"label": "Verbosity", "flag": "-v", "kind": "switch", "style": "switch",
                     "default": False, "visible": True},
    },
    {
        "flag": "-n / --numprocesses",
        "aliases": ["-n", "--numprocesses"],
        "default_passed": "-n=<min(chunk_tests, 3)>",
        "description": "Parallel execution via pytest-xdist (overriding replaces runner default)",
        "override": {"label": "pytest xdist processes", "flag": "--numprocesses", "kind": "choice",
                     "style": "separate", "values": ["1", "2", "3", "auto"], "default": "",
                     "required": False, "visible": True},
    },
    {
        "flag": "-p",
        "aliases": ["-p"],
        "default_passed": "-p gridtest.results_plugin -p gridtest.allure_labels",
        "description": "Records per-test results and browser labels",
        "override": {"label": "pytest plugin", "flag": "-p", "kind": "choice", "style": "separate",
                     "values": ["no:xdist", "no:cacheprovider"], "default": "",
                     "required": False, "visible": True},
    },
    {
        "flag": "-o",
        "aliases": ["-o"],
        "default_passed": "-o cache_dir=<tmp>/cache",
        "description": "Keeps .pytest_cache out of read-only directories",
        "override": {"label": "pytest override", "flag": "-o", "kind": "choice", "style": "separate",
                     "values": ["xfail_strict=True", "cache_dir=/tmp/.pytest_cache"], "default": "",
                     "required": False, "visible": True},
    },
    {
        "flag": "--alluredir",
        "aliases": ["--alluredir"],
        "default_passed": "--alluredir=<tmp>/grid-allure-...",
        "description": "Collects Allure results for Dashboard reports (overriding disables auto-upload)",
        "override": {"label": "Allure results directory", "flag": "--alluredir", "kind": "choice",
                     "style": "joined", "values": ["allure/results"], "default": "",
                     "required": False, "visible": True},
    },
    {
        "flag": "--headed",
        "aliases": ["--headed"],
        "default_passed": "--headed (when GRID_LIVE_VIEW=1)",
        "description": "Added automatically whenever live view is active on the pod",
        "override": {"label": "Headed browser", "flag": "--headed", "kind": "switch", "style": "switch",
                     "default": False, "visible": True},
    },
    {
        "flag": "--output",
        "aliases": ["--output"],
        "default_passed": "--output=<tmp>/grid-playwright-...",
        "description": "Collects Playwright traces and videos for Dashboard (overriding disables auto-upload)",
        "override": {"label": "Playwright output directory", "flag": "--output", "kind": "choice",
                     "style": "joined", "values": ["test-results"], "default": "",
                     "required": False, "visible": True},
    },
]


def check(flag, style, value) -> str | None:
    """None when (flag, style, value) is an acceptable argument, else why not."""
    if not isinstance(flag, str) or not FLAG.match(flag):
        return f"{flag!r} is not a pytest option name (like -m or --env)"
    if style not in STYLES:
        return f"style must be one of {', '.join(STYLES)}"
    if style == "switch":
        return None if value is None else f"{flag} is a switch and takes no value"
    if style == "joined" and not flag.startswith("--"):
        return f"{flag} is a short option: use the separate style ({flag} value)"
    if not isinstance(value, str) or not value or len(value) > MAX_VALUE or _CONTROL.search(value):
        return f"the value of {flag} must be 1-{MAX_VALUE} printable characters"
    if style == "separate" and value.startswith("-"):
        return f"the value of {flag} cannot start with '-' in the separate style (pytest would read it as an option)"
    return None


def words(args: list[dict]) -> list[str]:
    """The command-line words the runner will build from checked arguments (shown as a preview)."""
    out: list[str] = []
    for a in args:
        flag, style, value = a["flag"], a["style"], a.get("value")
        out += [flag] if style == "switch" else ([f"{flag}={value}"] if style == "joined" else [flag, value])
    return out





# ── definitions (admin) ───────────────────────────────────────────────────────

def _text(value, name: str, limit: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value.strip()) > limit or _CONTROL.search(value):
        raise ValueError(f"{name} must be text of at most {limit} characters")
    return value.strip()


def normalize(item) -> dict:
    """One definition, checked and in canonical form. Raises ValueError with a message fit for the admin."""
    if not isinstance(item, dict):
        raise ValueError("Each argument must be an object")
    kind = item.get("kind") or "choice"
    flag = _text(item.get("flag"), "The option", 66 + 1 + MAX_VALUE if kind == "toggle" else 66)
    inline_value = None
    if kind == "toggle":
        inline = _INLINE.match(flag)
        if inline:                    # "--tracing on" / "--tracing=on": option, format and value all come from this text
            flag, inline_value = inline.group(1), inline.group(3).strip()
            item = {**item, "style": "joined" if inline.group(2) == "=" else "separate"}
            if not inline_value:
                raise ValueError(f"{flag}: write the value after the option, for example {flag} on")
    elif _INLINE.match(flag):                                  # a space or "=" is never part of an option name
        raise ValueError(f"{flag!r} is not a pytest option name (like -m or --env): to pass the option with a value, "
                         "choose On/off with value, or Pick from values and list the values")
    if kind == "environment":                  # migrate old values to an ordinary pytest choice
        kind = "choice"
        if not item.get("values"):
            from amplify_server.server_secrets import load_grid_environments
            old = load_grid_environments()
            item = {**item, "values": old["environments"], "default": old["default_environment"]}
    if kind not in KINDS:
        raise ValueError(f"{flag or 'An argument'}: kind must be one of {', '.join(KINDS)}")
    style = "switch" if kind == "switch" else (item.get("style") or "separate")
    if style not in ("separate", "joined") and kind != "switch":
        raise ValueError(f"{flag}: style must be separate or joined")
    problem = check(flag, style, None if style == "switch" else "x")
    if problem:
        raise ValueError(problem)
    label = _text(item.get("label"), f"{flag}: the label", 60) or flag
    out = {"flag": flag, "label": label, "kind": kind, "style": style}
    visible = item.get("visible", True)
    if not isinstance(visible, bool):
        raise ValueError(f"{flag}: show in New run is true or false")
    if not visible:
        out["visible"] = False
    report_environment = item.get("report_environment", False)
    if not isinstance(report_environment, bool):
        raise ValueError(f"{flag}: use in reporting environment is true or false")
    if report_environment:
        out["report_environment"] = True
    if kind == "toggle":
        value = inline_value if inline_value is not None else _text(item.get("value"), f"{flag}: the value", MAX_VALUE)
        if not value:
            raise ValueError(f"{flag}: write the value after the option, for example {flag} on")
        problem = check(flag, style, value)
        if problem:
            raise ValueError(problem)
        out["value"] = value
    if kind in ("switch", "toggle"):
        default = item.get("default", False)
        if not isinstance(default, bool):
            raise ValueError(f"{flag}: a checkbox's default is on (true) or off (false)")
        out["default"] = default
    elif kind == "choice":
        values = item.get("values")
        if not isinstance(values, list) or not values or len(values) > MAX_VALUES:
            raise ValueError(f"{flag}: give 1 to {MAX_VALUES} values to choose from")
        clean = []
        for v in values:
            v = v.strip() if isinstance(v, str) else v
            problem = check(flag, style, v)
            if problem:
                raise ValueError(problem)
            if v not in clean:
                clean.append(v)
        required = item.get("required", False)
        if not isinstance(required, bool):
            raise ValueError(f"{flag}: required is true or false")
        default = _text(item.get("default"), f"{flag}: the default", MAX_VALUE)
        if default and default not in clean:
            raise ValueError(f"{flag}: the default must be one of its values")
        out.update(values=clean, required=required, default=default or (clean[0] if required else ""))
    return out


def validate_definitions(items) -> list[dict]:
    if not isinstance(items, list):
        raise ValueError("arguments must be a list")
    if len(items) > MAX_ARGS:
        raise ValueError(f"At most {MAX_ARGS} arguments")
    out = [normalize(i) for i in items]
    flags = [d["flag"] for d in out]
    duplicate = next((f for f in flags if flags.count(f) > 1), None)
    if duplicate:
        raise ValueError(f"{duplicate} is defined twice")
    return out


def _saved_definitions() -> list[dict] | None:
    """Validated saved list, or None when grid_pytest_args has never been saved (or is corrupt)."""
    saved = _load_server_file().get(_KEY)
    if not isinstance(saved, dict) or not isinstance(saved.get("arguments"), list):
        return None
    try:
        return validate_definitions(saved["arguments"])
    except ValueError:
        return None                                  # a hand-edited file that breaks the rules passes nothing


def load_definitions() -> list[dict]:
    """What the admin saved; [] (no extra arguments) when nothing was saved."""
    saved = _saved_definitions()
    return [] if saved is None else saved


def admin_definitions(items=None) -> list[dict]:
    """Definitions for the Admin table: only what the admin saved (empty until configured)."""
    if items is not None:
        return validate_definitions(items)
    return load_definitions()


def save_definitions(items) -> list[dict]:
    clean = validate_definitions(items)
    data = _load_server_file()
    data[_KEY] = {"arguments": clean}
    save_server_config(data)
    return clean


def save_admin_definitions(items) -> list[dict]:
    """Save the Admin table exactly as submitted so removed rows stay removed."""
    return save_definitions(items)


# ── a run's choice (Grid tab) ─────────────────────────────────────────────────

def resolve(definitions: list[dict], selection) -> list[dict]:
    """The run's arguments [{"flag", "style", "value"}] for what the user picked. Raises ValueError."""
    if selection is None:
        selection = {}
    if not isinstance(selection, dict):
        raise ValueError("pytest_args must be an object of option → value")
    known = {d["flag"]: d for d in definitions}
    unknown = [f for f in selection if f not in known]
    if unknown:
        raise ValueError(f"{unknown[0]!r} is not one of the pytest arguments an admin configured")
    out = []
    for d in definitions:
        flag, kind, style = d["flag"], d["kind"], d["style"]
        visible = d.get("visible", True)
        if kind in ("switch", "toggle"):
            on = selection.get(flag, d.get("default", False)) if visible else d.get("default", False)
            if not isinstance(on, bool):
                raise ValueError(f"{d['label']} is on (true) or off (false)")
            if on:
                value = None if kind == "switch" else d["value"]
                problem = check(flag, style, value)
                if problem:
                    raise ValueError(problem)
                out.append({"flag": flag, "style": style, "value": value})
            continue
        else:
            value = selection.get(flag, d.get("default", "")) if visible else d.get("default", "")
            if value is None or value == "":
                if d.get("required"):
                    raise ValueError(f"Choose a value for {d['label']}")
                continue
            if value not in d.get("values", []):
                raise ValueError(f"{value!r} is not one of the values configured for {d['label']}")
        problem = check(flag, style, value)
        if problem:
            raise ValueError(problem)
        out.append({"flag": flag, "style": style, "value": value})
    return out


def reporting_environment(definitions: list[dict], args: list[dict]) -> str | None:
    """Build reporting metadata from marked arguments; None keeps the coordinator's legacy behavior.

    Only the selected values, never the option names, joined with "-" (no spaces):
    `--env int` and `--color green` give "int-green". A switch has no value, so an enabled one contributes its label.
    """
    marked = {d["flag"]: d for d in definitions if d.get("report_environment")}
    if not marked:
        return None
    environment = "-".join(
        (marked[arg["flag"]].get("label") or arg["flag"]) if arg["style"] == "switch" else arg["value"]
        for arg in args if arg["flag"] in marked
    )
    if len(environment) > MAX_VALUE:
        raise ValueError(f"The combined reporting environment must be at most {MAX_VALUE} characters")
    return environment
