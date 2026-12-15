"""Phase 5/6 CLI verification tests via Typer CliRunner."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import respx
from typer.testing import CliRunner

from ortf.cli import app

runner = CliRunner()


def test_cli_init_with_api_key_flag(
    ortf_home: Path,
    mock_keyring: dict[tuple[str, str], str],
    monkeypatch,
) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    with respx.mock(assert_all_called=False) as mock_router:
        mock_router.get("https://openrouter.ai/api/v1/key").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": {
                        "limit_remaining": 0.0,
                        "free_model_daily_requests": {"remaining": 50, "limit": 50},
                    }
                },
            )
        )
        mock_router.get("https://openrouter.ai/api/v1/credits").mock(
            return_value=httpx.Response(
                200,
                json={"data": {"total_credits": 0.0, "total_usage": 0.0}},
            )
        )
        res = runner.invoke(app, ["init", "--api-key", "sk-or-v1-cli-test"])
    assert res.exit_code == 0
    assert "OpenRouter Key Verified" in res.stdout
    assert "ortf_local_" in res.stdout
    assert (ortf_home / "config.yaml").exists()
    assert (ortf_home / "providers.yaml").exists()

    res_status = runner.invoke(app, ["service", "status"])
    assert res_status.exit_code == 0
    assert "Auto-start installed:" in res_status.stdout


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


def test_cli_setup_vscode_apply_merges_preserving_existing(
    ortf_home: Path,
    tmp_path: Path,
    monkeypatch,
) -> None:
    vscode_user = tmp_path / "Code" / "User"
    vscode_user.mkdir(parents=True, exist_ok=True)
    existing_file = vscode_user / "chatLanguageModels.json"
    existing_file.write_text(json.dumps([{"name": "Google", "vendor": "gemini"}]), encoding="utf-8")
    monkeypatch.setenv("ORTF_VSCODE_USER_DIR", str(vscode_user))

    res = runner.invoke(app, ["setup", "vscode", "--apply"])
    assert res.exit_code == 0
    data = json.loads(existing_file.read_text(encoding="utf-8"))
    names = [d["name"] for d in data]
    assert "Google" in names
    assert "OpenRouter Token Factory" in names
    ortf_group = next(d for d in data if d["name"] == "OpenRouter Token Factory")
    assert ortf_group["vendor"] == "customendpoint"
    assert len(ortf_group["models"]) == 5
    assert ortf_group["models"][0]["requestHeaders"]["Authorization"].startswith("Bearer ortf_local_")
