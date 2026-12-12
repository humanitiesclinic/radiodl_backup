# radiodl backup

Backup all Cherry Servers `/radiodl` folders to local drive. Append-only: never deletes; changed files get timestamp-renamed.

## Features
- Discovers ALL servers in Cherry account automatically
- Append-only archive: no deletions, changed files timestamp-renamed
- Parallel downloads (default: 4 concurrent)
- rsync over SSH with progress

## Defaults
- paths: [/radiodl]
- dest: first /Volumes/*/zzRADIO-DL-fromCherryServers-ONLYCOPY (or ~/zzRADIO-DL-fromCherryServers-ONLYCOPY)
- account: default
- concurrency: auto (min(4, cpu_count))

## Setup
```bash
pip install -r requirements.txt
brew install hudochenkov/sshpass/sshpass  # For password auth
export CHERRY_AUTH_TOKEN={{your_token}}
```

## Credentials
Default: `server_creds.csv` (IP,user,password per line)

Example:
```
5.199.166.100,root,Akmewt9dq1cp9hU
84.32.22.64,root,3gkf6J3P
```

## Usage
```bash
# Dry run (preview only)
python src/radiodl_backup.py --dry-run

# Actual backup (uses server_creds.csv by default)
python src/radiodl_backup.py

# Custom destination
python src/radiodl_backup.py --dest /path/to/backup

# Custom creds file
python src/radiodl_backup.py --creds-file /path/to/creds.csv

# Use SSH key instead
python src/radiodl_backup.py --ssh-key ~/.ssh/cherry_key --creds-file ""

# Help
python src/radiodl_backup.py --help
```
