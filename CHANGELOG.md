# Changelog

All notable changes to this project will be documented in this file.

## [Unreleased]

- Retain additional Xiaomi sport-report metrics and decoded workout channels in the local cache and JSON/CSV exports. Add synthetic compatibility coverage for outdoor cycling v7, indoor running v9 and elliptical detail records.

- Decode outdoor step v9 and outdoor cycling formats with their own channel layouts. Retry workout heart-rate detail when the cache contains only GPS or samples without heart rate. Distinguish missing sport detail files, parse failures, and files without heart-rate samples.

- Import workout training load and recovery time when Mi Fitness returns `train_load` and `recover_time`. Existing fields keep their precedence, and recovery time retains the upstream unit.

- Use ASCII status markers in setup, doctor and sync so strict GBK terminals can display diagnostics without an emoji encoding exception. Synthetic GBK-stream regression checks cover successful, failed and partial operations; this does not establish a fix for upstream login failures.

- Correct body measurements: convert upstream muscle percentage to `muscle_mass_kg` using the same record's weight. Missing, zero-default or invalid percentages remain unavailable without discarding valid weight readings. Reject non-finite weights. Existing cached rows require an explicit date-range body-measurement re-sync after installing this fix; exporting alone does not repair them. Covered by synthetic conversion and repeated-upsert tests (Issue #20).

- Parse per-second workout detail for indoor running / treadmill (`proto_type` 3) and free training / strength (`proto_type` 8, 12, 16). Previously these workouts were skipped before download although the cloud holds their detail files. Channel tables follow kevinkwee/Mi-Fitness-Sync (MIT). Indoor running: dataValid lengths for versions 1/2 as upstream plus version 6 (4 bytes), verified against a real treadmill blob whose length matched the header plus 12-byte records exactly; other versions are skipped, not guessed. Free training: four-dimension layout from version 3 (dataValid as upstream); the one-dimension layout of versions 1/2 is not implemented and is skipped. Synthetic regression tests only.

- Reject truncated/impossible FDS sample counts before allocating records; propagate parse failures so partial files are not cached as completed workouts and remain retryable. Report mixed workout-detail sync failures as `partial`. Regression tests use synthetic blobs only.

- Integrate workout detail with the current 18-tool MCP catalog while preserving renamed query aliases, persistent sync jobs and pagination. Guarantee the workout detail series point cap for negative offsets and detail extending beyond the report window, with regression coverage.

- Address code-review findings on the workout-detail changeset: per-second samples and GPS points accept slightly negative offsets (device blob timestamps can precede the cloud-reported activity start — previously a pydantic violation discarded the whole workout's detail); the workout-detail sync reports `partial` instead of `ok` when every attempted workout fails; Phase 1 summary and FDS metadata fields parse 0 as a legitimate value instead of collapsing it to NULL (e.g. sea-level altitude, zero anaerobic training effect, blob version 0); child record ids include the user id to rule out cross-user primary-key collisions; feasibility doc no longer claims a required `region_tag` header (verified unnecessary on a real account).
- Known limitations (accepted trade-offs, documented in `docs/workout-detail-feasibility.md`): workouts whose detail fetch yields nothing are retried on each sync by design (self-backfill; cost is one metadata request per missing workout); first-time backfill fetches workouts sequentially under the per-type timeout, which large histories may exceed.

- Add the `workout_detail_series` MCP tool (18 tools total): per-second detail curves (heart_rate/cadence/pace/speed) for one workout from the FDS detail cache, reusing the `agent-safe-series/v1` envelope — numeric second offsets, disclosed downsampling (default 400 points, hard cap 500), full-resolution stats, `time_in_zone` for heart rate, and data quality that counts excluded sensor-zero samples. Workouts without synced detail return an empty series rather than an error. Server instructions and `docs/mcp-tool-contracts.md` updated accordingly.

- Fix default (no-date) sync failing with "start_date must not be after end_date" for any data type that already has records from the current day: the resume watermark is a timestamp (e.g. today 16:34) while the range end is computed at midnight, so re-running `mi-fitness-bridge sync` on the same day always failed. The watermark-derived start is now clamped to the end date, re-syncing today's range idempotently.

- Add optional per-workout detail download (`workout_detail`): a new FDS client (`src/mi_fitness_mcp/adapters/fds.py`) constructs the cloud data-ID suffix, requests presigned download URLs via `healthapp/service/gen_download_url`, decrypts the AES-CBC blobs and parses the binary per-second record and GPS track formats. Included in the default full sync: it does not use the date-range watermark — it scans the whole workouts cache and downloads detail only for workouts that do not have it yet (zero requests for covered workouts), so it self-backfills older workouts; explicit date arguments filter the scan, and `force_full_sync` re-fetches covered workouts. Requires the workouts cache to hold the FDS metadata, which the preceding workouts sync provides.
- Store parsed detail in two new tables, `workout_detail_samples` (per-second heart rate/calories/distance/cadence/pace/speed/altitude, depending on the sport's channel table) and `workout_gps_points` (latitude/longitude/accuracy/speed/source/altitude/hdop), both upsert-idempotent per (user, workout, offset). Caches created by early Phase 2 builds gain the cadence/pace/speed/altitude columns through an additive migration. Coverage inspection and exports include the new datasets (`workout_detail`, `workout_gps`). Binary parsing is config-driven: it supports the outdoor sport family (proto_type 1/2/4/5/15) and the outdoor step family (proto_type 22/23, which is what Xiaomi watches report for outdoor running and which carries per-second cadence); other sport types are skipped with a log entry.
- New runtime dependency: `cryptography` (AES-CBC blob decryption).
- Protocol provenance for the FDS module is credited to kevinkwee/Mi-Fitness-Sync (MIT) in `THIRD_PARTY_NOTICES.md`; see `docs/workout-detail-feasibility.md` for the full protocol reference and known caveats. This remains unofficial/experimental: the detail endpoint is unverified against live accounts, tests use synthetic blobs only.

- Enrich `workouts` with summary fields already present in the upstream sport-report payload but not previously stored: min heart rate, valid duration, average/max cadence, stride, speed, minimum pace, altitude statistics (avg/max/min, rise/fall, total climbing), VO2max, aerobic/anaerobic training effect, training load, recovery time and average SpO2. The cloud adapter, cache schema, MCP `query_workouts` output and exports carry these fields when the device reports them; older caches gain the columns through an additive migration and backfill on the next workouts re-sync. Fields may remain null depending on device, firmware and sport type.
- Also persist the FDS detail-blob addressing metadata per workout (upstream `sid`, `proto_type`, report version, report-level time and 15-minute timezone offset) as preparation for optional second-level workout detail and GPS track retrieval; see `docs/workout-detail-feasibility.md`. No new cloud endpoints are called in this phase.

## [0.3.3] - 2026-09-29

### Added

- Add `cancel_sync` for background MCP jobs. Cancellation preserves records already committed to SQLite; counts may be incomplete. Foreground jobs cannot be cancelled through this tool.
- Add `query_sync_history` and persistent, account-scoped MCP sync status in local SQLite. Retain the latest 500 terminal jobs plus active jobs; exclude CLI syncs, raw exception messages, credentials and health payloads. Mark unfinished jobs `interrupted` after restart rather than automatically resuming them.
- Add `limit`/`offset` and `data.pagination` to ten record-list query tools, with stable SQL ordering for raw samples and events. Keep filters unchanged and avoid syncing between pages; use `next_offset` until it is null. Sleep main-session statistics and data-quality metadata still describe the full selected date range.
- Add an OS-released per-database MCP server lock and cleanup regression tests for cancellation and failed startup/shutdown.

### Changed

- Advertise `query_daily_activity` and `query_workout_series` for consistent query naming. Existing `get_daily_summary` and `workout_series` calls remain supported, but legacy aliases are not duplicated in the 17-tool catalog.
- Clarify when to use daily activity rows, single-metric trends, raw body measurements, ordinary heart-rate samples and workout-specific curves.
- Align English/Chinese README and MCP contracts with current pagination and sync lifecycle behavior; guard tool catalog/documentation consistency with synthetic tests.

### Validation and limitations

- Validation uses synthetic data and mocked cloud responses only, not real Xiaomi credentials, accounts or health records. This release does not establish device/region compatibility.
- Glama re-evaluation is external and pending; the changes address reported deductions but do not guarantee a full score.
- The project remains unofficial, experimental and local-first. No public service, credential proxy, telemetry or automatic cloud sync is introduced.

## [0.3.2] - 2026-09-23

- Document all 15 MCP tools with purpose, alternatives, local/cloud effects, response shapes, units, parameter defaults and constraints; publish server guidance and explicit tool safety annotations without renaming existing tools.
- Reject invalid calendar dates and reversed ranges before dispatch, and add schema constraints for date/range selection, dataset enums, positive sample limits and workout-series bounds.
- Fix advertised metric-series behavior: `weight_kg` now reads the body-measurement cache (latest reading per stored day); weekly/monthly `latest` selects the last daily value instead of summing.
- Require MCP SDK >=1.12.0,<2.0 for the tool-schema validation and metadata API used by the server; verify the lower bound as well as the installed SDK.
- Add synthetic MCP wire-contract and metric-series regression tests. See `docs/mcp-tool-contracts.md` and `docs/tdqs-remediation-2026-09-21.md`; external TDQS re-evaluation remains pending.

- Correct cloud sleep stage labels to `2=deep`, `3=light`, `4=rem`, `5=awake` (#13, thanks @FibreCase), with synthetic regression coverage. Evidence is community-reported from four `cn`-region records, not a guarantee for every device or region. Code 1 remains unverified and falls back to light, as do other unknown codes.
- Existing stored sleep stages are not migrated automatically: after updating, explicitly re-sync the affected date range with `mi-fitness-bridge sync --type sleep --start-date YYYY-MM-DD --end-date YYYY-MM-DD` (replace the date placeholders), then regenerate any exports. No credentials or real health data are needed for the regression tests.

- Add an account-free bilingual static demo built only from the synthetic SQLite/JSON/CSV export fixture, plus compatibility limitations and a privacy-safe feedback form.
- Close read-only SQLite export connections explicitly to avoid leaked file handles, including Windows temporary-file cleanup failures.
- Add regression tests for synthetic web samples and export connection cleanup.

### Fixed

- Address missing sleep scores (#14) with a best-effort own-account daily aggregate report lookup when raw main-sleep records have no valid score. Match local wake date/source and reported segment boundaries conservatively; do not score naps, ambiguous devices, mismatched segments or conflicting reports. Keep raw scores authoritative, isolate invalid optional scores, and preserve base sleep records if the optional lookup fails. The endpoint remains experimental; encrypted HTTP mocks are not live-account verification.
- Add nullable `sleep_score_source` (`sleep_record` / `daily_report`) to sleep models, cache, MCP and exports with an additive cache migration. Preserve last known scores on re-sync only for unchanged session boundaries and nap flags; never carry them to changed sessions. Existing unknown provenance remains null. Re-sync affected dates after updating; export alone does not fetch scores.

- Daily-activity deduplication now groups parallel device records by local minute even when their seconds differ, retaining one coherent largest record instead of summing duplicates (fixes #12).

- Reject malformed login JSON, invalid field types/redirects and missing session cookies with credential-safe errors; validate responses before changing adapter/keyring state.
- Preserve valid token rotation on redirect network failure without including redirect URLs or keyring exception content in diagnostics; add respx protocol regressions.

- Validate Xiaomi login payload fields before reading authentication values, returning a clear authentication error instead of leaking `KeyError`/base64 parsing exceptions when the cloud response is incomplete.
- Added synthetic regression coverage for incomplete and malformed login payloads.


### Security

- Removed the `--user-id` / `--pass-token` flags from `mi-fitness-bridge setup`; credentials are now only accepted through the interactive prompt, so a passToken can no longer end up in shell history.
- The Xiaomi login redirect `location` (server-controlled input) is validated against an allowlist of Xiaomi-owned HTTPS hosts (`*.xiaomi.com`, `*.mi.com`) before it is followed, closing an SSRF/credential-leak vector.
- `setup` and `doctor` print a prominent warning when the active keyring backend stores secrets weakly or not at all (fail/null/plaintext backends); the flow is not blocked.
- On POSIX, the SQLite database file is created with `0600`, its directory with `0700`, and export files with `0600` (unchanged on Windows, where ACLs apply).
- Removed the `store_raw_payloads` config field: it was declared but never read anywhere (dead configuration that never took effect). Existing `config.json` files containing the key keep loading (pydantic ignores unknown fields).
- `get_profile` no longer returns the plaintext `user_id` to the model; it now returns `account_id_masked`.
- Account-id masking is unified between the MCP server and the CLI via a shared `auth.mask_account_id`: a fixed six asterisks plus only the last 2 characters (inputs of length ≤ 2 are fully masked, empty values return `None`). The server previously kept the first 3 and last 2 characters with length-preserving asterisks, which leaked the id length and disagreed with the CLI output.
- CSV exports escape formula injection: string cells whose first non-whitespace character is `=`, `+`, `-`, `@` (leading spaces/Tabs/CR are stripped before the check) are prefixed with a single quote. Strings that parse as numbers (including negatives and decimals, e.g. `-3.5`) are no longer escaped, because the irreversible quote prefix would corrupt them on re-import.
- After a successful Xiaomi login the rotated `passToken` is written back to the keyring (previously it lived only in memory, so the next start failed with the stale token); a keyring write failure logs a warning without interrupting the sync.
- `doctor` warns when a non-default database path is in use (`--db` or `MI_FITNESS_DB_PATH`): on Windows the tool does not tighten ACLs on custom locations, so the user must verify permissions themselves (e.g. with `icacls`).
- The README privacy sections now warn that `query_*` tool results flow through the MCP client into the cloud LLM behind it, and that the server must only be wired to a local client over local stdio — never to a remote or hosted agent.

### Fixed

- Daily-activity steps no longer double-count when two sources (e.g. phone and band) report the same minute: records are merged per (local date, minute timestamp) taking the larger value, and the suppressed overlap is logged (fixes #11 — synced step counts ran tens to hundreds of steps above the app on dual-device days; measured +73/+208 steps on real data before the fix).
- Sync no longer stalls permanently on one bad record: `_sync_range` isolates per-record failures — a record that fails insert/validation increments `skipped` (previously stuck at 0 forever) and is logged in a per-range `bad_records` list (capped at 20 entries, error text truncated to 200 chars, no sensitive payload values), while the remaining records continue and the sync-state watermark still advances using the last successful record's timestamp. Chunk-level (adapter) failures keep the existing abort-and-report behaviour.
- Cloud adapter `iter_*` generators skip and count records whose `time` field is missing, unparsable, or earlier than year 2000, instead of collapsing ids to `..._0` and timestamps to 1970; an aggregate warning reports the skipped count per data type.
- Upserts now refresh all mutable columns: `body_measurements` also updates `bone_mass_kg` / `visceral_fat_score` / `basal_metabolism_kcal` / `metabolic_age`, `workouts` also updates `end_at` / `activity_type` / `avg_pace_sec_per_km` / `max_pace_sec_per_km` / `total_steps`, and `sleep_sessions` also updates `start_at` / `end_at` / `is_nap`.
- `workout_series` no longer filters heart-rate samples by a `workout` sample_type the cloud adapter never writes (it only stores passive/active/resting), which made the filtered query always empty. The series now uses every sample inside the activity window, and `data_quality.sample_type` reports the types actually observed (`None` when the window is empty).
- Version strings aligned at 0.3.1 across `pyproject.toml`, `src/mi_fitness_mcp/__init__.py`, and `server.json`; the release checklist now includes a version-consistency check.
- Body-measurement records with a missing or zero `weight` are skipped instead of crashing the generator on the `weight_kg > 0` validation (same class of bug as the earlier `bmi=0` fix).
- Leftover `shkyyy18/mi-bridge` repository references replaced with `shkyyy18/mi_fitness_data_bridge` in `server.json`, `pyproject.toml`, both READMEs, and the issue-template config (the `mi-bridge` server nickname in the MCP client config examples is intentionally kept).
- README.en.md "External contributions" statement corrected: two outside PRs have been merged (#3 docs, #7 feature) and #10 is under review.

### Changed

- List queries (`query_heart_rate`, `query_spo2`, `query_stress`, `query_abnormal_heart_beat`) push `limit` down to SQL `LIMIT` instead of loading the full table and slicing in Python, and default to a hard cap of 5000 rows when no limit is given.
- `query_sleep` preserves its raw start-date session list and adds a wake-date main-sleep summary with coverage, missing-date, duplicate-session, nap, score-availability, and invalid-record quality metadata; missing dates are never averaged as zero sleep.
- Project renamed to 米桥 / Mi Bridge; README GitHub links point to the new `shkyyy18/mi-bridge` repository name, and the trademark disclaimer is a standalone prominent line.
- The MIT license text of upstream author Aleksej Kubulashvili is preserved in a NOTICE block at the top of `LICENSE`, with the license history (MIT before 2026-08-03, AGPL-3.0-only after) stated in the README.
- Added the own copyright line `Copyright (c) 2026 shkyyy18 and contributors` to the NOTICE block of `LICENSE` for the AGPL-3.0-only portion.
- Dropped the unused `click` and `rich` dependencies.
- The issue-template security contact link now points at `SECURITY.md` (private vulnerability reporting is not enabled on the repository yet).

## [0.3.1] - 2026-08-13

### Added

- `--db` option and `MI_FITNESS_DB_PATH` environment variable to override the SQLite database location for `sync`, `export`, `serve`, and `doctor`; precedence is CLI option > environment variable > default platform location. This enables test and multi-database isolation, which the platformdirs default cannot provide (it ignores `LOCALAPPDATA` on Windows).
- "How to get user_id and passToken" guidance in the README configuration sections (browser-cookie method and QR-login tooling), referenced from `doctor` output when no configuration file is found.
- Git Bash virtualenv activation command in the installation instructions.
- Export-sensitivity note in `docs/export-format.md` and the README privacy sections: exports contain no passToken but do carry plaintext `user_id` identifier columns and must be handled as sensitive personal data.
- Warn after successful CLI exports when selected datasets contain zero rows; exported JSON/CSV bytes are unchanged (#7, thanks @pollychen-lab).

### Changed

- `load_config()` no longer writes a default `config.json` on first run; configuration is persisted only by the explicit `setup` command.
- README test-suite counts updated to the current 46 tests.

## [0.3.0] - 2026-08-13

### Added

- Agent-safe `workout_series` MCP tool: auto-downsamples workout time series under a hard `max_points` cap (default 400, max 500) using fixed time-bucket means aggregated in SQLite, reports honest `downsampled`/`source_points`/`returned_points`/`method` metadata, and always includes full-resolution stats (avg/min/max/quantiles) and heart-rate time-in-zone.
- `data_quality` field (coverage days, missing metrics, last sync time) on `query_workouts` and `get_daily_summary` responses.
- Synthetic 3-hour ride fixture (10,800 1 Hz heart-rate points with known ground-truth stats) and regression tests for the downsampling pipeline.
- `workout_series` contract `agent-safe-series/v1`: top-level `start_time`, `t_unit` (`seconds_from_start`), `unit`, `contract_version`, and `requested_resolution_seconds` (alongside the effective `resolution_seconds`); `stats.percentile_method` (`linear_interpolation`); `time_in_zone.reference_source` (`activity_recorded_max` / `observed_max` / `caller_provided`); `data_quality.actual_samples`, `data_quality.sample_interval_seconds`, and `data_quality.coverage_anchor`.
- Optional `reference_max_hr` input on `workout_series` so agents can normalize time-in-zone against a consistent reference when comparing activities.
- Duration-anchored coverage in `workout_series`: `expected_samples` is computed from the activity's nominal duration (workout `duration_minutes`, else the recorded start/end), so samples missing at the start or end of an activity surface as `coverage_ratio < 1.0` instead of looking like a shorter, fully-sampled workout; falls back to the first-to-last sample span (`coverage_anchor: "sample_span"`) when no nominal duration is recorded.
- Garmin-layout counterpart of the synthetic 3-hour ride fixture (`tests/garmin_fixtures.py`, `metricDescriptors`/`activityDetailMetrics` shape) plus cross-format regression tests proving both layouts yield identical stats and downsampled points, including a sensor-gap scenario (garmin-mcp issue #19).

### Changed

- **Breaking:** `workout_series` `points[].t` is now a numeric offset in seconds from `start_time` instead of an ISO timestamp string.

- Hide passToken entry in the interactive setup flow.
- Close the experimental cloud adapter reliably after CLI diagnostics and synchronization.
- Use `cn` consistently as the default cloud region.
- Reject malformed or reversed export date ranges before reading the local database.
- Apply configured HTTP limits, retries, pagination, sync chunking, and operation timeouts to CLI diagnostics and synchronization.
- Reject invalid synchronization lookback and chunk sizes instead of risking non-terminating chunk loops.
- Report partial and failed CLI synchronization results accurately instead of displaying them as successful.
- Return a non-zero process status when diagnostics are not ready or any synchronization is partial/failed.

## [0.2.0] - 2026-07-15

### Added

- Independent `mi-fitness-data-bridge` package and repository boundary.
- SQLite, JSON, CSV, Python, and MCP-compatible access paths.
- Dataset/date-filtered `export` command.
- `mi-fitness-bridge` command with the `mi-fitness-mcp` compatibility alias.
- Local keyring setup and diagnostic commands.
- Security, contribution, CI, and third-party attribution documentation.
- Synthetic release screenshot with no credentials or personal health data.

### Changed

- Preserved the `mi_fitness_mcp` Python namespace for downstream compatibility.
- Clarified that the Xiaomi cloud adapter is unofficial and experimental.

[0.3.1]: https://github.com/shkyyy18/mi_fitness_data_bridge/releases/tag/v0.3.1
[0.3.0]: https://github.com/shkyyy18/mi_fitness_data_bridge/releases/tag/v0.3.0
[0.2.0]: https://github.com/shkyyy18/mi_fitness_data_bridge/releases/tag/v0.2.0
