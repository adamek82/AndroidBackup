#!/usr/bin/env python3
"""Read-only ADB source, incremental Windows backup. Python 3.10+."""
import argparse

__version__ = "1.2.0"
import concurrent.futures as cf
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from decimal import Decimal
from datetime import datetime

@dataclass(frozen=True)
class Entry:
    remote: str
    relative: str
    size: int
    mtime: int
    directory: bool


def adb_run(adb, args, timeout=None):
    p = subprocess.run([*adb, *args], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, timeout=timeout)
    if p.returncode:
        raise RuntimeError(f"ADB exit {p.returncode}: {p.stderr.decode('utf-8', 'replace').strip()} "
                           f"{p.stdout.decode('utf-8', 'replace')[-1000:]}")
    return p.stdout, p.stderr


def select_device(executable, serial):
    out, _ = adb_run([executable], ['devices'], 30)
    devices = [line.split() for line in out.decode().splitlines()[1:] if line.strip()]
    ready = [d[0] for d in devices if len(d) >= 2 and d[1] == 'device']
    if serial is None:
        if len(ready) != 1:
            raise RuntimeError(f'Expected exactly one authorized device; found {ready}. Set serial in config.')
        serial = ready[0]
    if serial not in ready:
        raise RuntimeError(f'Device {serial} is not authorized/connected.')
    adb = [executable, '-s', serial]
    model, _ = adb_run(adb, ['shell', '-T', 'getprop ro.product.model'], 30)
    logging.info('Device: %s (%s)', model.decode().strip(), serial)
    return adb


def relative_path(value):
    p = PurePosixPath(value)
    if not value or p.is_absolute() or any(x in ('', '.', '..') for x in value.split('/')):
        raise ValueError(f'Invalid relative path: {value!r}')
    return p


def windows_key(value):
    parts = relative_path(value).parts
    for part in parts:
        if (re.search(r'[<>:"\\|?*\x00-\x1f]', part) or part.endswith((' ', '.'))
                or (os.path.isreserved(part) if os.name == "nt" and hasattr(os.path, "isreserved")
                    else PureWindowsPath(part).is_reserved())):
            raise ValueError(f'Filename cannot be copied losslessly to Windows: {value!r}')
    if parts[0].casefold() == '.backup-versions':
        raise ValueError(f'Reserved backup directory: {value!r}')
    return '/'.join(x.casefold() for x in parts)


def manifest(adb, cfg):
    source = cfg['source'].rstrip('/')
    roots = [source + '/' + str(relative_path(x)) for x in cfg['include']]
    q = shlex.quote
    # Toybox find can emit NUL-delimited records; verify this before trusting output.
    fmt = r'%s\t%T@\t%p\0'
    probe = f"find {q(roots[0])} -maxdepth 0 -printf {q('d' + fmt)}"
    out, err = adb_run(adb, ['shell', '-T', probe], 30)
    if err or not out.endswith(b'\0') or out.count(b'\0') != 1:
        raise RuntimeError(f'Toybox find NUL-format probe failed: {out[:200]!r}, {err!r}')
    exclude = cfg.get('exclude_directory_names', [])
    prune = ''
    if exclude:
        names = ' -o '.join('-name ' + q(n) for n in exclude)
        prune = r'\( -type d \( ' + names + r' \) \) -prune -o '
    command = ('find ' + ' '.join(map(q, roots)) + ' ' + prune +
               r'\( -type f -printf ' + q('f' + fmt) +
               r' -o -type d -printf ' + q('d' + fmt) +
               r' -o -printf ' + q('x' + fmt) + r' \)')
    logging.info('Reading remote file inventory...')
    out, err = adb_run(adb, ['shell', '-T', command], 1800)
    if err or not out.endswith(b'\0'):
        raise RuntimeError(f'Incomplete inventory: {err.decode("utf-8", "replace")}')
    entries = []
    seen = {}
    for raw in out[:-1].split(b'\0'):
        kind = raw[:1]
        if kind not in (b'f', b'd'):
            raise RuntimeError(f'Unsupported source entry: {raw!r}')
        size, stamp, path = raw[1:].split(b'\t', 2)
        remote = path.decode('utf-8', 'strict')
        if not remote.startswith(source + '/'):
            raise RuntimeError(f'Unexpected path: {remote!r}')
        rel = remote[len(source)+1:]
        if not any(remote == root or remote.startswith(root + '/') for root in roots):
            raise RuntimeError(f'Path outside configured roots: {remote!r}')
        key = windows_key(rel)
        # Check parent spelling too, including implicit parents.
        for i in range(1, len(rel.split('/'))+1):
            parent = '/'.join(rel.split('/')[:i])
            k = '/'.join(key.split('/')[:i])
            if k in seen and seen[k] != parent:
                raise RuntimeError(f'Windows case collision: {seen[k]!r} and {parent!r}')
            seen[k] = parent
        entries.append(Entry(remote, rel, int(size), int(Decimal(stamp.decode())), kind == b'd'))
    if len({e.remote for e in entries}) != len(entries):
        raise RuntimeError('Duplicate source paths (overlapping include roots?)')
    if not all(any(e.remote == root for e in entries) for root in roots):
        raise RuntimeError('One or more configured roots missing from inventory.')
    return entries


def dest_path(root, relative):
    path = root.joinpath(*PurePosixPath(relative).parts)
    # Never follow existing local symlinks or junctions into another directory.
    for p in (path, *path.parents):
        if p.is_symlink() or (hasattr(p, 'is_junction') and p.is_junction()):
            raise RuntimeError(f'Local symlink/junction refused: {p}')
        if p == root:
            break
    return path


def matches(path, entry):
    if not path.exists():
        return False
    if not path.is_file():
        raise RuntimeError(f'Expected local file: {path}')
    s = path.stat()
    return s.st_size == entry.size and int(s.st_mtime) == entry.mtime


def local_hash(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest() if hasattr(hashlib, 'file_digest') else hash_stream(f)


def hash_stream(f):
    h = hashlib.sha256()
    for block in iter(lambda: f.read(1024*1024), b''):
        h.update(block)
    return h.hexdigest()


def gib(n):
    return f'{n / 1024**3:.2f} GiB'


# Each batch returns NUL-separated (index, pipeline status, combined output).
# dd reports actual bytes read; pipefail propagates its read errors even if
# sha256sum successfully hashes a truncated stream. No phone-side files.
REMOTE_HEADER = r'''export LC_ALL=C
set -o pipefail || exit 90
check() {
    idx=$1; shift
    # Capture dd diagnostics and hash output separately, without device files.
    # fd 3 carries the payload into sha256sum; fd 4 carries diagnostics
    # into the outer substitution. Emit the hash only after the pipeline ends.
    result=$(
        exec 4>&1
        digest=$(
            { diagnostics=$(dd "$@" 2>&1 >&3); dd_rc=$?;
              printf '%s\n' "$diagnostics" >&4; exit "$dd_rc"; } 3>&1 | sha256sum
        )
        pipeline_rc=$?
        printf '%s\n' "$digest"
        exit "$pipeline_rc"
    )
    rc=$?
    printf '%s\0%s\0%s\0' "$idx" "$rc" "$result"
}
'''


def decode_batch(out, expected):
    fields = out.split(b'\0')
    if fields[-1] != b'' or len(fields) != expected * 3 + 1:
        raise RuntimeError('Incomplete remote verification response')
    records = []
    for i in range(expected):
        idx, rc, msg = fields[i*3:i*3+3]
        if idx != str(i).encode() or not rc.isdigit():
            raise RuntimeError('Invalid remote verification framing')
        records.append((int(rc), msg.decode('utf-8', 'replace')))
    return records


def parse_digest(rc, msg):
    if rc:
        return None, None
    hashes = re.findall(r'(?m)^([a-fA-F0-9]{64})[ \t]+-\s*$', msg)
    counts = re.findall(r'(?m)^\s*(\d+) bytes(?:\s|$)', msg)
    if len(hashes) != 1 or len(counts) != 1:
        raise RuntimeError(f'Unsupported dd/sha256sum output: {msg!r}')
    return int(counts[0]), hashes[0].lower()


def classify_remote_failure(message, remote):
    """Recognize only an explicit dd ENOENT for this input path.

    Other failures (including EIO, permissions and ambiguous diagnostics)
    remain read errors. LC_ALL=C is set in the remote shell.
    """
    missing = f'dd: {remote}: No such file or directory'
    diagnostics = [line for line in message.splitlines() if line.startswith('dd:')]
    if diagnostics == [missing]:
        return 'REMOTE_FILE_MISSING'
    return 'REMOTE_READ_ERROR'


def checked_batch(adb, commands):
    out, err = adb_run(adb, ['shell', '-T', REMOTE_HEADER + '\n'.join(commands)], 3600)
    if err:
        raise RuntimeError(f'Unexpected remote shell stderr: {err.decode("utf-8", "replace")}')
    return decode_batch(out, len(commands))


def probe_verifier(adb):
    records = checked_batch(adb, [
        'check 0 if=/dev/zero bs=4096 count=1',
        'check 1 if=/dev/null/invalid bs=4096',
        'check 2 if=/dev/null bs=4096',
    ])
    if (parse_digest(*records[0]) != (4096, hashlib.sha256(bytes(4096)).hexdigest())
            or records[1][0] == 0
            or parse_digest(*records[2]) != (0, hashlib.sha256(b'').hexdigest())):
        raise RuntimeError(f'Remote verifier self-test failed: {records!r}')
    logging.info('Remote verifier self-test passed (byte count, SHA-256, read failure, empty file).')


def verification_batches(files):
    batch, length, size = [], 0, 0
    for e in files:
        cost = len(e.remote.encode('utf-8')) * 2 + 100
        if batch and (len(batch) >= 50 or length + cost > 12000 or size + e.size > 256*1024**2):
            yield batch
            batch, length, size = [], 0, 0
        batch.append(e)
        length += cost
        size += e.size
    if batch:
        yield batch


def inventory_signature(entries):
    return {(e.remote, e.directory, 0 if e.directory else e.size,
             0 if e.directory else e.mtime) for e in entries}


def inventory_changes(before, after):
    """Compare paths, types, file sizes and second-resolution mtimes."""
    old = {item[0]: item[1:] for item in inventory_signature(before)}
    new = {item[0]: item[1:] for item in inventory_signature(after)}

    def metadata(value):
        directory, size, mtime = value
        return dict(directory=directory, size=None if directory else size,
                    mtime=None if directory else mtime)

    return dict(
        added=[dict(path=path, **metadata(new[path])) for path in sorted(new.keys() - old.keys())],
        removed=[dict(path=path, **metadata(old[path])) for path in sorted(old.keys() - new.keys())],
        modified=[dict(path=path, before=metadata(old[path]), after=metadata(new[path]))
                  for path in sorted(old.keys() & new.keys()) if old[path] != new[path]],
    )


INVENTORY_WARNING = (
    'Source inventory changed during {operation}; results are not a stable snapshot. '
    'This can be normal when apps create, modify or delete files in the background. '
    'It does not by itself indicate storage failure. Review the inventory changes '
    'and investigate or recheck affected paths.'
)


def verify_only(adb, cfg, root, entries, limit=None, only_path=None):
    from collections import Counter
    files = [e for e in entries if not e.directory]
    if only_path is not None:
        files = [e for e in files if e.relative == only_path]
        if not files:
            raise RuntimeError(f"File not found in configured source inventory: {only_path!r}")
    if limit is not None:
        files = files[:limit]
    full = limit is None and only_path is None
    if (root / '.androidbackup.lock').exists():
        raise RuntimeError('Backup lock exists; do not verify during a backup.')
    probe_verifier(adb)
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    report = Path(__file__).with_name(f'verify-{stamp}.jsonl')
    summary_path = report.with_suffix('.summary.json')
    logging.info('Read-only verification: %d files, %s; report: %s',
                 len(files), gib(sum(e.size for e in files)), report)
    counts = Counter()
    done = 0
    attempted_bytes = 0
    total_bytes = sum(e.size for e in files)
    start = time.monotonic()
    last = start
    complete = False
    fatal = None
    inventory_stable = None
    changes = None
    warning = None
    try:
        with report.open('x', encoding='utf-8') as output:
            for batch in verification_batches(files):
                commands = [f'check {i} {shlex.quote("if=" + e.remote)} bs=1048576'
                            for i, e in enumerate(batch)]
                records = checked_batch(adb, commands)
                for e, (rc, msg) in zip(batch, records):
                    row = dict(path=e.remote, expected_size=e.size, expected_mtime=e.mtime,
                               remote_bytes=None, remote_sha256=None, local_bytes=None,
                               local_sha256=None, issues=[])
                    issues = row['issues']
                    if rc:
                        issues.append(classify_remote_failure(msg, e.remote))
                        row['remote_error'] = msg
                    else:
                        try:
                            n, digest = parse_digest(rc, msg)
                            row.update(remote_bytes=n, remote_sha256=digest)
                            if n != e.size:
                                issues.append('REMOTE_SIZE_MISMATCH')
                        except RuntimeError as exc:
                            issues.append('REMOTE_PROTOCOL_ERROR')
                            row['remote_error'] = str(exc)
                    try:
                        p = dest_path(root, e.relative)
                        before = p.stat()
                        h = hashlib.sha256()
                        n = 0
                        with p.open('rb') as f:
                            for block in iter(lambda: f.read(1024*1024), b''):
                                h.update(block)
                                n += len(block)
                        after = p.stat()
                        row.update(local_bytes=n, local_sha256=h.hexdigest())
                        if n != e.size or before.st_size != n or after.st_size != n:
                            issues.append('LOCAL_SIZE_MISMATCH')
                        if int(before.st_mtime) != e.mtime or int(after.st_mtime) != e.mtime:
                            issues.append('LOCAL_MTIME_MISMATCH')
                        if before.st_mtime_ns != after.st_mtime_ns or before.st_size != after.st_size:
                            issues.append('LOCAL_CHANGED_DURING_READ')
                    except FileNotFoundError as exc:
                        issues.append('MISSING')
                        row['local_error'] = str(exc)
                    except (OSError, RuntimeError) as exc:
                        issues.append('LOCAL_READ_ERROR')
                        row['local_error'] = str(exc)
                    if (row['remote_bytes'] == e.size and row['local_bytes'] == e.size
                            and row['remote_sha256'] != row['local_sha256']):
                        issues.append('HASH_MISMATCH')
                    row['status'] = 'VERIFIED' if not issues else 'ERROR'
                    counts.update(issues or ['VERIFIED'])
                    output.write(json.dumps(row, ensure_ascii=False) + '\n')
                    if issues:
                        counts['FILES_WITH_ERRORS'] += 1
                        output.flush()
                        logging.warning('%s: %s', ', '.join(issues), e.remote)
                    done += 1
                    attempted_bytes += e.size
                output.flush()
                now = time.monotonic()
                if now-last >= 2 or done == len(files):
                    elapsed = max(now-start, .001)
                    eta = max((len(files)-done)*elapsed/max(done, 1),
                              (total_bytes-attempted_bytes)*elapsed/max(attempted_bytes, 1))
                    logging.info('Checked %d/%d | %s/%s | OK %d | errors %d | ETA ~%.1f min',
                                 done, len(files), gib(attempted_bytes), gib(total_bytes),
                                 counts['VERIFIED'], counts['FILES_WITH_ERRORS'], eta/60)
                    last = now
        if full:
            changes = inventory_changes(entries, manifest(adb, cfg))
            inventory_stable = not any(changes.values())
            if not inventory_stable:
                warning = (INVENTORY_WARNING.format(operation='verification') +
                           ' Previously verified files retain their per-file results.')
                logging.warning('%s', warning)
                logging.warning('Inventory changes: %d added, %d removed, %d modified. See summary JSON.',
                                *(len(changes[key]) for key in ('added', 'removed', 'modified')))
        complete = inventory_stable is not False
    except BaseException as exc:
        fatal = str(exc) or type(exc).__name__
        raise
    finally:
        result = dict(complete=complete, scope='full' if full else 'sample',
                      planned=len(files), checked=done, counts=dict(counts), fatal=fatal,
                      inventory_stable=inventory_stable, inventory_changes=changes, warning=warning,
                      elapsed_seconds=round(time.monotonic()-start, 2))
        summary_path.write_text(json.dumps(result, indent=2), encoding='utf-8')
        logging.info('Verification summary: %s', json.dumps(result))
        logging.info('Reports: %s ; %s', report, summary_path)
    if counts['FILES_WITH_ERRORS'] or inventory_stable is False:
        raise SystemExit(2)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--version', action='version', version=__version__)
    ap.add_argument('--config', type=Path, default=Path(__file__).with_name('config.json'))
    ap.add_argument('--dry-run', action='store_true', help='Inventory and plan; no backup files created')
    ap.add_argument('--verify', '--verify-only', action='store_true', help='Read-only full verification; never copy or replace files')
    ap.add_argument('--verify-limit', type=int, help='Verify only first N files for testing')
    ap.add_argument('--workers', type=int, help='Override parallel pull count (1-8)')
    ap.add_argument('--verify-path', help='Verify one exact source-relative file path (use forward slashes)')
    args = ap.parse_args()
    if args.verify_path is not None and (not args.verify or args.verify_limit is not None):
        ap.error('--verify-path requires --verify and cannot be combined with --verify-limit')
    if args.verify_limit is not None and (not args.verify or args.verify_limit < 1):
        ap.error('--verify-limit requires --verify and a positive number')
    if args.verify and args.dry_run:
        ap.error('--verify and --dry-run are mutually exclusive')
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s', datefmt='%H:%M:%S')
    if not args.config.is_file():
        ap.error(f'Configuration not found: {args.config}. Copy config.example.json to config.json and tailor it, or use --config PATH.')
    cfg = json.loads(args.config.read_text(encoding='utf-8-sig'))
    workers = args.workers if args.workers is not None else cfg.get('workers', 4)
    if not 1 <= workers <= 8:
        raise ValueError('workers must be between 1 and 8')
    if not cfg['include']:
        raise ValueError('Empty include list')
    root = Path(cfg['destination'])
    if not root.is_absolute():
        raise ValueError('Destination must be absolute')
    if not Path(root.anchor).is_dir():
        raise RuntimeError(f'Destination volume unavailable: {root.anchor}')
    adb = select_device(cfg['adb'], cfg.get('serial'))
    entries = manifest(adb, cfg)
    if args.verify:
        return verify_only(adb, cfg, root, entries, args.verify_limit, args.verify_path)
    dirs = [e for e in entries if e.directory]
    files = [e for e in entries if not e.directory]
    todo, skipped = [], []
    for e in dirs:
        p = dest_path(root, e.relative)
        if p.exists() and not p.is_dir():
            raise RuntimeError(f'Expected local directory: {p}')
    for e in files:
        p = dest_path(root, e.relative)
        (skipped if matches(p, e) else todo).append(e)
    total = sum(e.size for e in todo)
    # Old versions are copied before atomic replacement; allow for temporary duplication.
    old_sizes = sorted((dest_path(root, e.relative).stat().st_size for e in todo
                        if dest_path(root, e.relative).exists()), reverse=True)
    required = total + sum(old_sizes[:workers])
    free = shutil.disk_usage(root.anchor).free
    logging.info('Destination: %s', root)
    logging.info('Inventory: %s files, %s directories, %s', len(files), len(dirs), gib(sum(e.size for e in files)))
    for name in cfg['include']:
        group = [e for e in files if e.relative == name or e.relative.startswith(name + '/')]
        logging.info('  %s: %s files, %s', name, len(group), gib(sum(e.size for e in group)))
    logging.info('To copy: %s files, %s; already matching: %s; free: %s', len(todo), gib(total), len(skipped), gib(free))
    if args.dry_run:
        if required > free:
            logging.warning('Insufficient free space')
        logging.info('DRY RUN: no backup files written, no hashes checked.')
        return
    if required > free:
        raise RuntimeError('Insufficient free space')
    root.mkdir(parents=True, exist_ok=True)
    # O_EXCL lock protects against two concurrent runs targeting same destination.
    lock_path = root / '.androidbackup.lock'
    fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    os.close(fd)
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    log_path = Path(__file__).with_name(f'backup-{stamp}.log')
    handler = logging.FileHandler(log_path, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    logging.getLogger().addHandler(handler)
    stop = threading.Event()
    lock = threading.Lock()
    start = time.monotonic()
    done = 0
    copied = 0
    last = start
    try:
        for e in dirs:
            dest_path(root, e.relative).mkdir(parents=True, exist_ok=True)
        # On the same volume as destination, so final rename is atomic.
        with tempfile.TemporaryDirectory(prefix='.androidbackup-stage-', dir=root.parent) as stage:
            stage = Path(stage)
            def transfer(e):
                nonlocal done, copied, last
                if stop.is_set():
                    return
                target = dest_path(root, e.relative)
                target.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(dir=stage) as one:
                    temp = Path(one) / 'payload.part'
                    adb_run(adb, ['pull', '-a', e.remote, str(temp)], 3600)
                    if not temp.is_file() or temp.stat().st_size != e.size:
                        raise RuntimeError(f'Incorrect downloaded size: {e.remote}')
                    if int(temp.stat().st_mtime) != e.mtime:
                        raise RuntimeError(f'Source mtime changed or adb failed to preserve it: {e.remote}')
                    os.utime(temp, (e.mtime, e.mtime))
                    if target.exists():
                        # Preserve the previous file before replacing it.
                        version = dest_path(root, f'.backup-versions/{stamp}/{e.relative}')
                        version.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(target, version)
                    os.replace(temp, target)
                with lock:
                    done += e.size
                    copied += 1
                    now = time.monotonic()
                    if now-last >= 2 or copied == len(todo):
                        speed = done / max(now-start, .001)
                        eta = (total-done)/speed if speed else 0
                        logging.info('%d/%d files | %s/%s | %.1f MiB/s | ETA %.1f min', copied, len(todo), gib(done), gib(total), speed/1024**2, eta/60)
                        last = now
                logging.debug('Copied %s', e.remote)
            # Keep priority groups in order; cap outstanding work to avoid queueing tens of thousands.
            with cf.ThreadPoolExecutor(max_workers=workers) as pool:
                pending = set()
                iterator = iter(todo)
                try:
                    for _ in range(workers):
                        e = next(iterator, None)
                        if e is not None:
                            pending.add(pool.submit(transfer, e))
                    while pending:
                        finished, pending = cf.wait(pending, return_when=cf.FIRST_COMPLETED)
                        for f in finished:
                            f.result()
                        for _ in finished:
                            e = next(iterator, None)
                            if e is not None:
                                pending.add(pool.submit(transfer, e))
                except BaseException:
                    stop.set()
                    for f in pending:
                        f.cancel()
                    raise
        logging.info('Checking source inventory again...')
        after = manifest(adb, cfg)
        changes = inventory_changes(entries, after)
        if any(changes.values()):
            logging.warning('Inventory changes: %s', json.dumps(changes, ensure_ascii=False))
            raise RuntimeError(INVENTORY_WARNING.format(operation='backup') +
                               ' Completed copies remain; rerun backup to capture changes.')
        for e in files:
            if not matches(dest_path(root, e.relative), e):
                raise RuntimeError(f'Final local size/mtime mismatch: {e.relative}')
        logging.info('SUCCESS: %d files checked; %d copied; %s transferred. SHA-256: %s', len(files), copied, gib(done), args.verify)
    except BaseException:
        logging.exception('BACKUP INCOMPLETE. Correct the issue and rerun; completed files remain.')
        raise
    finally:
        lock_path.unlink(missing_ok=True)
        logging.getLogger().removeHandler(handler)
        handler.close()

if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit(130)
    except Exception as exc:
        logging.error('%s', exc)
        raise SystemExit(1)
