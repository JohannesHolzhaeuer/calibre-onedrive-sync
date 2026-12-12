# Contributing

Thanks for your interest in `calibre-onedrive-sync`!

## Development model

- **Trunk-based, one feature per PR.** Every change ships as its own pull
  request and is squash-merged into `main`.
- **Conventional Commits** (https://www.conventionalcommits.org/): `feat:`,
  `fix:`, `chore:`, `ci:`, `docs:`, `refactor:`, `test:`. `feat:` → minor bump,
  `fix:` → patch bump, `feat!:`/`BREAKING CHANGE:` → major.
- Never push directly to `main`; branch protection requires a PR and passing
  checks.

## Repository layout

| Path | Purpose |
| --- | --- |
| `src/` | All plugin source (contents become the zip). |
| `src/common/` | Calibre-independent, unit-testable logic. |
| `src/gui/` | Calibre/Qt UI (guarded imports). |
| `tests/` | pytest suite (imports from `src/`); offline by default, plus an opt-in live smoke module. |
| `dist/` | Build output only — **gitignored, never committed**. |

## Workflow

1. Create a feature branch off `main`.
2. Keep testable logic in `src/common/`. Anything that can be unit-tested
   belongs there, not in the Qt/calibre layer.
3. GUI code uses guarded imports so `src/` stays importable without calibre/Qt
   (the shims in `tests/` make this possible).
4. Add/update tests for any new logic, and update `README.md` /
   `AGENTS.md` when user-visible behaviour or the layout changes. The default
   `pytest` suite must stay **offline**: use the injectable `transport` /
   `downloader` seams, never a real Graph call. Manual checks against Microsoft
   belong in the opt-in live smoke module described below.
5. Run the checks before pushing:

   ```bash
   pip install -e ".[dev]"
   ruff check src tests build build.py
   ruff format --check src tests build build.py
   pytest --cov --cov-report=term-missing
   pytest --mcdc onedrive_sync.common --mcdc onedrive_sync.gui --mcdc-fail-under 100
   python build/sync_version.py --check
   python build.py
   ```

6. Open a pull request, keeping it scoped to a single feature.

## Unit tests vs. opt-in live smoke tests

`pytest` is the source of truth and runs entirely against fakes; CI never
contacts Microsoft and never needs credentials. On top of that,
`tests/test_live_smoke.py` is an **optional manual harness** for checking the
real Graph path (sign-in, list, small upload, download, delete). It is separate
from the unit suite and **skipped by default** — `pytest -ra` prints the reason
(`live Microsoft Graph smoke tests are opt-in; …`).

It runs only when all of the following are true:

- `ONEDRIVE_SYNC_LIVE_TESTS=1` is set;
- a real calibre install is importable in the running interpreter (the headless
  shims from `tests/` are deliberately not accepted), and
- `ONEDRIVE_SYNC_LIVE_REFRESH_TOKEN` and `ONEDRIVE_SYNC_LIVE_FOLDER` are set;
  `ONEDRIVE_SYNC_LIVE_CLIENT_ID` optionally overrides the shared app ID.

### Setup

1. Use a **disposable Microsoft account and an already existing, dedicated,
   empty OneDrive folder**, e.g. `/onedrive-sync-live` (the harness creates no
   folders). Never point the harness at a real
   backup folder, a calibre library or the drive root: the test refuses a
   non-empty folder, but a dedicated account is still the right isolation.
2. Get a refresh token for that account with the plugin's own device-code flow.
   Run this from the repository root in a shell you trust; with PowerShell set
   `$env:PYTHONPATH="src"` first instead of the prefix:

   ```bash
   PYTHONPATH=src python -c "
   from onedrive_sync.common import oauth
   from onedrive_sync.common.defaults import DEFAULT_CLIENT_ID
   code = oauth.start_device_code(DEFAULT_CLIENT_ID)
   print(code.message or f'{code.verification_uri} -> {code.user_code}')
   print(oauth.poll_device_code(DEFAULT_CLIENT_ID, code).refresh_token)
   "
   ```

3. Run the module, for example (PowerShell uses
   `$env:NAME="value"` per variable):

   ```bash
   ONEDRIVE_SYNC_LIVE_TESTS=1 \
   ONEDRIVE_SYNC_LIVE_FOLDER=/onedrive-sync-live \
   ONEDRIVE_SYNC_LIVE_REFRESH_TOKEN='<token>' \
   pytest tests/test_live_smoke.py -v
   ```

### Safety cautions

- **The refresh token is a live credential.** It grants
  `Files.ReadWrite.All` on that account. Keep it out of the repository, shell
  history, screenshots, logs and CI secrets; pass it through the environment of
  a single shell. Treat a leaked token as compromised and revoke the plugin's
  access in the account's Microsoft privacy settings.
- Microsoft rotates refresh tokens. Each live run may invalidate the token you
  pasted, so obtain a new one (step 2) and do not share it between machines or
  parallel runs.
- The harness creates exactly one uniquely named
  `onedrive-sync-live-smoke-<uuid>.txt`, lists the folder, downloads that file,
  deletes that same item id and checks the folder is empty again. It never uses
  **Clear backup**, never deletes by folder listing, never imports into calibre
  and never touches a calibre library. If a run is interrupted, delete the
  leftover smoke file by hand in OneDrive (the next run expects an empty
  folder).
- Live tests are **not** part of CI and must not be added to it.

## MC/DC (DO-178C structural coverage)

On top of the 100 % statement-coverage gate, the shipped decision logic is
measured against **modified condition/decision coverage (MC/DC)** — the Level A
structural-coverage criterion from DO-178C. A condition is only counted when a
pair of tests shows it *independently* affecting its decision (masking MC/DC:
the two observations differ in that one condition, have opposite decision
outcomes and agree on every other condition evaluated in both).

- **Tool:** the `mcdc-coverage` pytest plugin, installed pinned to a commit
  (`pyproject.toml` → `[project.optional-dependencies].dev`) because it is not
  published on PyPI. It is dev/CI tooling only and must never be imported by
  plugin runtime code.
- **Scope:** `onedrive_sync.common` + `onedrive_sync.gui` — every decision of
  the shipped logic. The zip-root `src/__init__.py` is deliberately outside the
  scope: it is decision-free wiring (calibre registers exactly one `Plugin`
  subclass there), so there is nothing to measure.
- **Gate:** `--mcdc-fail-under 100`. CI runs the suite with it and uploads the
  `mcdc.json`/`mcdc.html` evidence artifacts (`mcdc-evidence`); the same run
  must pass locally before pushing:

  ```bash
  pytest --mcdc onedrive_sync.common --mcdc onedrive_sync.gui \
      --mcdc-fail-under 100 --mcdc-json mcdc.json --mcdc-html mcdc.html
  ```

### When a condition genuinely cannot be covered

Three documented reason categories exist, spelled out in the pragma itself:

| Reason | Meaning | Example |
| --- | --- | --- |
| `constant` | The leaf is a constant expression whose truth never varies (`X or CONST` fallbacks, `row["x"] or ""`), so no test pair can ever flip it. | `name=str(raw.get("name") or "")` |
| `degenerate` | The outcome is provably constant in every reachable state (`while True:` retry loops, an injected seam that is always callable). | `while True:` in `http.py`/`graph.py` |
| `unreachable` | The condition can never take one of its outcomes given the invariants of the caller. | `entry.remote` already guaranteed by the plan builder |

The pragma is a **trailing comment on the decision node's first line**:

```python
while True:  # pragma: no mcdc: degenerate
    ...
```

Because `ruff format` may wrap a long line and move a trailing comment onto a
later line (where the tool can no longer bind it to the decision), write the
code already pre-wrapped so the pragma stays on the line of the first operand.

### Restructure first, pragma second

A `X or CONST` fallback whose real condition *is* coverable must not be
pragmatised — restructure it behaviour-identically so both outcomes become
coverable, and let a test exercise each side:

```python
# before: `str(exception or _("Unknown error"))` — the fallback call is
#         always truthy, so no pair can ever flip the fallback leaf
if not exception:
    exception = _("Unknown error")
message = str(exception)
```

Prefer removing a dead defensive guard outright when the surrounding design
already guarantees the condition (that is what happened in `common.reconcile`
and `common.sync` during the initial MC/DC pass). A pragma is only the right
answer when the condition is genuinely unobservable.

## Hard product constraints

- **No password handling and no cloud SDK.** Authentication uses the OAuth 2.0
  device-code flow; the plugin stores only a refresh token and keeps the access
  token in memory. Do not add `requests`, MSAL, or other third-party runtime
  dependencies.
- **Keep Graph access folder-scoped.** The app requests `Files.ReadWrite.All`,
  but the plugin works only on the user's own OneDrive (`/me/drive`) and may
  only touch the **direct children of the selected folder**. There is no export
  subfolder: exports go straight into the selected folder. Subfolders are never
  listed, entered, downloaded from or deleted into, and shared drives/drive
  shortcuts are not offered.
- **Do not sync a library into itself.** The target must be a dedicated OneDrive
  folder, never the calibre library folder.
- **Runtime dependencies are calibre-bundled only.** pytest/ruff live only in
  CI/dev and are never imported by plugin runtime code.
- **Network code goes through `common.http`.** Use the injectable transport and
  downloader seams so the unit tests never contact Microsoft; any real-API
  check is the opt-in live smoke module (see above), never part of `pytest`.

## User-facing strings

Mark user-facing strings with the translation hook at the point of use:

```python
from ..common.i18n import _

label = _("Sync now")
```

`common.i18n.activate()` binds the shared `_` to calibre's gettext at plugin
startup; outside calibre it is an identity function. There are no translation
catalogues yet — when German strings are added, the `.po`/`.mo` build wiring
from the sibling `onleihe-import` project can be adopted.

## CI, branch protection & releases

Every change to this repo goes through the automated gates; `dist/` is
**CI-produced and gitignored** — artifacts are never committed.

- **Required checks** on every PR (branch protection):
  1. `lint, test, build` — ruff lint/format, pytest + coverage, **MC/DC
     (`--mcdc-fail-under 100`, evidence uploaded as the `mcdc-evidence`
     artifact)**, version-sync check, plugin build with ROOT-level artifact
     validation.
  2. `Conventional Commits` — the PR title and every commit.
- **Releases**: merging the release-please PR into `main` tags a **draft**
  release (version bump + CHANGELOG). `release-artifact.yml` then builds
  `dist/onedrive-sync.zip`, uploads it to the draft, and publishes the release.
  Drafts are required because the repository uses **immutable releases**.
- **Single place the version lives**: `pyproject.toml` (`[project].version`) is
  the release-please source of truth; `src/common/version.py` is the runtime
  mirror. Run `python build/sync_version.py --check` in CI.
- **Coverage is a merge gate.** `fail_under = 100` in `pyproject.toml` requires
  full statement coverage locally and in CI; Codecov enforces `target: auto`
  with a 0 % threshold for the project and patch. Add a `CODECOV_TOKEN` secret
  for reliable uploads (public repositories can also use tokenless uploads).
