# Contributing

## Branching & Pull Requests

- Branch from `main` using `feature/<short-name>` or `fix/<short-name>`.
- Open pull requests targeting `main`.

## Commit Messages

Use Conventional Commit prefixes:

- `feat:` new functionality
- `fix:` bug fixes
- `chore:` maintenance, dependencies, or tooling
- `refactor:` code changes without behavior changes
- `test:` test additions or updates
- `docs:` documentation updates
- `release:` version bumps and release preparation

## Before Opening a Pull Request

1. Ensure the test suite and linter pass locally:
   ```bash
   pytest -v
   ruff check .
   ```
2. Update `README.md` (and `docs/USER_GUIDE.md` when applicable) in the same PR whenever user-facing behavior changes.
3. Add an entry under `[Unreleased]` in `CHANGELOG.md` following [Keep a Changelog](https://keepachangelog.com/).

## Secrets & Local State

Never commit API keys, passphrases, `.env` files, `*.db` databases, or vault files (`vault.enc`, `*.key`, `.ortf/`). Use `.env.example` for safe placeholder configuration only.
