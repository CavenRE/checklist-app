# checklist-app - Development Summary

A record of how this app was designed and built, the decisions behind it, and the bugs fixed along the way.
Written for whoever (human or agent) picks this up next.

## What it is

A lazygit-style terminal UI that shows live progress on task lists and plays a chime when a list is done.
It is driven by JSON files in a `checklists/` folder: an agent (or a human) writes one file per task and ticks
items off, and the running TUI reacts on its own - ticking items, advancing a progress bar, and playing a sound
once the active checklist completes. A docked sidebar lists every checklist; two optional panels below the body
show the highlighted item's detail and notes as markdown. The sidebar or Left/Right switch between checklists.

## Stack

- Python 3 + [Textual](https://textual.textualize.io/) (chosen over `rich` alone because it handles the
  bordered panels, keyboard focus/toggle, mouse drag, and a polling timer cleanly; `rich` can't capture the
  toggle keypress while doing a live render).
- Isolated in a `.venv` in the app folder (Textual 8.2.8, Python 3.13).
- Single-file app: `checklist_app.py`.

## Files in this folder

- `checklist_app.py` - the whole app.
- `checklists/` - one `*.json` file per task (named by its id); the files an agent edits. (Started life as a
  single top-level `checklist.json`, now migrated into this folder.)
- `config.json` - persisted UI state (auto-created/merged): the sound settings and every panel's
  visibility/size. See **Data model** below for the full key list.
- `sounds/` - the `.wav`/`.mp3` files; the completion chime and the item-tick sound are chosen from here via
  the Config menu. Defaults: `contra-stage-clear.mp3` (completion) and `checklist-item-done.mp3` (tick).
- `requirements.txt` - just `textual`.
- `README.md` - agent-facing usage guide (the JSON contract).
- `.venv/` - the virtualenv.

## Architecture (checklist_app.py)

Three layers, top to bottom:

- **Data/IO helpers:**
  - `read_checklist(path)` - tolerant parse of one checklist file into `[{label, done, detail, notes?}]`;
    accepts either a bare array or a `{name, items}` object; `notes` is kept only when it's a non-empty string.
  - `read_checklist_name(path)` / `checklist_name(path)` - the file's custom `name` (if the object form), or
    `None` / the filename stem respectively.
  - `write_checklist(path, items, name)` - writes back a `{name, items}` object when a name is set, else a bare
    array (so the `name` round-trips and is never lost).
  - `list_checklists()` - sorted `*.json` in `checklists/`.
  - `file_sigs(by_name)` - `(name, mtime_ns)` per file; feeds the poll's change signature.
  - `load_config()` / `save_config()` - read/merge `config.json`.
  - `list_sounds()` - sorted `.wav`/`.mp3` in `sounds/`; `find_sound_file()` - the configured completion sound
    (abs / `~` / app-relative), else the default, else the first sound in `sounds/`; `find_tick_sound()` - the
    configured tick sound or default (None if neither exists); `play_sound()` - fire-and-forget subprocess.
- **Widgets:**
  - `Sidebar(OptionList)` - docked list of checklists; `j`/`k` + arrows move AND switch the active checklist
    live; `Enter`/click selects.
  - `Divider(Static)` - generic draggable gutter; axis `"x"` renders a vertical `┃` and resizes a width, axis
    `"y"` a horizontal `━` and resizes a height. Dragging nudges the size live; the mouse-up persists it.
  - `HeaderPanel(Container)` - focusable top panel (progress). Holds the filename, percentage and the bar;
    there is no longer a sound checkbox here.
  - `BlockBar(Widget)` - custom solid-block progress bar (`█`), green fill over a dim track, sized to width.
  - `ChecklistContent(Static)` - the checklist text; forwards clicks to the `BodyPanel`.
  - `BodyPanel(VerticalScroll)` - the checklist/detail panel (see below).
  - `AuxPanel(VerticalScroll)` - focusable, scrollable markdown panel; used for both the Detail and the Notes
    panel, each showing the highlighted item's `detail`/`notes`.
  - **Modals** (`ModalScreen`): `Confirm` (yes/no), `EditItem` (edit an item's title + description),
    `ChecklistSwitcher` (pick or delete a checklist), `ActionsMenu` (context action list), `RenameChecklist`
    (set/clear a checklist's `name`), `SoundPicker` (pick a file from `sounds/`), `ThemePicker` (pick a theme
    with live preview / commit / revert), `ConfigMenu` (sound files + enables + panel sizes + a Theme row that
    opens the `ThemePicker`). `SwitcherList` is a small shared `OptionList` subclass used by the pickers.
- **App:** `ChecklistApp(App)` - composes the sidebar + `┃` divider + a main column (header, body, a `━`
  divider + Detail panel, a `━` divider + Notes panel). It polls `checklists/` every 0.5s (`set_interval`),
  tracks the active checklist by name, updates the bar/percentage, pushes the active list's items to the body,
  keeps the sidebar and aux panels in sync, and runs the per-checklist sound logic. `_switch_checklist()` /
  the sidebar handle switching; `_apply_layout()` handles visibility, sizes and fullscreen.

### Leader key

A tmux-style prefix: `Ctrl+G` sets a leader flag (`action_leader`, cleared after a 2s timeout). `check_action`
gates the follow-up keys so `w`/`o`/`c`/`d`/`n`/`f` only fire while the leader is active - `w` checklist
switcher, `o` context actions, `c` Config menu, `d`/`n` toggle the Detail/Notes panels, `f` fullscreen the
focused section. `Ctrl+L` (toggle sidebar), `s` (stop chime), `q` (quit) and Left/Right are plain bindings.

### Layout / fullscreen

`_apply_layout()` is the single place that sets each section's display and size. Normally the sidebar and the
two aux panels show per their persisted `*_visible` flags at their persisted sizes; when a section is
fullscreened (`_fullscreen` holds its id), that section fills `1fr` and the others hide. `_nudge_size` +
`_persist_size` drive the divider drags (live, then persist on release); `_set_number` / `_step_number` drive
the Config menu's numeric settings.

### Poll gating & per-widget diffing

`refresh_state()` runs every 0.5s but does as little as possible. It first builds a cheap signature from the
active checklist name plus every file's name + `mtime_ns`; if nothing changed since the last tick it returns
**before any widget update**, so an idle poll does no repaint (this fixed a per-tick cursor flicker - the old
code rebuilt the body composite every tick and re-parked the cursor). When something did change, it diffs per
widget (`_last_fname`, `_last_progress`, `_last_body_key`) and touches only the widgets whose content actually
changed, then syncs the sidebar and the aux panels.

### Theming

Themes are Textual `Theme` objects. `on_mount` registers a custom `checklist-default` theme that reproduces the
app's original look, then applies the saved theme (`config.json` `theme`, default `checklist-default`).
`checklist-default` carries the old hardcoded values as theme `variables`: `border-blurred #555555` (unfocused
borders), block-cursor `ansi_green`/`ansi_black` (sidebar selection), `divider-color #666666`, `bar-track
#444444`, and `bar-fill`/`cursor-bg` = `green` (progress fill + body cursor), with the scrollbar colours pinned
to textual-dark's palette so they don't shift under the default theme.

The hardcoded CSS colours were replaced with theme variables (`$background`, `$border`,
`$block-cursor-background`, etc.), so switching a theme reskins the CSS-styled widgets automatically. The
widgets whose colours are drawn in Python - the checklist cursor row, the dividers, the progress bar, and the
"Notes" header - read the active theme at render time via the `_rich_color(*candidates, fallback)` helper (which
tolerates 8-digit RGBA, `auto`, and `ansi_*` values that Rich can't take raw), and `App._restyle()` refreshes
them on any theme change (it calls `get_css_variables()` to update `theme_variables` immediately, then
re-renders the body, dividers and bar).

`ThemePicker` (a `ModalScreen`) does the live preview: `j`/`k` set `app.theme` + `_restyle()` to reskin the app
behind it, `Enter` commits (`_set_theme` persists to `config.json`), `Esc` reverts to the theme it opened with.
It is pushed over the app from `action_leader_config`'s callback (after `ConfigMenu` dismisses with
`"open_theme"`), not nested under the Config modal, so the whole app stays visible behind it.

**Gotcha - no global `Screen { background }` rule.** The modals use a translucent overlay
(`background: $background 15%`) so the app shows through them, which is what makes the live theme preview
visible. A global `Screen { background: ... }` rule would paint an opaque background over that overlay and hide
the app behind every modal, so the base `Screen` rule deliberately sets no background and lets the theme's
`$background` apply.

## Data model

Each `checklists/<id>.json` is **either** a bare array of item objects, **or** an object
`{ "name"?: string, "items": [ ... ] }`:

```json
{
  "name": "Optional custom display name (file stays <id>.json)",
  "items": [
    { "label": "Task name", "done": false, "detail": "Markdown brief.", "notes": "Markdown running record." }
  ]
}
```

- Item fields: `label` (string), `done` (bool), `detail` (optional markdown string), `notes` (optional
  markdown string). `detail` and `notes` both render as markdown (code blocks, links, lists).
- `name` is a SHARED, user-editable display name - the app's Rename writes it into this field and never renames
  the file; `write_checklist` preserves it on every rewrite. `notes` is treated as append-style and shared.
- One file per task/job, named by its id. The app re-reads the folder on a timer and tolerates a mid-write /
  invalid file by keeping the last good state.

`config.json` persists: `play_completion_sound`, `completion_sound`, `tick_sound`, `tick_sound_enabled`,
`sidebar_visible`, `sidebar_width`, `detail_visible`, `notes_visible`, `detail_height`, `notes_height`,
`theme`.

## Features & behavior

- **Bordered panels, lazygit look.** The focused panel gets a green border and title; others are grey.
  `Tab`/`Shift+Tab` cycle focus between the visible panels.
- **Checklists sidebar:** a docked `OptionList` on the left, toggled with `Ctrl+L`. Moving the highlight
  (`j`/`k`/arrows) switches the active checklist live; `Enter`/click also selects. Width is drag-resizable via
  the `┃` divider and persisted.
- **Header:** the block progress bar with the active filename on the left of the row above it and the
  percentage (`0%`..`100%`) on the far right. Bar + percentage reflect the ACTIVE checklist.
- **Body - two modes in one panel:**
  - *List mode:* each item shows `✅`/`🔲` + label. `j`/`k` + arrows move a selection cursor (highlighted full
    width only while the body has focus); `Space` toggles the highlighted item; clicking the **checkbox**
    toggles the item while clicking the row only selects it; `Enter` opens the selected item's detail.
  - *Detail mode:* shows the item's label + `detail`. `j`/`k` + arrows scroll a line; `Escape` returns. The
    border title shows `<name> · detail`.
  - `PgUp`/`PgDn` = half a page in both modes.
- **Detail & Notes panels:** two optional stacked `AuxPanel`s below the body, hidden by default, toggled with
  leader `d`/`n`. Each shows the highlighted item's `detail`/`notes` as live markdown, is focusable + scrollable,
  and is drag-resizable via its `━` divider (heights persisted). Any section can be fullscreened with leader `f`.
- **Completion sound - per active checklist:** when every item in the active checklist is `done` AND the
  completion toggle is on, the configured chime plays once. Each checklist has its own armed/played state; it
  re-arms if an item goes back to `done: false`, and switching TO an already-complete checklist does not
  re-chime.
- **Tick sound:** when an **agent** ticks an item (the done-count rose), the configured tick sound plays. The
  human's manual `Space`/click toggles suppress it (`_tick_suppress`), and structural changes like deleting an
  item suppress all sound (`_sound_suppress`), so a delete that completes a list doesn't chime. A completing
  tick with the completion sound on plays the chime, not the tick. The agent never plays a sound - it only
  edits the JSON.
- **Sound playback** shells out to whatever player is present (`ffplay`/`mpg123`/`paplay`/`aplay`/`play`),
  choosing by extension. On WSL, mp3 needs `ffplay` or `mpg123`; if no player works, the sound is skipped
  silently rather than crashing. `s` stops a playing completion chime.
- **Config menu (leader `c`):** completion sound file + enable, tick sound file + enable, a Theme row (opens the
  `ThemePicker`), sidebar width, detail height, notes height. Numeric settings adjust with `h`/`l` or arrows;
  sound/enable settings open a picker or toggle on `Enter`. Everything it changes is written straight to
  `config.json`.

## Key design decisions (as agreed during development)

- Sound settings moved into a Config menu: the completion-sound enable and the chosen files all live there,
  replacing the old header sound checkbox. The tick sound was added as a separate, independently-toggled cue
  for agent-driven ticks only.
- Completion chime fires only when ALL items complete and is scoped to the ACTIVE checklist; a tick sound
  marks individual agent ticks; manual/structural changes stay silent.
- Sounds live in a `sounds/` subfolder and are chosen explicitly (completion defaults to
  `contra-stage-clear.mp3`, tick to `checklist-item-done.mp3`), rather than auto-playing whatever file is
  present.
- One checklist per file, named by task id, in a `checklists/` folder; switched from the sidebar or Left/Right.
  A file may optionally be a `{name, items}` object to give a custom display name without renaming the file.
- Both `detail` and `notes` are markdown; `notes` is the agent's running record and is preserved on rewrites.
- Checkboxes use the emoji `✅` (done) and `🔲` (not done). (Earlier used `☑/☐`, then `⬜`, settled on `🔲`.)
- The idle poll is gated (mtime signature) and widget updates are diffed, so a timer tick that changes nothing
  does no work.

## Notable bugs fixed

- **Per-tick cursor flicker / re-park.** The 0.5s poll rebuilt the body composite and re-applied the cursor
  every tick, so the selection visibly flickered and scroll jumped even when nothing changed. Fixed by gating
  `refresh_state()` on a cheap `(active name, per-file name+mtime)` signature - an unchanged tick now returns
  before any `.update()` - and by diffing per widget so only changed widgets are touched.
- **Focus styling never applied to the body panel.** `BodyPanel.watch_has_focus` overrode the base watcher
  without calling `super()`. The base `Widget.watch_has_focus` is what calls `update_node_styles()` to re-apply
  CSS on focus change, so `#body:focus` (green border + auto title) never took effect, while the header worked
  because it doesn't override that watcher. Fix: call `super().watch_has_focus(has_focus)` before re-rendering.
  (Diagnosed headlessly via Textual's `run_test()` pilot, measuring computed border colors.)
- **Full-width cursor highlight misaligned with emoji.** The highlight padded with `str.ljust`, which counts the
  double-width `✅`/`🔲` as one character. Fixed by padding with `rich.cells.cell_len` (the same width measure
  Textual renders with), so the highlight fills exactly to the panel width. The same `cell_len` measure decides
  whether a click landed on the checkbox (toggle) vs the label (select).

## Controls

The focused panel shows a green border; `Tab` / `Shift+Tab` cycle focus between the visible panels.

- `Ctrl+L` - show/hide the Checklists sidebar
- `Left` / `Right` - switch between checklists
- Checklists sidebar (focused) - `j`/`k` or arrows move + switch the active checklist live; `Enter`/click selects
- Checklist (focused) - `j`/`k` or arrows move the cursor; `Space` toggles the highlighted item; click the
  checkbox to toggle or the row to select; `Enter` opens the detail; `Escape` returns; `PgUp`/`PgDn` half a page
- Detail / Notes panels (focused) - `j`/`k` or arrows scroll
- Drag the `┃` / `━` dividers to resize the sidebar / detail / notes panels
- Leader `Ctrl+G`, then: `w` switcher, `o` actions, `c` Config, `d`/`n` toggle Detail/Notes, `f` fullscreen
- `s` - stop a playing completion chime
- `q` - quit

## Running it

Launched via the `checklist-app` alias in `~/.zshrc`:

```zsh
alias checklist-app='/home/synju/Projects/python/checklist-app/.venv/bin/python /home/synju/Projects/python/checklist-app/checklist_app.py'
```

Run `rshell` to load the alias in a new terminal, then `checklist-app`.

## Agent contract (for automation)

An agent working on some other task can use this as a live progress HUD: write its task list to
`checklists/<id>.json` (all `done: false`), then flip each item's `done` to `true` as it genuinely completes,
appending to `notes` and preserving any `name` on each rewrite. The running app does the rest. See `README.md`
(this folder) and `~/.claude/checklist-app-guide.md` for the full contract.
