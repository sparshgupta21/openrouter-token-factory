# Changelog

All notable changes to this project are documented here.

The format is based on [Keep a Changelog 1.1.0](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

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

## [0.1.0] - 2026-12-15

Initial implementation.
