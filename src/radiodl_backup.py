import os
import sys
import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from datetime import datetime
from typing import List, Optional, Dict

import typer
from rich import print
from rich.progress import Progress, BarColumn, TimeRemainingColumn, SpinnerColumn

app = typer.Typer(help="Cherry Servers radiodl backup (append-only)")

API_BASE = "https://api.cherryservers.com/v1"
DEFAULT_PATHS = ["/radiodl"]
DEFAULT_DEST_GLOB = "/Volumes/*/zzRADIO-DL-fromCherryServers-ONLYCOPY"
DEFAULT_ACCOUNT = "humanitiesclinic@gmail.com"
DEFAULT_CREDS_FILE = Path(__file__).parent.parent / "server_creds.csv"
STATUS_FILE = Path(__file__).parent.parent / "backup_status.json"
SUMMARY_CSV_MASTER = Path(__file__).parent.parent / "summary_data.csv"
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


def _dest_root() -> Path:
    # Only accept external volumes; pick first match if any
    matches = sorted(Path("/Volumes").glob("*/zzRADIO-DL-fromCherryServers-ONLYCOPY"))
    if matches:
        return matches[0]
    # No fallback to home; return an indicative path under /Volumes so caller can error out
    return Path("/Volumes/zzRADIO-DL-fromCherryServers-ONLYCOPY")


def _ensure_dir(p: Path):
    p.mkdir(parents=True, exist_ok=True)


def _load_status() -> Dict:
    if not STATUS_FILE.exists():
        return {"servers": {}}
    try:
        return json.loads(STATUS_FILE.read_text())
    except Exception:
        return {"servers": {}}


def _save_status(status: Dict) -> None:
    STATUS_FILE.write_text(json.dumps(status, indent=2, sort_keys=True))


def _get_sort_key_unified(row_or_server):
    """Unified sort key for master_data (dict) or Server objects.
    Sort by: integer GB (smallest first), 0s/nils at bottom, then next_billing_date, then hostname.
    """
    if isinstance(row_or_server, dict):
        # For master_data dict rows
        remote_str = row_or_server['Remote']  # e.g. "15.28GB"
        size_gb_int = int(float(remote_str.replace('GB', '')))
        billing = row_or_server['Next Bill'] if row_or_server['Next Bill'] != 'N/A' else '9999-12-31'
        hostname = row_or_server['Server']
    else:
        # For Server objects (used in backup command)
        status_servers = {}  # Will be populated from context
        info = status_servers.get(row_or_server.ip, {}) if hasattr(row_or_server, 'ip') else {}
        remote_bytes = int(info.get("remote_size_bytes", 0))
        size_gb_int = int(remote_bytes / (1024**3)) if remote_bytes > 0 else 0
        billing = row_or_server.next_billing_date if row_or_server.next_billing_date else "9999-12-31"
        hostname = row_or_server.hostname
    
    return (size_gb_int == 0, size_gb_int if size_gb_int > 0 else float('inf'), billing, hostname)


def _get_account_username(account: str) -> str:
    """Extract username from email (part before @). If no @, return as-is."""
    if '@' in account:
        return account.split('@')[0]
    return account


def _get_summary_csv_paths(account: str) -> tuple:
    """Return (master_path, snapshot_prefix) for account-namespaced CSVs.
    Uses username (part before @) in filenames."""
    username = _get_account_username(account)
    master = SUMMARY_CSV_MASTER.parent / f"summary_data_{username}.csv"
    snapshot_prefix = SUMMARY_CSV_MASTER.parent / f"summary_data_{username}"
    return (master, snapshot_prefix)


def _load_summary_csv(account: str) -> Dict[str, Dict]:
    """Load account-namespaced summary CSV into dict by IP. Returns {ip: {col: val, ...}}."""
    master_path, _ = _get_summary_csv_paths(account)
    data = {}
    if not master_path.exists():
        return data
    try:
        with master_path.open('r') as f:
            reader = csv.DictReader(f)
            for row in reader:
                ip = row.get('IP', '')
                if ip:
                    data[ip] = row
    except Exception:
        pass
    return data


def _save_summary_csv(rows_data: List[Dict], account: str) -> None:
    """Save rows to both master and timestamped CSV for account."""
    if not rows_data:
        return
    
    fieldnames = list(rows_data[0].keys())
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    master_path, snapshot_prefix = _get_summary_csv_paths(account)
    
    # Write master CSV
    with master_path.open('w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows_data)
    
    # Write timestamped snapshot
    snapshot_path = Path(f"{snapshot_prefix}_{ts}.csv")
    with snapshot_path.open('w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows_data)


def _load_creds(creds_file: Path) -> Dict[str, tuple]:
    """Load IP -> (user, password) mapping from CSV."""
    creds = {}
    if not creds_file.exists():
        return creds
    for line in creds_file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        parts = line.split(',')
        if len(parts) >= 2:
            ip = parts[0].strip()
            user = parts[1].strip() if len(parts) >= 2 else 'root'
            pw = parts[2].strip() if len(parts) >= 3 else ''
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
            if 'SERVER_IP=' in line:
                ip = line.split('=', 1)[1].strip().strip('"')
            elif 'SERVER_USER=' in line:
                user = line.split('=', 1)[1].strip().strip('"')
            elif 'SERVER_PASSWORD=' in line:
                pw = line.split('=', 1)[1].strip().strip('"')
        if ip:
            creds[ip] = (user or 'root', pw or '')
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
    with creds_file.open('w') as f:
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
        if 'T' in created_at:
            created_dt = datetime.fromisoformat(created_at.replace('Z', '+00:00'))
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


def rsync_copy(src_spec: str, dest_dir: Path, ssh_key: Optional[Path] = None, password: Optional[str] = None, progress: Optional[Progress]=None, task_id=None, verbose: bool = False):
    """Append-only rsync: never delete; changed files get timestamp-renamed."""
    _ensure_dir(dest_dir)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_suffix = f"_{ts}"
    
    # Build rsync cmd with SSH key or password
    env = os.environ.copy()
    # Determine verbosity flags
    verbose_flags = "-vv" if verbose else "-v"
    
    if password:
        # Use sshpass for password auth; pass password via environment
        env["SSHPASS"] = password
        ssh_cmd = "sshpass -p $SSHPASS ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null"
        cmd = f'rsync {verbose_flags} -avz --progress --backup --suffix={backup_suffix} --no-perms --no-owner --no-group -e "{ssh_cmd}" {src_spec} {str(dest_dir) + "/"}'
        use_shell = True
    elif ssh_key:
        cmd = [
            "rsync", verbose_flags, "-avz", "--progress",
            "--backup", f"--suffix={backup_suffix}",
            "--no-perms", "--no-owner", "--no-group",
            "-e", f"ssh -i {ssh_key} -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null",
            src_spec, str(dest_dir) + "/"
        ]
        use_shell = False
    else:
        cmd = [
            "rsync", verbose_flags, "-avz", "--progress",
            "--backup", f"--suffix={backup_suffix}",
            "--no-perms", "--no-owner", "--no-group",
            src_spec, str(dest_dir) + "/"
        ]
        use_shell = False
    
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env, shell=use_shell)
        for line in proc.stdout:  # type: ignore
            if verbose:
                print(line.rstrip())
            if progress and task_id:
                progress.update(task_id, advance=0)
        ret = proc.wait()
        if ret != 0:
            raise RuntimeError(f"rsync failed with exit code {ret}")
    except Exception as e:
        raise RuntimeError(f"rsync failed: {e}")


def _verify_files(hostname: str, ip: str, user: str, password: str, remote_path: str, local_path: Path) -> tuple:
    """Verify remote vs local files by size and mtime. Returns (corrupt_files, verification_log_path)."""
    from datetime import datetime
    
    _ensure_dir(local_path)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_file = local_path.parent / f"verification_{hostname}_{ts}.txt"
    
    corrupt_files = []
    
    try:
        # Get remote file list: find /radiodl -type f -printf "%s %T@ %p\n"
        ssh_cmd = ["sshpass", "-p", password, "ssh", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                   f"{user}@{ip}", f"find {remote_path} -type f -printf '%s %T@ %p\\n' 2>/dev/null"]
        result = subprocess.run(ssh_cmd, capture_output=True, text=True, timeout=120)
        remote_files = {}
        if result.returncode == 0 and result.stdout.strip():
            for line in result.stdout.strip().splitlines():
                parts = line.split()
                if len(parts) >= 3:
                    size, mtime, fpath = int(parts[0]), float(parts[1]), ' '.join(parts[2:])
                    remote_files[fpath] = (size, mtime)
        
        # Get local file list using Python (portable on macOS)
        local_files = {}
        for root, _, files in os.walk(local_path):
            for name in files:
                fp = os.path.join(root, name)
                try:
                    st = os.stat(fp)
                    local_files[fp] = (int(st.st_size), float(st.st_mtime))
                except Exception:
                    continue
        
        # Write verification report
        with log_file.open('w') as f:
            f.write(f"Filename | Remote Filepath | Local Filepath | Remote Size (B) | Local Size (B) | Remote mtime | Local mtime | Size Match | mtime Match | Status\n")
            f.write("="*180 + "\n")
            
            # Check all remote files
            for remote_fpath, (remote_size, remote_mtime) in remote_files.items():
                filename = Path(remote_fpath).name
                # Skip known files to exclude
                if filename == "radio_bycron.php_bycontroller.txt":
                    continue
                # Find corresponding local file (strip remote_path prefix)
                rel_path = remote_fpath[len(remote_path):].lstrip('/')
                expected_local = local_path / rel_path
                
                if str(expected_local) in local_files:
                    local_size, local_mtime = local_files[str(expected_local)]
                    size_match = "match" if remote_size == local_size else "mismatch"
                    mtime_match = "match" if abs(remote_mtime - local_mtime) < 1 else "mismatch"
                    status = "verified" if size_match == "match" and mtime_match == "match" else "corrupt"
                    if status == "corrupt":
                        corrupt_files.append(str(expected_local))
                    f.write(f"{filename} | {remote_fpath} | {str(expected_local)} | {remote_size} | {local_size} | {remote_mtime} | {local_mtime} | {size_match} | {mtime_match} | {status}\n")
                else:
                    status = "missing"
                    corrupt_files.append(str(expected_local))
                    f.write(f"{filename} | {remote_fpath} | (not found) | {remote_size} | 0 | {remote_mtime} | 0 | mismatch | mismatch | {status}\n")
        
        return (corrupt_files, log_file)
    except Exception as e:
        print(f"[red]Verification failed for {hostname}: {e}[/red]")
        return ([], log_file)


@app.command()
def update_creds(
    config_dir: Path = typer.Option(Path.home() / "Documents", help="Directory with radiodl_cloud_config*.sh files"),
    creds_file: Path = typer.Option(DEFAULT_CREDS_FILE, help="CSV file to update"),
):
    """Update server_creds.csv from radiodl_cloud_config*.sh files (append-only)."""
    total = _merge_update_creds(config_dir, creds_file)
    print(f"[green]Updated {creds_file} (total {total})[/green]")


@app.command(name="summary")
@app.command(name="check-space")
def check_space(
    account: str = typer.Option(DEFAULT_ACCOUNT, help="Cherry account profile"),
    creds_file: Optional[Path] = typer.Option(DEFAULT_CREDS_FILE, help="CSV file with server credentials"),
    paths: List[str] = typer.Option(DEFAULT_PATHS, help="Paths to check on servers"),
    verify_threshold: float = typer.Option(90.0, help="Only verify files if completion >= this percent"),
    full: bool = typer.Option(False, help="Show full details: ID, Plan, Region, OS, Status, Created date"),
    dest: Optional[Path] = typer.Option(None, help="Local destination root"),
):
    """Check disk space needed per server and total."""
    token = _read_cherry_token(account)
    if not token:
        print("[red]No Cherry token found. Set CHERRY_AUTH_TOKEN or config.txt[/red]")
        raise typer.Exit(1)

    servers = discover_servers(token)
    if not servers:
        print("[yellow]No servers found[/yellow]")
        raise typer.Exit(0)

    # Auto-update credentials from config files (append-only)
    if creds_file:
        total = _merge_update_creds(Path.home() / "Documents", creds_file)
        print(f"Creds merged (total {total})")
    
    creds_map = _load_creds(creds_file) if creds_file else {}
    if creds_file and creds_file.exists():
        print(f"Loaded credentials for {len(creds_map)} servers from {creds_file}")
    dest_root = dest if dest else _dest_root()
    print("\n" + "="*80)
    print(f"DESTINATION ROOT: {dest_root}")
    print("="*80)
    print("\nSearch algorithm: Searches /Volumes for folder with EXACT name 'zzRADIO-DL-fromCherryServers-ONLYCOPY'")
    print("(use --dest flag to override)\n")
    
    print(f"Checking {len(servers)} servers...\n")
    
    from concurrent.futures import ThreadPoolExecutor, as_completed
    
    # Create server_map before check_server so it's available in the function
    server_map = {s.hostname: s for s in servers}
    
    def check_server(s: Server):
        if s.ip not in creds_map:
            return (s.hostname, s.ip, 0, 0, "no credentials")
        
        user, password = creds_map[s.ip]
        if not password:
            return (s.hostname, s.ip, 0, 0, "no password")
        
        # Get remote size
        remote_size_bytes = 0
        for p in paths:
            try:
                ssh_cmd = ["sshpass", "-p", password, "ssh", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                           f"{user}@{s.ip}", f"du -sb {p} 2>/dev/null || echo 0"]
                result = subprocess.run(ssh_cmd, capture_output=True, text=True, timeout=30)
                if result.returncode == 0 and result.stdout.strip():
                    parts = result.stdout.strip().split()
                    if parts:
                        remote_size_bytes += int(parts[0])
            except Exception as e:
                return (s.hostname, s.ip, 0, 0, str(e))
        
        # Get local downloaded size (macOS: use du -sk and convert KB→bytes)
        local_size_bytes = 0
        username = _get_account_username(account)
        folder_name = f"{username}_{s.hostname}_{s.ip}_{s.id}"
        local_path = dest_root / folder_name
        if local_path.exists():
            try:
                # du -sk uses 1K blocks on macOS
                result = subprocess.run(["du", "-sk", str(local_path)], capture_output=True, text=True, timeout=60)
                if result.returncode == 0 and result.stdout.strip():
                    parts = result.stdout.strip().split()
                    if parts:
                        local_kb = int(parts[0])
                        local_size_bytes = local_kb * 1024
            except Exception:
                pass
        
        return (s.hostname, s.ip, remote_size_bytes, local_size_bytes, None)
    
    results = []  # (hostname, ip, remote_size_bytes, local_size_bytes)
    verify_map: Dict[str, str] = {}  # hostname -> verify status summary
    
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(check_server, s): s for s in servers}
        for i, fut in enumerate(as_completed(futs), 1):
            hostname, ip, remote_size_bytes, local_size_bytes, err = fut.result()
            print(f"[{i}/{len(servers)}] {hostname}...")
            if err:
                print(f"  Skipped: {err}")
            else:
                results.append((hostname, ip, remote_size_bytes, local_size_bytes))
                # conditional verification per server if above threshold
                completion_pct = (local_size_bytes / remote_size_bytes * 100) if remote_size_bytes > 0 else 0
                if completion_pct >= verify_threshold:
                    # Need creds to verify
                    if ip in creds_map and creds_map[ip][1]:
                        user, password = creds_map[ip]
                        total_corrupt = 0
                        for p in paths:
                            username = _get_account_username(account)
                            folder_name = f"{username}_{hostname}_{ip}"
                            # Find matching server object to get ID
                            s = server_map.get(hostname)
                            if s:
                                folder_name = f"{username}_{hostname}_{ip}_{s.id}"
                            local_dir = dest_root / folder_name / Path(p).name
                            corrupt_files, log_file = _verify_files(hostname, ip, user, password, p, local_dir)
                            total_corrupt += len(corrupt_files)
                        verify_map[hostname] = "verified" if total_corrupt == 0 else f"{total_corrupt} issues"
                    else:
                        verify_map[hostname] = "no creds"
                else:
                    verify_map[hostname] = f"skipped (<{int(verify_threshold)}%)"
                print(f"  Size: {remote_size_bytes / (1024**3):.2f}GB remote, {local_size_bytes / (1024**3):.2f}GB local")
    
    total_remote_bytes = sum(r[2] for r in results)
    total_local_bytes = sum(r[3] for r in results)
    
    # Persist size info into status file
    status = _load_status()
    status_servers = status.get("servers", {})
    now = datetime.utcnow().isoformat() + "Z"
    for hostname, ip, remote_size_bytes, local_size_bytes in results:
        entry = status_servers.get(ip, {})
        entry["hostname"] = hostname
        entry["remote_size_bytes"] = int(remote_size_bytes)
        entry["local_size_bytes"] = int(local_size_bytes)
        entry["last_size_checked_at"] = now
        status_servers[ip] = entry
    status["servers"] = status_servers
    _save_status(status)
    
    # Summary table showing all servers and creds
    status_servers = status.get("servers", {})
    
    import builtins
    _print = builtins.print  # Use builtin print to avoid Rich formatting
    
    # Load existing CSV data for merge
    existing_csv = _load_summary_csv(account)
    
    # Build unified row data: (server_obj, hostname, ip, remote_bytes, local_bytes, err_reason)
    rows = []
    
    # Add servers with backup status
    for hostname, ip, remote_bytes, local_bytes in sorted(results, key=lambda x: x[2], reverse=True):
        s = server_map.get(hostname)
        if s:
            rows.append((s, hostname, ip, remote_bytes, local_bytes, None))
    
    # Add servers without creds
    for s in servers:
        if s.ip not in creds_map or not creds_map[s.ip][1]:
            rows.append((s, s.hostname, s.ip, 0, 0, "no credentials"))
    
    # Add creds-only servers (not in cloud)
    creds_only = set(creds_map.keys()) - {s.ip for s in servers}
    for ip in sorted(creds_only):
        rows.append((None, "(not in cloud)", ip, 0, 0, "not in cloud"))
    
    # Build master data structure - single source for CSV and UI
    master_data = []
    for s, hostname, ip, remote_bytes, local_bytes, err_reason in rows:
        remote_gb = remote_bytes / (1024**3) if remote_bytes > 0 else 0
        local_gb = local_bytes / (1024**3) if local_bytes > 0 else 0
        completion_pct = (local_bytes / remote_bytes * 100) if remote_bytes > 0 else 0
        verify_txt = verify_map.get(hostname, "N/A") if err_reason is None else "N/A"
        status_overall = "in cloud" if s is not None else "not in cloud"
        
        # Build sshpass command if credentials available
        sshpass_cmd = "N/A"
        if ip in creds_map:
            user, password = creds_map[ip]
            sshpass_cmd = f'sshpass -p "{password}" ssh root@{ip}'
        
        # Get API metadata from current server object or preserve from CSV
        if s:
            server_id = str(s.id)
            plan = s.plan_name or "N/A"
            region = s.region_name or "N/A"
            status = s.status or "N/A"
            created_date = s.created_at[:10] if s.created_at else "N/A"
            billing_date = s.next_billing_date[:10] if s.next_billing_date else "N/A"
        else:
            # Preserve old API metadata from CSV if server no longer in cloud
            old_row = existing_csv.get(ip, {})
            server_id = old_row.get('ID', 'N/A')
            plan = old_row.get('Plan', 'N/A')
            region = old_row.get('Region', 'N/A')
            status = old_row.get('Status', 'N/A')
            created_date = old_row.get('Created', 'N/A')
            billing_date = old_row.get('Next Bill', 'N/A')
        
        row_data = {
            'Account': account,
            'ID': server_id,
            'Server': hostname,
            'IP': ip,
            'Plan': plan,
            'Region': region,
            'Status': status,
            'Created': created_date,
            'Next Bill': billing_date,
            'Remote': f"{remote_gb:.2f}GB",
            'Downloaded': f"{local_gb:.2f}GB",
            'Completion': f"{completion_pct:.1f}%",
            'Verify': verify_txt,
            'status_overall': status_overall,
            'sshpass_cmd': sshpass_cmd
        }
        master_data.append(row_data)
    
    # Sort master_data ONCE using unified sort key
    master_data_sorted = sorted(master_data, key=_get_sort_key_unified)
    
    # Save CSV before display (uses sorted data)
    _save_summary_csv(master_data_sorted, account)
    
    if full:
        # Full output: extended details + backup status
        # Sort: non-zero sizes (smallest first by integer GB), then 0s/nils at bottom, then billing date and hostname
        def sort_key_summary(x):
            remote_bytes = x[3]
            size_gb_int = int(remote_bytes / (1024**3)) if remote_bytes > 0 else 0
            billing = x[0].next_billing_date if x[0] and x[0].next_billing_date else "9999-12-31"
            hostname = x[1]
            return (size_gb_int == 0, size_gb_int if size_gb_int > 0 else float("inf"), billing, hostname)
        rows_sorted = sorted(rows, key=sort_key_summary)
        
        _print(f"\n{'ID':<8} {'Server':<35} {'IP':<18} {'Plan':<15} {'Region':<15} {'Status':<10} {'Created':<12} {'Next Bill':<12} {'Remote':<12} {'Downloaded':<12} {'Completion':<12} {'Verify':<14} {'Cloud':<12} {'sshpass_cmd'}")
        _print("=" * 220)
        
        # Display using pre-sorted master_data_sorted
        for row_data in master_data_sorted:
            server_id = row_data['ID'][:8] if row_data['ID'] != 'N/A' else "N/A     "
            hostname = row_data['Server']
            ip = row_data['IP']
            plan = row_data['Plan'][:15]
            region = row_data['Region'][:15]
            status = row_data['Status'][:10]
            created_date = row_data['Created']
            billing_date = row_data['Next Bill']
            remote_gb_str = row_data['Remote']
            downloaded_str = row_data['Downloaded']
            completion = row_data['Completion']
            verify = row_data['Verify']
            status_overall = row_data['status_overall']
            sshpass = row_data['sshpass_cmd']
            
            _print(f"{server_id} {hostname:<35} {ip:<18} {plan:<15} {region:<15} {status:<10} {created_date:<12} {billing_date:<12} {remote_gb_str:>12} {downloaded_str:>12} {completion:>12} {verify:<14} {status_overall:<12} {sshpass}")
        
        _print("=" * 280)
        total_remote_gb = total_remote_bytes / (1024**3)
        total_local_gb = total_local_bytes / (1024**3)
        total_completion_pct = (total_local_bytes / total_remote_bytes * 100) if total_remote_bytes > 0 else 0
        _print(f"{'TOTALS:':<8} {'':35} {'':18} {'':15} {'':15} {'':10} {'':12} {'':12} {total_remote_gb:>10.2f}GB {total_local_gb:>10.2f}GB {total_completion_pct:>10.1f}%")
        
        # Summary statistics - count ALL rows displayed in table
        total_servers = len(rows)
        nil_count = sum(1 for r in rows if r[0] is None or not r[0].created_at)
        zero_gb_count = sum(1 for r in rows if r[0] is not None and r[3] == 0)
        remaining_count = total_servers - nil_count - zero_gb_count
        grand_total_servers = remaining_count
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        
        stats_msg = f"\nSUMMARY: Total={total_servers} | Nil={nil_count} | 0GB={zero_gb_count} | Remaining={remaining_count} | GrandTotal={grand_total_servers} | {ts}"
        _print(stats_msg)
        
        # Save statistics to file
        stats_file = Path(__file__).parent.parent / f"summary_stats_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
        stats_file.write_text(stats_msg + "\n")
        
        # Open latest CSV in TextEdit
        master_path, _ = _get_summary_csv_paths(account)
        open_cmd = f'open -a TextEdit "{master_path}"'
        _print(f"\nOpening CSV: {open_cmd}")
        subprocess.run(open_cmd, shell=True)
    else:
        # Standard output
        _print(f"\n{'Server':<45} {'IP':<18} {'Remote':<12} {'Downloaded':<12} {'Completion':<12} {'Verify':<14}")
        _print("=" * 121)
        
        for s, hostname, ip, remote_bytes, local_bytes, err_reason in rows:
            remote_gb = remote_bytes / (1024**3) if remote_bytes > 0 else 0
            local_gb = local_bytes / (1024**3) if local_bytes > 0 else 0
            completion_pct = (local_bytes / remote_bytes * 100) if remote_bytes > 0 else 0
            verify_txt = verify_map.get(hostname, "N/A") if err_reason is None else "N/A"
            
            _print(f"{hostname:<45} {ip:<18} {remote_gb:>10.2f}GB {local_gb:>10.2f}GB {completion_pct:>10.1f}% {verify_txt:<14}")
        
        _print("=" * 105)
        total_remote_gb = total_remote_bytes / (1024**3)
        total_local_gb = total_local_bytes / (1024**3)
        total_completion_pct = (total_local_bytes / total_remote_bytes * 100) if total_remote_bytes > 0 else 0
        _print(f"{'TOTALS:':<45} {'':18} {total_remote_gb:>10.2f}GB {total_local_gb:>10.2f}GB {total_completion_pct:>10.1f}%")


@app.command()
def backup(
    paths: List[str] = typer.Option(DEFAULT_PATHS, help="Source paths on servers", show_default=True),
    dest: Optional[Path] = typer.Option(None, help="Local destination root"),
    account: str = typer.Option(DEFAULT_ACCOUNT, help="Cherry account profile"),
    creds_file: Optional[Path] = typer.Option(DEFAULT_CREDS_FILE, help="CSV file with IP,user,password per server"),
    ssh_key: Optional[Path] = typer.Option(None, help="SSH private key for servers (ignored if creds_file used)"),
    concurrency: int = typer.Option(1, help="Parallel servers (default: 1 = one-by-one)"),
    dry_run: bool = typer.Option(False, help="Preview without copying"),
    include: Optional[List[str]] = typer.Option(None, help="Include only these servers (hostname or IP, repeatable)"),
    only: Optional[List[str]] = typer.Option(None, help="Alias for --include"),
    exclude: Optional[List[str]] = typer.Option(None, help="Exclude these servers (hostname or IP, repeatable)"),
    verbose: bool = typer.Option(False, help="Show verbose rsync output"),
):
    token = _read_cherry_token(account)
    if not token:
        print("[red]No Cherry token found. Set CHERRY_AUTH_TOKEN or ~/.cherry/config[/red]")
        raise typer.Exit(1)

    dest_root = dest if dest else _dest_root()
    if not dest_root.exists():
        default_hint = Path("/Volumes").glob("*/zzRADIO-DL-fromCherryServers-ONLYCOPY")
        suggested = next(default_hint, None)
        suggested_path = suggested if suggested else Path.home() / "zzRADIO-DL-fromCherryServers-ONLYCOPY"
        print(f"[red]Destination root does not exist: {dest_root}[/red]")
        print(f"[red]Create this folder first: {suggested_path}[/red]")
        print(f"[red]Or specify an existing path with --dest[/red]")
        raise typer.Exit(1)

    servers = discover_servers(token)
    if not servers:
        print("[yellow]No servers found[/yellow]")
        raise typer.Exit(0)
    
    # Handle --only as alias for --include
    include_list = include or only or []
    exclude_list = exclude or []
    
    # Filter servers by include/exclude
    if include_list or exclude_list:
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
    
    # Load size/backup status and sort servers using unified sort key
    status = _load_status()
    status_servers = status.get("servers", {})
    
    # Create sort key wrapper for Server objects that uses status_servers context
    def _server_sort_key_with_context(s: Server):
        info = status_servers.get(s.ip, {})
        remote_bytes = int(info.get("remote_size_bytes", 0))
        size_gb_int = int(remote_bytes / (1024**3)) if remote_bytes > 0 else 0
        billing = s.next_billing_date if s.next_billing_date else "9999-12-31"
        return (size_gb_int == 0, size_gb_int if size_gb_int > 0 else float("inf"), billing, s.hostname)
    
    servers = sorted(servers, key=_server_sort_key_with_context)
    
    workers = concurrency

    print(f"Destination root: {dest_root}")
    print(f"Servers discovered: {len(servers)}")

    if dry_run:
        for s in servers:
            for p in paths:
                print(f"DRY-RUN: rsync -a {s.hostname}:{p} -> {dest_root / s.hostname}")
        raise typer.Exit(0)

    from concurrent.futures import ThreadPoolExecutor, as_completed

    errors = []
    per_server_results = []  # (hostname, ip, result, error)
    
    def work(s: Server, idx: int):
        try:
            print(f"[{idx+1}/{len(servers)}] Starting: {s.hostname} (ID: {s.id})")
            # Match server by IP to get credentials
            user = 'root'
            password = None
            if s.ip in creds_map:
                user, password = creds_map[s.ip]
            else:
                raise RuntimeError(f"No credentials for {s.hostname}")
            
            max_retries = 3
            for p in paths:
                src = f"{user}@{s.ip}:{p.rstrip('/')}/"
                # Generate folder name with account, hostname, IP, and server ID
                username = _get_account_username(account)
                folder_name = f"{username}_{s.hostname}_{s.ip}_{s.id}"
                dest_subdir = dest_root / folder_name / Path(p).name
                _ensure_dir(dest_subdir)
                
                # Ensure 100% size completion first
                def sizes():
                    # remote bytes
                    ssh_cmd = ["sshpass", "-p", password, "ssh", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                               f"{user}@{s.ip}", f"du -sb {p} 2>/dev/null || echo 0"]
                    r = subprocess.run(ssh_cmd, capture_output=True, text=True, timeout=60)
                    remote_b = int(r.stdout.strip().split()[0]) if r.returncode == 0 and r.stdout.strip() else 0
                    # local bytes (KB on macOS)
                    lr = subprocess.run(["du", "-sk", str(dest_subdir)], capture_output=True, text=True, timeout=60)
                    local_b = int(lr.stdout.strip().split()[0]) * 1024 if lr.returncode == 0 and lr.stdout.strip() else 0
                    return remote_b, local_b
                
                # Repeat rsync until local >= remote
                for _ in range(max_retries):
                    remote_b, local_b = sizes()
                    if local_b >= remote_b and remote_b > 0:
                        break
                    rsync_copy(src, dest_subdir, ssh_key=ssh_key if not password else None, password=password, verbose=verbose)
                
                # Deep verify; delete corrupt and retry up to max_retries
                for attempt in range(max_retries):
                    corrupt_files, log_path = _verify_files(s.hostname, s.ip, user, password, p, dest_subdir)
                    if corrupt_files:
                        print(f"[yellow]{s.hostname}: {len(corrupt_files)} corrupt/missing files. Deleting and retrying (attempt {attempt+1}/{max_retries})[/yellow]")
                        for cf in corrupt_files:
                            try:
                                Path(cf).unlink()
                            except Exception:
                                pass
                        rsync_copy(src, dest_subdir, ssh_key=ssh_key if not password else None, password=password, verbose=verbose)
                        continue
                    else:
                        break
                else:
                    raise RuntimeError(f"Verification failed after {max_retries} attempts for {s.hostname}")
            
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
    now = datetime.utcnow().isoformat() + "Z"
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
