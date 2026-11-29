# AndroidBackup

Incremental, non-destructive backup of selected Android shared-storage files to Windows over ADB, with optional read-only SHA-256 verification. No third-party Python packages required.

## Requirements

- Windows 10/11, Python 3.10+ (Python 3.14 recommended), and [Android SDK Platform-Tools](https://developer.android.com/tools/releases/platform-tools).
- USB debugging enabled and the computer authorized on the phone. Use a trusted computer and disable debugging when no longer needed.
- Android shell tools supporting Toybox `find -printf` with NUL separators, `dd`, `sha256sum`, and shell `pipefail`. Compatibility varies by device; the script probes the actual device before relying on these features.
- A local destination volume with sufficient free space (NTFS recommended). Very long paths may require Windows long-path support. Do not assume every Windows filename can represent an Android filename.

## Configure for your own device (required)

From the repository directory in PowerShell:

```powershell
Copy-Item config.example.json config.json
notepad config.json
```

**`config.example.json` is only a starting point. Tailor `config.json` to your device and storage layout before running the script.** The example destination is not automatically suitable for your computer. The script never loads the example implicitly.

| Setting | Meaning |
| --- | --- |
| `adb` | `adb` on PATH, or an absolute path to `adb.exe` (escape backslashes in JSON). |
| `destination` | Absolute Windows path for this device's backup. Use a separate destination per device. |
| `source` | Shared-storage root, typically `/sdcard`. |
| `serial` | ADB device serial; `null` allows exactly one authorized device. Pin the serial after checking `adb devices` to avoid selecting another phone. |
| `workers` | Concurrent ADB pulls, 1–8 (default 4). Reduce if transfers are unstable. |
| `include` | Non-overlapping source-relative paths to existing files or directories, in priority order. Use forward slashes. Remove nonexistent example folders and add your own. |
| `exclude_directory_names` | Directory names to prune at every depth (e.g. `.thumbnails`); patterns follow `find -name`. |

Use `adb shell ls /sdcard` to inspect available shared-storage folders. Private app data, contacts, SMS, account credentials and other protected data are not automatically backed up. This is not a full device image or a phone migration tool.

## Run a backup

```powershell
py -3.14 backup.py --dry-run
py -3.14 backup.py
```

Review the inventory, device and destination before the real run. Use your installed Python version if different. `--config PATH` selects a different private configuration; `--workers 1` overrides concurrency. `--version` shows the script version.

The dry run does not write backup files or verify hashes. A real backup skips files matching local size and second-resolution modification time, copies new or changed files, and preserves replaced local versions under `.backup-versions/`. Source deletions are not propagated. Transfers use temporary files on the destination volume, check size and timestamp, and promote completed files via `os.replace`. Rerun after interruption; matching completed files are skipped, but individual partial transfers restart from the beginning. Directory timestamps are not preserved. No backup or verification operation intentionally writes files to the phone.

Size and timestamp matching cannot detect corruption with unchanged metadata. A second independent backup is recommended; the script does not maintain that second copy automatically.

## Verify contents

```powershell
py -3.14 backup.py --verify
py -3.14 backup.py --verify --verify-path 'DCIM/Camera/example.jpg'
py -3.14 backup.py --verify --verify-limit 100
```

`--verify` (alias `--verify-only`) is a separate, read-only mode: it never repairs, replaces or deletes backup files. It checks all selected files, including those skipped by incremental backup. The other examples restrict verification to one exact existing source-relative path or the first N inventory files. They are sample runs, not full verification.

The remote verifier pipes `dd` into `sha256sum`, checks pipeline status and actual byte count, and compares against local SHA-256 and metadata. This guards against a hash utility returning a successful digest of a truncated read. A remote self-test runs first. Individual file issues are recorded and verification continues; global failures stop the run. `errors` is cumulative and counts affected files, not individual issue codes.

The JSONL report contains one record per checked file. The summary JSON includes counters and final inventory comparison. Both are saved beside `backup.py`.

| Result | Meaning |
| --- | --- |
| `VERIFIED` | Bytes, SHA-256 and checked metadata agree at the time of the read. This does not prove a file is semantically valid (e.g. an already damaged JPEG). |
| `REMOTE_FILE_MISSING` | Remote `dd` explicitly reported that the input path no longer exists. Background app activity can cause this. |
| `REMOTE_READ_ERROR` | Other remote pipeline failures, including I/O errors, permission errors or unrecognized diagnostics. Inspect `remote_error`. |
| `REMOTE_SIZE_MISMATCH`, `REMOTE_PROTOCOL_ERROR` | Unexpected byte count or unsupported verifier response. |
| `MISSING`, `LOCAL_READ_ERROR`, `LOCAL_SIZE_MISMATCH`, `LOCAL_MTIME_MISMATCH`, `LOCAL_CHANGED_DURING_READ` | Local backup missing, unreadable, inconsistent or changing. |
| `HASH_MISMATCH` | Full-size remote and local hashes differ. No automatic repair. |

A file can have multiple issues. `FILES_WITH_ERRORS` counts each affected file only once.

### Inventory changes and exit status

A full run compares initial and final inventories (paths, types, sizes and file mtimes). Android is a live system: background apps may create, modify or remove files. A difference is **not automatically a storage fault**, but requires investigation. Review `inventory_changes` (`added`, `removed`, `modified`, with old/new metadata where relevant) in the summary, then recheck affected paths or rerun when the device is idle. Previous per-file results remain evidence of what was read at that time, not a guarantee of a stable snapshot. A failed final scan is still a fatal error, including if a configured root disappears.

- `complete`: all planned checks finished and, for full verification, final inventory matched; this flag alone does not mean every file passed.
- `inventory_stable`: `true`/`false` for a completed full inventory comparison; `null` when not performed (sample or interrupted run).
- `fatal`: actual fatal error, or `null`. Inventory drift with a successful final scan is reported as `warning`, not a fatal exception.

Exit codes: `0` success; `2` verification completed with file issues or inventory drift (also used by CLI argument errors); `1` runtime failure, including changed inventory during a backup; `130` keyboard interruption. A verification run with drift remains `complete: false` and nonzero. A stable inventory is not an atomic filesystem snapshot and cannot detect changes that preserve metadata or revert before the final scan.

## Operational notes

- Keep the phone connected, avoid editing source files, and prevent the computer from sleeping during a run. Do not run overlapping backups/verifications or edit the backup while running.
- Windows-incompatible filenames, case collisions, missing configured roots and unsupported inventory formats fail visibly instead of silently skipping files. Windows long-path behavior depends on OS and Python configuration.
- Logs are created beside the script during backups. An abrupt termination can leave `.androidbackup.lock` in the destination and `.androidbackup-stage-*` beside it. Remove stale items only after confirming no backup process is running. Do not delete completed copies. Ctrl+C may wait for active transfers.
- For a second copy, use another independent disk. Example (tailor both paths):

```powershell
robocopy 'D:\Backups\AndroidPhone' 'E:\Backups\AndroidPhone' /E /COPY:DAT /DCOPY:DAT /R:2 /W:3 /XJ
$LASTEXITCODE
```

Robocopy exit codes 0–7 are not fatal, but inspect the output; 8 or greater indicates failures. Avoid `/MIR` and `/PURGE` if you want to preserve destination files. A second copy is not automatically hash-verified.

## Privacy and contributing

Only the generic example configuration belongs in the repository. Keep real configuration, logs, verification reports, backup data and device identifiers private. `.gitignore` covers the default generated filenames and local config conventions, but it does not protect files already tracked, custom filenames or data pasted into issues. Review `git status` and staged changes before committing. Never place the backup destination inside the repository.

Run the standard-library tests with:

```powershell
py -3.14 -m unittest discover -s tests -v
```

Tests exercise classification, inventory changes and simulated verification without a connected phone. Real-device and Windows integration testing is still necessary when changing transfer or shell behavior.
