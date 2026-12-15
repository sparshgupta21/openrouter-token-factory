"""Phase 5/6 CLI verification tests via Typer CliRunner."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from ortf.cli import app

runner = CliRunner()


def test_cli_help_simulate_token_and_setup(ortf_home: Path) -> None:
    res_help = runner.invoke(app, ["--help"])
    assert res_help.exit_code == 0
    assert "simulate" in res_help.stdout
    assert "setup" in res_help.stdout

    res_sim = runner.invoke(
        app,
        ["simulate", "Architect a multi-tenant RBAC service", "--mode", "free-only"],
    )
    assert res_sim.exit_code == 0
    assert "frontier" in res_sim.stdout
    assert "openrouter/free" in res_sim.stdout

    res_tok = runner.invoke(app, ["token", "create", "--name", "cli-test", "--daily-budget", "3.0"])
    assert res_tok.exit_code == 0
    assert "ortf_local_" in res_tok.stdout

    res_list = runner.invoke(app, ["token", "list"])
    assert res_list.exit_code == 0
    assert "cli-test" in res_list.stdout

    res_setup = runner.invoke(app, ["setup", "vscode"])
    assert res_setup.exit_code == 0
    assert "127.0.0.1:8787/v1" in res_setup.stdout
    assert "ortf_local_" in res_setup.stdout
