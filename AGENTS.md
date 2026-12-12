# AGENTS.md

Guidance for AI coding agents (and humans) working in this repository.

## Project overview

`calibre-onedrive-sync` is a **calibre 9** plugin that syncs a calibre library
with a folder in OneDrive. It talks to **Microsoft Graph** with OAuth 2.0's
**device-code flow**. The local OneDrive desktop client is not required; the
selected folder must be in the user's own OneDrive (`/me/drive`).

A calibre zip registers exactly **one** `Plugin` subclass, so the zip declares a
single **interface action** (`OneDriveSyncAction` in `src/__init__.py`).

Hard product constraints:

- **No password handling, no cloud SDK.** Authentication is delegated to
  Microsoft's device-code flow. Only a refresh token is persisted; the
  short-lived access token stays in memory. Never add `requests`, MSAL, or any
  other third-party runtime dependency.
- **Graph access is folder-scoped by behaviour.** The app requests delegated
  `Files.ReadWrite.All`, but the plugin must only touch the folder the user
  selected — and only its **direct children**; subfolders are never entered.
- **Everything is manual — with one documented exception.** No scheduler,
  startup sync or background timer may be introduced. Uploads, downloads, scans
  and clean-ups only run from an explicit toolbar click or a button in the review
  window. The single automatic path is the **add-books hook**
  (`gui/library_watch.py` → `SyncEngine.upload_books`): a book calibre has just
  *created* is uploaded on its own, in a calibre job, and the user can switch
  that off with `Settings.auto_upload_new_books`. Nothing else may ever start by
  itself.
- **Runtime dependencies are calibre-bundled only.** `pytest`, `pytest-cov` and
  `ruff` are dev/CI-only and must never be imported by plugin runtime code.
- **Never sync a library into itself.** The plugin works remotely, but keep the
  invariant that the target is a dedicated OneDrive folder, never the calibre
  library folder.

## Repository layout

```
.
├── pyproject.toml                 # pytest/coverage + ruff + packaging config (version source of truth)
├── package.json                   # dev-only commitlint tooling
├── commitlint.config.ts           # Conventional Commits rules
├── build.py                       # builds/validates dist/onedrive-sync.zip (stdlib only)
├── build/sync_version.py          # mirror pyproject version into src/common/version.py
├── src/                           # plugin source; its CONTENTS become the zip
│   ├── __init__.py                # OneDriveSyncAction (InterfaceActionBase) — must sit at zip ROOT
│   ├── plugin-import-name-onedrive_sync.txt   # calibre import-namespace marker
│   ├── common/                    # calibre-independent, unit-testable logic
│   │   ├── auth.py                # access-token cache + refresh-token store
│   │   ├── auto_upload.py         # queue of newly added books awaiting upload
│   │   ├── config.py              # persistent settings + token storage
│   │   ├── defaults.py            # shared public app ID
│   │   ├── errors.py              # typed plugin errors
│   │   ├── graph.py               # Microsoft Graph client (drives, children, upload/download)
│   │   ├── http.py                # urllib transport with test seams
│   │   ├── i18n.py                # shared `_` translation hook
│   │   ├── index.py               # calibre-onedrive-index.json format + builder
│   │   ├── log.py                 # logger factory
│   │   ├── models.py              # dataclasses shared by the layers
│   │   ├── oauth.py               # device-code + refresh flows
│   │   ├── progress.py            # transfer speed + remaining-time estimates
│   │   ├── reconcile.py           # local/remote book matching for the review UI
│   │   ├── state.py               # SQLite import/export/book-link state
│   │   ├── sync.py                # flat import/export/scan engine (network injected)
│   │   └── version.py             # runtime version mirror (release-please-managed)
│   ├── gui/                       # calibre/Qt layer (guarded imports)
│   │   ├── action.py              # InterfaceAction wiring
│   │   ├── auth_dialog.py         # device-code sign-in dialog
│   │   ├── config_widget.py       # configuration dialog
│   │   ├── folder_picker.py       # Graph-backed OneDrive folder browser
│   │   ├── library.py             # DB identity/adapter + add/update format + identifiers
│   │   ├── library_watch.py       # calibre DB listener for newly created books
│   │   ├── review_dialog.py       # matching window (bulk actions + row upload/download/delete)
│   │   └── sync_job.py            # ThreadedJob (index/scan/apply/task) + GUI-thread marshalling
│   └── resources/images/          # toolbar icon
├── tests/                         # pytest suite (imports the package from src/)
└── .github/                       # workflows, release-please, dependabot
```

## Golden rules

1. **Keep testable logic out of the Qt/calibre layer.** Anything unit-testable
   belongs in `src/common/`. `src/gui/` uses guarded imports so the package
   stays importable without calibre/Qt installed (see `tests/*_shims.py`).
2. **Do not hand-edit the version.** `pyproject.toml` (`[project].version`) is
   the release-please source of truth; `src/common/version.py` is the runtime
   mirror, kept in sync by `build/sync_version.py` and by release-please via the
   `# x-release-please-version` marker. Run
   `python build/sync_version.py --check` if unsure.
3. **The plugin `__init__.py` must remain at the zip root.** `build.py` zips the
   *contents* of `src/` so calibre resolves imports as
   `calibre_plugins.onedrive_sync.*`. Zipping the `src/` folder itself breaks
   the plugin.
4. **Only one `Plugin` subclass may be declared** in `src/__init__.py`.
5. **Runtime deps = calibre only.** No third-party imports in `src/`; use the
   standard library and calibre's bundled modules.
6. **Mark user-facing strings with `_()`** at the point of use; never bind the
   result to a module constant at import time.
7. **All network access goes through `common.http`.** Keep the injectable
   `transport` / `downloader` / `_open` seams so tests never touch Microsoft; do
   not call `urllib` directly from the engine or GUI. Every transport failure
   (timeout, reset, refused connection) is normalised into `HttpError(status=0)`
   so the OAuth and Graph layers can retry it. Throttling (`429`) and transient
   `500/502/503/504` responses use bounded exponential backoff + jitter and honour
   `Retry-After`; retries stay method-aware (no blind POST/new-file rename PUT,
   guarded `If-Match` PUT only). Chunk uploads resume from `nextExpectedRanges`
   or session status. Downloads stream to `.part` with cumulative progress +
   optional size verification, then `os.replace`; partials are cleaned and never
   double-count bytes. The redirect handler there restores
   the bearer token for Microsoft storage hosts, because OneDrive answers
   `/content` with a `302` to `*.files.1drv.com` and Python drops the header
   cross-host; redirects outside `REDIRECT_TRUSTED_SUFFIXES` lose it.
8. **GUI-thread rule.** Long sync work runs in a `ThreadedJob`. Adding books to
   the calibre DB must happen on the GUI thread via
   `MainThreadBookAdder`; never call the calibre API from the worker.
9. **Jobs stay cancellable.** Every job is created with `killable=True` and the
   engine checks `should_abort` between files/books. calibre marks a killed job
   `failed=True` without an exception and skips the callback for a job killed
   while still queued, so the action treats `job.killed`/`abort.is_set()` as a
   cancellation and releases dead job references lazily. Never report a
   cancellation as a sync failure.

## How to build

```bash
python build.py            # creates/validates dist/onedrive-sync.zip
python build.py --install  # ... and installs it into calibre
```

`build.py` asserts the zip ROOT holds `__init__.py` + the import-name marker,
and that no `src/` prefix or bytecode leaks into the archive. Install manually
via *Preferences → Plugins → Load plugin from file*.

## How to test & lint

```bash
pip install -e ".[dev]"
ruff check src tests build build.py
ruff format --check src tests build build.py
pytest
pytest --cov --cov-report=term-missing   # required: 100 % statement coverage
pytest --mcdc onedrive_sync.common --mcdc onedrive_sync.gui \
    --mcdc-fail-under 100               # required: 100 % MC/DC (DO-178C)
```

`tests/conftest.py` registers `src/` as the `onedrive_sync` package and injects
headless calibre/Qt stand-ins so the GUI modules can be imported and tested
without calibre installed. CI additionally uploads `coverage.xml` to Codecov
and `mcdc.json`/`mcdc.html` as the `mcdc-evidence` artifact.

MC/DC is a second merge gate, measured by the `mcdc-coverage` pytest plugin
(dev/CI only, pinned to a commit — never a plugin runtime import) over
`onedrive_sync.common` + `onedrive_sync.gui`. A condition counts only when a
test pair shows it independently affecting its decision (masking MC/DC). When a
condition genuinely cannot be covered, exclude it with a trailing pragma on the
decision node's first line — `# pragma: no mcdc: constant|degenerate|unreachable`
— and document which of the three reasons applies (see CONTRIBUTING.md →
"MC/DC"). Prefer a behaviour-identical restructure over a pragma whenever the
real condition is coverable: turn `X or CONST` fallbacks into `if not X:`
statements and add a test for each side. The zip-root `src/__init__.py` is
outside the scope: it is decision-free wiring by design.

Coverage is a merge gate: `[tool.coverage.report].fail_under = 100` makes
`pytest --cov` fail below 100 %, `codecov.yml` requires no decrease vs. the
base branch (project) plus coverage of new lines (patch), and the
`main-protection` ruleset makes **`codecov/patch` a required status check** — a
PR that does not cover its own changed lines at 100 % cannot merge
(`codecov/project` is not required, Codecov only posts it when it has a base
report to compare against). To check patch coverage locally, run
`pytest --cov --cov-report=xml` and look up the added lines of the diff in
`coverage.xml`; `0` hits means the line needs a test.

`tests/test_scale.py` covers direct-id matching and index-write batching; its
1k/10k/50k timing cases require `ONEDRIVE_SYNC_BENCHMARKS=1`.
`tests/test_live_smoke.py` is skipped unless `ONEDRIVE_SYNC_LIVE_TESTS=1`, a real
calibre/refresh token and an empty disposable OneDrive folder are supplied. It is
never part of CI; see `CONTRIBUTING.md` for the safety protocol.

## Commit & release conventions

- Commits and PR titles **must** follow
  [Conventional Commits](https://www.conventionalcommits.org/) (`feat:`, `fix:`,
  `chore:`, `ci:`, `docs:`, `refactor:`, `test:`…), enforced by commitlint.
  Run locally with `npm ci && npx commitlint --from main --to HEAD`.
- One feature per PR, **squash-merge only** into `main`; never push to `main`.
- `feat:` → minor bump, `fix:` → patch bump, `feat!:`/`BREAKING CHANGE:` →
  major.
- Every PR/push runs `ci.yml`: ruff lint/format, `pytest` with coverage uploaded
  to Codecov, `build/sync_version.py --check`, and `python build.py` with
  ROOT-level artifact validation.
- Merging the release-please PR into `main` creates a **draft** release;
  `release-artifact.yml` uploads the built plugin zip to the draft and then
  publishes it (releases are immutable, so assets cannot be added later).

## Authentication and sync design

- A shared public Entra app ID is bundled as `DEFAULT_CLIENT_ID` in
  `common/defaults.py`; users may override it with their own public client. The
  shared app is personal-account-only and uses the `consumers` authority;
  custom app IDs use `common` and must support personal + organizational
  accounts. Never add a client secret.
- Scopes: `offline_access Files.ReadWrite.All User.Read`. `offline_access`
  yields the refresh token; the access token is cached in memory only.
- `gui.library.library_identity` supplies a stable calibre-library id (UUID,
  canonical path fallback). `common.config.activate_library` selects that
  library's destination/transfer profile in the shared JSON settings.
  `default_state_path(library_id, drive_id, folder_id)` gives the real GUI flow a
  separate, hash-named SQLite store per library+destination; the unscoped
  `state.sqlite` is retained for tests/legacy callers. Calibre book ids must
  never be used across these stores. `library_changed` rebinds the DB listener
  and late writes use captured `CalibreLibrary` adapters, never the new current db.
- `AuthManager` refreshes on expiry and retries one Graph request after a 401.
  `ConfigTokenStore` persists the refresh token (keyring if available, otherwise
  calibre JSON config).
- The folder picker uses a lazily loaded tree for `/me/drive` only; shared drives
  and drive shortcuts are not listed. It is opened **only** when no folder is
  stored yet (setup flow) or when a Graph 404 shows the stored folder is gone;
  the picker is then prefilled through :class:`FolderPickerDialog`'s ``initial``
  argument (the "Current folder: …" top-level entry). A configured folder is used
  as-is. Keep all later requests scoped to the chosen `drive_id`/`folder_id`.
- Exports always go directly into the selected folder. There is no export
  subfolder: `SyncEngine._ensure_export_folder` resolves the selected folder with
  `graph.get_item` and uploads into it.
- `SyncEngine._list_folder` is the only sync-listing path. It streams
  `graph.iter_children` (the list-returning `list_children` remains for UI/legacy
  callers), drops `deleted` items, and does not retain raw Graph pages; recursive
  listing, delta
  links and subfolder traversal must not come back. A folder with no usable
  calibre index gets the safe adopt/review offer first; clear+upload is a second
  explicitly destructive recovery option, never the default. `rebuild_index`
  links existing files and writes only the index, without transferring books.
- Import state stores `(drive_id, item_id)` so remote files are never imported
  twice. Export state stores `(book_id, format)` plus the remote item id so
  updates replace the same file. A scan prunes the links of the selected drive
  whose item id is missing from the listing (and the action clears the calibre
  `onedrive` identifier of those books), so deleting files in OneDrive by hand is
  picked up on the next scan instead of leaving the books marked as linked.
  `StateStore.transaction()` groups export/link records into one commit. Export
  baselines (`all_exports`) preserve local mtime/size and the last uploaded ETag;
  reconciliation uses them for `upload_update`, `remote_changed` and `conflict`.
  Local updates send the listed remote ETag as `If-Match`; conflicts need an
  explicit direction in the review UI. A remote download-update replaces the
  existing calibre format on the GUI thread and refreshes both baselines.
- A downloaded file is renamed in OneDrive the way an upload would have named
  it. `_apply_download` (shared by `download_all` and the review window's
  download rows) calls `_rename_imported` after the book is in calibre: the
  target is `build_export_name` of the imported book's calibre title/authors
  with the file's own extension, sent as a `PATCH` through
  `GraphClient.rename_item`. The import record, the book link, the folder index
  and the window's row are all written with the renamed item. The rename is
  best-effort: an existing target name (Graph 409) or any other Graph error
  keeps the old name and lands in the result's errors — the import itself
  already succeeded, so it is never counted as a failure. The first import record
  is committed immediately after calibre returns the new book id and **before**
  this cosmetic rename, closing the crash window that otherwise imports a second
  copy on the next pass. The review window
  previews the new name on every download row: `_annotate_rename_previews`
  (run by `scan` and `_rebuild_plan`) sets the row's note to
  `rename_preview(title, authors, extension)` — the probed title/authors, the
  file name as title fallback, and `ID` for the book id calibre has not
  assigned yet — and `apply_plan` clears the note once the row is imported.
- Book links are stored twice: in the `book_links` SQLite table for fast
  matching and in the calibre `identifiers` field under the `onedrive` key (web
  URL, or item id when Graph has no URL). The review window persists matches for
  both, and imports/exports save links automatically.
- The index file `calibre-onedrive-index.json` in the selected folder
  (`common.index`) maps `(drive_id, item_id)` and the unique filename to the
  calibre book id, so a scan against a folder filled by an earlier export is
  deterministic. New scoped indexes also carry a SHA-256 `library` fingerprint
  (never the raw local UUID/path) and `folder_id`;
  `BookIndex.belongs_to` rejects another library's baseline. A missing, empty,
  broken or mismatched index is not an error for the scan (it falls back to the
  per-row heuristics), `SyncEngine.index_available()` reports it as absent, and
  the action offers safe adoption or explicit fresh upload.
- **The index is written during the pass, not after it.** `SyncEngine` keeps
  `_index_dirty` (set by `_persist_link` and by a delete) and `_index_item` (the
  file as the listing found it, so a rewrite replaces it in place instead of
  creating `(1)` copies), and `_flush_index` pushes it. Small passes retain the
  book-by-book checkpoint; after `INDEX_DEBOUNCE_AFTER` links, intermediate writes
  are batched by `INDEX_BATCH_SIZE`, while completion and every cancellation path
  force a final write. Closing the window mid-upload must leave a folder that
  describes itself, which is what turns an abort into a pause. A failed write is
  retried with growing gaps (1, 2, 4 books) so a dead endpoint cannot cost one
  request per book; `upload_all` counts the failure, `apply_plan` and
  `download_all` only log it. `clear_backup` resets `_index_item`, because the
  file it pointed at has just been deleted.
- `common.reconcile` builds the review plan. Matching precedence is: an explicit
  link (state or `identifiers["onedrive"]`), then the calibre index (item id,
  then a unique casefolded filename), then filename/title evidence. EPUB/PDF
  metadata read during the scan resolves files with unusual names; one book is
  assigned at most one remote item, and further copies are offered for deletion.
  A duplicate row names the file that is kept (`Duplicate of … (kept)`), so the
  row itself — the file that would be deleted — is unambiguous. Title-only
  scores are capped below the threshold when the file's own metadata names an
  author that matches none of the book's authors (`_score_titles`
  ``author_conflict``) — that is what keeps same-titled series (podcast
  episodes with different guests) from collapsing into one book; a filename
  candidate that names a matching author still scores at full strength.
  Plugin-generated `… (book id).ext` names use a linear direct-id grouping path
  before the fuzzy matcher; cache every computed pair score/rank within a plan so
  conflict-heavy rounds never repeat that work. Keep this fast path ahead of any
  future candidate index. `Settings.remote_metadata_scan` disables full-file
  metadata downloads without changing conservative filename matching.
- The toolbar click flow in `gui/action.py` is: activate the current library →
  `_defer_until_auto_finishes` when needed → `_settings_for` →
  `_prepare_engine` → `_ensure_folder` → `_rebind_destination` after a new
  selection (the stored folder is used as-is; `_pick_folder` → `_remember_folder`
  only when none is stored) → `_open_window`
  (the review window is shown **first**, so every later step is visible) →
  `_check_index` (`start_index_job` runs `SyncEngine.index_available()` off the
  GUI thread) → `_on_index_checked`. An index starts the scan into the open
  window; otherwise `_offer_folder_adoption` proposes a non-destructive scan
  first. Only its *No* reaches `_offer_fresh_upload`, whose explicit *Yes* starts
  the `clear_backup` → `upload_all` chain (`_next_task`) in the open window.
  `_defer_until_auto_finishes` aborts cooperatively, then waits for the automatic
  job callback/watchdog before running one pending manual continuation; never
  start another writer at the abort call itself. A Graph 404 during the check means the
  stored folder is gone: `_reselect_folder` asks for a new one and reopens the
  window. The review window is **non-modal** — `_open_window` uses `show()` and
  the flow ends in `_on_review_finished` (the dialog's `finished` signal), so a
  long transfer keeps running while the user works in calibre or minimizes the
  window (the minimize and maximize buttons are forced on). A second toolbar
  click therefore
  arrives while the window is still open and only raises it (`_focus_window`)
  instead of starting a second flow.
- **Bulk actions run inside the open window.** `ReviewDialog.bulk_requested` is
  answered by `_on_bulk_request`, which starts the job and puts the window into
  its busy state (`ReviewDialog.start_task`); progress arrives through
  `_scan_status` → `dialog.set_progress`, and `_end_task` shows the summary and
  starts a fresh scan so the rows match what the job did. `_finish_review` no
  longer starts anything — closing the window during a job aborts it.
  `SyncResult.summary()` is the message that ends a task. Every completion
  callback that ends in that re-scan (the bulk tasks *and* apply's
  `_on_job_done`) must therefore leave the engine and state alive; the state is
  closed with the window (`_finish_review` → `_release_review`).
- **Transfers report speed and time left.** `common.progress.TransferMeter`
  turns bytes into a smoothed rate (EWMA, `MIN_SAMPLE_INTERVAL` guards a ~0 s
  window) plus an ETA; `SyncEngine` owns one per pass, seeded with the total
  bytes it is about to move (`_upload_bytes`/`_transfer_bytes`, and the listing's
  sizes for downloads). Every progress line is `meter.line(...)`, so the review
  window, calibre's job panel and the status bar all show
  `Uploading 12/80: Title · 4.5 MB/s · 8 min 12 s left`. `GraphClient.upload_file`
  reports cumulative bytes through `on_progress` (once per request: one shot for
  a simple PUT, per chunk above `SIMPLE_UPLOAD_LIMIT`), which is what makes the
  rate move inside a single large file. The engine's `clock` is injected, so
  tests advance time by hand and never sleep.
- **A newly added book is uploaded on its own.** `LibraryWatcher`
  (`gui/library_watch.py`) registers `Cache.add_listener` on
  `gui.current_db.new_api` and forwards `EventType.book_created` to the GUI
  thread; nothing else is registered, so conversions, edits and deletions stay
  manual. The action queues the ids in `common.auto_upload.BookUploadQueue` and
  drains them `AUTO_UPLOAD_DELAY_MS` (2.5 s) later — calibre writes the format
  files *after* the book record, and a whole import must become one pass, not one
  pass per book. `SyncEngine.upload_books(book_ids)` then uploads just those
  books (no listing, index flushed from the state) and skips any book that
  already has a link; that check is why a book imported from OneDrive is never
  uploaded back as a second copy. The pass uses `_build_engine`, which the manual
  flow shares, runs in an `UploadBooksJob`, and reports to the log and the status
  bar only — no window, no modal box. While a manual job runs, the batch waits
  (the timer is re-armed) instead of writing the same state concurrently. A
  manual operation stores one continuation for the automatic completion callback
  (with `_auto_wait_timer` watchdog), and closing the review window clears it.
  `shutting_down` stops the listener (`Cache.remove_listener`, with a strong reference to the bound method
  because calibre keeps only a weakref). `Settings.auto_upload_new_books`
  switches the whole thing off; the watcher stays installed, the toggle is read
  when the batch is drained.
- **The list keeps up with a running transfer.** `_finish_upload` *returns* the
  finished row (a `ReconcileEntry` is frozen, so rows are values and are never
  mutated) and `_publish_rows(plan, rows)` puts each new row at its old position
  in the plan the window already has, then fires `on_plan(plan, "transfer")` —
  that is what flips an uploaded book to *Already linked* while the pass is still
  running. `upload_all`, `apply_plan` and `download_all` all publish, on the
  caller's thread next to the index flush, and the cancellation path publishes
  first so a paused pass leaves a list that matches the folder. Per-file numbers
  come from `progress.format_transfer(bytes, seconds)` (`_send_upload` times its
  own request into `UploadJob.seconds`) and land in the review window's **Transfer**
  column; the status line keeps the aggregate rate, which is why
  `ReviewDialog.set_plan` checks `_busy()` and not `_scanning` before it touches
  the status line and incrementally inserts/updates/moves rows by key rather than
  clearing the whole tree. Search/status filters do not discard hidden checkbox
  state, native column sorting stays enabled, and the context label names the
  library, account and folder. Conflict rows have a Choice selector and are not
  returned by `selected_entries()` until its direction is explicit.
  `SyncResult.failed_keys` powers **Retry failed**; **Save error report…** writes
  the complete diagnostics through `common.errors.write_error_report`.
- **Uploads run in a bounded pool, everything around them stays serial.**
  `SyncEngine._upload_entries` is the only upload loop (`upload_all` and the
  upload rows of `apply_plan` both go through it). It prepares a book on the
  caller's thread (`_prepare_upload`: calibre reads, export name, reused item
  id, folder resolution), submits only the Graph request to a
  `ThreadPoolExecutor` (`_send_upload`), and writes the sync state on the
  caller's thread again (`_finish_upload`) — the calibre DB and the SQLite
  connection are not thread-safe. Size comes from
  `Settings.upload_workers` (default 3, clamped 1–8, spin box in the config
  dialog); `1` is the plain sequential pass. Cancelling stops queueing, cancels
  the futures that never started and lets the in-flight files finish, and a
  cancellation is still reported as a cancellation, never as a failure.
  `AuthManager.get_access_token` is lock-guarded because Microsoft rotates
  refresh tokens: two concurrent refreshes would burn the token the first one
  stored, so a thread that waits for the lock reuses the fresh token.
  `download_all` stays serial for the GUI-thread rule below. The scan's
  metadata probe (`_probe_remote_metadata`) runs in the same kind of pool with
  the same worker count: `_probe_download` does the Graph download + the pure
  metadata parse in a worker, while the cache check and `set_remote_metadata`
  stay on the caller's thread; a cancel stops queueing probes the same way.
- Listing is streamed: `GraphClient.iter_children(..., on_page=...)` reports every
  Graph page, `SyncEngine.scan` turns each page into a `listing` plan snapshot and
  raises `CancelledError` from the page callback, so closing the window stops a
  scan of a huge folder. `SyncEngine._load_index_by_path` reads the index file
  through `graph.download_path` in one request — a folder with thousands of files
  is never listed just to find it.
- The review window's bulk buttons map to engine methods through `TaskJob`:
  `rebuild_index` (links matched files only), `upload_all` (uploads new/local-
  changed books, links existing files, writes the index), `download_all`
  (imports every not-yet-imported ebook and deliberately keeps
  duplicates for calibre's Find Duplicates plugin), and `clear_backup` (deletes
  every direct child after the dialog's confirmation, then
  `state.forget_drive` and the action clears the calibre `onedrive`
  identifiers). `forget_drive` is only called when nothing failed or was
  cancelled.
- The scan job streams plan snapshots (`SyncEngine.on_plan`, phases `library`,
  `onedrive`, `metadata`, `final`) and progress lines (`SyncEngine.on_progress`,
  forwarded by `ScanJob`) into the open window while the worker runs. Closing the
  window aborts the scan (`job.abort`). There is no other entry point into the
  engine.
- `config_widget.py` only exposes the client ID, sign-in, folder, export format
  (EPUB/PDF fallback or EPUB/PDF/AZW3/MOBI/FB2/CBZ/TXT), parallel uploads, the
  automatic upload of newly added books, full-file remote metadata probing and
  the debug toggle. The remaining legacy `Settings` fields (`export_subfolder`, `export_directly`,
  `export_enabled`, `import_enabled`, `auto_sync`, `sync_interval_minutes`) are
  legacy compatibility only — do not wire them back into behaviour.

## When adding a feature

1. Put pure logic in `src/common/` and add tests in `tests/`; inject network via
   `common.http` and calibre via the `Library` protocol in `common.sync`.
2. Wire any UI into `src/gui/` behind guarded imports; never do blocking file
   I/O on the GUI thread (use calibre jobs for long syncs).
3. Add user-facing strings via `_()`.
4. Keep runtime code dependency-free (stdlib + calibre only).
5. Use a Conventional Commit message.
