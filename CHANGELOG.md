# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.9.1](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/compare/v0.9.0...v0.9.1) (2026-12-26)


### Miscellaneous Chores

* **deps-dev:** bump typescript from 7.0.2 to 7.1.2 ([#48](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/48)) ([3dc9cae](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/3dc9cae109ee0e7861204b25e15bbe4ffdf000a3))

## [0.9.0](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/compare/v0.8.0...v0.9.0) (2026-12-12)


### Features

* add change-aware OneDrive synchronization ([6b18f2c](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/6b18f2cc413a968e48d517c82bd510b02ad0ead8))


### Miscellaneous Chores

* **deps-dev:** bump @commitlint/cli from 21.2.4 to 21.3.0 ([#46](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/46)) ([1c2115b](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/1c2115b78a2cc462f6e825a909ac24c141541cdf))
* **deps-dev:** bump @commitlint/types from 21.2.3 to 21.3.0 ([#45](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/45)) ([bfbf313](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/bfbf3130a64ffe33598a76c17ffd974a83a0ad05))


### Tests

* enforce full statement coverage ([#43](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/43)) ([06aa217](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/06aa2173dd810ca6428c698fdd897ff1add7bfac))
* reach 100% MC/DC with the mcdc-coverage plugin ([#47](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/47)) ([4de73e4](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/4de73e4d4cf0374ff543f2844c075a9aa02c1fa5))

## [0.8.0](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/compare/v0.7.0...v0.8.0) (2026-11-22)


### Features

* preview the OneDrive rename and name the kept duplicate in the review list ([#36](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/36)) ([1b0547c](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/1b0547cd392a404fe0ca520c9576b93e94482ea0))
* probe remote metadata in parallel ([#37](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/37)) ([ce724aa](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/ce724aae6edb2ad5ac8e6e80c4d80d790fd9b3a4))


### Bug Fixes

* do not fold same-titled files with different authors into one book ([#38](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/38)) ([2da1040](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/2da1040cdbd530d46efddac6b05ed5c8bd0a166c))
* keep the engine alive for the rescan after an apply ([#40](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/40)) ([d946f0d](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/d946f0df3784c59a086222e54a888fb5f3a85a2e))

## [0.7.0](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/compare/v0.6.0...v0.7.0) (2026-11-22)


### Features

* make the review window non-modal ([#33](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/33)) ([f53683b](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/f53683b5b06068b3bc969994bd24c48d21041fd1))
* rename imported files to the export name ([#35](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/35)) ([9fff9c1](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/9fff9c1cbf74de83483814390928230296b3982d))

## [0.6.0](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/compare/v0.5.0...v0.6.0) (2026-10-31)


### Features

* upload newly added books automatically ([#31](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/31)) ([b34ac47](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/b34ac4704edd567290df396db29c8b8243ce503c))

## [0.5.0](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/compare/v0.4.0...v0.5.0) (2026-10-29)


### Features

* make syncing fully manual with an index-gated flat folder ([#24](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/24)) ([021c038](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/021c03890aa456c9d0e123240da3149a67f58119))
* report every transferred book in the review list ([#30](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/30)) ([8c85b18](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/8c85b18bbc44e0a46bafeeab31b6e6a36c89a276))
* report transfer speed and time left in the review window ([#27](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/27)) ([02f20c9](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/02f20c98055a68e3d46ca880afe3a720cc528719))
* upload several books at the same time ([#28](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/28)) ([85a42ac](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/85a42aca083b21dd43f74752de3433fa4f7f557e))
* write the index while the transfer runs ([#29](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/29)) ([3ca5160](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/3ca5160c3fbc53686c83fd1ab753b3d30b11487f))


### Tests

* cover every line of the manual sync rework ([#26](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/26)) ([69756b6](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/69756b6537aeeb6a04f175af70ab889d62f94a6f))

## [0.4.0](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/compare/v0.3.0...v0.4.0) (2026-10-26)


### Features

* add tree folder picker and direct export target ([#16](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/16)) ([7e22a2f](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/7e22a2f64bf497757c14c16470be4e1cab01f193))
* use a shared Entra app by default ([#20](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/20)) ([40b2c41](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/40b2c41c0b2024aedfeb032a6f17894b8dd7028d))


### Bug Fixes

* avoid false app id change warning ([#18](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/18)) ([0e6ffd8](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/0e6ffd8e67a30c15107bebe869d423eea94aa81e))
* enlarge the OneDrive sign-in dialog ([#17](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/17)) ([5148d66](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/5148d6622abf8afbc759acb550345a6dc9ee5e1f))
* make toolbar icon sync without a menu ([#19](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/19)) ([0219b9a](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/0219b9a809dcf6321a1c8455503a2dfc6d10483b))
* restrict OneDrive access to /me/drive ([#14](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/14)) ([b4ac898](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/b4ac898200eab3240c1bf3fed30acd92c34d511b))

## [0.3.0](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/compare/v0.2.0...v0.3.0) (2026-10-25)


### Features

* add Microsoft Graph OneDrive sync ([#3](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/3)) ([200adc3](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/200adc3fde5f3cafb4f95d3a2ec79d99eb0911a8))


### Bug Fixes

* honor draft release config in release-please ([#5](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/5)) ([021290c](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/021290c3554f08b8b474cf6896a6e2b7ff0e9c71))
* sanitize mirror options and prefill library path ([aa31188](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/aa31188ccc3161e2631b3c5a4e8e328535eb20ab))


### Miscellaneous Chores

* bootstrap calibre OneDrive sync plugin ([158b9fc](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/158b9fc979b37b144c08e3a12e7d2798761bb0d8))
* **main:** release 0.1.0 ([67371a9](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/67371a9348d2e5e89aa677d310ff1e5741d6ab68))
* **main:** release 0.2.0 ([#4](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/4)) ([6770dd6](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/6770dd6eb4170655b6a9c43bee1ae92a31641019))

## [0.2.0](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/compare/v0.1.0...v0.2.0) (2026-10-25)


### Features

* add Microsoft Graph OneDrive sync ([#3](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/issues/3)) ([200adc3](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/200adc3fde5f3cafb4f95d3a2ec79d99eb0911a8))

## 0.1.0 (2026-10-24)


### Bug Fixes

* sanitize mirror options and prefill library path ([aa31188](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/commit/aa31188ccc3161e2631b3c5a4e8e328535eb20ab))

## [0.1.0](https://github.com/JohannesHolzhaeuer/calibre-onedrive-sync/releases/tag/v0.1.0)

### Features

- Bootstrap the calibre plugin: toolbar action, configuration dialog, settings
  persistence, path validation, build tooling, tests, CI and release
  automation.
