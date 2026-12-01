# calibre-onedrive-sync

A [calibre 9](https://calibre-ebook.com/) plugin that keeps a calibre library
in sync with a folder in **OneDrive**.

The plugin talks to **Microsoft Graph** directly using OAuth 2.0's device-code
flow. It does not need the OneDrive desktop client and never asks for your
Microsoft password. The plugin ships with a shared public Entra app, so you can
sign in without registering your own app. Advanced users can replace the
prefilled Application (client) ID with their own app registration.

## What it does

Everything is **manual**, with one exception: a book you add to calibre is
uploaded right away (switchable in the settings). The plugin never syncs at
startup, on a timer or every time the library changes: apart from that one
newly added book, nothing leaves your machine and nothing is imported until you
click the toolbar button. It only ever looks at the **direct children of the
selected folder** — subfolders are never read.

- **Stored folder**: the toolbar button uses the OneDrive folder from the
  settings — the picker only appears while setting the plugin up, when no folder
  is stored yet. The plugin then checks whether that folder already carries a
  calibre index.
- **Safe folder adoption**: if the folder has a usable, matching
  `calibre-onedrive-index.json`, the matching window opens. If it does not, the
  default is to review the existing files **without deleting anything** and
  rebuild the index. Clearing the folder and uploading the library remains a
  separate, explicitly confirmed recovery action.
- **Imports** book files that appear in the selected folder into the current
  calibre library — only when you ask for it (single rows or **Download all** in
  the review window). Files are tracked by drive/item id, so a book is imported
  only once.
- **Exports** calibre books as **EPUB** (preferred), **PDF**, **AZW3**, **MOBI**,
  **FB2**, **CBZ**, or **TXT** directly into the selected folder. Re-exporting an
  update replaces the same remote file instead of creating duplicates.
- **Reviews changes and conflicts**: local file changes become upload updates;
  changed OneDrive files can replace the corresponding calibre format. When both
  sides changed, nothing is overwritten until you choose the version to keep.
  Upload updates protect the remote version with its ETag.
- **Keeps libraries separate**: settings, SQLite state and the recovery index are
  scoped by calibre library and OneDrive destination. Switching calibre libraries
  rebinds the add-books watcher without mixing book ids or late writes.
- **New books go up immediately**: when calibre adds a book (Add books, drag and
  drop, an import from elsewhere), the plugin uploads it a couple of seconds
  later in the background — no click, no window. Books that are already linked to
  OneDrive are skipped, so importing *from* OneDrive never creates a second copy.
  The job shows up in calibre's job panel and the status bar; failures are only
  logged, never a popup. Turn it off with *Upload newly added books
  automatically* in the settings.
- **Matches before syncing**: the review window fills in while OneDrive is
  scanned: local books first, then their OneDrive counterparts, then
  metadata-based refinements. It lists what would be uploaded or downloaded and
  which extra copies can be removed. Download rows show the name the file will
  get in OneDrive after import, and a duplicate row names the copy that is kept,
  so you always see which of the two files would be deleted. Nothing is
  transferred until you confirm. Search, action filters and column sorting keep
  large lists usable. Failed rows can be retried on their own and complete
  diagnostics can be saved as a UTF-8 error report.
- **Writes a calibre index** (`calibre-onedrive-index.json`) into the selected
  folder. The index maps each stored file to its calibre book id, so a later
  scan matches by item id instead of guessing from the filename. It is rewritten
  **while** a transfer runs. Small passes write book by book; large passes batch
  intermediate rewrites. Completion and cancellation always force a final write,
  so stopping a pass leaves a folder that describes itself.
- **Bulk actions** in the review window: **Rebuild index** links matched files
  without deleting or transferring books, **Upload all** uploads new and changed
  books and writes the index, **Download all** imports everything without matching (clean
  duplicates up afterwards with calibre's *Find Duplicates* plugin), and
  **Clear backup** deletes every file in the selected folder after a
  confirmation so you can start over.
- **Remembers the OneDrive link** for each book in calibre's identifiers field,
  so later scans recognise the same file even after it was renamed.
- Runs long operations in **calibre threaded jobs**; the GUI stays responsive and
  a running scan/upload/download can be cancelled from calibre's job panel.
- Never deletes local books and never mirrors local deletions. Deleting a
  duplicate OneDrive copy is possible from the review window and moves that file
  to the OneDrive recycle bin; **Clear backup** deletes the whole remote folder
  only after an explicit confirmation.

## Requirements

- calibre **9.0** or newer (Qt6 / Python 3).
- A Microsoft account. The shared app supports personal Microsoft accounts;
  work/school accounts need your own app registration.
- No Entra app registration is required for personal accounts; a shared public
  app is preconfigured.
- For development: Python **3.11+** plus the dev extras
  (`pip install -e ".[dev]"`).

## Microsoft app

The plugin uses the shared public app ID
`9f70f5c3-4b51-43d2-b0d4-3f2abad5754f` by default. It is registered for personal
Microsoft accounts, so every user with a personal account can sign in with it;
each user consents once and the refresh token stays on their machine. No client
secret is used.

Microsoft Graph does not support limiting OAuth consent to a single OneDrive
folder. After sign-in the plugin browses `/me/drive`; only the folder you select
is accessed (and only its direct children).

### Why the app cannot be created or picked automatically

Two things users often ask for are not possible, which is exactly why a shared
app is bundled:

- **The plugin cannot register an app for you.** Microsoft Entra ID has no
  anonymous or dynamic client registration, and creating an app through the
  Graph API or Azure CLI requires a token with `Application.ReadWrite.*` that
  already has admin consent. An unauthenticated desktop client cannot bootstrap
  its own registration.
- **The app cannot be chosen during sign-in.** The device-code flow sends the
  `client_id` when it requests a device code, *before* any user signs in, so the
  app must be known up front.

The shared public app removes per-user app creation for personal accounts. Only
work/school accounts still need their own registration (plus tenant or admin
consent for `Files.ReadWrite.All`) - see below.

## Use your own Entra app (optional)

Only needed if you do not want to use the shared app, or need work/school
accounts. Register the app for any Entra tenant plus personal Microsoft accounts
and allow public client flows; custom app IDs use the `common` authority.
App registrations and Microsoft Graph API calls are free, but your OneDrive
storage limits still apply.

1. Open the [Microsoft Entra admin center](https://entra.microsoft.com/) →
   **App registrations** → **New registration**.
2. Name it (for example `calibre-onedrive-sync`) and choose the account types
   you need (personal Microsoft accounts and/or work/school accounts). Leave
   the redirect URI empty — the device-code flow does not use one.
3. Open **Authentication** → **Advanced settings** → **Allow public client
   flows** → **Yes**, then save.
4. Open **API permissions** → **Add a permission** → **Microsoft Graph** →
   **Delegated permissions** and add:
   - `Files.ReadWrite.All` — read/write the folder you select in your
     OneDrive;
   - `User.Read` — show the signed-in account name;
   - `offline_access` — receive a refresh token so you do not sign in every
     time.
5. If your organisation requires it, click **Grant admin consent**.
6. Copy the **Application (client) ID** from the app's overview page.

`Files.ReadWrite.All` is broad: it lets the plugin access any file the signed-in
user can access. The plugin only touches the folder you select.

## Build & install

```bash
python build.py            # creates dist/onedrive-sync.zip
python build.py --install  # ... and installs it into calibre
```

Install the zip manually via *calibre → Preferences → Plugins → Load plugin
from file*.

## Configure

Open *Preferences → Plugins → Customize plugin → OneDrive Sync*:

1. The shared **Application (client) ID** is prefilled. Replace it only if you
   are using your own Entra app.
2. Click **Sign in…**. A browser page opens; enter the short code shown in the
   dialog. The dialog closes automatically when sign-in succeeds.
3. Click **Choose folder…** and select an existing folder from the tree. The
   picker uses `/me/drive`; it does not list shared drives. This folder is what
   every toolbar click uses; change it here to point the plugin somewhere else.
4. Choose the export format: **EPUB, falling back to PDF**, **EPUB only**, or a
   single **PDF/AZW3/MOBI/FB2/CBZ/TXT** format. Books are always uploaded directly
   into the selected folder. Optionally disable *Read embedded metadata of
   unmatched OneDrive books* to avoid downloading large EPUB/PDF files for matching.
5. Set **Parallel uploads** — how many files to put on the wire at the same
   time, 1 to 8, three by default. Microsoft measures the transfer rate per
   account, so a few concurrent uploads use the line far better than one; the
   speed and time estimate in the review window follow automatically. Set it to
   **1** if your connection likes single transfers better.
6. Add the **OneDrive Sync** button to a toolbar via *Preferences → Toolbars &
   menus*. If the plugin is not configured yet, the first click opens this
   dialog.
7. **Upload newly added books automatically** is on by default: adding a book to
   calibre uploads it a moment later. Untick it to keep every upload behind a
   click.

There is no automatic scan, no import that runs by itself and no interval to
configure; the only automatic transfer is the upload of a freshly added book.
The configuration is stored in calibre's settings. The refresh token is stored in
the platform keyring when available and otherwise in calibre's JSON config; the
short-lived access token is never written to disk.

## How syncing behaves

- **One click, one window**: clicking the toolbar button opens the matching
  window right away, so you always see what the plugin is doing. It uses the
  configured OneDrive folder and checks it for `calibre-onedrive-index.json`
  (a single request; the folder is never listed just for that). Only when no
  folder is stored does the folder picker open first.
  - **Index found** → the window fills in while the scan runs: local books
    first, then the OneDrive files page by page, then metadata-based
    refinements.
  - **No index** → the safe default is to review the folder without deleting
    anything. After reviewing the matches, **Rebuild index** links them and
    recreates the JSON index. Choosing the destructive recovery path asks again
    before clearing the folder (everything goes to the OneDrive recycle bin) and
    uploading the library with a fresh index.
  - **Folder is gone** (deleted or renamed since you chose it) → you are told so
    and asked to pick a new folder.
  Closing the window stops whatever is running: the scan, an upload, an import or
  a clean-up.
- **Flat folder only**: only the direct children of the selected folder are
  listed. Nothing inside a subfolder is read, matched, downloaded or deleted.
- **New books upload themselves**: as soon as calibre creates a book, it is
  queued and uploaded a couple of seconds later (one pass for a whole import).
  The pass never lists the folder — it addresses the file it writes and rewrites
  the index from the sync state — and it skips books that already have an
  OneDrive link, so an import from OneDrive is not mirrored back. While a manual
  pass runs, the upload waits for it; clicking the toolbar button stops a running
  automatic upload. Failures are logged and shown in the status bar, never in a
  popup, and the setting *Upload newly added books automatically* turns the whole
  path off.
- **Bulk review actions**: **Upload all** uploads every book that is not in
  OneDrive yet (existing files are linked, not uploaded again) and rewrites the
  index. **Download all** imports every ebook file it has not imported before,
  deliberately allowing duplicates — run calibre's *Find Duplicates* plugin
  afterwards to clean them up. **Clear backup** asks once, then deletes every
  item directly inside the selected OneDrive folder, forgets the sync state for
  that drive, and clears the `onedrive` identifier from your books, so the next
  **Upload all** starts from an empty folder.
- **The window stays open during a transfer**: a full-library upload takes
  minutes to hours, so the matching window keeps running and shows the live
  progress line, including speed and the time estimate:

  ```
  Uploading 12/80: Aaron Kahlau - Was uns falsch beigebracht wird (German Edition) · 4.5 MB/s · 8 min 12 s left
  ```

  The same line goes to calibre's job log and to its status bar. **The list keeps
  up with it**: a row flips to *Already linked* the moment its file arrives, and
  the **Transfer** column shows what that one book cost — `1.2 MB/s · 4 s` —
  while the line above shows the rate of the whole pass. Closing the window stops
  the transfer. When the job ends, the window shows the summary and scans the
  folder again, so the rows describe what is in OneDrive now.
- **Uploads run in parallel, imports do not**: the files go to OneDrive
  concurrently (see **Parallel uploads** above), because that time is mostly
  request latency. The scan's metadata reads run in the same pool — a folder
  full of unrecognised files is probed with several concurrent downloads, not
  one after another. Imports stay one by one, since adding a book to the
  calibre library has to happen on calibre's own thread. A cancelled pass stops
  queueing new files and lets the ones already on the wire finish.
- **Matching**: a saved OneDrive link wins, then the `calibre-onedrive-index.json`
  written by the plugin (item id first, then a unique filename), then the
  calibre book id in the export filename, then title and author. For remote
  EPUB/PDF files whose names are not conclusive it temporarily downloads the
  file to read its embedded metadata (never importing the book just for this),
  and caches the result until the file changes. If the file's own metadata
  clearly names a different author, a title-only match is not enough — that is
  what keeps episodes of a series that share a title but have different guests
  from being folded into one book.
- **Import**: lists the direct children of the selected folder, downloads files
  with supported book extensions, and adds them through calibre's normal
  add-books API. The imported file is then **renamed in OneDrive** to the same
  `Author - Title (book ID)` name the plugin's uploads use, so the folder reads
  like one collection; if that name is already taken by another file, the
  original name is kept. The source item is immediately stored as the book's
  OneDrive link, so a later upload does not add it back as a duplicate.
- **Export and updates**: uploads one selected-format file per book into the
  selected folder. The remote item id, ETag and local file fingerprint are
  remembered, so local edits are offered again and replace the same remote file
  with an `If-Match` precondition. If that remote version changed in the meantime,
  the update fails instead of overwriting it silently. Existing files are linked
  and adopted instead of duplicated. The index is checkpointed during the pass;
  large passes batch intermediate writes and always make a final recovery write.
- **Links**: each linked book gets an `onedrive` identifier containing the
  OneDrive web URL (or the item id when Graph supplies no URL). The SQLite state
  stores the same information so a reinstall can rebuild it on the next scan.
  If you delete files in OneDrive yourself, the next scan sees that the linked
  files are gone: those links are dropped, the `onedrive` identifier is removed
  from the affected books and they are offered for upload again, so an emptied
  folder is never reported as full.
- **No local deletes**: removing a book locally or remotely does not delete the
  other copy. Only an explicitly ticked duplicate in the review window is
  removed, and it goes to the OneDrive recycle bin.
- **No self-sync**: the plugin works through Graph and never copies a calibre
  library into itself.
- **Conflicts** are reviewed explicitly. New files still use OneDrive's rename
  conflict behaviour; the plugin does not merge versions. If calibre and
  OneDrive both changed a linked book, use the row's *Choice* selector and tick
  the row only after choosing **Keep calibre and upload** or **Keep OneDrive and
  replace calibre**. Unticked conflicts do nothing.
- **Retries and resilience**: transient Graph throttling is retried with bounded
  backoff and `Retry-After` support. Large uploads recover failed chunks and
  streamed downloads use verified temporary `.part` files before the final
  rename. See **Retry failed** and **Save error report…** after a partial pass.

## Project structure

| Path | Purpose |
| --- | --- |
| `src/` | All plugin source. The **contents** of this folder become the zip. |
| `src/__init__.py` | Declares the `OneDriveSyncAction` plugin class (`InterfaceActionBase`). Must sit at the zip root. |
| `src/common/` | Calibre-independent logic: settings, OAuth, Graph client, sync state, matching, sync engine. |
| `src/gui/` | Interface action, configuration/sign-in/folder dialogs, matching window and jobs. |
| `src/resources/` | Icons. |
| `tests/` | pytest suite with fake Graph/HTTP/Qt/calibre seams (no network). |
| `dist/` | Build output — `dist/onedrive-sync.zip` (gitignored). |
| `build.py` | Zips the contents of `src/` into `dist/onedrive-sync.zip`. |
| `build/` | Build tooling (`sync_version.py`). |

## Development

```bash
pip install -e ".[dev]"
ruff check src tests build build.py
ruff format --check src tests build build.py
pytest --cov --cov-report=term-missing
python build/sync_version.py --check
python build.py
```

`tests/conftest.py` puts `src/` on `sys.path` and registers the tree as the
`onedrive_sync` package, so tests import the exact code path calibre uses.
`tests/calibre_shims.py` and `tests/qt_shims.py` provide headless stand-ins so
the GUI modules can be imported without calibre or PyQt installed. Network code
is tested through the injectable `transport` / `downloader` seams in
`common/http.py`; the default suite never contacts Microsoft. Large-library
regressions live in `tests/test_scale.py`; set `ONEDRIVE_SYNC_BENCHMARKS=1` to
include the slow 1k/10k/50k timing measurements. `tests/test_live_smoke.py` is
an explicitly opt-in real-Graph harness requiring a disposable account and an
empty dedicated folder; see `CONTRIBUTING.md` for its safety requirements.

## CI, branch rules & releases

- Every PR and push to `main` runs `.github/workflows/ci.yml`: **ruff**
  lint/format, **pytest** with coverage (uploaded to Codecov), the version-sync
  check, and `python build.py` plus ROOT-level artifact validation.
- Every PR runs `.github/workflows/commitlint.yml`: the PR title and all commits
  must be [Conventional Commits](https://www.conventionalcommits.org/).
- `main` is protected: pull requests only, squash merges only, linear history,
  no force pushes/deletions, and the CI + commitlint checks are required.
- Merging the release-please PR creates a **draft** GitHub Release;
  `.github/workflows/release-artifact.yml` builds `dist/onedrive-sync.zip`,
  uploads it to the draft, and publishes the release. Drafts are required
  because this repository enables **immutable releases**.

## License

GPL-3.0. See `LICENSE`.
