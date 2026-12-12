import os
import sys
import json
from pathlib import Path
from typing import Optional, Dict, Any

import typer
from rich import print
import requests

app = typer.Typer(help="Duplicate Cherry Servers by cloning config")

API_BASE = "https://api.cherryservers.com/v1"
DEFAULT_ACCOUNT = "default"
DEFAULT_CONFIG_FILE = Path(__file__).parent.parent / "config.txt"


def _read_cherry_token(profile: str = DEFAULT_ACCOUNT, config_file: Path = DEFAULT_CONFIG_FILE) -> Optional[str]:
    """Read Cherry token from config.txt."""
    token = os.getenv("CHERRY_AUTH_TOKEN")
    if token:
        return token
    
    if config_file.exists():
        cur = None
        for line in config_file.read_text().splitlines():
            line = line.strip()
            if line.startswith("[") and line.endswith("]"):
                cur = line.strip("[]")
            elif cur == profile and line.lower().startswith("token="):
                return line.split("=", 1)[1].strip()
    
    return None


def cherry_get(path: str, token: str) -> Dict[str, Any]:
    """GET request to Cherry API."""
    r = requests.get(f"{API_BASE}{path}", headers={"Authorization": f"Bearer {token}"}, timeout=30)
    r.raise_for_status()
    return r.json()


def cherry_post(path: str, token: str, data: Dict[str, Any]) -> Dict[str, Any]:
    """POST request to Cherry API."""
    r = requests.post(
        f"{API_BASE}{path}",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json=data,
        timeout=30
    )
    r.raise_for_status()
    return r.json()


def get_server_config(token: str, server_id: int) -> Dict[str, Any]:
    """Fetch server details."""
    return cherry_get(f"/servers/{server_id}", token)


def get_server_project(token: str, server_id: int) -> int:
    """Find which project contains this server."""
    teams = cherry_get("/teams", token)
    for team in teams:
        tid = team["id"]
        projects = cherry_get(f"/teams/{tid}/projects", token)
        for proj in projects:
            pid = proj["id"]
            svs = cherry_get(f"/projects/{pid}/servers", token)
            for s in svs:
                if s["id"] == server_id:
                    return pid
    raise RuntimeError(f"Server {server_id} not found in any project")


def duplicate_server(
    source_server_id: int,
    new_hostname: str,
    token: str,
) -> Dict[str, Any]:
    """Clone server config and create new server."""
    print(f"[cyan]Fetching source server {source_server_id}...[/cyan]")
    src = get_server_config(token, source_server_id)
    
    print(f"[cyan]Source: {src['hostname']} ({src['id']})[/cyan]")
    print(f"[cyan]Plan: {src.get('plan', {}).get('name', 'unknown')}[/cyan]")
    print(f"[cyan]Region: {src.get('region', {}).get('name', 'unknown')}[/cyan]")
    print(f"[cyan]OS: {src.get('operating_system', {}).get('name', 'unknown')}[/cyan]")
    # Debug: print all server data
    # print(f"[dim]Full data: {json.dumps(src, indent=2, default=str)}[/dim]")
    
    # Extract key fields
    plan_id = src.get("plan", {}).get("id")
    region_id = src.get("region", {}).get("id")
    image = src.get("image")
    
    if not all([plan_id, region_id]):
        raise RuntimeError("Missing plan or region from source server")
    
    print(f"[cyan]Extracted: plan={plan_id}, region={region_id}, image={image}[/cyan]")
    
    # Find project
    pid = get_server_project(token, source_server_id)
    print(f"[cyan]Project ID: {pid}[/cyan]")
    
    # Create new server with same specs
    print(f"[yellow]Creating new server: {new_hostname}...[/yellow]")
    payload = {
        "hostname": new_hostname,
        "plan_id": plan_id,
        "region_id": region_id,
    }
    if image:
        payload["image"] = image
    
    try:
        new_srv = cherry_post(f"/projects/{pid}/servers", token, payload)
        print(f"[green]✓ Created server {new_srv['id']}: {new_srv['hostname']}[/green]")
    except Exception as e:
        print(f"[red]API Error: {e}[/red]")
        print(f"[red]Payload sent: {payload}[/red]")
        raise
    
    # Print new server details
    if "ip_addresses" in new_srv:
        ips = new_srv["ip_addresses"]
        if ips:
            print(f"[green]IP: {ips[0].get('address', 'N/A')}[/green]")
    
    return new_srv


@app.command()
def duplicate(
    source_id: int = typer.Argument(..., help="Source server ID to clone"),
    name: Optional[str] = typer.Option(None, help="New hostname (defaults to source-copy-{timestamp})"),
    account: str = typer.Option(DEFAULT_ACCOUNT, help="Cherry account profile"),
    config_file: Path = typer.Option(DEFAULT_CONFIG_FILE, help="Path to config.txt"),
):
    """Duplicate a Cherry Server by cloning its configuration."""
    token = _read_cherry_token(account, config_file)
    if not token:
        print("[red]No Cherry token found. Set CHERRY_AUTH_TOKEN or config.txt[/red]")
        raise typer.Exit(1)
    
    if not name:
        from datetime import datetime
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        name = f"source-copy-{ts}"
    
    try:
        new_srv = duplicate_server(source_id, name, token)
        print(f"\n[green]Success! New server ID: {new_srv['id']}[/green]")
    except Exception as e:
        print(f"[red]Error: {e}[/red]")
        raise typer.Exit(1)


if __name__ == "__main__":
    app()

