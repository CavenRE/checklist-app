# checklist-app - agent usage guide

A small terminal app that shows a live progress bar + checklist and plays a sound when a checklist is done.
It is meant to be driven by an **agent**: you write a task list as a JSON file in the `checklists/` folder and
flip items to `done: true` as you finish them. A human runs the TUI (`checklist-app`) to watch progress - a
left sidebar lists the checklists, and optional Detail/Notes panels show the highlighted item. The app plays
the sound by itself - **the agent never plays the sound, it only edits the JSON.**

Each task/job gets its OWN file, named by its id or name (e.g. `4552.json`, `nightly-build.json`). The human
switches between checklists from the sidebar or with Left/Right.

## The contract (for agents)

1. Write your task list to `checklists/<id>.json` (pick a filename that identifies the task), all items
   starting as `done: false`; optionally give each item a `detail` string for the human to read.
2. As you complete each task, set that item's `"done"` to `true` in that same file. If the file is an object
   with a `"name"` (a custom display name the human may have set), **read it first and keep that field** -
   never drop it on a rewrite.
3. That is the whole job. The running app polls the folder every 0.5s, ticks items, and advances the bar for
   whichever checklist is on screen.
4. When every item in the **active** checklist is `true`, the app plays the sound once (if the human has the
   completion-sound toggle on). Do not try to play any sound yourself.

**Folder to write into:** `/home/synju/Projects/python/checklist-app/checklists/` (one `*.json` file per task).

## Checklist file format

Each `checklists/<id>.json` is **either** a bare JSON array of item objects, **or** an object
`{ "name"?: string, "items": [ ... ] }` whose `items` is that same array. The optional `name` is a custom
display name shown in the app (the filename never changes - see the name rule below).

Each item is `{ "label", "done", "detail"?, "notes"? }`:

- `label` (string) - the task text; keep it stable across updates.
- `done` (boolean) - the tick state.
- `detail` (optional **markdown** string) - the task brief, shown in the detail view and the Detail panel.
- `notes` (optional **markdown** string) - a running record the agent appends to (see below).

Both `detail` and `notes` render as markdown, so code blocks, links and lists display properly.

```json
[
  { "label": "Download dataset", "done": false, "detail": "Fetch the raw CSVs into ./data." },
  { "label": "Run migration", "done": false, "detail": "Apply pending migrations, then verify schema." },
  { "label": "Build project", "done": false, "detail": "" },
  { "label": "Run tests", "done": false, "detail": "" }
]
```

`detail` is optional - an item without it (or with `""`) shows "(no detail)".

### With a custom name

Wrap the array in an object and add `name`. The app shows `Feature X rollout`; the file stays `<id>.json`:

```json
{
  "name": "Feature X rollout",
  "items": [
    { "label": "Analyse requirements", "done": true },
    { "label": "Implement feature", "done": false }
  ]
}
```

### With notes (markdown)

`notes` is where you record what was actually done - the fix, findings, a snippet, a link. The `\n` are
literal newlines inside the JSON string:

```json
{
  "label": "Fix the upload 400",
  "done": true,
  "notes": "Root cause: storage-account firewall blocked the local IP.\n\n```sql\nselect top 5 * from dbo.uploads order by created_date desc;\n```\n\nFix: added the IP in the portal. Ref: [task 4531](https://dev.azure.com/.../4531)."
}
```

### As you finish each item

Rewrite the file with that item's `done` set to `true` (keep the others, and any `name`/`notes`, as they are):

```json
[
  { "label": "Analyse requirements", "done": true, "detail": "Read the ticket, list acceptance criteria." },
  { "label": "Implement feature", "done": false, "detail": "Write the code in src/feature.py." },
  { "label": "Write tests", "done": false, "detail": "Cover the new paths in tests/test_feature.py." }
]
```

When the last item in that checklist flips to `true`, the human hears the sound (if that checklist is the one
currently on screen).

## Rules and notes

- **One file per task/job**, named by its id. Drop as many `*.json` files in `checklists/` as you like.
- **Edit in place, do not delete the file.** Rewrite the whole array (or `{ name, items }` object) each time
  with valid JSON.
- **Keep `label` text stable** for a given item across updates - only change its `done` flag.
- **Preserve `name`.** It is SHARED and user-editable: the human can rename a checklist in the app, which
  rewrites this field (never the filename). Read the current name and keep it on every rewrite; don't be
  surprised if it changed between your reads, and only change it when explicitly asked. An empty/absent name
  just means the app shows the filename stem.
- **Treat `notes` as APPEND-style and SHARED.** Read the current `notes`, add to it (don't clobber earlier
  notes), and don't be surprised if the human edited it. Use it when you complete or make progress on an item
  so the record isn't lost. It is markdown, so fenced code blocks (```` ``` ````) and links (`[text](url)`)
  are preserved.
- **Only set `done: true` when the task is actually complete.** The tick is a real signal to the human.
- The app tolerates a mid-write / invalid file: it keeps showing the last good state until the next valid read.
- Progress bar, percentage, and completion sound are **per active checklist** (the one on screen). The chime
  **re-arms** if an item goes back to `false`, so the same file is reusable for the next run. Switching TO an
  already-complete checklist does not re-chime.
- You may set or change an item's `detail` at any time; the detail view and Detail panel re-read it live.
- An empty `checklists/` folder shows a "no checklists" message and never plays the sound.

## Projects

Checklists can be grouped into projects by putting them in a subfolder of `checklists/`:

- `checklists/<project>/<id>.json` is a checklist in the project `<project>` (the folder name is the project).
- A plain `checklists/<id>.json` (no subfolder) still works and shows at the top of the sidebar, ungrouped,
  above the project headers.
- An id only has to be unique within its project, so `checklists/sc/build.json` and
  `checklists/xtuko/build.json` are two different checklists.
- If the work belongs to a project that already has a folder, write into that folder rather than making a new
  one. Everything else (the JSON format, ticking, `name`/`notes`, the chime) is identical for a checklist in a
  project.

In the sidebar each project is a header with its checklists indented beneath it. Press `Enter` on a project
header to collapse or expand it (`Enter` on a checklist still opens it); collapsed projects persist to
`config.json` as `collapsed_projects`.

## Running the viewer (human)

The human launches the viewer once, then leaves it open while agents work:

```zsh
checklist-app
```

Alias: `checklist-app` -> `/home/synju/Projects/python/checklist-app/.venv/bin/python
/home/synju/Projects/python/checklist-app/checklist_app.py`

### Controls

The focused panel shows a green border; `Tab` / `Shift+Tab` cycle focus between the visible panels.

- `Ctrl+L` - show/hide the Checklists sidebar
- `Left` / `Right` - switch between checklists
- Checklists sidebar (focused) - `j`/`k` or arrows move and switch the active checklist live; `Enter`/click
  selects
- Checklist (focused) - `j`/`k` or arrows move the cursor; `Space` toggles the highlighted item; click the
  **checkbox** to toggle it, or the row to just select it; `Enter` opens the inline detail view, `Escape`
  returns; `PgUp`/`PgDn` move half a page
- Detail / Notes panels (focused) - `j`/`k` or arrows scroll
- Drag the `┃` / `━` dividers with the mouse to resize the sidebar / detail / notes panels (sizes persist)
- `s` - stop a playing completion chime
- `q` - quit

Leader key `Ctrl+G`, then:

- `w` - checklist switcher (pick or delete a checklist)
- `o` - context actions for the focused section: on the sidebar, Rename / Delete Checklist; on an item, Edit
  Item / Delete Item (the Progress panel has none)
- `c` - Config menu (sound files + enables, **Theme**, sidebar width, detail/notes heights; `h`/`l` or arrows
  adjust the numbers)
- `d` - show/hide the Detail panel (the highlighted item's `detail`, as markdown)
- `n` - show/hide the Notes panel (the highlighted item's `notes`, as markdown)
- `f` - fullscreen the focused section (toggle)

Panel visibility, sizes, the sound settings, and the chosen theme persist to `config.json`.

### Sound

Sounds live in the `sounds/` subfolder (`.wav`/`.mp3`). There are two, each chosen in the Config menu
(`Ctrl+G c`) with its own enable toggle:

- the **completion chime** - plays once when the active checklist is finished;
- the **tick sound** - plays when an **agent** ticks an item, not on the human's manual `Space`/click toggles
  (and a delete that happens to complete a list does not chime).

On WSL, mp3 playback needs a reachable player (`ffplay`/`mpg123`); if none works, the app skips the sound
silently rather than crashing.

### Theme

The Config menu (`Ctrl+G c`) has a **Theme** row. Selecting it closes Config and opens a theme picker over the
app, listing the custom `checklist-default` (the app's original look) plus Textual's built-ins - nord, dracula,
gruvbox, catppuccin-*, tokyo-night, monokai, flexoki, textual-dark/light, ansi-*, and more (~22 in all). In the
picker, `j`/`k` preview a theme live (the app reskins behind the picker), `Enter` applies and persists it, and
`Esc` reverts to the previous theme.

Switching themes fully reskins everything - panels, borders, the selection/cursor highlight, the progress bar,
scrollbars and the modals. The modals now show the app behind them through a light translucent overlay, so the
live preview is visible while the picker is open. The chosen theme is saved to `config.json` as `"theme"`
(default `"checklist-default"`).
