# Changelog

Notable changes to Kalium are documented here.

## 1.3.1 — 2026-12-01

### Game detection and Wabbajack

- Steam game detection now checks the installed bit in `StateFlags` instead of requiring an exact flag value. This avoids missing installed games when Steam sets additional state bits.
- Known-game title matching now handles common Steam display names such as “The Elder Scrolls V: Skyrim” and “The Elder Scrolls V: Skyrim Special Edition” without treating arbitrary partial titles as matches.
- Heroic GOG detection can use the installed game's display title when its store ID is not in Kalium's known-game catalog, matching the existing Epic fallback behavior.
- The game list returned to the UI now deduplicates games found through more than one launcher or library.
- Wabbajack game-type handling recognizes common enum aliases and namespaced forms, so supported games can be matched to detected installations and passed through to MO2 setup.
- Wabbajack manifest inspection tolerates malformed archive entries and non-numeric download sizes rather than failing the whole metadata read.

### Jackify

- Updated the fallback Jackify release to 0.8.2. Kalium continues to check GitHub Releases for newer versions; this version is only used when the release API cannot be reached and no existing installation would be downgraded.
- When a release is distributed as a 7z archive, checksum lookup now uses the extracted `Jackify.AppImage` filename from `SHA256SUMS`.
- Jackify remains a separate, upstream AppImage. Kalium handles installing, checking, updating, rolling back, and launching it without modifying the AppImage or taking ownership of Jackify's data/configuration.

### AppImage build and packaging

- Added a GitHub Actions workflow to run the test suite, build the AppImage, and publish it as a workflow artifact.
- Relative AppImage output directories are now resolved before the build changes its working directory. The builder creates the output directory and reports a clear error if it is not writable.
- Python dependencies are installed into the bundled interpreter's own `site-packages`, rather than being treated as satisfied by packages installed in the CI runner's user environment.
- The build now imports the bundled runtime dependencies before packaging and runs the finished AppImage's version command as a smoke check.

### Tests

- Added focused unit tests for Steam installed-state flags, known-game title matching, Wabbajack game-type normalization and manifest parsing, and Jackify version parsing/comparison.
