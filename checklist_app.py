#!/usr/bin/env python3
"""checklist-app - a lazygit-style terminal checklist with a progress bar and completion sound.

Reads JSON checklists from the ./checklists/ folder live, ticks items as they complete,
and plays the first sound file in this folder once the active checklist is done (if the
toggle is on). Left/Right switch between checklists.
"""

from __future__ import annotations

import bisect
import json
import re
import shutil
import subprocess
from pathlib import Path

from rich.cells import cell_len
from rich.console import Console, Group
from rich.markdown import Markdown
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.theme import Theme
from textual.widget import Widget
from textual.widgets import Button, Input, OptionList, Static, TextArea
from textual.widgets.option_list import Option

APP_DIR = Path(__file__).resolve().parent
CHECKLISTS_DIR = APP_DIR / "checklists"
SOUNDS_DIR = APP_DIR / "sounds"
CONFIG_FILE = APP_DIR / "config.json"
SOUND_EXTS = (".wav", ".mp3")
COMPLETION_SOUND = "sounds/contra-stage-clear.mp3"  # default chime when config.json has no completion_sound
TICK_SOUND = "sounds/checklist-item-done.mp3"  # default item-tick sound when config.json has no tick_sound
SIDEBAR_DEFAULT_WIDTH = 28
SIDEBAR_MIN_WIDTH = 16
SIDEBAR_MAX_WIDTH = 60
DETAIL_DEFAULT_HEIGHT = 8
NOTES_DEFAULT_HEIGHT = 10
PANEL_MIN_HEIGHT = 3
PANEL_MAX_HEIGHT = 40
POLL_INTERVAL = 0.5  # seconds between checklist re-reads
_MEASURE_CONSOLE = Console()  # measures wrapped line counts for cursor scrolling

_RICH_HEX6 = re.compile(r"^#[0-9a-fA-F]{6}$")


def _rich_color(*candidates: str | None, fallback: str) -> str:
    """First candidate that's a plain #rrggbb hex, else fallback.

    Theme variables can be 8-digit RGBA (#E0E0E099), 'auto 87%' or 'ansi_*' - none
    of which Rich can parse - so Python-rendered styles sanitise them here.
    """
    for candidate in candidates:
        if candidate and _RICH_HEX6.match(candidate):
            return candidate
    return fallback


# --- data helpers ---------------------------------------------------------

def read_checklist(path: Path) -> list[dict]:
    """Return [{label, done, detail}] from a checklist file (a bare array, or {name, items})."""
    try:
        data = json.loads(path.read_text())
    except Exception:
        return []
    raw = data.get("items", []) if isinstance(data, dict) else data
    items: list[dict] = []
    if isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, dict):
                item = {
                    "label": str(entry.get("label", "")),
                    "done": bool(entry.get("done", False)),
                    "detail": str(entry.get("detail", "")),
                }
                notes = entry.get("notes")
                if isinstance(notes, str) and notes:  # optional markdown; kept only when non-empty
                    item["notes"] = notes
                items.append(item)
    return items


def read_checklist_name(path: Path) -> str | None:
    """The checklist's custom 'name' field if the file is a {name, items} object, else None."""
    try:
        data = json.loads(path.read_text())
    except Exception:
        return None
    if isinstance(data, dict):
        name = data.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return None


def checklist_name(path: Path) -> str:
    """Display name: the custom name if set, otherwise the filename stem."""
    return read_checklist_name(path) or path.stem


def write_checklist(path: Path, items: list[dict], name: str | None) -> None:
    """Write items back, embedding {name, items} when a name is set, else a bare array."""
    payload: object = {"name": name, "items": items} if name else items
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def checklist_key(path: Path) -> str:
    """Unique id for a checklist: its path under checklists/, without .json (POSIX slashes).

    A loose file is just its stem ('tsm'); a file in a project folder is 'project/stem'
    ('sc/sc-android'), so two projects can hold a same-named file without their ids colliding.
    """
    try:
        return path.relative_to(CHECKLISTS_DIR).with_suffix("").as_posix()
    except ValueError:
        return path.stem


def checklist_project(path: Path) -> str | None:
    """The project a checklist belongs to: its immediate subfolder under checklists/, or None if loose."""
    try:
        parts = path.relative_to(CHECKLISTS_DIR).parts
    except ValueError:
        return None
    return parts[0] if len(parts) > 1 else None


def checklist_label(path: Path) -> str:
    """Flat display label (for the switcher): 'project/name' when in a project, else just the name."""
    project = checklist_project(path)
    return f"{project}/{checklist_name(path)}" if project else checklist_name(path)


def list_checklists() -> list[Path]:
    """All *.json checklist files under checklists/ (recursing into project subfolders), sorted by key."""
    try:
        return sorted((p for p in CHECKLISTS_DIR.rglob("*.json") if p.is_file()), key=checklist_key)
    except Exception:
        return []


def checklists_by_key() -> dict[str, Path]:
    """Map each checklist's unique key -> its path (the canonical id used throughout the app)."""
    return {checklist_key(p): p for p in list_checklists()}


def file_sigs(by_name: dict[str, Path]) -> list[tuple[str, int]]:
    """(name, mtime_ns) per checklist file; feeds the poll's change signature."""
    out: list[tuple[str, int]] = []
    for name, path in by_name.items():
        try:
            out.append((name, path.stat().st_mtime_ns))
        except OSError:
            out.append((name, -1))
    return out


def load_config() -> dict:
    try:
        return json.loads(CONFIG_FILE.read_text())
    except Exception:
        return {}


def save_config(cfg: dict) -> None:
    try:
        CONFIG_FILE.write_text(json.dumps(cfg, indent=2))
    except Exception:
        pass


# --- sound ----------------------------------------------------------------

def list_sounds() -> list[Path]:
    """Sorted .wav/.mp3 files in the sounds folder."""
    try:
        return sorted(p for p in SOUNDS_DIR.iterdir() if p.is_file() and p.suffix.lower() in SOUND_EXTS)
    except Exception:
        return []


def find_sound_file() -> Path | None:
    """The completion_sound from config (abs, ~, or app-relative), else the default, else first sound in sounds/."""
    configured = load_config().get("completion_sound") or COMPLETION_SOUND
    path = Path(configured).expanduser()
    if not path.is_absolute():
        path = APP_DIR / path  # relative paths resolve against the app folder
    if path.is_file():
        return path
    sounds = list_sounds()
    return sounds[0] if sounds else None


def find_tick_sound() -> Path | None:
    """The tick_sound from config (abs, ~, or app-relative), else the default; None if neither exists."""
    configured = load_config().get("tick_sound") or TICK_SOUND
    path = Path(configured).expanduser()
    if not path.is_absolute():
        path = APP_DIR / path  # relative paths resolve against the app folder
    return path if path.is_file() else None


def play_sound(path: Path) -> "subprocess.Popen | None":
    """Play via whatever player is installed; return the process (or None on failure)."""
    candidates = {
        ".wav": ["paplay", "aplay", "ffplay", "play"],
        ".mp3": ["ffplay", "mpg123", "play", "paplay"],
    }.get(path.suffix.lower(), ["ffplay", "play"])
    player = next((p for p in candidates if shutil.which(p)), None)
    if player is None:
        return None
    if player == "ffplay":
        cmd = ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", str(path)]
    else:
        cmd = [player, str(path)]
    try:
        return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        return None


# --- widgets --------------------------------------------------------------

class Confirm(ModalScreen[bool]):
    """Generic yes/no confirmation dialog (message may be multi-line)."""

    DEFAULT_CSS = """
    Confirm { align: center middle; background: $background 15%; }
    #confirm_dialog {
        width: auto;
        max-width: 60;
        height: auto;
        padding: 1 2;
        border: round $border-blurred;
        background: $surface;
    }
    #confirm_msg { height: auto; margin-bottom: 1; }
    #confirm_buttons { height: auto; align: center middle; }
    #confirm_buttons Button { height: 1; border: none; margin: 0; }
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("left,up,h,k", "focus_previous", "Previous", show=False),
        Binding("right,down,l,j", "focus_next", "Next", show=False),
    ]

    def __init__(self, message: str) -> None:
        super().__init__()
        self._message = message

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm_dialog"):
            yield Static(self._message, id="confirm_msg")
            with Vertical(id="confirm_buttons"):
                yield Button("Yes", id="confirm_yes")
                yield Button("No", id="confirm_no")

    def on_mount(self) -> None:
        self.query_one("#confirm_no").focus()  # default to No for safety

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "confirm_yes")

    def action_cancel(self) -> None:
        self.dismiss(False)

    def action_focus_previous(self) -> None:
        self.focus_previous()

    def action_focus_next(self) -> None:
        self.focus_next()


class EditItem(ModalScreen[dict | None]):
    """Edit an item's title + description; Escape prompts to save (yes/no)."""

    DEFAULT_CSS = """
    EditItem { align: center middle; background: $background 15%; }
    #edit_dialog {
        width: 70;
        max-width: 95%;
        height: auto;
        max-height: 90%;
        padding: 1 2;
        border: round $border-blurred;
        background: $surface;
    }
    #edit_title_label, #edit_detail_label { height: 1; text-style: bold; color: $text-muted; }
    #edit_detail_label { margin-top: 1; }
    #edit_detail { height: 12; }
    #edit_hint { height: 1; margin-top: 1; color: $text-muted; }
    """

    BINDINGS = [Binding("escape", "finish", "Finish", show=False)]

    def __init__(self, label: str, detail: str) -> None:
        super().__init__()
        self._label = label
        self._detail = detail

    def compose(self) -> ComposeResult:
        with Vertical(id="edit_dialog"):
            yield Static("Title", id="edit_title_label")
            yield Input(value=self._label, id="edit_title")
            yield Static("Description", id="edit_detail_label")
            yield TextArea(self._detail, id="edit_detail")
            yield Static("Tab: next field   ·   Esc: finish", id="edit_hint")

    def on_mount(self) -> None:
        self.query_one("#edit_title", Input).focus()

    def action_finish(self) -> None:
        def after(save: bool | None) -> None:
            if save:
                title = self.query_one("#edit_title", Input).value
                detail = self.query_one("#edit_detail", TextArea).text
                self.dismiss({"label": title, "detail": detail})
            else:
                self.dismiss(None)

        self.app.push_screen(Confirm("Save changes?"), after)


class SwitcherList(OptionList):
    """OptionList with j/k added alongside the default arrow-key navigation."""

    BINDINGS = [
        Binding("j", "cursor_down", show=False),
        Binding("k", "cursor_up", show=False),
    ]


class HelpScreen(ModalScreen[None]):
    """'?': the leader-key cheat sheet. Esc or ? closes it."""

    DEFAULT_CSS = """
    HelpScreen { align: center middle; background: $background 15%; }
    #help_dialog {
        width: auto;
        max-width: 60;
        height: auto;
        padding: 1 2;
        border: round $border-blurred;
        background: $surface;
    }
    #help_text { width: auto; height: auto; }
    """

    BINDINGS = [Binding("escape,question_mark", "close", "Close", show=False)]

    TEXT = (
        "[b]Leader: Ctrl+G[/b], then:\n\n"
        "  [b]w[/b]  checklist switcher\n"
        "  [b]o[/b]  actions\n"
        "  [b]c[/b]  config\n"
        "  [b]d[/b]  detail\n"
        "  [b]n[/b]  notes\n"
        "  [b]f[/b]  fullscreen\n\n"
        "esc / ?: close"
    )

    def compose(self) -> ComposeResult:
        with Vertical(id="help_dialog"):
            yield Static(self.TEXT, id="help_text")

    def action_close(self) -> None:
        self.dismiss(None)


class ChecklistSwitcher(ModalScreen[str | None]):
    """Leader 'w': pick a checklist (j/k move, Enter switches, d/x deletes)."""

    DEFAULT_CSS = """
    ChecklistSwitcher { align: center middle; background: $background 15%; }
    #switcher_dialog {
        width: 54;
        max-width: 90%;
        height: auto;
        max-height: 90%;
        padding: 1 2;
        border: round $border-blurred;
        background: $surface;
    }
    #switcher_title { height: 1; margin-bottom: 1; text-style: bold; }
    #switcher_list { height: auto; max-height: 15; }
    #switcher_hint { height: 1; margin-top: 1; color: $text-muted; }
    """

    BINDINGS = [
        Binding("d,x", "delete", "Delete", show=False),
        Binding("escape", "cancel", "Cancel", show=False),
    ]

    def __init__(self, entries: list[tuple[str, str]], active: str | None) -> None:
        super().__init__()
        self._entries = entries  # (stem, display name)
        self._active = active

    def compose(self) -> ComposeResult:
        with Vertical(id="switcher_dialog"):
            yield Static("Checklists", id="switcher_title")
            yield SwitcherList(*[Option(name, id=stem) for stem, name in self._entries], id="switcher_list")
            yield Static("j/k move  ·  enter switch  ·  d/x delete  ·  esc cancel", id="switcher_hint")

    def on_mount(self) -> None:
        ol = self.query_one(OptionList)
        ol.focus()
        stems = [stem for stem, _ in self._entries]
        if self._active in stems:
            ol.highlighted = stems.index(self._active)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)

    def action_delete(self) -> None:
        ol = self.query_one(OptionList)
        if ol.highlighted is None:
            return
        name = ol.get_option_at_index(ol.highlighted).id
        if name is None:
            return

        def after(confirmed: bool | None) -> None:
            if confirmed:
                self.app._delete_checklist_file(name)
                self._reload()

        self.app.push_screen(Confirm(f'Delete "{name}.json"\nAre you sure?'), after)

    def _reload(self) -> None:
        ol = self.query_one(OptionList)
        by_key = checklists_by_key()
        entries = [(key, checklist_label(by_key[key])) for key in self.app._ordered_checklist_keys(by_key)]
        ol.clear_options()
        for key, name in entries:
            ol.add_option(Option(name, id=key))
        if not entries:
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class ActionsMenu(ModalScreen[str | None]):
    """Leader 'o': a keyboard-navigable list of actions."""

    DEFAULT_CSS = """
    ActionsMenu { align: center middle; background: $background 15%; }
    #actions_dialog {
        width: 44;
        max-width: 90%;
        height: auto;
        max-height: 90%;
        padding: 1 2;
        border: round $border-blurred;
        background: $surface;
    }
    #actions_title { height: 1; margin-bottom: 1; text-style: bold; }
    #actions_list { height: auto; max-height: 15; }
    #actions_hint { height: 1; margin-top: 1; color: $text-muted; }
    """

    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False)]

    def __init__(self, title: str, options: list[tuple[str, str]]) -> None:
        super().__init__()
        self._title = title
        self._options = options

    def compose(self) -> ComposeResult:
        with Vertical(id="actions_dialog"):
            yield Static(self._title, id="actions_title")
            yield SwitcherList(*[Option(label, id=oid) for oid, label in self._options], id="actions_list")
            yield Static("j/k move  ·  enter run  ·  esc cancel", id="actions_hint")

    def on_mount(self) -> None:
        self.query_one(OptionList).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)

    def action_cancel(self) -> None:
        self.dismiss(None)


class RenameChecklist(ModalScreen[str | None]):
    """Rename the active checklist (renames its .json file)."""

    DEFAULT_CSS = """
    RenameChecklist { align: center middle; background: $background 15%; }
    #rename_dialog {
        width: 54;
        max-width: 90%;
        height: auto;
        padding: 1 2;
        border: round $border-blurred;
        background: $surface;
    }
    #rename_label { height: 1; text-style: bold; color: $text-muted; }
    #rename_hint { height: 1; margin-top: 1; color: $text-muted; }
    """

    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False)]

    def __init__(self, name: str) -> None:
        super().__init__()
        self._name = name

    def compose(self) -> ComposeResult:
        with Vertical(id="rename_dialog"):
            yield Static("Rename checklist", id="rename_label")
            yield Input(value=self._name, id="rename_input")
            yield Static("enter: save   ·   esc: cancel", id="rename_hint")

    def on_mount(self) -> None:
        self.query_one(Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value)

    def action_cancel(self) -> None:
        self.dismiss(None)


class SoundPicker(ModalScreen[str | None]):
    """Pick a sound from the sounds/ folder; returns the chosen app-relative path."""

    DEFAULT_CSS = """
    SoundPicker { align: center middle; background: $background 15%; }
    #sound_dialog {
        width: 54;
        max-width: 90%;
        height: auto;
        max-height: 90%;
        padding: 1 2;
        border: round $border-blurred;
        background: $surface;
    }
    #sound_title { height: 1; margin-bottom: 1; text-style: bold; }
    #sound_list { height: auto; max-height: 15; }
    #sound_hint { height: 1; margin-top: 1; color: $text-muted; }
    """

    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False)]

    def __init__(self, title: str, current: str) -> None:
        super().__init__()
        self._title = title
        self._current = current

    def compose(self) -> ComposeResult:
        sounds = list_sounds()
        with Vertical(id="sound_dialog"):
            yield Static(self._title, id="sound_title")
            if sounds:
                yield SwitcherList(*[Option(p.name, id=p.name) for p in sounds], id="sound_list")
            else:
                yield Static("No sounds in the sounds/ folder", id="sound_list")
            yield Static("j/k move  ·  enter select  ·  esc cancel", id="sound_hint")

    def on_mount(self) -> None:
        try:
            ol = self.query_one(OptionList)
        except Exception:
            return  # empty folder: no list to focus
        ol.focus()
        current = Path(self._current).name
        names = [p.name for p in list_sounds()]
        if current in names:
            ol.highlighted = names.index(current)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        name = event.option.id
        self.dismiss(f"sounds/{name}" if name else None)  # app-relative keeps it portable

    def action_cancel(self) -> None:
        self.dismiss(None)


class ThemePicker(ModalScreen[str | None]):
    """Pick a theme with live preview; returns the chosen theme name, or None on cancel."""

    DEFAULT_CSS = """
    ThemePicker { align: center middle; background: $background 15%; }
    #theme_dialog {
        width: 54;
        max-width: 90%;
        height: auto;
        max-height: 90%;
        padding: 1 2;
        border: round $border-blurred;
        background: $surface;
    }
    #theme_title { height: 1; margin-bottom: 1; text-style: bold; }
    #theme_list { height: auto; max-height: 15; }
    #theme_hint { height: 1; margin-top: 1; color: $text-muted; }
    """

    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False)]

    def __init__(self, themes: list[str], current: str) -> None:
        super().__init__()
        self._themes = themes
        self._current = current  # theme to revert to on cancel

    def compose(self) -> ComposeResult:
        with Vertical(id="theme_dialog"):
            yield Static("Theme", id="theme_title")
            yield SwitcherList(*[Option(name, id=name) for name in self._themes], id="theme_list")
            yield Static("j/k preview  ·  enter apply  ·  esc cancel", id="theme_hint")

    def on_mount(self) -> None:
        ol = self.query_one(OptionList)
        ol.focus()
        if self._current in self._themes:
            ol.highlighted = self._themes.index(self._current)  # pre-highlight (fires a preview of current)

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option.id:  # live preview as the cursor moves
            self.app.theme = event.option.id
            self.app._restyle()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)  # commit the previewed theme

    def action_cancel(self) -> None:
        self.app.theme = self._current  # revert the live preview
        self.app._restyle()
        self.dismiss(None)


class ConfigMenu(ModalScreen[None]):
    """Leader 'c': app settings. Enter on a setting opens its editor."""

    DEFAULT_CSS = """
    ConfigMenu { align: center middle; background: $background 15%; }
    #config_dialog {
        width: 60;
        max-width: 90%;
        height: auto;
        max-height: 90%;
        padding: 1 2;
        border: round $border-blurred;
        background: $surface;
    }
    #config_title { height: 1; margin-bottom: 1; text-style: bold; }
    #config_list { height: auto; max-height: 15; }
    #config_hint { height: 1; margin-top: 1; color: $text-muted; }
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
        Binding("left,h", "step(-1)", show=False),
        Binding("right,l", "step(1)", show=False),
    ]

    # (setting id = config key, label, kind, default). kind: sound->picker, toggle->On/Off,
    # number->←/→ step, theme->picker.
    SETTINGS = [
        ("theme", "Theme", "theme", "checklist-default"),
        ("completion_sound", "Completion Sound", "sound", COMPLETION_SOUND),
        ("play_completion_sound", "Completion Sound Enabled", "toggle", True),
        ("tick_sound", "Tick Sound", "sound", TICK_SOUND),
        ("tick_sound_enabled", "Tick Sound Enabled", "toggle", True),
        ("sidebar_width", "Sidebar Width", "number", SIDEBAR_DEFAULT_WIDTH),
        ("detail_height", "Detail Height", "number", DETAIL_DEFAULT_HEIGHT),
        ("notes_height", "Notes Height", "number", NOTES_DEFAULT_HEIGHT),
    ]

    def compose(self) -> ComposeResult:
        with Vertical(id="config_dialog"):
            yield Static("Config", id="config_title")
            yield SwitcherList(*self._options(), id="config_list")
            yield Static("j/k move  ·  h/l adjust  ·  enter edit  ·  esc cancel", id="config_hint")

    def on_mount(self) -> None:
        self.query_one(OptionList).focus()

    def _options(self) -> list[Option]:
        cfg = load_config()
        width = max(len(label) for _, label, _, _ in self.SETTINGS)  # align the · column
        opts: list[Option] = []
        for key, label, kind, default in self.SETTINGS:
            if kind == "sound":
                value = Path(cfg.get(key) or default).name
            elif kind == "toggle":
                value = "On" if bool(cfg.get(key, default)) else "Off"
            elif kind == "theme":
                value = str(cfg.get(key, default))
            else:  # number
                value = str(cfg.get(key, default))
            opts.append(Option(f"{label.ljust(width)}   ·   {value}", id=key))
        return opts

    def action_step(self, delta: int) -> None:
        ol = self.query_one(OptionList)
        if ol.highlighted is None:
            return
        setting = next((s for s in self.SETTINGS if s[0] == ol.get_option_at_index(ol.highlighted).id), None)
        if setting is None or setting[2] != "number":
            return
        self.app._step_number(setting[0], delta)
        self._refresh_rows()

    def _refresh_rows(self) -> None:
        ol = self.query_one(OptionList)
        idx = ol.highlighted
        ol.clear_options()
        for opt in self._options():
            ol.add_option(opt)
        if idx is not None:
            ol.highlighted = min(idx, len(self.SETTINGS) - 1)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        setting = next((s for s in self.SETTINGS if s[0] == event.option.id), None)
        if setting is None:
            return
        key, label, kind, default = setting
        if kind == "sound":
            current = load_config().get(key) or default

            def after(choice: str | None) -> None:
                if choice:
                    self.app._set_sound(key, choice)
                    self._refresh_rows()

            self.app.push_screen(SoundPicker(label, current), after)
        elif kind == "toggle":
            self.app._toggle_flag(key)
            self._refresh_rows()
        elif kind == "theme":
            # close Config and let the app open the picker OVER THE APP, so the app shows behind it
            self.dismiss("open_theme")

    def action_cancel(self) -> None:
        self.dismiss(None)


class Sidebar(OptionList):
    """Docked checklist list; up/down (or j/k) switch the active checklist live."""

    BINDINGS = [
        Binding("j,down", "move(1)", show=False),
        Binding("k,up", "move(-1)", show=False),
    ]

    def action_move(self, delta: int) -> None:
        (self.action_cursor_down if delta > 0 else self.action_cursor_up)()
        if self.highlighted is not None:
            opt = self.get_option_at_index(self.highlighted)
            if opt.id and not opt.id.endswith("/"):  # project headers (id ends '/') don't switch
                self.app._sidebar_select(opt.id)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        oid = event.option.id
        if not oid:  # enter / click
            return
        if oid.endswith("/"):  # project header: toggle collapse/expand
            self.app._toggle_project(oid[:-1])
        else:
            self.app._sidebar_select(oid)


class Divider(Static):
    """Draggable gutter; axis 'x' (vertical ┃, resize a width) or 'y' (horizontal ━, resize a height)."""

    def __init__(self, axis: str, key: str, **kwargs) -> None:
        super().__init__(**kwargs)
        self._axis = axis
        self._key = key
        self._dragging = False
        self._last = 0

    def _bar_color(self) -> str:
        """Muted divider colour from the active theme (safe fallback #666666)."""
        tv = getattr(self.app, "theme_variables", {}) or {}
        theme = self.app.get_theme(self.app.theme)
        secondary = theme.secondary if theme else None
        return _rich_color(tv.get("divider-color"), tv.get("foreground-muted"), secondary, fallback="#666666")

    def render(self) -> Text:
        color = self._bar_color()
        if self._axis == "x":
            return Text("\n".join("┃" for _ in range(self.size.height or 1)), style=color)
        return Text("━" * (self.size.width or 1), style=color)

    def on_resize(self, event: events.Resize) -> None:
        self.refresh()  # re-render the bar for the new size

    def on_mouse_down(self, event: events.MouseDown) -> None:
        self._dragging = True
        self._last = event.screen_x if self._axis == "x" else event.screen_y
        self.capture_mouse()

    def on_mouse_move(self, event: events.MouseMove) -> None:
        if not self._dragging:
            return
        pos = event.screen_x if self._axis == "x" else event.screen_y
        delta = pos - self._last
        self._last = pos
        # x: drag right grows the sidebar (panel is to the left). y: drag down shrinks the panel below.
        self.app._nudge_size(self._key, delta if self._axis == "x" else -delta)

    def on_mouse_up(self, event: events.MouseUp) -> None:
        if self._dragging:
            self._dragging = False
            self.release_mouse()
            self.app._persist_size(self._key)


class AuxPanel(VerticalScroll):
    """Focusable, scrollable markdown panel - shows the detail or notes of the highlighted item."""

    BINDINGS = [
        Binding("j,down", "scroll_down", show=False),
        Binding("k,up", "scroll_up", show=False),
    ]

    def compose(self) -> ComposeResult:
        yield Static("")

    def show(self, markdown: str, empty: str) -> None:
        try:
            content = self.query_one(Static)
        except Exception:
            return
        content.update(Markdown(markdown) if markdown.strip() else Text(empty, style="dim"))


class HeaderPanel(Container):
    """Top panel: progress. Focusable as one unit."""

    can_focus = True


class ChecklistContent(Static):
    """The checklist text; clicking the checkbox toggles that item (clicking the label just selects it)."""

    def on_click(self, event: events.Click) -> None:
        parent = self.parent
        if hasattr(parent, "on_content_click"):
            parent.on_content_click(event.x, event.y)


class BodyPanel(VerticalScroll):
    """Checklist / detail panel.

    List mode: j/k + arrows move the cursor, PgUp/PgDn move half a page,
    Enter opens the selected item's detail. The cursor is only highlighted
    while this panel has focus.
    Detail mode: j/k + arrows scroll a line, PgUp/PgDn scroll half a page,
    Escape returns to the checklist.
    """

    BINDINGS = [
        Binding("j,down", "nav_down", "Down", show=False),
        Binding("k,up", "nav_up", "Up", show=False),
        Binding("pagedown", "half_down", "Half page down", show=False),
        Binding("pageup", "half_up", "Half page up", show=False),
        Binding("enter", "open_detail", "Open detail", show=False),
        Binding("escape", "close_detail", "Back", show=False),
        Binding("space", "toggle_item", "Toggle item", show=False),
        Binding("left", "app.prev_checklist", "Prev checklist", show=False),
        Binding("right", "app.next_checklist", "Next checklist", show=False),
    ]

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.items: list[dict] = []
        self.cursor = 0
        self.mode = "list"  # "list" or "detail"
        self._title = "Checklist"
        self._empty_message = "This checklist is empty"
        self._item_tops: list[int] = []  # display-line offset of each item (accounts for wrapping)
        self._total_lines = 0

    def compose(self) -> ComposeResult:
        yield ChecklistContent("", id="body_content")

    # --- state / rendering ---

    def set_items(
        self, items: list[dict], title: str = "Checklist", empty_message: str = "This checklist is empty"
    ) -> None:
        self.items = items
        self._title = title
        self._empty_message = empty_message
        if self.cursor >= len(items):
            self.cursor = max(0, len(items) - 1)
        if self.mode == "detail" and not items:
            self.mode = "list"
        self.render_body()

    def reset_view(self) -> None:
        """Back to the top of the list when the active checklist changes."""
        self.cursor = 0
        self.mode = "list"
        self.scroll_to(y=0, animate=False)
        self.render_body()

    def render_body(self) -> None:
        if not self.is_mounted:
            return
        content = self.query_one("#body_content", Static)
        if self.mode == "detail":
            self.border_title = f"{self._title} · detail"
            content.update(self._detail_renderable())
        else:
            self.border_title = self._title
            content.update(self._list_renderable())

    def _cursor_style(self) -> str:
        """Highlighted-row style from the active theme's block cursor (Rich-safe)."""
        theme = self.app.get_theme(self.app.theme)
        raw = theme.variables if theme else {}  # raw theme vars may hold Rich color names (e.g. "green")
        tv = getattr(self.app, "theme_variables", {}) or {}
        bg = raw.get("cursor-bg") or _rich_color(tv.get("block-cursor-background"), tv.get("primary"), fallback="#008000")
        fg = raw.get("cursor-fg") or _rich_color(tv.get("block-cursor-foreground"), tv.get("background"), fallback="#000000")
        return f"{fg} on {bg}"

    def _list_renderable(self) -> Text:
        if not self.items:
            self._item_tops = []
            self._total_lines = 0
            return Text(self._empty_message, style="dim")
        width = self.scrollable_content_region.width
        if not width:
            # width unknown (pre-layout): paint nothing so the first laid-out frame is already
            # correctly wrapped, instead of flashing a naively-wrapped version first
            self._item_tops = []
            self._total_lines = 0
            return Text()
        focused = self.has_focus
        cursor_style = self._cursor_style()  # read the current theme each render
        prefix_w = cell_len("🔲 ")  # checkbox glyph + space; continuation lines hang-indent to here
        indent = " " * prefix_w
        avail = max(1, width - prefix_w)
        text = Text()
        tops: list[int] = []
        y = 0
        for i, it in enumerate(self.items):
            box = "✅ " if it["done"] else "🔲 "
            label = it["label"]
            wrapped = [str(wl) for wl in Text(label).wrap(_MEASURE_CONSOLE, avail, overflow="fold")] or [""]
            tops.append(y)
            y += len(wrapped)
            highlighted = focused and i == self.cursor
            for j, part in enumerate(wrapped):
                row = f"{box}{part}" if j == 0 else f"{indent}{part}"
                if highlighted:
                    row += " " * max(0, width - cell_len(row))
                    text.append(row, style=cursor_style)
                else:
                    text.append(row)
                text.append("\n")
        self._item_tops = tops
        self._total_lines = y
        return text

    def _detail_renderable(self):
        if not self.items:
            return Text("No item selected", style="dim")
        it = self.items[self.cursor]
        # detail + notes both render as markdown: code blocks, links, lists, headings
        blocks: list = [Text(it["label"], style="bold"), Text("")]
        detail = it.get("detail")
        blocks.append(Markdown(detail) if detail else Text("(no detail)", style="dim"))
        notes = it.get("notes")
        if notes:
            blocks.append(Text(""))
            blocks.append(Text("Notes", style="bold dim"))  # dims the theme foreground: muted + themed
            blocks.append(Markdown(notes))
        return Group(*blocks)

    # --- navigation ---

    def _half(self) -> int:
        return max(1, self.scrollable_content_region.height // 2)

    def _move_cursor(self, delta: int) -> None:
        if not self.items:
            return
        self.cursor = max(0, min(len(self.items) - 1, self.cursor + delta))
        self.render_body()
        self._scroll_cursor_into_view()
        self.app._update_aux_panels()  # keep Detail/Notes panels on the highlighted item

    def _scroll_cursor_into_view(self) -> None:
        if not self._item_tops or self.cursor >= len(self._item_tops):
            return
        view_h = self.scrollable_content_region.height
        top = self.scroll_offset.y
        item_top = self._item_tops[self.cursor]
        item_bottom = (
            self._item_tops[self.cursor + 1]
            if self.cursor + 1 < len(self._item_tops)
            else self._total_lines
        )
        if item_top < top:
            self.scroll_to(y=item_top, animate=False)
        elif item_bottom > top + view_h:
            self.scroll_to(y=item_bottom - view_h, animate=False)

    def on_content_click(self, x: int, line: int) -> None:
        """Click at (x, line): select the item; toggle only if the click is on its checkbox."""
        if self.mode != "list" or not self.items or not self._item_tops:
            return
        if line >= self._total_lines:
            return
        idx = bisect.bisect_right(self._item_tops, line) - 1
        idx = max(0, min(len(self.items) - 1, idx))
        self.cursor = idx
        self.render_body()
        self._scroll_cursor_into_view()
        self.app._update_aux_panels()  # keep Detail/Notes panels on the highlighted item
        # toggle only on the item's first line, within the checkbox glyph + its space (label starts after)
        if line == self._item_tops[idx] and x < cell_len("🔲 "):
            self.app._toggle_item(idx)

    def action_nav_down(self) -> None:
        if self.mode == "detail":
            self.scroll_relative(y=1, animate=False)
        else:
            self._move_cursor(1)

    def action_nav_up(self) -> None:
        if self.mode == "detail":
            self.scroll_relative(y=-1, animate=False)
        else:
            self._move_cursor(-1)

    def action_half_down(self) -> None:
        if self.mode == "detail":
            self.scroll_relative(y=self._half(), animate=False)
        else:
            self._move_cursor(self._half())

    def action_half_up(self) -> None:
        if self.mode == "detail":
            self.scroll_relative(y=-self._half(), animate=False)
        else:
            self._move_cursor(-self._half())

    def action_open_detail(self) -> None:
        if self.mode == "list" and self.items:
            self.mode = "detail"
            self.render_body()
            self.scroll_to(y=0, animate=False)

    def action_close_detail(self) -> None:
        if self.mode == "detail":
            self.mode = "list"
            self.render_body()
            self._scroll_cursor_into_view()

    def action_toggle_item(self) -> None:
        if self.mode == "list" and 0 <= self.cursor < len(self.items):
            self.app._toggle_item(self.cursor)

    def watch_has_focus(self, has_focus: bool) -> None:
        super().watch_has_focus(has_focus)  # re-applies CSS so #body:focus takes effect
        self.render_body()

    def on_resize(self, event: events.Resize) -> None:
        # re-wrap as soon as the real width is known, so wrapping is correct on the first frame
        self.render_body()
        if self.mode == "list":
            self._scroll_cursor_into_view()


class BlockBar(Widget):
    """Solid block progress bar: filled portion green, track dim."""

    DEFAULT_CSS = "BlockBar { height: 1; width: 100%; }"

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._total = 1
        self._progress = 0

    def set_progress(self, progress: int, total: int) -> None:
        self._progress = progress
        self._total = total
        self.refresh()

    def render(self) -> Text:
        width = self.size.width
        if width <= 0:
            return Text("")
        ratio = self._progress / self._total if self._total > 0 else 0.0
        ratio = max(0.0, min(1.0, ratio))
        filled = round(width * ratio)
        theme = self.app.get_theme(self.app.theme)
        raw = theme.variables if theme else {}  # raw vars may hold Rich color names (e.g. "green")
        tv = getattr(self.app, "theme_variables", {}) or {}
        fill = raw.get("bar-fill") or _rich_color(tv.get("primary"), fallback="#008000")
        track = _rich_color(tv.get("bar-track"), fallback="#444444")
        text = Text()
        text.append("█" * filled, style=fill)
        text.append("█" * (width - filled), style=track)
        return text


# --- app ------------------------------------------------------------------

class ChecklistApp(App):
    TITLE = "checklist-app"
    ALLOW_SELECT = False  # no mouse text-selection (stops the divider drag highlighting panels)

    # size key -> (attr, min, max, css dimension, selector)
    _SIZE_SPECS = {
        "sidebar_width": ("_sidebar_width", SIDEBAR_MIN_WIDTH, SIDEBAR_MAX_WIDTH, "width", "#sidebar"),
        "detail_height": ("_detail_height", PANEL_MIN_HEIGHT, PANEL_MAX_HEIGHT, "height", "#detail"),
        "notes_height": ("_notes_height", PANEL_MIN_HEIGHT, PANEL_MAX_HEIGHT, "height", "#notes"),
    }

    CSS = """
    Screen { layout: vertical; }  /* no explicit bg: the theme's $background applies, and this keeps modal overlays translucent */

    #root { width: 100%; height: 100%; }
    #main { width: 1fr; height: 100%; }

    #sidebar {
        width: 28;
        height: 100%;
        background: $background;
        border: round $border-blurred;
        border-title-align: left;
        padding: 0 1;
    }
    #sidebar:focus { border: round $border; background-tint: $foreground 0%; }
    /* selection: plain when blurred, themed block-cursor (black on green by default) when focused */
    #sidebar > .option-list--option-highlighted { background: transparent; color: $foreground; text-style: none; }
    #sidebar:focus > .option-list--option-highlighted { background: $block-cursor-background; color: $block-cursor-foreground; text-style: none; }
    #divider { width: 1; height: 100%; }

    #header {
        height: auto;
        border: round $border-blurred;
        border-title-align: left;
        padding: 0 1;
    }
    #header:focus { border: round $border; }

    #name_row { height: 1; }
    #file_name { width: 1fr; height: 1; }
    #bar { width: 100%; }
    #percent { width: auto; height: 1; text-align: right; }

    #body {
        height: 1fr;
        border: round $border-blurred;
        border-title-align: left;
        padding: 0 1;
    }
    #body:focus { border: round $border; }

    #detail, #notes {
        height: 8;
        background: $background;
        border: round $border-blurred;
        border-title-align: left;
        padding: 0 1;
    }
    #detail:focus, #notes:focus { border: round $border; }
    #detail_divider, #notes_divider { width: 100%; height: 1; }
    """

    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("ctrl+c", "quit", "Quit", show=False),
        Binding("left", "prev_checklist", "Prev checklist", show=False),
        Binding("right", "next_checklist", "Next checklist", show=False),
        Binding("ctrl+g", "leader", "Leader", show=False, priority=True),
        Binding("w", "leader_checklists", "Checklists", show=False, priority=True),
        Binding("o", "leader_actions", "Actions", show=False, priority=True),
        Binding("c", "leader_config", "Config", show=False, priority=True),
        Binding("d", "leader_detail", "Detail", show=False, priority=True),
        Binding("n", "leader_notes", "Notes", show=False, priority=True),
        Binding("f", "leader_fullscreen", "Fullscreen", show=False, priority=True),
        Binding("s", "stop_sound", "Stop sound", show=False),
        Binding("ctrl+l", "toggle_sidebar", "Toggle sidebar", show=False),
        Binding("question_mark", "help", "Help", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        cfg = load_config()
        self._sound_on = bool(cfg.get("play_completion_sound", True))
        self._tick_sound_on = bool(cfg.get("tick_sound_enabled", True))
        self._sidebar_visible = bool(cfg.get("sidebar_visible", True))
        self._sidebar_width = int(cfg.get("sidebar_width", SIDEBAR_DEFAULT_WIDTH))
        self._detail_visible = bool(cfg.get("detail_visible", False))
        self._notes_visible = bool(cfg.get("notes_visible", False))
        self._detail_height = int(cfg.get("detail_height", DETAIL_DEFAULT_HEIGHT))
        self._notes_height = int(cfg.get("notes_height", NOTES_DEFAULT_HEIGHT))
        self._fullscreen: str | None = None  # id of the fullscreened section, or None
        self._collapsed: set[str] = set(cfg.get("collapsed_projects", []))  # collapsed project folders
        self._last_sidebar_entries: list[tuple[str, str]] | None = None
        self._sidebar_active: str | None = None  # active checklist the sidebar highlight currently reflects
        self._active_name: str | None = None
        self._sound_active: str | None = None  # which checklist the chime baseline tracks
        self._sound_was_complete = False
        self._tick_prev_done = 0  # done-count baseline for detecting item ticks
        self._tick_suppress = False  # one-shot: skip the tick sound for a manual Space/click toggle
        self._sound_suppress = False  # one-shot: skip all sound for a structural change (e.g. item delete)
        self._sound_proc: "subprocess.Popen | None" = None  # the currently-playing chime
        self._leader_active = False
        # idle-poll gating: skip re-read/repaint when nothing changed (stops per-tick cursor flicker)
        self._poll_sig: object = None
        self._last_fname: str | None = None
        self._last_progress: tuple[int, int] | None = None
        self._last_body_key: object = None

    def compose(self) -> ComposeResult:
        with Horizontal(id="root"):
            yield Sidebar(id="sidebar")
            yield Divider("x", "sidebar_width", id="divider")
            with Vertical(id="main"):
                with HeaderPanel(id="header"):
                    with Horizontal(id="name_row"):
                        yield Static("", id="file_name")
                        yield Static("0%", id="percent")
                    yield BlockBar(id="bar")
                yield BodyPanel(id="body")
                yield Divider("y", "detail_height", id="detail_divider")
                yield AuxPanel(id="detail")
                yield Divider("y", "notes_height", id="notes_divider")
                yield AuxPanel(id="notes")

    def on_mount(self) -> None:
        # Register the custom default (reproduces the current look) and apply the saved theme.
        self.register_theme(Theme(
            name="checklist-default",
            primary="#008000",    # focus borders + selection green
            secondary="#555555",  # grey divider/border
            background="#0c0c0c",
            foreground="#e0e0e0",
            surface="#1a1a1a",
            panel="#141414",
            success="#4EBF71",
            warning="#ffa62b",
            error="#ba3c5b",
            dark=True,
            variables={
                "border-blurred": "#555555",          # unfocused panel borders (grey)
                "block-cursor-background": "ansi_green",  # sidebar selection: ANSI green (matches body)
                "block-cursor-foreground": "ansi_black",
                "block-cursor-text-style": "none",
                "divider-color": "#666666",           # the divider's exact prior grey
                "bar-track": "#444444",               # progress-bar track (unfilled) grey
                "cursor-bg": "green",                 # body cursor (Rich): black on ANSI green
                "cursor-fg": "black",
                "bar-fill": "green",                  # progress-bar fill (Rich): ANSI green
                # scrollbars pinned to the original (textual-dark) palette
                "scrollbar": "#003054",
                "scrollbar-hover": "#003C6A",
                "scrollbar-active": "#0178D4",
                "scrollbar-background": "#000000",
                "scrollbar-background-hover": "#000000",
                "scrollbar-background-active": "#000000",
                "scrollbar-corner-color": "#000000",
            },
        ))
        self.theme = load_config().get("theme", "checklist-default")
        self._restyle()
        self.query_one("#header").border_title = "Progress"
        self.query_one("#body").border_title = "Checklist"
        self.query_one("#sidebar").border_title = "Checklists"
        self.query_one("#detail").border_title = "Detail"
        self.query_one("#notes").border_title = "Notes"
        self.refresh_state()  # populate sidebar + aux content before the first layout
        self._apply_layout()  # sizes + visibility
        (self.query_one("#sidebar") if self._sidebar_visible else self.query_one("#body")).focus()
        self.set_interval(POLL_INTERVAL, self.refresh_state)

    def action_stop_sound(self) -> None:
        proc = self._sound_proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
        self._sound_proc = None

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action in ("leader_checklists", "leader_actions", "leader_config",
                      "leader_detail", "leader_notes", "leader_fullscreen"):
            return True if self._leader_active else None  # these keys only fire after the leader
        return True

    def action_leader(self) -> None:
        if isinstance(self.screen, ModalScreen):
            return
        self._leader_active = True
        self.set_timer(2.0, self._clear_leader)  # tmux-style prefix timeout

    def _clear_leader(self) -> None:
        self._leader_active = False

    def action_leader_checklists(self) -> None:
        self._leader_active = False
        by_key = checklists_by_key()
        # the switcher lists EVERY checklist (collapsed ones included), in the sidebar's visual order
        entries = [(key, checklist_label(by_key[key])) for key in self._ordered_checklist_keys(by_key)]
        if not entries:
            return

        def handle(selected: str | None) -> None:
            if selected:  # selected is the checklist key (option id)
                self._active_name = selected
                self._expand_project_of(selected)  # a pick inside a collapsed project reveals it
                self.query_one("#body", BodyPanel).reset_view()
                self.refresh_state()

        self.push_screen(ChecklistSwitcher(entries, self._active_name), handle)

    def _expand_project_of(self, key: str) -> None:
        """If the checklist's project is collapsed, expand it (and persist) so its row is visible."""
        path = checklists_by_key().get(key)
        project = checklist_project(path) if path else None
        if project and project in self._collapsed:
            self._collapsed.discard(project)
            cfg = load_config()
            cfg["collapsed_projects"] = sorted(self._collapsed)
            save_config(cfg)
            # Redraw now: the poll-sig gate ignores collapse state, so if the pick was already the
            # active checklist refresh_state would early-return and never show the expanded rows.
            self._sidebar_active = None  # force the sync to park the highlight on the picked checklist
            self._sync_sidebar(checklists_by_key())

    def action_leader_actions(self) -> None:
        self._leader_active = False

        if isinstance(self.focused, HeaderPanel):
            return  # the Progress panel has no actions that make sense

        if isinstance(self.focused, Sidebar):  # checklist context
            def handle(action: str | None) -> None:
                if action == "rename":
                    self._rename_checklist()
                elif action == "delete":
                    self._request_delete()

            self.push_screen(
                ActionsMenu("Checklist", [("rename", "Rename Checklist"), ("delete", "Delete Checklist")]), handle
            )
        else:  # checklist-item context
            def handle(action: str | None) -> None:
                if action == "edit":
                    self._edit_item()
                elif action == "delete":
                    self._delete_item()

            self.push_screen(ActionsMenu("Item", [("edit", "Edit Item"), ("delete", "Delete Item")]), handle)

    def _rename_checklist(self) -> None:
        if self._active_name is None:
            return
        path = checklists_by_key().get(self._active_name)
        if path is None:
            return

        def after(value: str | None) -> None:
            if value is None:
                return
            new = value.strip()
            # empty clears the custom name (falls back to the filename stem); the file is never renamed
            name = new or None
            if name == path.stem:
                name = None
            try:
                write_checklist(path, read_checklist(path), name)
            except Exception:
                return
            self.refresh_state()

        self.push_screen(RenameChecklist(checklist_name(path)), after)

    def action_help(self) -> None:
        self.push_screen(HelpScreen())

    def action_leader_config(self) -> None:
        self._leader_active = False

        def after(result: str | None) -> None:
            if result == "open_theme":  # Config closed; open the picker over the app (visible behind)
                self.push_screen(ThemePicker(sorted(self.available_themes), self.theme), self._theme_after)

        self.push_screen(ConfigMenu(), after)

    def _theme_after(self, choice: str | None) -> None:
        if choice:  # committed; else the picker already reverted the live preview
            self._set_theme(choice)

    def _set_sound(self, key: str, rel_path: str) -> None:
        """Persist a chosen sound path (completion_sound/tick_sound) into config.json (merge, keep other keys)."""
        cfg = load_config()
        cfg[key] = rel_path
        save_config(cfg)

    def _toggle_flag(self, key: str) -> None:
        """Flip a bool config flag and its live attribute (Config-menu enable toggles)."""
        attr = {"play_completion_sound": "_sound_on", "tick_sound_enabled": "_tick_sound_on"}[key]
        new = not getattr(self, attr)
        setattr(self, attr, new)
        cfg = load_config()
        cfg[key] = new
        save_config(cfg)

    def _restyle(self) -> None:
        """Re-render the Python-drawn themed widgets (cursor row + dividers) for the current theme."""
        self.get_css_variables()  # refresh self.theme_variables now (the watcher defers this to call_next)
        try:
            self.query_one("#body", BodyPanel).render_body()
        except Exception:
            pass
        for divider in self.query(Divider):
            divider.refresh()
        for bar in self.query(BlockBar):
            bar.refresh()

    def _set_theme(self, name: str) -> None:
        """Apply a theme and persist the choice (merge into config.json, keep other keys)."""
        self.theme = name
        self._restyle()
        cfg = load_config()
        cfg["theme"] = name
        save_config(cfg)

    def action_toggle_sidebar(self) -> None:
        if isinstance(self.screen, ModalScreen):
            return  # don't toggle/steal focus while a modal is open
        self._toggle_panel("sidebar_visible", "_sidebar_visible", "#sidebar")

    def action_leader_detail(self) -> None:
        self._leader_active = False
        self._toggle_panel("detail_visible", "_detail_visible", "#detail")

    def action_leader_notes(self) -> None:
        self._leader_active = False
        self._toggle_panel("notes_visible", "_notes_visible", "#notes")

    def action_leader_fullscreen(self) -> None:
        self._leader_active = False
        fid = getattr(self.focused, "id", None)
        if fid not in ("sidebar", "header", "body", "detail", "notes"):
            return  # focus isn't on a toggleable section
        self._fullscreen = None if self._fullscreen == fid else fid
        self._apply_layout()

    def _toggle_panel(self, key: str, attr: str, selector: str) -> None:
        self._fullscreen = None  # a visibility change exits fullscreen
        setattr(self, attr, not getattr(self, attr))
        cfg = load_config()
        cfg[key] = getattr(self, attr)
        save_config(cfg)
        self._apply_layout()
        self.query_one(selector if getattr(self, attr) else "#body").focus()

    def _apply_layout(self) -> None:
        """Apply sizes + per-section visibility, honoring the current fullscreen target (if any)."""
        fs = self._fullscreen
        main_fs = fs in ("header", "body", "detail", "notes")

        # sizes: the fullscreen section fills (1fr); others use their configured size
        self.query_one("#sidebar").styles.width = "1fr" if fs == "sidebar" else self._sidebar_width
        self.query_one("#detail").styles.height = "1fr" if fs == "detail" else self._detail_height
        self.query_one("#notes").styles.height = "1fr" if fs == "notes" else self._notes_height
        self.query_one("#header").styles.height = "1fr" if fs == "header" else "auto"

        # sidebar column
        self.query_one("#sidebar").display = self._sidebar_visible and not main_fs
        self.query_one("#divider").display = self._sidebar_visible and fs is None
        self.query_one("#main").display = fs != "sidebar"

        # sections inside main
        show_header = True if fs is None else fs == "header"
        show_body = True if fs is None else fs == "body"
        show_detail = self._detail_visible if fs is None else fs == "detail"
        show_notes = self._notes_visible if fs is None else fs == "notes"
        self.query_one("#header").display = show_header
        self.query_one("#body").display = show_body
        self.query_one("#detail").display = show_detail
        self.query_one("#notes").display = show_notes
        self.query_one("#detail_divider").display = show_detail and fs is None
        self.query_one("#notes_divider").display = show_notes and fs is None

    def _nudge_size(self, key: str, delta: int) -> None:
        """Live-resize a panel during a drag (no persist)."""
        attr, lo, hi, dim, selector = self._SIZE_SPECS[key]
        value = max(lo, min(hi, getattr(self, attr) + delta))
        setattr(self, attr, value)
        setattr(self.query_one(selector).styles, dim, value)

    def _persist_size(self, key: str) -> None:
        cfg = load_config()
        cfg[key] = getattr(self, self._SIZE_SPECS[key][0])
        save_config(cfg)

    def _set_number(self, key: str, value: int) -> None:
        """Set a panel size to an absolute value and persist (used by the Config menu)."""
        attr, lo, hi, dim, selector = self._SIZE_SPECS[key]
        value = max(lo, min(hi, int(value)))
        setattr(self, attr, value)
        setattr(self.query_one(selector).styles, dim, value)
        self._persist_size(key)

    def _step_number(self, key: str, delta: int) -> None:
        self._set_number(key, getattr(self, self._SIZE_SPECS[key][0]) + delta)

    def _sidebar_select(self, key: str) -> None:
        """Switch the active checklist from the sidebar (no-op if already active or gone)."""
        if key == self._active_name or key not in checklists_by_key():
            return
        self._active_name = key
        self.query_one("#body", BodyPanel).reset_view()
        self.refresh_state()

    def _toggle_project(self, project: str) -> None:
        """Collapse/expand a project in the sidebar and persist the set of collapsed projects."""
        if project in self._collapsed:
            self._collapsed.discard(project)
        else:
            self._collapsed.add(project)
        cfg = load_config()
        cfg["collapsed_projects"] = sorted(self._collapsed)
        save_config(cfg)
        self._sync_sidebar(checklists_by_key())  # rebuild; the cursor stays on the toggled header

    def _grouped(self, by_key: dict[str, Path]) -> tuple[list[Path], list[tuple[str, list[Path]]]]:
        """The sidebar's display grouping: (loose paths sorted, [(project, child paths sorted), ...] sorted).

        The single source of row order, shared by the sidebar and the Left/Right + switcher cycling.
        """
        loose: list[Path] = []
        projects: dict[str, list[Path]] = {}
        for path in by_key.values():
            project = checklist_project(path)
            (loose if project is None else projects.setdefault(project, [])).append(path)
        loose.sort(key=checklist_key)
        ordered = [(project, sorted(projects[project], key=checklist_key)) for project in sorted(projects)]
        return loose, ordered

    def _ordered_checklist_keys(self, by_key: dict[str, Path], *, visible_only: bool = False) -> list[str]:
        """Checklist keys in the sidebar's visual order; visible_only drops collapsed projects' children."""
        loose, projects = self._grouped(by_key)
        keys = [checklist_key(p) for p in loose]
        for project, children in projects:
            if visible_only and project in self._collapsed:
                continue
            keys.extend(checklist_key(p) for p in children)
        return keys

    def _fallback_active_key(self, by_key: dict[str, Path]) -> str | None:
        """Which checklist to make active when the current one is gone: first visible, else first overall."""
        order = self._ordered_checklist_keys(by_key, visible_only=True)
        if not order:
            order = self._ordered_checklist_keys(by_key, visible_only=False)
        return order[0] if order else None

    def _sidebar_rows(self, by_key: dict[str, Path]) -> list[tuple[str, Text, bool]]:
        """Ordered sidebar rows: loose checklists first, then each project header + its children.

        Returns (option_id, prompt, is_header). A project header's id ends with '/' (e.g. 'sc/') and
        its children are hidden while the project is collapsed. Loose checklists have no header.
        """
        loose, projects = self._grouped(by_key)
        rows: list[tuple[str, Text, bool]] = []
        for path in loose:
            rows.append((checklist_key(path), Text(checklist_name(path)), False))
        for project, children in projects:
            collapsed = project in self._collapsed
            marker = "▸" if collapsed else "▾"
            rows.append((f"{project}/", Text(f"{marker} {project}", style="bold"), True))
            if not collapsed:
                for path in children:
                    rows.append((checklist_key(path), Text(f"  {checklist_name(path)}"), False))
        return rows

    def _sync_sidebar(self, by_key: dict[str, Path]) -> None:
        """Keep the sidebar (projects + checklists) + highlight in step with the files and active checklist."""
        try:
            sidebar = self.query_one("#sidebar", Sidebar)
        except Exception:
            return
        rows = self._sidebar_rows(by_key)
        sig = [(rid, str(prompt)) for rid, prompt, _ in rows]
        ids = [rid for rid, _, _ in rows]
        if sig != self._last_sidebar_entries:
            prev_id = None
            try:
                if sidebar.highlighted is not None:
                    prev_id = sidebar.get_option_at_index(sidebar.highlighted).id
            except Exception:
                prev_id = None
            sidebar.clear_options()
            for rid, prompt, _ in rows:
                sidebar.add_option(Option(prompt, id=rid))
            self._last_sidebar_entries = sig
            if self._active_name != self._sidebar_active:
                target = self._active_name  # active genuinely changed (switch/switcher/delete): follow it
            else:
                target = prev_id if prev_id in ids else self._active_name  # same active: keep cursor put
            if target in ids:
                sidebar.highlighted = ids.index(target)
        elif self._active_name != self._sidebar_active and self._active_name in ids:
            # only follow a genuine active-checklist change; an idle poll (e.g. an agent tick) must not
            # re-park the cursor, which would yank it off a project header the user is sitting on.
            sidebar.highlighted = ids.index(self._active_name)
        self._sidebar_active = self._active_name  # remember what the highlight now reflects

    def _update_aux_panels(self) -> None:
        """Refresh the Detail/Notes panels to the body's highlighted item (both render markdown)."""
        body = self.query_one("#body", BodyPanel)
        item = body.items[body.cursor] if 0 <= body.cursor < len(body.items) else {}
        self.query_one("#detail", AuxPanel).show(item.get("detail") or "", "(no detail)")
        self.query_one("#notes", AuxPanel).show(item.get("notes") or "", "(no notes)")

    def _request_delete(self) -> None:
        if self._active_name is None:
            return
        name = self._active_name

        def handle(confirmed: bool | None) -> None:
            if confirmed:
                self._delete_checklist_file(name)
                self._active_name = self._fallback_active_key(checklists_by_key())  # prefer a visible one
                self.query_one("#body", BodyPanel).reset_view()
                self.refresh_state()

        self.push_screen(Confirm(f'Delete "{name}.json"\nAre you sure?'), handle)

    def _delete_checklist_file(self, name: str) -> None:
        """Delete one checklist file."""
        path = checklists_by_key().get(name)
        if path is not None:
            try:
                path.unlink()
            except Exception:
                pass

    def _edit_item(self) -> None:
        """Edit the selected item's title + description in a modal, then save on confirm."""
        if self._active_name is None:
            return
        path = checklists_by_key().get(self._active_name)
        if path is None:
            return
        index = self.query_one("#body", BodyPanel).cursor
        items = read_checklist(path)
        if not (0 <= index < len(items)):
            return
        label, detail = items[index]["label"], items[index]["detail"]

        def after(result: dict | None) -> None:
            if result is None:
                return
            cur = read_checklist(path)
            if 0 <= index < len(cur):
                cur[index]["label"] = result["label"]
                cur[index]["detail"] = result["detail"]
                try:
                    write_checklist(path, cur, read_checklist_name(path))  # keep any custom name
                except Exception:
                    return
                self.refresh_state()

        self.push_screen(EditItem(label, detail), after)

    def _delete_item(self) -> None:
        """Delete the selected item from the active checklist (with confirmation)."""
        if self._active_name is None:
            return
        path = checklists_by_key().get(self._active_name)
        if path is None:
            return
        index = self.query_one("#body", BodyPanel).cursor
        items = read_checklist(path)
        if not (0 <= index < len(items)):
            return
        label = items[index]["label"]

        def after(confirmed: bool | None) -> None:
            if not confirmed:
                return
            cur = read_checklist(path)
            if 0 <= index < len(cur):
                del cur[index]
                try:
                    write_checklist(path, cur, read_checklist_name(path))  # keep any custom name
                except Exception:
                    return
                self._sound_suppress = True  # a delete that completes the list shouldn't chime
                self.refresh_state()

        self.push_screen(Confirm(f'Delete item:\n"{label}"\nAre you sure?'), after)

    def _toggle_item(self, index: int) -> None:
        """Flip the done state of one item in the active checklist and write it back."""
        if self._active_name is None:
            return
        path = checklists_by_key().get(self._active_name)
        if path is None:
            return
        items = read_checklist(path)
        if 0 <= index < len(items):
            items[index]["done"] = not items[index]["done"]
            try:
                write_checklist(path, items, read_checklist_name(path))  # keep any custom name
            except Exception:
                return
            self._tick_suppress = True  # manual toggle: don't play the tick sound
            self.refresh_state()

    def refresh_state(self) -> None:
        by_key = checklists_by_key()
        if self._active_name not in by_key:
            self._active_name = self._fallback_active_key(by_key)  # prefer a visible checklist

        # Gate the poll on a cheap signature (active checklist + every file's key/mtime).
        # Unchanged tick -> return before any .update(), so no composite and no cursor re-park.
        sig = (self._active_name, tuple(sorted(file_sigs(by_key))))
        if sig == self._poll_sig:
            return
        self._poll_sig = sig

        if self._active_name is None:
            items: list[dict] = []
            title = "Checklist"
            empty_message = "No checklists - add a <name>.json to the checklists/ folder"
        else:
            items = read_checklist(by_key[self._active_name])
            title = checklist_name(by_key[self._active_name])  # custom name, else filename stem
            empty_message = "This checklist is empty"

        total = len(items)
        done = sum(1 for it in items if it["done"])

        # Per-widget diffing: only touch a widget whose content actually changed.
        fname = f"{self._active_name}.json" if self._active_name else "-"
        if fname != self._last_fname:
            self.query_one("#file_name", Static).update(fname)
            self._last_fname = fname

        if (done, total) != self._last_progress:
            self.query_one("#bar", BlockBar).set_progress(done, total)
            pct = round(done / total * 100) if total > 0 else 0
            self.query_one("#percent", Static).update(f"{pct}%")
            self._last_progress = (done, total)

        body_key = (self._active_name, title, empty_message, items)
        if body_key != self._last_body_key:
            self.query_one("#body", BodyPanel).set_items(items, title=title, empty_message=empty_message)
            self._last_body_key = body_key

        self._sync_sidebar(by_key)
        self._update_aux_panels()

        all_done = total > 0 and done == total
        if self._active_name != self._sound_active:
            # active checklist changed (or startup): re-baseline, never play now.
            # An already-complete checklist must not play just for being shown/switched to.
            self._sound_active = self._active_name
            self._sound_was_complete = all_done
            self._tick_prev_done = done
        else:
            ticked = done > self._tick_prev_done  # an item flipped not-done -> done
            completed = all_done and not self._sound_was_complete
            if completed and self._sound_on and not self._sound_suppress:
                # completing tick with the completion sound on: completion sound wins (no tick).
                sound = find_sound_file()
                if sound is not None:
                    self._sound_proc = play_sound(sound)
            elif ticked and self._tick_sound_on and not self._tick_suppress and not self._sound_suppress:
                # agent-driven tick (manual Space/click toggles suppress this); or the
                # completing tick when the completion sound is off.
                tick = find_tick_sound()
                if tick is not None:
                    play_sound(tick)
            self._sound_was_complete = all_done
            self._tick_prev_done = done
        self._tick_suppress = False  # consume the one-shot manual-toggle suppression
        self._sound_suppress = False  # consume the one-shot structural-change suppression

    def action_prev_checklist(self) -> None:
        self._switch_checklist(-1)

    def action_next_checklist(self) -> None:
        self._switch_checklist(1)

    def _switch_checklist(self, delta: int) -> None:
        # cycle in the sidebar's visual order, skipping checklists hidden inside collapsed projects
        order = self._ordered_checklist_keys(checklists_by_key(), visible_only=True)
        if not order:
            return
        if self._active_name in order:
            nxt = order[(order.index(self._active_name) + delta) % len(order)]
        else:
            nxt = order[0] if delta > 0 else order[-1]  # active is hidden/gone: enter from an end
        self._active_name = nxt
        self.query_one("#body", BodyPanel).reset_view()
        self.refresh_state()  # re-baselines the chime (active changed), so no chime on switch


if __name__ == "__main__":
    ChecklistApp().run()
