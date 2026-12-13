import os
import sys
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from datetime import datetime
from typing import List, Optional, Dict

import typer
from rich import print

app = typer.Typer(help="Cherry Servers radiodl backup to Backblaze (rclone, append-only)")

API_BASE = "https://api.cherryservers.com/v1"
DEFAULT_PATHS = ["/radiodl"]
DEFAULT_ACCOUNT = "humanitiesclinic@gmail.com"
DEFAULT_CREDS_FILE = Path(__file__).parent.parent / "server_creds.csv"
STATUS_FILE = Path(__file__).parent.parent / "backup_status.json"
DEFAULT_DEST_REMOTE = "backblaze:zzRADIO-DL-fromCherryServers-ONLYCOPY"
import csv


@dataclass
class Server:
    id: int
    hostname: str
    ip: str
    plan_name: Optional[str] = None
    region_name: Optional[str] = None
    os_name: Optional[str] = None
    status: Optional[str] = None
    created_at: Optional[str] = None
    next_billing_date: Optional[str] = None


def _read_cherry_token(profile: str = DEFAULT_ACCOUNT) -> Optional[str]:
    # 1) Environment variable
    token = os.getenv("CHERRY_AUTH_TOKEN")
    if token:
        return token

    # 2) config.txt in working directory
    cfg_file = Path.cwd() / "config.txt"
    if cfg_file.exists():
        cur = None
        for line in cfg_file.read_text().splitlines():
            line = line.strip()
            if line.startswith("[") and line.endswith("]"):
                cur = line.strip("[]")
            elif cur == profile and line.lower().startswith("token="):
                return line.split("=", 1)[1].strip()

    return None


def _load_status() -> Dict:
    if not STATUS_FILE.exists():
        return {"servers": {}}
    try:
        return json.loads(STATUS_FILE.read_text())
    except Exception:
        return {"servers": {}}


def _save_status(status: Dict) -> None:
    STATUS_FILE.write_text(json.dumps(status, indent=2, sort_keys=True))


def _get_account_username(account: str) -> str:
    """Extract username from email (part before @). If no @, return as-is."""
    if "@" in account:
        return account.split("@")[0]
    return account


def _load_creds(creds_file: Path) -> Dict[str, tuple]:
    """Load IP -> (user, password) mapping from CSV."""
    creds = {}
    if not creds_file.exists():
        return creds
    for line in creds_file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(",")
        if len(parts) >= 2:
            ip = parts[0].strip()
            user = parts[1].strip() if len(parts) >= 2 else "root"
            pw = parts[2].strip() if len(parts) >= 3 else ""
            creds[ip] = (user, pw)
    return creds


def _update_creds_from_configs(config_dir: Path) -> Dict[str, tuple]:
    """Parse radiodl_cloud_config*.sh files and extract IP,user,password."""
    creds = {}
    if not config_dir.exists():
        return creds
    for cfg_file in sorted(config_dir.glob("radiodl_cloud_config*.sh")):
        ip = user = pw = None
        for line in cfg_file.read_text().splitlines():
            if "SERVER_IP=" in line:
                ip = line.split("=", 1)[1].strip().strip('"')
            elif "SERVER_USER=" in line:
                user = line.split("=", 1)[1].strip().strip('"')
            elif "SERVER_PASSWORD=" in line:
                pw = line.split("=", 1)[1].strip().strip('"')
        if ip:
            creds[ip] = (user or "root", pw or "")
    return creds


def _merge_update_creds(config_dir: Path, creds_file: Path) -> int:
    """BWTF + merge existing creds CSV with latest from config files (append-only). Returns total count."""
    # BWTF
    if creds_file.exists():
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup = creds_file.parent / f"{creds_file.stem}_backup_{ts}{creds_file.suffix}"
        backup.write_text(creds_file.read_text())
        print(f"Backed up creds to: {backup}")
    existing = _load_creds(creds_file)
    found = _update_creds_from_configs(config_dir)
    merged = {**existing, **found}
    with creds_file.open("w") as f:
        for ip in sorted(merged.keys()):
            user, pw = merged[ip]
            f.write(f"{ip},{user},{pw}\n")
    return len(merged)


def _calculate_next_billing_date(created_at: Optional[str]) -> Optional[str]:
    """Calculate next billing date relative to current time.
    Billing is on (created_day - 1) at 08:00 GMT+8.
    Returns datetime string in format: YYYY-MM-DD HH:MM:SS+08:00
    """
    if not created_at:
        return None
    try:
        from datetime import datetime, timedelta, timezone
        import calendar

        # Parse ISO format
        if "T" in created_at:
            created_dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        else:
            created_dt = datetime.fromisoformat(created_at)

        # Billing day is one day before anniversary
        billing_day = created_dt.day - 1
        if billing_day < 1:
            # If anniversary is 1st, billing is last day of previous month
            if created_dt.month == 1:
                billing_day = calendar.monthrange(created_dt.year - 1, 12)[1]
            else:
                billing_day = calendar.monthrange(created_dt.year, created_dt.month - 1)[1]

        # Get current time in GMT+8
        gmt8_tz = timezone(timedelta(hours=8))
        now_gmt8 = datetime.now(gmt8_tz)

        # Try this month's billing date at 08:00 GMT+8
        try:
            next_bill = datetime(now_gmt8.year, now_gmt8.month, billing_day, 8, 0, 0, tzinfo=gmt8_tz)
        except ValueError:
            # Day doesn't exist in this month (e.g. Feb 30), use last day
            last_day = calendar.monthrange(now_gmt8.year, now_gmt8.month)[1]
            next_bill = datetime(now_gmt8.year, now_gmt8.month, last_day, 8, 0, 0, tzinfo=gmt8_tz)

        # If billing time already passed, move to next month
        if next_bill <= now_gmt8:
            next_month = now_gmt8.month + 1
            next_year = now_gmt8.year
            if next_month > 12:
                next_month = 1
                next_year += 1

            try:
                next_bill = datetime(next_year, next_month, billing_day, 8, 0, 0, tzinfo=gmt8_tz)
            except ValueError:
                last_day = calendar.monthrange(next_year, next_month)[1]
                next_bill = datetime(next_year, next_month, last_day, 8, 0, 0, tzinfo=gmt8_tz)

        return next_bill.strftime("%Y-%m-%d %H:%M:%S%z")
    except Exception:
        return None


def cherry_get(path: str, token: str):
    import requests
    r = requests.get(f"{API_BASE}{path}", headers={"Authorization": f"Bearer {token}"}, timeout=30)
    r.raise_for_status()
    return r.json()


def discover_servers(token: str) -> List[Server]:
    teams = cherry_get("/teams", token)
    servers: List[Server] = []
    for team in teams:
        tid = team["id"]
        projects = cherry_get(f"/teams/{tid}/projects", token)
        for proj in projects:
            pid = proj["id"]
            svs = cherry_get(f"/projects/{pid}/servers", token)
            for s in svs:
                ip = s.get("ip_addresses", [{}])[0].get("address")
                if not ip:
                    continue
                created_at = s.get("created_at")
                servers.append(Server(
                    id=s["id"],
                    hostname=s.get("hostname") or s.get("name"),
                    ip=ip,
                    plan_name=s.get("plan", {}).get("name"),
                    region_name=s.get("region", {}).get("name"),
                    os_name=s.get("operating_system", {}).get("name"),
                    status=s.get("status"),
                    created_at=created_at,
                    next_billing_date=_calculate_next_billing_date(created_at)
                ))
    return servers


def rclone_copy(src_spec: str, dest_spec: str, password: Optional[str] = None, verbose: bool = False) -> None:
    """rclone copy: append-only via --backup-dir for changed files."""
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = f"{dest_spec.rsplit('/', 1)[0]}-changed/{ts}"
    
    env = os.environ.copy()
    verbose_flags = "-vv" if verbose else "-v"
    
    if password:
        env["RCLONE_SFTP_PASS"] = password
    
    cmd = [
        "rclone", "copy", src_spec, dest_spec,
        "--backup-dir", backup_dir,
        verbose_flags
    ]
    
    try:
        result = subprocess.run(cmd, env=env, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(f"rclone failed with exit code {result.returncode}: {result.stderr}")
        if verbose:
            print(result.stdout)
    except Exception as e:
        raise RuntimeError(f"rclone copy failed: {e}")


def rclone_size(remote_path: str) -> int:
    """Get size in bytes from rclone size."""
    try:
        result = subprocess.run(
            ["rclone", "size", remote_path, "--json"],
            capture_output=True, text=True, timeout=120
        )
        if result.returncode == 0:
            data = json.loads(result.stdout)
            return int(data.get("bytes", 0))
    except Exception:
        pass
    return 0


@app.command()
def update_creds(
    config_dir: Path = typer.Option(Path.home() / "Documents", help="Directory with radiodl_cloud_config*.sh files"),
    creds_file: Path = typer.Option(DEFAULT_CREDS_FILE, help="CSV file to update"),
):
    """Update server_creds.csv from radiodl_cloud_config*.sh files (append-only)."""
    total = _merge_update_creds(config_dir, creds_file)
    print(f"[green]Updated {creds_file} (total {total})[/green]")


@app.command()
def backup(
    paths: List[str] = typer.Option(DEFAULT_PATHS, help="Source paths on servers", show_default=True),
    dest: str = typer.Option(DEFAULT_DEST_REMOTE, help="Remote destination (e.g. backblaze:Radiodl/path)"),
    account: str = typer.Option(DEFAULT_ACCOUNT, help="Cherry account profile"),
    creds_file: Optional[Path] = typer.Option(DEFAULT_CREDS_FILE, help="CSV file with IP,user,password per server"),
    concurrency: int = typer.Option(1, help="Parallel servers (default: 1 = one-by-one)"),
    dry_run: bool = typer.Option(False, help="Preview without copying"),
    include: Optional[List[str]] = typer.Option(None, help="Include only these servers (hostname or IP, repeatable)"),
    only: Optional[List[str]] = typer.Option(None, help="Alias for --include"),
    exclude: Optional[List[str]] = typer.Option(None, help="Exclude these servers (hostname or IP, repeatable)"),
    include_by_index_mod: Optional[str] = typer.Option(None, help="Include servers by index modulo (e.g. 0:20 = index 0 out of 20)"),
    verbose: bool = typer.Option(False, help="Show verbose rclone output"),
):
    token = _read_cherry_token(account)
    if not token:
        print("[red]No Cherry token found. Set CHERRY_AUTH_TOKEN or config.txt[/red]")
        raise typer.Exit(1)

    servers = discover_servers(token)
    if not servers:
        print("[yellow]No servers found[/yellow]")
        raise typer.Exit(0)

    # Handle --only as alias for --include
    include_list = include or only or []
    exclude_list = exclude or []

    # Filter servers by include/exclude or by index modulo
    if include_by_index_mod:
        # Parse M:N notation
        try:
            mod_index_str, mod_total_str = include_by_index_mod.split(":")
            mod_index = int(mod_index_str)
            mod_total = int(mod_total_str)
            if mod_index < 0 or mod_index >= mod_total or mod_total <= 0:
                raise ValueError(f"Invalid modulo range: {mod_index}:{mod_total}")
        except (ValueError, IndexError) as e:
            print(f"[red]Invalid --include-by-index-mod format. Use M:N (e.g., 0:20)[/red]")
            raise typer.Exit(1)
        
        filtered_servers = []
        for idx, s in enumerate(servers):
            if idx % mod_total == mod_index:
                filtered_servers.append(s)
        servers = filtered_servers
        print(f"Filtered by index modulo {mod_index}:{mod_total} to {len(servers)} server(s)")
        if not servers:
            print("[yellow]No servers match filter criteria[/yellow]")
            raise typer.Exit(0)
    elif include_list or exclude_list:
        filtered_servers = []
        for s in servers:
            # Check include filter (if specified, must match)
            if include_list:
                if not any(match.lower() in s.hostname.lower() or match == s.ip or match == str(s.id) for match in include_list):
                    continue
            # Check exclude filter (if specified, must not match)
            if exclude_list:
                if any(match.lower() in s.hostname.lower() or match == s.ip or match == str(s.id) for match in exclude_list):
                    continue
            filtered_servers.append(s)
        servers = filtered_servers
        print(f"Filtered to {len(servers)} server(s)")
        if not servers:
            print("[yellow]No servers match filter criteria[/yellow]")
            raise typer.Exit(0)

    # Ensure creds are up to date (append-only)
    if creds_file:
        total = _merge_update_creds(Path.home() / "Documents", creds_file)
        print(f"Creds merged (total {total})")

    # Load credentials mapping
    creds_map = _load_creds(creds_file) if creds_file else {}
    if creds_file and creds_file.exists():
        print(f"Loaded credentials for {len(creds_map)} servers from {creds_file}")

    # Load size/backup status and sort servers
    status = _load_status()
    status_servers = status.get("servers", {})

    def _server_sort_key_with_context(s: Server):
        info = status_servers.get(s.ip, {})
        remote_bytes = int(info.get("remote_size_bytes", 0))
        size_gb_int = int(remote_bytes / (1024**3)) if remote_bytes > 0 else 0
        billing = s.next_billing_date if s.next_billing_date else "9999-12-31"
        return (size_gb_int == 0, size_gb_int if size_gb_int > 0 else float("inf"), billing, s.hostname)

    # Only sort if --include was not specified (preserve user's --include order)
    if not include_list:
        servers = sorted(servers, key=_server_sort_key_with_context)

    workers = concurrency

    print(f"Destination remote: {dest}")
    print(f"Servers discovered: {len(servers)}")

    if dry_run:
        for s in servers:
            for p in paths:
                print(f"DRY-RUN: rclone copy :sftp,host={s.ip},user=root,pass=*** {p} -> {dest}/{_get_account_username(account)}_{s.hostname}_{s.ip}_{s.id}/{Path(p).name}")
        raise typer.Exit(0)

    from concurrent.futures import ThreadPoolExecutor, as_completed

    errors = []
    per_server_results = []  # (hostname, ip, result, error)

    def work(s: Server, idx: int):
        try:
            print(f"[{idx+1}/{len(servers)}] Starting: {s.hostname} (ID: {s.id})")
            # Match server by IP to get credentials
            user = "root"
            password = None
            if s.ip in creds_map:
                user, password = creds_map[s.ip]
            else:
                raise RuntimeError(f"No credentials for {s.hostname}")

            if not password:
                raise RuntimeError(f"No password for {s.hostname}")

            max_retries = 3
            # Obscure password for rclone
            obscure_result = subprocess.run(["rclone", "obscure", password], capture_output=True, text=True)
            obscured_pw = obscure_result.stdout.strip()
            for p in paths:
                # Build rclone SFTP source with inline connection string
                src = f":sftp,host={s.ip},user={user},pass={obscured_pw}:{p}/"
                
                # Generate folder name with account, hostname, IP, and server ID
                username = _get_account_username(account)
                folder_name = f"{username}_{s.hostname}_{s.ip}_{s.id}"
                dest_path = f"{dest}/{folder_name}/{Path(p).name}"

                # Create destination directory
                mkdir_cmd = ["rclone", "mkdir", dest_path]
                subprocess.run(mkdir_cmd, capture_output=True, text=True)
                
                # Repeat copy until remote size is known and matches or exceeds local
                for attempt in range(max_retries):
                    remote_size = rclone_size(dest_path)
                    if remote_size > 0:
                        # Check remote server size
                        ssh_cmd = ["sshpass", "-p", password, "ssh", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                                   f"{user}@{s.ip}", f"du -sb {p} 2>/dev/null || echo 0"]
                        r = subprocess.run(ssh_cmd, capture_output=True, text=True, timeout=60)
                        server_bytes = int(r.stdout.strip().split()[0]) if r.returncode == 0 and r.stdout.strip() else 0
                        
                        if remote_size >= server_bytes and server_bytes > 0:
                            break
                    
                    rclone_copy(src, dest_path, password=password, verbose=verbose)

            per_server_results.append((s.hostname, s.ip, "success", None))
            print(f"  ✓ Completed: {s.hostname}\n")
        except Exception as e:
            msg = str(e)
            errors.append((s.hostname, msg))
            per_server_results.append((s.hostname, s.ip, "error", msg))
            print(f"  ✗ Failed: {s.hostname} - {msg}\n")

    if workers == 1:
        # Sequential execution to preserve order
        for idx, s in enumerate(servers):
            work(s, idx)
    else:
        # Parallel execution
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(work, s, idx) for idx, s in enumerate(servers)]
            for _ in as_completed(futs):
                pass

    # Update status with backup results
    status = _load_status()
    status_servers = status.get("servers", {})
    now = datetime.now(datetime.UTC if hasattr(datetime, 'UTC') else __import__('datetime').timezone.utc).isoformat() + "Z"
    for hostname, ip, result, err in per_server_results:
        entry = status_servers.get(ip, {})
        entry["hostname"] = hostname
        entry["last_backup_at"] = now
        entry["last_backup_status"] = result
        if err:
            entry["last_error"] = err
        status_servers[ip] = entry
    status["servers"] = status_servers
    _save_status(status)

    if errors:
        print("[yellow]Errors occurred:[/yellow]")
        for host, err in errors:
            print(f"  {host}: {err}")
    else:
        print("[green]Done[/green]")


if __name__ == "__main__":
    app()
