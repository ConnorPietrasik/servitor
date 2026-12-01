# playwright-cli against this session's browser

Every fact here was measured against a real Chromium over CDP.
`<pw>` means `playwright-cli -s=<name>` (the name `scripts/browser-attach.sh` prints).
Sessions are keyed to the **workspace**, so run every browser command from the session
workdir.

## The shape of a reply

Most commands print `### Ran Playwright code` (the call it resolved — read it, it
tells you which element your ref actually meant), then `### Page` (URL + title),
then a snapshot or `### Result`. `--raw` gives just the value (pipe it to
`node`/`jq`); `--json` wraps everything. Auto-named output lands in
`.playwright-cli/` in the workdir; pass `--filename` when the output is part of
the record.

## Snapshots and refs

- `<pw> snapshot` prints the aria tree with `ref=eNN`. **Refs belong to that
  snapshot generation** — after any re-render (rows added, dependent options,
  step change) take a fresh one before clicking a ref. A stale ref can resolve to
  a *different* element and the click will "succeed" on the wrong thing.
- `snapshot --depth=4` first on a long page; `snapshot <ref>` or
  `snapshot "#container"` for a subtree; `--boxes` adds viewport CSS px boxes
  (useful when a control is below the fold).
- `find <text>` / `find --regex "/sign (in|up)/i"` searches the snapshot and
  returns matches with context — prefer it to pulling a 5 000-line snapshot into
  context. `--max-results=N`, `--filename=f` to keep the hits.
- Custom listboxes usually DO appear in this snapshot (it is Playwright's own
  aria tree, not the browser's truncated one). Where a board still hides its
  options (portal + `aria-hidden`, canvas), read them with `eval`.

## Input: the one distinction that matters

`fill <ref> <text>` sets the value and fires `input` **only** — measured: no
`keydown`, no `keyup`. Anything whose React/Vue state commits on keyboard input
(comboboxes, date pickers, "type to search") will look filled and submit the old
value.

`type <text>` takes **no target**: it is `keyboard.type` into the element that
has focus, and it produces real key events (measured: `keydown` + `input` per
character). The pattern for a framework-sensitive field is therefore

```
<pw> click <ref>            # real, trusted click → focus
<pw> press Control+a
<pw> press Delete
<pw> type "Seattle"
<pw> press Tab              # blur / commit
```

`select <ref> <value>` is `selectOption` with the **raw option value**, not the
label — measured: `select e9 9` works, `September` would be silently rejected on
a board whose month values are `1`–`12`. Dump the values first:
`eval "(el) => [...el.options].map(o => [o.value, o.text])" <ref>`.
`check`/`uncheck`, `click`/`dblclick`, `hover`, `drag`, `press`, `mousemove`,
`mousewheel` all behave as real input.

Before clicking anything below the fold, scroll it in — a click on an
off-viewport control can report success and do nothing, and a checkbox can accept
the click and silently not toggle:
`run-code "(page) => page.locator('button:has-text(\"Continue\")').scrollIntoViewIfNeeded()"`,
then a fresh snapshot, then click, then verify state in the DOM.

## JavaScript

- `eval "() => …" [ref] [--filename=f]` — the argument is a *function*; it must
  `return` a value. `--raw eval` prints bare JSON, which is what you want when
  parsing. `--filename` writes the result to a file (that is how the posting text
  gets to `capture-posting.mjs --from-file` without passing through context).
- `run-code "(page) => …" [--filename=f]` — a Playwright snippet invoked with one
  argument, `page`. This is the escape hatch for anything the flat commands cannot
  do: `page.waitForResponse`, `page.on('dialog')`, frame locators,
  `page.bringToFront()`, custom read-back loops. `--filename` loads the code from
  a file — that is how the bundled helpers are used.
- Open shadow roots are pierced by locators; **closed** ones are not — for a
  closed root, walk from the host element with `eval`.
- Same-origin iframes are transparent to `eval`, but a Playwright locator needs
  `page.frameLocator(...)`: `run-code "(page) =>
  page.frameLocator('#icimsframe').getByRole('textbox', {name:'City'}).fill('…')"`.

## Uploads

`setInputFiles` is the reliable path and it works on a **hidden** input —
measured on `input[type=file]` with `hidden`: no actionability wait, `change`
fires, the parse starts.

```
<pw> run-code "(page) => page.setInputFiles('#main-attachment', '/abs/path/resume.pdf')"
```

Absolute paths only. This retires the old "make the hidden input visible,
re-snapshot, upload to its uid" workaround.

`<pw> upload <abs files…>` works **only with a file chooser already open**
(measured error: `upload requires an open file chooser`). So: click the control
that opens the chooser, then `upload`. Playwright intercepts the chooser, so no
native dialog appears — but the open chooser **blocks the page**: every other
command answers `… is blocked by an open File chooser; run upload first` until you
resolve it. If an upload fails for another reason, resolve the chooser (upload
the file, or `run-code "(page) => page.once('filechooser', fc => fc.cancel())"`
*before* clicking), never walk away from it.

## Dialogs

A blocking dialog is surfaced, not swallowed: the command fails with
`… is blocked by an open "alert" dialog with message "…"; run dialog-accept or
dialog-dismiss first`, and every later reply repeats `### Modal state` until it is
handled. `<pw> dialog-accept [prompt text]` / `dialog-dismiss`, then re-snapshot.
Page and form data survive the dialog.

## Tabs

`tab-list`, `tab-new [url]`, `tab-select <index>`, `tab-close [index]`.
`tab-select` changes *your* context only — to raise the tab in the human's viewer
(and keep it there while they watch): `<pw> run-code "(page) =>
page.bringToFront()"`. `goto <url>`, `reload`, `go-back`, `go-forward`;
`resize <w> <h>`.

`goto` refuses the `file:` protocol ("Access to \"file:\" protocol is blocked"):
to see a locally built page — a resume you just assembled, the posting html you
captured — render it with `lib/jobs/apply/resume/render-pdf.sh` and read the pdf,
dont start a web server to preview your own files.

Two things about the human's side of the glass: the viewer is the *display*, so
it shows whichever tab is in front, while your `$PW` context is whichever tab
you last `tab-select`ed — when those differ you are working on a screen the
human is not watching. And the app keeps a second DevTools connection open on
your browser when a viewer asked for live frames: it only watches (no input, no
navigation), it never takes a tab from you, and it follows your newest tab — so
`bringToFront` after switching is also what keeps their header thumbnail honest.
Nothing you do conflicts with it; do not try to close it.

## Evidence

- `screenshot --filename outbox/jobs/<slug>/review-<step>.png [--full-page]` —
  the review gate and the confirmation page.
- `requests [--filter "/applySubmit|validate/"] [--all] [--static] [--clear]`,
  then `request <n>`, `request-body <n>`, `response-body <n>` — this is how you
  prove a step actually saved instead of trusting the UI (a `200` from a shared
  endpoint is not a step advance; check the status *and* re-snapshot the step).
- `console [warn|error] [--all] [--clear]` — the page's own errors, cheaper than
  reading the network for a JS failure.
- `tracing-start` / `tracing-stop`, `video-start app.webm` / `video-stop` — a
  trace of a contested application is worth its bytes when a value goes missing.
- `generate-locator <ref>` — prints the Playwright locator for a ref. When you
  learn a selector worth keeping, record the locator, not the ref.
- `state-save cookies.json` / `state-load` — cookies + storage as one file. This
  is the human's tool for refreshing logins, not yours; do not move storage
  between sessions on your own initiative.
- `pdf` is **headless-mode only** — against this headed browser it fails. Render
  PDFs with `lib/jobs/apply/resume/render-pdf.sh`.

## Sessions

`attach` once (`scripts/browser-attach.sh`); attached browsers are never
auto-detached, so a long human detour is safe. `<pw> list` shows sessions;
`kill-all` clears a wedged daemon; `detach` leaves Chrome running for the human.
Never `close` mid-application unless the human asks — it kills their window too.
An unexpected `The browser '…' is not open` means the daemon died or you changed
workspace: `cd` back to the workdir and re-`attach`.

`drop <ref> --data "text/plain=…"` dispatches real drag events but delivers
nothing unless the target `preventDefault()`s `dragover` — measured as a silent
no-op on a plain listener. Where a board's add-control wants a drop, use the
board's own verified helper (`scripts/workday-picker-add.mjs`) rather than
assuming `drop` works.
