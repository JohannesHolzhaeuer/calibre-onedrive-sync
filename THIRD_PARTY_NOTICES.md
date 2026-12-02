# Third-party notices

This project is licensed under GPL-3.0 (see `LICENSE`).

## calibre

This project is a calibre plugin and interoperates with
[calibre](https://calibre-ebook.com), which is licensed under GPL-3.0.

## onleihe-import

The repository structure, build script, release automation and test-shim
approach were adapted from the sibling
[calibre-onleihe-import](https://github.com/JohannesHolzhaeuer/calibre-onleihe-import)
project (GPL-3.0). No Onleihe-specific runtime code was copied. This plugin's
network and API layer is original: it talks to Microsoft Graph directly over the
Python standard library (`src/common/http.py`, `src/common/oauth.py`,
`src/common/graph.py`) and bundles no third-party HTTP, OAuth or cloud SDK.
