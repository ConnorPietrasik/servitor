# Per-board mechanics

Field-verified against real applications. Read the section for the board you are
on. `$PW` is `playwright-cli -s=<name>` — the browser skill's attach sets it. "Real click" / "real keystrokes" means
`click` / `type` (trusted input); `fill` and `eval`-driven writes are **not**
keyboard input and some frameworks will not commit them.

The general traps — refs going stale across re-renders, off-viewport controls,
dependent fields, cross-origin iframes, autocomplete popups that live outside the
page — are in the **browser** skill's `references/browser-cli.md`; every board
below hits at least one of them.

This file is hand-written strategy; narrower facts a session verifies land in
the library at `lib/jobs/apply/learnings/<host>.jsonl`. When the two describe
the same fact, fix this file.

## Workday CXS (myworkdayjobs.com)

- **Start Your Application dialog**: "Autofill with Resume" / "Apply Manually" /
  "Use My Last Application" open **no** file chooser — `setInputFiles` on them
  fails; they navigate. Signed-out step 1 is Create Account / Sign In: hand that
  to the human, never touch credentials. The real resume upload is the "Select
  file" button on the resume step *after* sign-in (a hidden `input[type=file]`
  lives there — `run-code "(page) => page.setInputFiles('<sel>', '<abs pdf>')"`,
  path under `outbox/jobs/<slug>/`). The parse pre-fills name / city / state /
  zip / phone / websites; **street address is not parsed** — type it.
- **Self Identify (CC-305 disability) date spinbuttons** reject the native setter
  + synthetic `input`/`change`/`blur` (display updates, save fails with "The field
  Date is required and must have a value"): `click` the month field,
  `press Control+a`, `type` the digits — focus auto-advances month → day → year.
- **Dropdowns** (Select One question buttons, phone device type, EEO selects):
  `click` opens the listbox; if options are missing from `find`, read the visible
  `[role=listbox]`'s leaf text with `eval` and commit with
  `eval "(el) => el.click()" <option-ref>`. Allow ~1.5 s for options to render
  (`eval` an async function with a `setTimeout` promise). Verify by re-reading the
  button's text.
- **Work/education collection rows**: the container is the ancestor of the row's
  `h5` (`Work Experience N` / `Education N`) that holds 4+ inputs. Input order —
  work: `[title, company, location, current-here checkbox, fromM, fromY, (toM,
  toY if not current)]`; education: `[school, hidden degree ID, field of study,
  GPA, fromY, toY]`. Native setter + `input`/`change` works on all of these (the
  CC-305 dates above are the exception).
- **Searchable pickers (Skills, education Field of Study)**: do not improvise.
  `<skill>/scripts/workday-picker-add.mjs` is a page-side helper — its entire
  contents are one `() => {}` body, so install it once per page load with
  `eval "$(cat <skill>/scripts/workday-picker-add.mjs)"` (re-run after any
  reload), then one call per item:
  `eval "() => window.__wdAddSkill('Exact Taxonomy Name')"`,
  `eval "() => window.__wdAddFos('Exact Taxonomy Name', 'Education N')"`,
  `eval "() => window.__wdChips()"`. Statuses: `ok` / `auto-committed` (single
  match) / `already-present` / `not-in-results` + `rendered[]` (pick the exact
  name from `rendered` and retry — never auto-pick a near-match) /
  `verify-failed` / `no-row` / `no-input` / `no-dropdown`. It owns the hard-won
  mechanics (Enter-keyed search, the 5–8 s network wait, the virtualized scroll,
  the inner checkbox commit) — do not reinvent them.
  Removing a chip: `eval`-focus the exact-text chip in the last
  `ul[role=listbox]`, then `press Delete`; verify absence.
  Taxonomy names differ from profile phrasing ("C++ Programming Language",
  "Microsoft Windows", "Structured Query Language (SQL)") and ranking varies
  between runs — match exact full names, and probe an unfamiliar skill with one
  call first. Record the names that worked (`learning.md`).
- **Verify saves**: after Save and Continue, `$PW requests --filter
  "/(validate|package)/"` and check for 400s (`request <n>`,
  `response-body <n>`) before trusting the UI.

## Greenhouse (job-boards.greenhouse.io)

- **No prefill** from the resume upload (waited 20 s: fields stayed empty). Fill
  everything by hand; resume-upload-first is still the ordering rule.
- **react-select comboboxes** (country / location / self-ID): real keystrokes
  only (`click`, `press Control+a`, `press Delete`, `type`). Read the **last
  visible** `[role=listbox]` — the country listbox stays mounted behind the
  location one. The focused option carries `select__option--is-focused` (not
  `is-selected`), and **the first match is focused by default**: `ArrowDown` moves
  to the *second*. Always confirm the focused option before `press Enter` (this
  cost one wrong city: "Las Milpitas, Mexico"). Fix = the Clear-selections button,
  retype, check focus, Enter.
- **Fields appear after dropdown answers** — answering Hispanic/Latino renders a
  "Please identify your race" field. Re-snapshot after each self-ID answer.

## Phenom Career Connect (phenompeople.com sites, e.g. careers.vituity.com)

- **Address block is dependency-locked**: a real `click` on State/Province unlocks
  the "Region" county dropdown and makes "City" usable; then pick the county. Never
  hand-type Region or strip its `required`.
- **Zip/Postal Code** is its own autocomplete: `type` the zip, then click the
  returned suggestion (it carries city / county / state / country).
- **Step advance**: `Continue` POSTs to `/applySubmit` and a `200` does **not** mean
  the step advanced (the same endpoint serves zip lookups). `$PW requests
  --filter /applySubmit/` *and* re-snapshot to confirm the `step`/`stepname` in the
  URL changed.
- **JS fills can fail to commit to React state, silently**: native setter +
  synthetic events update the DOM (and your read-back) while the *old* pre-filled
  value is what submits. Text inputs/textarea: real keystrokes (`click`, `press
  Control+a`, `type`, `press Tab`). Selects: JS commits only if you wait ~400 ms
  per change — a synchronous batch reverts. **The Review step is the authoritative
  check**: it renders server-side values, not your DOM.
- **Education From/To are year-only pickers** (react-datepicker year grid): typing
  MM/DD/YYYY is ignored. `click` the input to open the grid (JS `focus()` does not
  stick), then `eval "(el) => el.click()"` on the `.react-datepicker__year-text`
  cell.
- **The resume parse pre-fills noise**: duplicated education rows and a
  multi-dozen-item skills blob of fragments ("Unit", "E2E", "HR") — audit it and
  replace the skills field with the resume's curated list.

## Breezy (breezy.hr)

- **Forms auto-fill** from the saved breezy profile (work history, education).
  Audit every entry against profile.yaml and correct in place (seen: a course name
  as Field of Study, missing summary detail, a concrete end date on a "present"
  role).
- **Resume upload**: the "Upload Resume" link is decorative; the real field is
  `input#main-attachment[type=file]`. `run-code "(page) =>
  page.setInputFiles('#main-attachment', '<abs pdf>')"`. Success = the link says
  "Attached" and the input has `ng-valid`.
- **Dates** (`input.input-date[type=date]`): one `eval` that sets each with the
  native setter + `input`/`change`/`blur` and **returns the values array** to
  verify. Order = work (start, end) then education (start, end); re-enumerate after
  any add/delete-row click.
- **"+ Add Position/Education"** appends an empty row — delete the unused empties
  (they fail validation).
- Verify by `:checked` state and zero `.ng-invalid` before review. **Salary** wants
  number + currency + frequency from `form_defaults.salary`. No confirmation number
  is issued — don't hunt for one.

## Ashby (jobs.ashbyhq.com)

- **No draft persistence**: navigating away loses the whole form; recovery is a
  full refill. Keep the URL from the first `tab-list` and restore with `goto`.
- **Stale refs are catastrophic here** (nothing to recover from): re-`snapshot`
  immediately before any ref interaction after rows are added or edited — or drive
  the form with `eval`/`run-code` so no ref is involved.
- **JS-driven fill** (prefer it for the long dynamic form): native value setter on
  the prototype + `input` + `change` (bubbles). Native `<select>`: same pattern,
  but **month option values are numeric `1`–`12`** — `'September'` is silently
  rejected (the value bounces); dump `o.value` first. School autocomplete:
  `eval "(el) => { el.click(); el.focus(); }"`, `type` real keystrokes, wait
  ~2.5 s, read the `[role=listbox]` options with `eval`, confirm the first is the
  school you want, then `press ArrowDown` + `press Enter`. "+ Add Education" and
  Yes/No buttons take a plain JS `.click()`; verify by counting row inputs
  (`input[placeholder="Search schools..."]`). **Read every row back and throw on
  mismatch** — one silently wrong row sails through.
- **The end-year `<select>` detaches when the end month is set** (options
  re-render constrained to ≥ start year): a ref snapshotted before that fails with
  "did not become interactive". Set the end selects last, via JS, or re-snapshot
  after the end month.
- **EEO radios**: label text includes the long description ("American Indian or
  Alaska Native (Not Hispanic or Latino) - A person having origins…") — match with
  `startsWith`, not equality. IDs contain dashes, so `querySelector('input#…')`
  throws; use `getElementById`. **Checked state can silently revert after a later
  re-render** — re-verify all radios/toggles immediately before submission.
- **Yes/No buttons expose `aria-pressed`** (the snapshot shows `pressed`) — the
  reliable programmatic check.
- **Uploads**: `setInputFiles` on the file input's selector (it renders as "Choose
  File"); the per-job resume PDF, by absolute path under `outbox/`.

## iCIMS (careers-<co>.icims.com)

The form is in a **same-origin iframe** (`Iframe "iCIMS Content iFrame"`) — refs
resolve into it, so fill in place (the new-tab workaround is only for
cross-origin frames). Prefer JS-driven fill after the first upload/snapshot; for
locators use `page.frameLocator(...)`.

- **The resume upload pre-fills AND replaces the profile** ("Existing data in the
  form will be replaced" is true): upload **first** (`setInputFiles` on the input
  behind the `"My Computer (Opens new window) … No file chosen"` button), wait
  ~8 s for "Parsing resume, please wait…", then audit everything. Parsed well
  (AMD): name, email, phone (`+1 ***-***-****`), city/zip/country/state, school +
  major from taxonomy, both work rows with titles, cities, month-day-year dates and
  bullet descriptions. **Not** parsed: street address, the required "Highest
  Degree", a second work row's Country/State (`— Make a Selection —` / "No states
  available"), title suffixes (`IT Lead / Receiving Manager` → `IT Lead`), PDF
  line-wrap hyphens in descriptions (`database- backed`). A stray empty education
  row may be left behind — reuse it. Education Day is not required (leave blank);
  work-history Days default to `1`.
- **Custom dropdowns** (Country/State/School/Degree/Major): the submitted field is
  a hidden native `select#<row>_<Field>` (`class="… dropdown-hide"`) whose value is
  a taxonomy **ID** (e.g. `14012`); the visible widget is `a.dropdown-select` +
  `input.dropdown-search` + `div.dropdown-container li[role=option]` matched by
  exact `title`. Visible text = `span#<id>_fakeSelected_icimsDropdown`.
  - Open: JS `a.click()` is a no-op. `click <ref>`, or a full synthetic sequence on
    the `<a>` (`pointerdown, mousedown, pointerup, mouseup, click`, each
    `bubbles, cancelable, view: iframeWin`, `clientX/Y` from
    `getBoundingClientRect()`). Opening auto-focuses the search input.
  - Search: **real keystrokes only** (`type` into the focused
    `input.dropdown-search`) — synthetic `input`/`keydown` do nothing. The list is
    paged (~26 alphabetical items preloaded, the rest AJAX): wait ~2.5–3 s, results
    replace the list. Partial prefixes work (`San Jose State`, `De Anza College`,
    `Network`); a full formal name can return 0. To re-search: native-setter the
    field empty + `input` event, keep focus, `type` again.
  - Commit: a plain JS `li.click()` **works** (sets the hidden select, updates the
    visible text, closes). Verify the hidden select's value and the visible span.
  - Taxonomy quirks (AMD): Degree ≈26 fixed options — `MS`, `BS`, `Associates` (no
    `Certificate`; both a canonical `BS` and an ad-hoc `B.S.` exist — use the
    canonical). Major has `Computer Science`, `Software Engineering`,
    `Mathematics`, `Liberal Arts`, `Computer Networks`; **not** `Systems
    Programming` / `Network Programming` / `Business Programming` — search, take the
    closest clean name and flag it (used: `Programming`, `Computer Networks`,
    `Business Information Systems`).
- **Native selects submit raw numeric codes**: the snapshot shows `value="May"` /
  `"Received"` but the DOM option values are `07` / `28598` (months zero-padded,
  blank `0`; AMD's `IsGraduated`: `28595` In Progress, `28596` Not Received,
  `28598` Received — codes are per-tenant, always dump `o.value` first). Year is a
  text input (native setter + `input`/`change`/`blur`).
- **Collection rows**: education/work fields are prefixed `-1`…`-N` on
  `CandProfileFields.*`; address/phone on `-1_PersonProfileFields.*`; AMD work rows
  are custom `rcf3211-<id>` (3212 Employer, 3213 Title, 3214_Year Start, 3215_Year
  End, 3216 City, 3217 State, 3218 Country, 3219 Description; blank End = current).
  "Add More (X)" is `a[id^=…Button]` with an `onclick` that calls the global
  `showGroup(...)` — call `showGroup` directly through `run-code`/`eval` (≈2 s per
  row; verify by counting the row's selects). Delete buttons are `…Button2_-(n+1)`
  (`hideGroup`). A textContent match finds wrapper DIVs first — target the `a[id]`.
- **Country→State**: State shows "No states available" until Country is set; after
  a JS `li.click()` on Country the State options load and a JS `li.click()` commits.
- **Submit gating**: "Please Enable Cookies to Continue"
  (`div#iCIMS_NoCookiesMessage`) shows while the *iframe's own* OneTrust banner is
  up — accept it inside the iframe (`#accept-recommended-btn-handler`; the outer
  page's `OptanonConsent` does not satisfy the check). Submit may also raise
  **hCaptcha** → hand it to the human.

## SAP SuccessFactors (career4.successfactors.com)

Company career sites (e.g. jobs.supermicro.com) route Apply here; the human signs
in first. The form **prefills from the saved profile, which can be stale** — audit
every section against profile.yaml before review (rows missing entirely, wrong
dates, off majors).

- **Date fields** are `ui5-date-picker-xweb-calendar-widget` (MM/DD/YYYY): `click`
  the textbox, `press Control+a` if populated, `type`, and commit with **`press
  Tab` — never Enter**. Enter in a form text input triggers an implicit submit → a
  `beforeunload` dialog; `dialog-dismiss` keeps the page and the entered data.
- **juic paginated picklists** (`rcmpaginatedselectinput`): JS `input.click()`
  opens the menu, options are `<li>` in the element named by the input's
  `aria-owns`, JS `li.click()` commits (verify `input.value`). Long lists (countries,
  majors) paginate and synthetic `input` events do **not** filter — `type` a prefix
  with real keystrokes, then click the matching `li`.
- **Row order**: Add appends a blank row. To insert mid-list, remove the trailing
  rows, add in the desired order, refill.
- **Salary expectation** wants a plain number ("$95,000" → "Invalid number.").
- **Submit**: plain buttons at the bottom. If a click reports "did not become
  interactive" on a **stale** submit-button ref, check the page title *before*
  retrying — the click may have landed (double-submit risk). Success = title
  "Successfully Applied to <job>" + "Your application has been sent." (no ref
  number).

## Oracle HCM Candidate Experience (<tenant>.fa.us2.oraclecloud.com)

- **Grid comboboxes** (school, month, year, country, license/cert taxonomy): real
  `click` opens the grid, `type` filters, then a JS pointer sequence
  (pointerdown/mousedown/pointerup/mouseup/click) on the **visible row's** gridcell
  commits. Synthetic `input`/`change` sets the display text only and **never
  commits** — the field looks filled and saves empty. Read back every combobox.
- **Multi-select listboxes** (`cx-multi-select`, the location pickers): search is
  **prefix-based** ("Santa Clara" → nothing; "US-Santa" → 1 hit). JS click toggles
  `aria-selected`; the selection commits only when the list **closes** (a real click
  outside), and the input keeps showing the stale filter until then. Committed value
  = `.cx-multi-select-pill__value-text`.
- **Hidden checkboxes** (`input-row__hidden-control`): click the visible label
  wrapper (`.input-row--checkbox label.apply-flow-input-checkbox`) with the JS
  pointer sequence; verify `checked` on the hidden input.
- **Add/edit dialogs** (Add Education / Add License): the edit form is
  `document.querySelectorAll('form')[1]` (nested in the main form); the NEW row's
  save button is named after the section ("ADD EDUCATION"), editing a row shows
  "SAVE". Text fields (major, gpa, minor) accept the native setter + events; the
  dialog's comboboxes do not.
- **Timeline items**: Edit/Delete render on hover only — a synthetic `mouseover` on
  the item's content div triggers them. Verify a save by reading each card's
  `.beautiful-timeline-item__info` text.
- **Import**: never click "IMPORT PROFILE AGAIN" after manual fixes — it overwrites
  them. The initial import also silently empties the street address; re-enter it.
- **Re-render lag**: a read-back ~1 s after Remove/attachment actions can still show
  the old state — re-verify on a fresh snapshot before re-uploading.
