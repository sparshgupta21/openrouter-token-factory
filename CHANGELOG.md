# Changelog

All notable changes to this project are documented here.

The format is based on [Keep a Changelog 1.1.0](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Optional `ortf/phantomgpu` mode for serving models on your Colab GPU through a local relay, with $0 ORTF accounting and opt-in OpenRouter fallback.
- CI `compose-config` job that validates `docker-compose.yml`.
- `VERSION` file as the single source of the package version.
- `requirements.txt` with exact deployment pins used by the Docker image and CI.
- README hero image and badges.
- `GOVERNANCE.md`, `CONTRIBUTING.md` and `.env.example`.
- This changelog.

### Changed

- Router-mode tests mock OpenRouter's `/endpoints` API and no longer need network access.
- CI installs the pinned `requirements.txt` and uses the null keyring backend.
- The Docker image builds pinned dependency wheels in their own cached layer.
- `ortf.__version__` and `/health` read the version from package metadata.
- Development tools use exact version pins.

### Fixed

- README, user guide, and governance docs now describe the uptime filter as a preference
  with fallback, the daily budget as an estimate-based reservation rather than a hard cap
  on billed spend, and the local response cache's on-disk storage.

### Security

- `ortf/secure-zdr` applies redaction as a floor and keeps a `block` policy instead of
  downgrading it.
- ZDR-required requests only reach a secondary provider marked private; otherwise they use
  the OpenRouter ZDR path or fail with a clear error.
- Streamed responses always close the upstream stream, record usage and release the budget
  reservation, including on client disconnect; `:free` to paid fallbacks are billed at the
  served model's reported cost.
- Catalog models with missing prices are budgeted at the baseline rate instead of `$0`.
- Remote `/v1/ortf/stats` callers see only their own token's data; the local dashboard is
  unchanged.
- SSE failover waits for content, tool, reasoning or refusal output before committing,
  and retries (streaming and non-streaming) skip failed candidates.
- The v2 vault reader validates cipher and KDF labels and bounds the PBKDF2 iteration
  count before deriving a key.

## [0.1.0] - 2026-12-15

Initial implementation.
