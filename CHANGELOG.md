# Changelog

All notable changes to Slab-QGIS are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.2.0] - 2026-12-21

### Added

- **Several versions of a model side by side.** *Manage models…* shows each model's installed
  versions as rows under it. **Install version…** installs any version published for this platform
  (pre-releases on request) next to the others; **Remove** deletes the selected version, or all
  versions from the model row; **Open folder** shows where a version is installed. *Keep the
  previous version when updating* keeps the old version when updating to the latest release.
- Run warnings: when a model lists warnings in `result.json` (Slab-Pro from the run-diagnostics
  change on), the Run page shows "finished with N warnings" with the ids, each warning's first
  message and an *open log* link, for failed runs too; a sweep's summary counts the runs with
  warnings per id; the Results page has a Warnings column (ids and messages as tooltip) and a
  per-id count in its header. Without such a list nothing changes.

### Changed

- Bundles slab-sweep 0.2.0. It runs models that declare an in-process adapter (manifest schema
  1.3, Slab-Pro 0.2.0 on) without starting a Python process per run: 1000 Slab-Pro runs on 20
  cores took 74 s instead of 181 s. Models with older manifests run as before.
- **Manage models…** replaces *Get models…*, *Add…*, *Remove* and *Model settings…* in the panel
  header: one dialog installs, updates and removes published models, adds local models (a
  `model.toml` on disk), reloads a local model after it changed on disk, removes it from the list
  (its files stay), and edits any installed or local version's settings. The panel header keeps
  just the model list and this button. Every removal asks for confirmation, with *No* as default.
- Model settings (e.g. `SLAB_PRO_BIN`) are stored per model version. A version without values of
  its own uses those saved for the model name before, so existing settings keep working.
- Installing a model resets its package-provided settings for the installed version only, instead
  of for every version of the model.
- With Slab-Pro from the run-diagnostics change on, a run folder holds the model's outputs
  (`max_values.tif`, `rasters/`, `particles/`, `warnings.json`) directly instead of in `raw/`, the
  same layout as a standalone Slab-Pro run. Older runs with `raw/` still load (results and "load
  results anyway").

### Fixed

- QGIS no longer freezes on the Results page with large sweeps. Filling the per-run metrics after
  **Compute hazard maps** blocked QGIS for about a minute with 1000 runs (each written cell
  re-measured every row), and loading a project a second time had the same cost; the table is
  now sized once per fill, so the longest pause is 0.2 s. Reading the project (every run's
  `result.json` and log) also runs in the background now.
- Installing or removing a model on Windows could fail with "Access is denied" when antivirus
  software was still scanning the freshly unpacked files; the move and delete now retry for a few
  seconds. A version whose files stay in use (e.g. by a running simulation) is reported, not
  half-deleted silently.

## [0.1.1] - 2026-12-01

### Fixed

- Installing from the plugin repository (`plugins.xml`) failed with "Could not store plugin to
  the plugin directory": QGIS takes the plugin folder name from the zip's file name up to the first
  dot, so `slab_qgis-0.1.0.zip` was looked up as `slab_qgis-0`. The zip is now named
  `slab_qgis.<version>.zip`, and the build refuses a file name QGIS would misread.

## [0.1.0] - 2026-11-26

The first public release.

### Added

- A dockable panel with Pre-processing, Parameters, Run and Results tabs, for QGIS 3.44 and QGIS 4.
- A persistent model list: models are registered from their slab-sweep manifest (`model.toml`),
  each with its own runtime settings (e.g. `SLAB_PRO_BIN`), defaults from the manifest shown as
  placeholders.
- **Get models…**: install, update and remove the models the plugin offers (Slab-Pro) from their
  GitHub releases, with checksum verification; a daily background check reports newer releases in
  the message bar.
- Parameters built from the manifest: groups, labels, units, bounds and controls that appear only
  when they apply; DEM and release inputs from QGIS layers, with live release area and volume and
  optional DEM resampling.
- DEM download for a region from swissALTI3D, merged and clipped into one GeoTIFF.
- Single runs and parameter sweeps (grid, Latin hypercube, Monte Carlo), run in parallel in the
  background with retries, progress and a time-remaining estimate; Stop ends the model process.
- Results loaded onto the map (per-band layers, frame series in the temporal controller) and, for
  sweeps, weighted hazard maps: impact probability, mean, envelope and percentile.
- Provenance for every run: versions of the plugin, engine and model, and input digests.
- The slab-sweep engine is bundled in the plugin zip (pinned in `engine.toml`, updated by pull
  request when slab-sweep releases); a separately installed slab-sweep takes precedence.
- Releases from a tag: tested zip, GitHub release, and a plugin repository on GitHub Pages
  (`https://almo-slf-eth.github.io/slab-qgis/plugins.xml`).
- An intro animation when the panel is opened: grains rain down into the word Slab-QGIS (a
  Slab-Pro simulation played backwards); `scripts/intro_animation` rebuilds it.
