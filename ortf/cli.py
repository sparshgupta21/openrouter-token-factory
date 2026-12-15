"""Typer CLI & Rich TUI for OpenRouter Token Factory (`ortf`)."""

from __future__ import annotations

import asyncio
import json
import os
import platform
import shutil
import signal
import sys
import time
from pathlib import Path
from typing import Annotated

import httpx
import typer
import uvicorn
from rich.console import Console
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.progress_bar import ProgressBar
from rich.table import Table
from rich.text import Text

from ortf import __version__
from ortf.catalog import CatalogService
from ortf.compressor import PromptCompressor
from ortf.config import (
    ensure_user_providers_file,
    get_ortf_home,
    load_config,
    load_providers_config,
    resolve_phantomgpu_config,
    save_user_config,
)
from ortf.db import DatabaseManager
from ortf.health import FreeRPMPacer
from ortf.models import KeyQuotaState, ORTFError, PIIAction, RoutingMode
from ortf.profiler import IntentProfiler
from ortf.router import RoutingEngine
from ortf.security import SecurityEngine
from ortf.vault import VaultError, create_client_token, store_master_api_key

app = typer.Typer(
    name="ortf",
    help="OpenRouter Token Factory — local-first LLM routing proxy, CLI, and security firewall.",
    no_args_is_help=True,
)
token_app = typer.Typer(help="Manage scoped local `ortf_local_...` client tokens.")
service_app = typer.Typer(help="Install or uninstall the background proxy daemon.")
app.add_typer(token_app, name="token")
app.add_typer(service_app, name="service")

console = Console()


async def _open_db() -> DatabaseManager:
    db = DatabaseManager(get_ortf_home() / "ortf.db")
    await db.initialize()
    return db


@app.command()
def version() -> None:
    """Print the installed `ortf` version."""
    console.print(f"openrouter-token-factory [bold cyan]{__version__}[/bold cyan]")


@app.command()
def init(
    skip_key: Annotated[
        bool,
        typer.Option(
            "--skip-key",
            help="Skip OpenRouter API key entry (e.g. for local Ollama-only usage).",
        ),
    ] = False,
    api_key: Annotated[
        str | None,
        typer.Option(
            "--api-key",
            envvar="OPENROUTER_API_KEY",
            help="OpenRouter API key (or set OPENROUTER_API_KEY env var).",
        ),
    ] = None,
    show_input: Annotated[
        bool,
        typer.Option(
            "--show-input",
            help="Show key characters while typing/pasting if your terminal blocks hidden paste.",
        ),
    ] = False,
) -> None:
    """Initialize `~/.ortf/`, validate and store your OpenRouter key, and create a local token."""
    cfg = load_config()
    pcfg = load_providers_config()
    or_base = pcfg.providers["openrouter"].base_url if "openrouter" in pcfg.providers else "https://openrouter.ai/api/v1"

    resolved_key = "" if skip_key else (api_key or "").strip()
    if not skip_key and not resolved_key:
        if not show_input:
            console.print(
                "[dim]Tip: Input is hidden (no asterisks appear). Right-click or Shift+Insert pastes on Windows, or re-run with --show-input or --api-key.[/dim]"
            )
        resolved_key = typer.prompt(
            "Enter your OpenRouter API key (leave blank to skip for local Ollama only)",
            default="",
            hide_input=not show_input,
            show_default=False,
        ).strip()

    recommended_mode = RoutingMode.AUTO
    if resolved_key:
        async def _validate_and_store() -> KeyQuotaState:
            cat = CatalogService(base_url=or_base, health_config=cfg.health)
            try:
                return await cat.sync_key_quota(resolved_key, force=True)
            finally:
                await cat.close()

        try:
            quota = asyncio.run(_validate_and_store())
            credit_str = (
                f"${quota.credit_remaining:.4f}"
                if quota.credit_remaining is not None
                else "Unlimited / Pay-as-you-go"
            )
            console.print(
                Panel.fit(
                    f"[green]OpenRouter Key Verified[/green]\n"
                    f"Credit Balance: [bold]{credit_str}[/bold]\n"
                    f"Daily :free Quota: [bold]{quota.free_daily_remaining} / {quota.free_daily_limit}[/bold]",
                    title="Account Status",
                )
            )
            if quota.credit_remaining is not None and quota.credit_remaining <= 0.0:
                recommended_mode = RoutingMode.FREE_ONLY
            else:
                recommended_mode = RoutingMode.AUTO
        except httpx.HTTPError as exc:
            console.print(f"[red]Failed to validate OpenRouter key:[/red] {exc}")
            raise typer.Exit(code=1)

        try:
            backend = store_master_api_key(resolved_key)
        except VaultError:
            passphrase = typer.prompt(
                "OS keyring unavailable. Enter passphrase for encrypted vault (~/.ortf/vault.enc)",
                hide_input=not show_input,
            )
            backend = store_master_api_key(resolved_key, passphrase=passphrase)
        console.print(f"Master API key stored safely in [bold]{backend}[/bold] vault.")
    else:
        console.print("[yellow]Skipped OpenRouter API key (local/offline mode).[/yellow]")

    cfg.routing.default_mode = recommended_mode
    config_path = save_user_config(cfg)
    providers_path = ensure_user_providers_file()
    console.print(
        f"Saved configuration to [bold]{config_path}[/bold] (default_mode=[cyan]{recommended_mode.value}[/cyan]) "
        f"and providers to [bold]{providers_path}[/bold]."
    )

    async def _create_initial_token() -> str:
        db = await _open_db()
        try:
            raw_tok, _ = await create_client_token(db, name="default-local")
            return raw_tok
        finally:
            await db.close()

    raw_token = asyncio.run(_create_initial_token())
    console.print(
        Panel.fit(
            f"[bold green]{raw_token}[/bold green]\n"
            "Save this client token now — it will not be shown again.\n"
            f"Proxy URL: [cyan]http://{cfg.server.host}:{cfg.server.port}/v1[/cyan]",
            title="Initial Scoped Client Token",
        )
    )


@app.command()
def serve(
    host: str | None = typer.Option(None, "--host", help="Bind host (default from config)."),
    port: int | None = typer.Option(None, "--port", help="Bind port (default from config)."),
) -> None:
    """Launch the local FastAPI routing proxy with Uvicorn."""
    cfg = load_config()
    bind_host = host or cfg.server.host
    bind_port = port or cfg.server.port
    pid_file = get_ortf_home() / "ortf.pid"
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(str(os.getpid()), encoding="utf-8")
    console.print(
        f"Starting OpenRouter Token Factory on [bold cyan]http://{bind_host}:{bind_port}/v1[/bold cyan]..."
    )
    try:
        uvicorn.run("ortf.proxy:app", host=bind_host, port=bind_port, log_level="info")
    finally:
        if pid_file.exists():
            try:
                pid_file.unlink()
            except OSError:
                pass


@token_app.command("create")
def token_create(
    name: str = typer.Option(..., "--name", help="Client label (e.g. vscode-copilot, cursor)."),
    daily_budget: float = typer.Option(5.0, "--daily-budget", help="Daily USD spend cap."),
    mode: str | None = typer.Option(
        None,
        "--mode",
        help="Allowed mode(s), comma-separated (default: all modes).",
    ),
    privacy: Annotated[
        PIIAction,
        typer.Option("--privacy", help="Default PII handling policy."),
    ] = PIIAction.AUTO_UPGRADE_ZDR,
) -> None:
    """Create a scoped `ortf_local_...` client bearer token."""
    allowed_modes = (
        [RoutingMode(m.strip()) for m in mode.split(",") if m.strip()]
        if mode
        else list(RoutingMode)
    )

    async def _run() -> tuple[str, str]:
        db = await _open_db()
        try:
            raw_tok, rec = await create_client_token(
                db,
                name=name,
                allowed_modes=allowed_modes,
                daily_budget_usd=daily_budget,
                privacy_level=privacy,
            )
            return raw_tok, rec.token_id
        finally:
            await db.close()

    raw_tok, tok_id = asyncio.run(_run())
    console.print(
        Panel.fit(
            f"Token ID: [cyan]{tok_id}[/cyan]\n"
            f"Name: [bold]{name}[/bold]\n"
            f"Daily Budget: [green]${daily_budget:.2f}[/green]\n"
            f"Secret: [bold green]{raw_tok}[/bold green]",
            title="Created Client Token",
        )
    )


@token_app.command("list")
def token_list() -> None:
    """List all local client tokens (hashes are never exposed)."""
    async def _run():
        db = await _open_db()
        try:
            return await db.list_client_tokens()
        finally:
            await db.close()

    records = asyncio.run(_run())
    table = Table(title="ORTF Scoped Client Tokens")
    table.add_column("Token ID", style="cyan")
    table.add_column("Name")
    table.add_column("Allowed Modes")
    table.add_column("Daily Cap", justify="right")
    table.add_column("Privacy")
    table.add_column("Status")

    for r in records:
        status = "[red]REVOKED[/red]" if r.revoked else "[green]ACTIVE[/green]"
        table.add_row(
            r.token_id,
            r.name,
            ", ".join(m.value for m in r.allowed_modes),
            f"${r.daily_budget_usd:.2f}",
            r.privacy_level.value,
            status,
        )
    console.print(table)


@token_app.command("revoke")
def token_revoke(token_id: str = typer.Argument(..., help="Token ID to revoke.")) -> None:
    """Revoke an existing client token immediately."""
    async def _run() -> bool:
        db = await _open_db()
        try:
            return await db.revoke_client_token(token_id)
        finally:
            await db.close()

    if asyncio.run(_run()):
        console.print(f"[green]Revoked token[/green] [bold]{token_id}[/bold].")
    else:
        console.print(f"[red]Token ID not found:[/red] {token_id}")
        raise typer.Exit(code=1)


def _render_top_dashboard(stats: dict) -> Layout:
    layout = Layout()
    layout.split_column(
        Layout(name="header", size=5),
        Layout(name="middle", size=6),
        Layout(name="requests"),
        Layout(name="breakers", size=6),
    )

    quota = stats.get("quota") or {}
    rem = int(quota.get("free_daily_remaining", 50))
    lim = max(1, int(quota.get("free_daily_limit", 50)))
    credit = quota.get("credit_remaining")
    credit_str = f"${credit:.4f}" if credit is not None else "Unlimited"

    header_text = Text.assemble(
        ("OpenRouter Token Factory ", "bold cyan"),
        (f"v{stats.get('version', __version__)}   ", "dim"),
        ("Mode: ", "bold"),
        (f"{stats.get('default_mode', 'auto')}   ", "green"),
        ("Balance: ", "bold"),
        (f"{credit_str}   ", "yellow"),
        (":free Quota: ", "bold"),
        (f"{rem}/{lim}", "magenta"),
    )
    bar = ProgressBar(total=lim, completed=rem, width=40)
    grid = Table.grid(expand=True)
    grid.add_row(header_text)
    grid.add_row(bar)
    layout["header"].update(Panel(grid, title="Live Status"))

    kpi = Table.grid(expand=True)
    kpi.add_column(ratio=1)
    kpi.add_column(ratio=1)
    kpi.add_column(ratio=1)
    kpi.add_column(ratio=1)
    hit_rate = float(stats.get("cache_hit_rate", 0.0)) * 100.0
    kpi.add_row(
        f"[bold]Requests:[/bold] {stats.get('total_requests', 0)}",
        f"[bold]Cache Hit Rate:[/bold] {hit_rate:.1f}%",
        f"[bold]Tokens Saved:[/bold] {stats.get('total_tokens_saved', 0)}",
        f"[bold green]Saved vs Flagship:[/bold green] ${stats.get('total_saved_usd', 0.0):.4f}",
    )
    layout["middle"].update(Panel(kpi, title="Savings & Throughput"))

    req_table = Table(expand=True, title="Recent Requests")
    req_table.add_column("Time", style="dim")
    req_table.add_column("Client")
    req_table.add_column("Tier")
    req_table.add_column("Model")
    req_table.add_column("Badges")
    req_table.add_column("Latency", justify="right")
    req_table.add_column("Cost", justify="right")

    for r in (stats.get("recent_requests") or [])[:10]:
        badges = []
        if r.get("cache_hit"):
            badges.append("CACHE")
        if r.get("pii_triggered"):
            badges.append("PII")
        req_table.add_row(
            str(r.get("timestamp", ""))[-8:],
            str(r.get("client_name", "")),
            str(r.get("tier", "")),
            str(r.get("selected_model", "")),
            ",".join(badges) or "-",
            f"{r.get('latency_ms', 0)}ms",
            f"${float(r.get('actual_cost_usd', 0.0)):.5f}",
        )
    layout["requests"].update(req_table)

    quarantined = stats.get("quarantined_routes") or []
    if quarantined:
        q_lines = [
            f"{q['route_key']} (failures={q['consecutive_failures']})" for q in quarantined
        ]
        layout["breakers"].update(
            Panel("\n".join(q_lines), title="Quarantined Routes", border_style="red")
        )
    else:
        layout["breakers"].update(
            Panel("[green]All monitored routes healthy[/green]", title="Circuit Breakers")
        )

    return layout


@app.command()
def top(
    url: str | None = typer.Option(
        None,
        "--url",
        help="Proxy base URL (defaults to configured http://host:port).",
    ),
) -> None:
    """Live terminal dashboard polling `GET /v1/ortf/stats` every 1.5s."""
    cfg = load_config()
    base = (url or f"http://{cfg.server.host}:{cfg.server.port}").rstrip("/")
    stats_url = f"{base}/v1/ortf/stats"

    with Live(console=console, refresh_per_second=2) as live:
        try:
            while True:
                try:
                    resp = httpx.get(stats_url, timeout=3.0)
                    resp.raise_for_status()
                    live.update(_render_top_dashboard(resp.json()))
                except (httpx.HTTPError, ValueError) as exc:
                    live.update(
                        Panel(
                            f"[red]Cannot reach ORTF proxy at {stats_url}[/red]\n{exc}",
                            title="Waiting for Proxy",
                        )
                    )
                time.sleep(1.5)
        except KeyboardInterrupt:
            pass


@app.command()
def simulate(
    prompt: str = typer.Argument(..., help="Prompt text to analyze offline."),
    mode: Annotated[
        RoutingMode,
        typer.Option("--mode", help="Routing mode to simulate."),
    ] = RoutingMode.AUTO,
) -> None:
    """Run SecurityEngine, PromptCompressor, IntentProfiler, and RoutingEngine offline."""
    cfg = load_config()
    messages = [{"role": "user", "content": prompt}]

    security = SecurityEngine(cfg.security)
    force_redact = mode == RoutingMode.SECURE_ZDR
    sec_report = security.scan_and_enforce(messages, force_redact=force_redact)
    if mode == RoutingMode.FREE_ONLY and sec_report.has_sensitive_data and sec_report.requires_zdr:
        sec_report = security.scan_and_enforce(
            messages,
            header_action=PIIAction.REDACT_LOCAL.value,
            token_privacy=PIIAction.REDACT_LOCAL,
            force_redact=True,
        )

    compressor = PromptCompressor(cfg.compression)
    compressed, tokens_saved = compressor.compress(sec_report.sanitized_messages)

    profiler = IntentProfiler()
    profile = profiler.profile({"messages": compressed})

    catalog = CatalogService(health_config=cfg.health)
    # Offline simulation: seed empty catalog cleanly without any network call
    router = RoutingEngine(
        config=cfg,
        catalog=catalog,
        pacer=FreeRPMPacer(cfg.routing.free_rpm_limit),
        providers_config=(
            resolve_phantomgpu_config(load_providers_config())
            if mode == RoutingMode.PHANTOMGPU
            else None
        ),
    )

    async def _route_offline():
        try:
            return await router.route(
                profile=profile,
                security_report=sec_report,
                quota=KeyQuotaState(
                    credit_remaining=0.0 if mode == RoutingMode.FREE_ONLY else 5.0,
                    free_daily_remaining=50,
                    free_daily_limit=50,
                ),
                header_mode=mode.value,
                acquire_pacer=False,
            )
        finally:
            await catalog.close()

    try:
        decision = asyncio.run(_route_offline())
    except ORTFError as exc:
        console.print(exc.message, markup=False)
        raise typer.Exit(1) from exc

    table = Table(title="ORTF Offline Route Simulation")
    table.add_column("Field", style="cyan")
    table.add_column("Value")
    table.add_row("Mode", decision.mode.value)
    table.add_row("Complexity Tier", decision.tier.value)
    table.add_row("SLA Profile", profile.sla.value)
    table.add_row("Estimated Input Tokens", str(profile.estimated_input_tokens))
    table.add_row("Compression Tokens Saved", str(tokens_saved))
    table.add_row(
        "Capabilities",
        f"tools={profile.needs_tools}, json={profile.needs_json}, vision={profile.needs_vision}",
    )
    table.add_row(
        "PII Findings",
        ", ".join(sec_report.findings) if sec_report.findings else "None",
    )
    table.add_row("Injection Warnings", ", ".join(sec_report.injection_reasons) or "None")
    table.add_row("ZDR Enforced", str(decision.zdr_enforced))
    table.add_row("Primary Model", decision.primary_model)
    table.add_row("Fallback Chain", " -> ".join(decision.fallback_models))
    table.add_row("Max Tokens", str(decision.max_tokens))
    console.print(table)


def _vscode_user_dir() -> Path:
    env_dir = os.environ.get("ORTF_VSCODE_USER_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    system = platform.system().lower()
    if system == "windows":
        appdata = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
        return appdata / "Code" / "User"
    if system == "darwin":
        return Path.home() / "Library" / "Application Support" / "Code" / "User"
    return Path.home() / ".config" / "Code" / "User"


def _build_vscode_group(base_url: str, token: str) -> dict:
    chat_url = f"{base_url}/chat/completions"
    headers = {"Authorization": f"Bearer {token}"}
    return {
        "name": "OpenRouter Token Factory",
        "vendor": "customendpoint",
        "apiKey": token,
        "apiType": "chat-completions",
        "models": [
            {
                "id": "ortf/auto",
                "name": "ORTF Auto (Free + Smart Paid)",
                "url": chat_url,
                "toolCalling": True,
                "vision": True,
                "maxInputTokens": 128000,
                "maxOutputTokens": 8192,
                "requestHeaders": headers,
            },
            {
                "id": "ortf/free-only",
                "name": "ORTF Free Only (18 RPM Paced)",
                "url": chat_url,
                "toolCalling": True,
                "vision": False,
                "maxInputTokens": 128000,
                "maxOutputTokens": 8192,
                "requestHeaders": headers,
            },
            {
                "id": "ortf/paid",
                "name": "ORTF Paid (:floor Cheapest)",
                "url": chat_url,
                "toolCalling": True,
                "vision": True,
                "maxInputTokens": 128000,
                "maxOutputTokens": 8192,
                "requestHeaders": headers,
            },
            {
                "id": "ortf/secure-zdr",
                "name": "ORTF Secure ZDR (Zero Retention + PII Redact)",
                "url": chat_url,
                "toolCalling": True,
                "vision": False,
                "maxInputTokens": 128000,
                "maxOutputTokens": 8192,
                "requestHeaders": headers,
            },
            {
                "id": "ortf/fast",
                "name": "ORTF Fast (Low Latency SLA)",
                "url": chat_url,
                "toolCalling": True,
                "vision": True,
                "maxInputTokens": 128000,
                "maxOutputTokens": 8192,
                "requestHeaders": headers,
            },
        ],
    }


def _apply_vscode_chat_models(base_url: str, token: str) -> Path:
    target = _vscode_user_dir() / "chatLanguageModels.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    existing: list = []
    if target.exists():
        raw = target.read_text(encoding="utf-8").strip()
        if raw:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                existing = [
                    item
                    for item in parsed
                    if not (isinstance(item, dict) and item.get("name") == "OpenRouter Token Factory")
                ]
    existing.append(_build_vscode_group(base_url, token))
    target.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
    return target


@app.command()
def setup(
    target: str = typer.Argument(
        ...,
        help="Target IDE or SDK: vscode, cursor, cline, continue, node",
    ),
    apply: Annotated[
        bool,
        typer.Option(
            "--apply",
            help="Automatically write the VS Code chatLanguageModels.json config (vscode only).",
        ),
    ] = False,
) -> None:
    """Generate a scoped client token and ready-to-paste config for an IDE or SDK."""
    normalized = target.strip().lower()
    valid_targets = {"vscode", "cursor", "cline", "continue", "node"}
    if normalized not in valid_targets:
        console.print(
            f"[red]Unknown setup target '{target}'.[/red] Choose one of: {', '.join(sorted(valid_targets))}"
        )
        raise typer.Exit(code=1)

    cfg = load_config()
    base_url = f"http://{cfg.server.host}:{cfg.server.port}/v1"
    label_map = {
        "vscode": "vscode-copilot",
        "cursor": "cursor",
        "cline": "cline",
        "continue": "continue",
        "node": "node-sdk",
    }

    async def _mint() -> str:
        db = await _open_db()
        try:
            raw_tok, _ = await create_client_token(db, name=label_map[normalized])
            return raw_tok
        finally:
            await db.close()

    token = asyncio.run(_mint())

    if normalized == "vscode":
        if apply:
            written_path = _apply_vscode_chat_models(base_url, token)
            console.print(
                f"[green]Updated VS Code config[/green] at [bold]{written_path}[/bold] "
                "with all 5 `ortf/*` models. Run `Developer: Reload Window` in VS Code."
            )
        snippet = (
            "1. Open VS Code Command Palette (Ctrl+Shift+P) -> 'Chat: Manage Language Models' -> Add Models -> Custom Endpoint.\n"
            f"   Or edit %APPDATA%\\Code\\User\\chatLanguageModels.json (Windows) / ~/.config/Code/User/chatLanguageModels.json (Linux).\n"
            f"2. Endpoint URL: {base_url}/chat/completions\n"
            f"3. API Key: {token}\n\n"
            "chatLanguageModels.json entry:\n"
            "{\n"
            '  "name": "OpenRouter Token Factory",\n'
            '  "vendor": "customendpoint",\n'
            f'  "apiKey": "{token}",\n'
            '  "apiType": "chat-completions",\n'
            '  "models": [\n'
            '    {\n'
            '      "id": "ortf/auto",\n'
            '      "name": "ORTF Auto (Free + Smart Paid)",\n'
            f'      "url": "{base_url}/chat/completions",\n'
            '      "toolCalling": true,\n'
            '      "vision": true,\n'
            '      "maxInputTokens": 128000,\n'
            '      "maxOutputTokens": 8192,\n'
            '      "requestHeaders": {\n'
            f'        "Authorization": "Bearer {token}"\n'
            "      }\n"
            "    }\n"
            "  ]\n"
            "}"
        )
    elif normalized == "cursor":
        snippet = (
            "Cursor -> Settings -> Models -> OpenAI API Key & Override OpenAI Base URL:\n"
            f"  Base URL: {base_url}\n"
            f"  API Key:  {token}\n"
            "  Custom Models: ortf/auto, ortf/free-only, ortf/paid, ortf/secure-zdr, ortf/fast"
        )
    elif normalized == "cline":
        snippet = (
            "Cline -> Settings -> API Provider = OpenAI Compatible:\n"
            f"  Base URL: {base_url}\n"
            f"  API Key:  {token}\n"
            "  Model ID: ortf/auto"
        )
    elif normalized == "continue":
        snippet = (
            "# Add to ~/.continue/config.yaml\n"
            "models:\n"
            "  - name: ORTF Auto\n"
            "    provider: openai\n"
            "    model: ortf/auto\n"
            f"    apiBase: {base_url}\n"
            f"    apiKey: {token}\n"
            "  - name: ORTF Free Only\n"
            "    provider: openai\n"
            "    model: ortf/free-only\n"
            f"    apiBase: {base_url}\n"
            f"    apiKey: {token}"
        )
    else:  # node
        snippet = (
            'import OpenAI from "openai";\n\n'
            "const client = new OpenAI({\n"
            f'  baseURL: "{base_url}",\n'
            f'  apiKey: "{token}",\n'
            "});\n\n"
            "const res = await client.chat.completions.create({\n"
            '  model: "ortf/auto",\n'
            '  messages: [{ role: "user", content: "Hello from Node.js!" }],\n'
            "});\n"
            "console.log(res.choices[0].message.content);"
        )

    console.print(Panel(snippet, title=f"ORTF Setup — {normalized}", border_style="cyan"))


def _service_target_path() -> tuple[str, Path]:
    system = platform.system().lower()
    if system == "linux":
        return "linux", Path.home() / ".config" / "systemd" / "user" / "ortf.service"
    if system == "darwin":
        return "darwin", Path.home() / "Library" / "LaunchAgents" / "com.ortf.proxy.plist"
    appdata = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    return (
        "windows",
        appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "ortf-proxy.bat",
    )


@service_app.command("install")
def service_install() -> None:
    """Install a user-level background daemon for `ortf serve`."""
    os_name, target = _service_target_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    ortf_bin = shutil.which("ortf") or f'"{sys.executable}" -m ortf.cli'

    if os_name == "linux":
        unit = (
            "[Unit]\n"
            "Description=OpenRouter Token Factory Proxy\n"
            "After=network.target\n\n"
            "[Service]\n"
            f"ExecStart={ortf_bin} serve\n"
            "Restart=on-failure\n\n"
            "[Install]\n"
            "WantedBy=default.target\n"
        )
        target.write_text(unit, encoding="utf-8")
    elif os_name == "darwin":
        plist = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0"><dict>\n'
            "  <key>Label</key><string>com.ortf.proxy</string>\n"
            "  <key>ProgramArguments</key><array>\n"
            f"    <string>{sys.executable}</string><string>-m</string><string>ortf.cli</string><string>serve</string>\n"
            "  </array>\n"
            "  <key>RunAtLoad</key><true/>\n"
            "  <key>KeepAlive</key><true/>\n"
            "</dict></plist>\n"
        )
        target.write_text(plist, encoding="utf-8")
    else:
        bat = f'@echo off\nstart /b "" "{sys.executable}" -m ortf.cli serve\n'
        target.write_text(bat, encoding="utf-8")

    console.print(f"[green]Installed service definition at[/green] [bold]{target}[/bold]")


@service_app.command("uninstall")
def service_uninstall() -> None:
    """Remove the user-level background daemon definition."""
    _, target = _service_target_path()
    if target.exists():
        target.unlink()
        console.print(f"[green]Removed service definition[/green] {target}")
    else:
        console.print(f"[yellow]No service definition found at[/yellow] {target}")


@service_app.command("status")
def service_status() -> None:
    """Check auto-start installation status and whether the local proxy is responding."""
    cfg = load_config()
    _, target = _service_target_path()
    installed = target.exists()
    health_url = f"http://{cfg.server.host}:{cfg.server.port}/health"
    running = False
    try:
        resp = httpx.get(health_url, timeout=2.0)
        running = resp.status_code == 200
    except httpx.HTTPError:
        running = False

    console.print(
        f"Auto-start installed: [{'green' if installed else 'yellow'}]{installed}[/] ({target})"
    )
    console.print(
        f"Proxy reachable: [{'green' if running else 'red'}]{running}[/] ({health_url})"
    )


@service_app.command("stop")
def service_stop() -> None:
    """Stop a running `ortf serve` background process using its PID file."""
    pid_file = get_ortf_home() / "ortf.pid"
    if not pid_file.exists():
        console.print("[yellow]No running `ortf serve` PID file found.[/yellow]")
        raise typer.Exit(code=0)

    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
        os.kill(pid, signal.SIGTERM)
        console.print(f"[green]Sent stop signal to `ortf serve` (PID {pid}).[/green]")
    except (ValueError, OSError) as exc:
        console.print(f"[yellow]Could not stop process cleanly:[/yellow] {exc}")
    finally:
        try:
            pid_file.unlink()
        except OSError:
            pass


if __name__ == "__main__":
    app()
