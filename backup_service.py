"""
backup_service.py  -  Backup & restore engine
═════════════════════════════════════════════
Framework-independent engine used by backup_routes.py (and by the
`flask backup ...` commands). It knows nothing about Flask requests.

WHAT A BACKUP IS
  One ZIP file:
      manifest.json          what is inside, row counts, SHA-256 of every member
      README.txt             plain-English restore notes
      data/<table>.jsonl     every database table, one JSON row per line
      files/uploads/...      uploaded + generated files (optional)
      files/templates_excel/ the school's Excel grading templates (optional)
      software/...           a snapshot of the application source code (optional)

  The data format is database-neutral, so a backup taken on SQLite can be
  restored into PostgreSQL (and the other way round).

WHAT A RESTORE DOES
  1. Verifies the whole archive (every SHA-256) before touching anything.
  2. Takes an automatic SAFETY BACKUP of the current system. If that fails,
     the restore is refused.
  3. Stages the files, then replaces the database contents in ONE transaction
     (all or nothing), then moves the staged files into place.
  The software/ snapshot is never applied automatically: replacing running code
  is unsafe. It is there so the system can be rebuilt on a new server.
"""

from __future__ import annotations

import base64
import datetime as dt
import decimal
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import sys
import threading
import time
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, field

FORMAT = 'eduassess-backup'
FORMAT_VERSION = 1
MANIFEST = 'manifest.json'
README = 'README.txt'
DATA_PREFIX = 'data/'
FILES_PREFIX = 'files/'
SOFTWARE_PREFIX = 'software/'

KINDS = ('manual', 'scheduled', 'safety', 'imported')
DEFAULT_KEEP = {'manual': 20, 'scheduled': 14, 'safety': 5, 'imported': 5}
LOG_TABLES = {'activity_logs'}
BATCH = 500
CHUNK = 1024 * 1024
MAX_TOTAL_UNCOMPRESSED = 12 * 1024 ** 3
SOFTWARE_MAX_FILE = 25 * 1024 * 1024
SOFTWARE_MAX_TOTAL = 200 * 1024 * 1024
UPLOAD_MAX_FILE = 200 * 1024 * 1024
MIN_FREE_BYTES = 100 * 1024 * 1024

BACKUP_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,150}\.zip$')
TABLE_NAME_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,62}$')

SOFTWARE_SKIP_DIRS = {'.git', '__pycache__', 'venv', '.venv', 'env', 'node_modules', 'instance',
                      'backups', '.idea', '.vscode', '.pytest_cache', '.mypy_cache',
                      'flask_sessions', 'uploads'}
SOFTWARE_SKIP_SUFFIX = ('.pyc', '.pyo', '.db', '.sqlite', '.sqlite3', '.log', '.zip', '.rar', '.7z',
                        '.partial', '.tmp')


class BackupError(Exception):
    """An error whose message is safe to show to the administrator."""


class BackupBusy(BackupError):
    pass


# ── configuration & data-source contract ─────────────────────────────────────

@dataclass
class BackupConfig:
    backup_dir: str
    file_roots: dict                      # {'uploads': '/path', 'templates_excel': '/path'}
    software_root: str | None = None
    exclude_paths: tuple = ()
    app_name: str = 'EduAssess'
    keep: dict = field(default_factory=lambda: dict(DEFAULT_KEEP))


@dataclass
class TableSpec:
    name: str
    columns: dict                         # column name -> kind
    pk: list
    handle: object = None                 # backend specific (a SQLAlchemy Table)


# ── value encoding (kinds: datetime date time binary decimal bool json other) ─

def encode_value(kind, value):
    if value is None:
        return None
    if kind in ('datetime', 'date', 'time') or isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat() if hasattr(value, 'isoformat') else str(value)
    if kind == 'binary' or isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(value)).decode('ascii')
    if isinstance(value, decimal.Decimal):
        return str(value)
    return value


def decode_value(kind, value):
    if value is None:
        return None
    if kind == 'datetime':
        return dt.datetime.fromisoformat(value) if isinstance(value, str) else value
    if kind == 'date':
        return dt.date.fromisoformat(value) if isinstance(value, str) else value
    if kind == 'time':
        return dt.time.fromisoformat(value) if isinstance(value, str) else value
    if kind == 'binary':
        return base64.b64decode(value) if isinstance(value, str) else value
    if kind == 'decimal':
        return decimal.Decimal(str(value))
    if kind == 'bool':
        return bool(value)
    return value


# ── small helpers ────────────────────────────────────────────────────────────

def _utcnow():
    return dt.datetime.now(dt.timezone.utc)


def _iso(ts):
    return ts.replace(microsecond=0).isoformat()


def _safe_label(text, limit=60):
    return re.sub(r'[^A-Za-z0-9._ @-]', '', str(text or ''))[:limit] or 'system'


def _zipinfo(arcname, mtime=None):
    try:
        t = time.localtime(mtime if mtime is not None else time.time())[:6]
        if t[0] < 1980:
            t = (1980, 1, 1, 0, 0, 0)
    except (OverflowError, OSError, ValueError):
        t = (1980, 1, 1, 0, 0, 0)
    zi = zipfile.ZipInfo(arcname, date_time=t)
    zi.compress_type = zipfile.ZIP_DEFLATED
    zi.external_attr = (0o644 & 0xFFFF) << 16
    return zi


def _safe_member(name):
    """True when a zip member name cannot escape its folder."""
    if not name or name.startswith(('/', '\\')) or '\\' in name or ':' in name.split('/')[0]:
        return False
    return all(p not in ('', '.', '..') for p in name.split('/'))


def _noop(pct, message):
    pass


@contextmanager
def backup_lock(backup_dir, stale_after=3600):
    """One backup/restore at a time, across all worker processes."""
    os.makedirs(backup_dir, exist_ok=True)
    path = os.path.join(backup_dir, '.lock')
    acquired = False
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f'{os.getpid()} {time.time()}'.encode())
            os.close(fd)
            acquired = True
            break
        except FileExistsError:
            try:
                age = time.time() - os.path.getmtime(path)
            except OSError:
                continue
            if age > stale_after:
                try:
                    os.remove(path)
                except OSError:
                    pass
                continue
            break
    if not acquired:
        raise BackupBusy('Another backup or restore is already running. Please wait a few minutes and try again.')
    try:
        yield
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def is_busy(backup_dir, stale_after=3600):
    """True while another backup or restore holds the lock."""
    try:
        return time.time() - os.path.getmtime(os.path.join(backup_dir, '.lock')) < stale_after
    except OSError:
        return False


def _walk_files(root, skip_dirs=(), skip_suffix=(), skip_names=(), exclude_paths=(), max_file=None):
    """Yield (absolute, posix-relative, size, mtime), sorted, never following symlinks."""
    root = os.path.abspath(root)
    excluded = tuple(os.path.abspath(p) for p in exclude_paths if p)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames
                             if d not in skip_dirs and not os.path.islink(os.path.join(dirpath, d))
                             and not any(os.path.abspath(os.path.join(dirpath, d)) == e for e in excluded))
        for fn in sorted(filenames):
            low = fn.lower()
            if fn in skip_names or low.startswith('.env') or low.endswith(tuple(skip_suffix)):
                continue
            full = os.path.join(dirpath, fn)
            if os.path.islink(full):
                continue
            try:
                st = os.stat(full)
            except OSError:
                continue
            if max_file is not None and st.st_size > max_file:
                continue
            rel = os.path.relpath(full, root).replace(os.sep, '/')
            yield full, rel, st.st_size, st.st_mtime


def _add_file(zf, arcname, path, mtime):
    sha = hashlib.sha256()
    size = 0
    with open(path, 'rb') as src, zf.open(_zipinfo(arcname, mtime), 'w', force_zip64=True) as dst:
        while True:
            chunk = src.read(CHUNK)
            if not chunk:
                break
            dst.write(chunk)
            sha.update(chunk)
            size += len(chunk)
    return sha.hexdigest(), size


def _add_bytes(zf, arcname, payload):
    zf.writestr(_zipinfo(arcname), payload)
    return hashlib.sha256(payload).hexdigest(), len(payload)


def _version_of(package):
    try:
        from importlib.metadata import version
        return version(package)
    except Exception:
        return None


# ── creating a backup ────────────────────────────────────────────────────────

def estimate_file_bytes(cfg, include_files):
    total = 0
    if include_files:
        for root in cfg.file_roots.values():
            if root and os.path.isdir(root):
                total += sum(s for _, _, s, _ in _walk_files(root, max_file=UPLOAD_MAX_FILE))
    return total


def create_backup(backend, cfg, *, kind='manual', created_by='system', include_files=True,
                  include_software=True, include_logs=True, progress=_noop, _locked=False, protect=()):
    """Writes a backup ZIP into cfg.backup_dir and returns its summary dict."""
    if kind not in KINDS:
        raise BackupError('Unknown backup type.')
    os.makedirs(cfg.backup_dir, exist_ok=True)
    if _locked:
        return _create_backup_locked(backend, cfg, kind, created_by, include_files, include_software, include_logs, progress, protect)
    with backup_lock(cfg.backup_dir):
        return _create_backup_locked(backend, cfg, kind, created_by, include_files, include_software, include_logs, progress, protect)


def _create_backup_locked(backend, cfg, kind, created_by, include_files, include_software, include_logs, progress, protect=()):
    started = time.time()
    now = _utcnow()
    needed = estimate_file_bytes(cfg, include_files) + MIN_FREE_BYTES
    free = shutil.disk_usage(cfg.backup_dir).free
    if free < needed:
        raise BackupError(f'Not enough free disk space for a backup ({free // 2**20} MB free, about '
                          f'{needed // 2**20} MB needed). Delete old backups or free some space.')

    name = f'eduassess-backup_{now:%Y-%m-%d_%H%M%S}_{kind}.zip'
    final_path = os.path.join(cfg.backup_dir, name)
    partial = final_path + '.partial'
    members, tables, warnings = {}, {}, []
    files_summary, software_summary = {}, {'included': False, 'count': 0, 'bytes': 0}

    specs = [s for s in backend.specs() if include_logs or s.name not in LOG_TABLES]
    skipped_tables = sorted(s.name for s in backend.specs() if s.name not in {x.name for x in specs})
    roots = [(label, p) for label, p in cfg.file_roots.items() if include_files and p and os.path.isdir(p)]
    sw_root = cfg.software_root if include_software and cfg.software_root and os.path.isdir(cfg.software_root) else None
    total_steps = len(specs) + len(roots) + (1 if sw_root else 0) + 1
    step = 0

    try:
        with zipfile.ZipFile(partial, 'w', zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as zf:
            # database
            with backend.snapshot() as conn:
                for spec in specs:
                    progress(5 + 80 * step // total_steps, f'Backing up table {spec.name}')
                    member = f'{DATA_PREFIX}{spec.name}.jsonl'
                    sha, n, size = hashlib.sha256(), 0, 0
                    with zf.open(_zipinfo(member), 'w', force_zip64=True) as out:
                        for row in backend.read_rows(conn, spec):
                            line = (json.dumps({c: encode_value(k, row.get(c)) for c, k in spec.columns.items()},
                                               ensure_ascii=False, separators=(',', ':'), default=str) + '\n').encode('utf-8')
                            out.write(line)
                            sha.update(line)
                            n += 1
                            size += len(line)
                    members[member] = {'sha256': sha.hexdigest(), 'bytes': size}
                    tables[spec.name] = {'rows': n, 'columns': list(spec.columns), 'pk': list(spec.pk)}
                    step += 1

            # uploaded / generated files and Excel templates
            for label, root in roots:
                progress(5 + 80 * step // total_steps, f'Adding files: {label}')
                count = total = 0
                for full, rel, size, mtime in _walk_files(root, skip_suffix=('.partial', '.tmp'),
                                                          exclude_paths=(cfg.backup_dir,), max_file=UPLOAD_MAX_FILE):
                    arc = f'{FILES_PREFIX}{label}/{rel}'
                    try:
                        sha, written = _add_file(zf, arc, full, mtime)
                    except OSError as exc:
                        warnings.append(f'Skipped {label}/{rel}: {exc.strerror or exc}')
                        continue
                    members[arc] = {'sha256': sha, 'bytes': written}
                    count += 1
                    total += written
                files_summary[label] = {'count': count, 'bytes': total}
                step += 1

            # software snapshot
            if sw_root:
                progress(5 + 80 * step // total_steps, 'Adding the software snapshot')
                count = total = 0
                for full, rel, size, mtime in _walk_files(sw_root, skip_dirs=SOFTWARE_SKIP_DIRS,
                                                          skip_suffix=SOFTWARE_SKIP_SUFFIX,
                                                          exclude_paths=(cfg.backup_dir, *cfg.exclude_paths),
                                                          max_file=SOFTWARE_MAX_FILE):
                    if total + size > SOFTWARE_MAX_TOTAL:
                        warnings.append('Software snapshot stopped at its size limit; some files were left out.')
                        break
                    arc = f'{SOFTWARE_PREFIX}{rel}'
                    try:
                        sha, written = _add_file(zf, arc, full, mtime)
                    except OSError as exc:
                        warnings.append(f'Skipped software/{rel}: {exc.strerror or exc}')
                        continue
                    members[arc] = {'sha256': sha, 'bytes': written}
                    count += 1
                    total += written
                software_summary = {'included': True, 'count': count, 'bytes': total}
                step += 1

            progress(90, 'Finishing the archive')
            manifest = {
                'format': FORMAT, 'format_version': FORMAT_VERSION,
                'created_at': _iso(now), 'created_by': _safe_label(created_by), 'kind': kind,
                'app': {'name': cfg.app_name, 'python': platform.python_version(),
                        'flask': _version_of('flask'), 'sqlalchemy': _version_of('sqlalchemy')},
                'database': {'backend': backend.dialect, 'tables': tables, 'excluded_tables': skipped_tables},
                'files': files_summary, 'software': software_summary,
                'options': {'files': bool(include_files), 'software': bool(include_software), 'logs': bool(include_logs)},
                'members': members, 'warnings': warnings,
            }
            _add_bytes(zf, README, _readme_text(manifest).encode('utf-8'))
            zf.writestr(MANIFEST, json.dumps(manifest, indent=1, ensure_ascii=False))
        os.replace(partial, final_path)
    except BaseException:
        try:
            os.remove(partial)
        except OSError:
            pass
        raise

    prune_backups(cfg, protect=protect)
    progress(100, 'Backup complete')
    return {'name': name, 'path': final_path, 'size': os.path.getsize(final_path), 'kind': kind,
            'seconds': round(time.time() - started, 1), 'tables': {k: v['rows'] for k, v in tables.items()},
            'warnings': warnings}


def _readme_text(m):
    return (
        f"{m['app']['name']} backup\n"
        f"Created : {m['created_at']} (UTC) by {m['created_by']}\n"
        f"Type    : {m['kind']}\n"
        f"Database: {m['database']['backend']} ({len(m['database']['tables'])} tables)\n\n"
        "HOW TO RESTORE\n"
        "  Sign in as the administrator, open Backup & Restore, choose Import a backup,\n"
        "  select this ZIP file and follow the confirmation steps.\n\n"
        "CONTENTS\n"
        "  manifest.json     list of everything inside, with SHA-256 checksums\n"
        "  data/             one .jsonl file per database table (one JSON row per line)\n"
        "  files/            uploaded files and Excel grading templates (if included)\n"
        "  software/         a copy of the application source code (if included).\n"
        "                    It is for rebuilding the system on a new server and is\n"
        "                    never applied automatically.\n\n"
        "SECURITY\n"
        "  This file contains student records, password hashes and API keys.\n"
        "  Store it somewhere private and never share it.\n"
    )


# ── reading, listing, verifying ──────────────────────────────────────────────

def inspect_backup(path):
    """Opens a backup and returns its manifest, or raises BackupError."""
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            if MANIFEST not in names:
                raise BackupError('This file is not an EduAssess backup (manifest.json is missing).')
            infos = zf.infolist()
            if sum(i.file_size for i in infos) > MAX_TOTAL_UNCOMPRESSED:
                raise BackupError('This archive expands to an unreasonable size and was refused.')
            if any(not _safe_member(i.filename.rstrip('/')) for i in infos if i.filename != MANIFEST):
                raise BackupError('This archive contains unsafe file paths and was refused.')
            if zf.getinfo(MANIFEST).file_size > 20 * 1024 * 1024:
                raise BackupError('The backup manifest is too large to be genuine.')
            try:
                manifest = json.loads(zf.read(MANIFEST).decode('utf-8'))
            except (ValueError, UnicodeDecodeError):
                raise BackupError('The backup manifest is damaged.')
    except zipfile.BadZipFile:
        raise BackupError('This file is not a valid ZIP archive. It may be incomplete or damaged.')
    except OSError as exc:
        raise BackupError(f'The backup file could not be read: {exc.strerror or exc}')

    if manifest.get('format') != FORMAT:
        raise BackupError('This file was not created by EduAssess backup.')
    if int(manifest.get('format_version', 0)) > FORMAT_VERSION:
        raise BackupError('This backup was made by a newer version of the software. Update the software first.')
    members = manifest.get('members')
    tables = (manifest.get('database') or {}).get('tables')
    if not isinstance(members, dict) or not isinstance(tables, dict):
        raise BackupError('The backup manifest is incomplete.')
    for t in tables:
        if not TABLE_NAME_RE.match(t) or f'{DATA_PREFIX}{t}.jsonl' not in members:
            raise BackupError('The backup manifest lists a table that is not in the archive.')
        if f'{DATA_PREFIX}{t}.jsonl' not in names:
            raise BackupError(f'The data for table "{t}" is missing from the archive.')
    return manifest


def verify_backup(path, progress=_noop):
    """Re-reads every member and checks its SHA-256. Returns {'ok', 'checked', 'problems'}."""
    manifest = inspect_backup(path)
    problems, checked = [], 0
    members = manifest['members']
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            total = max(len(members), 1)
            for i, (member, meta) in enumerate(members.items()):
                progress(5 + 90 * i // total, 'Checking the backup')
                if member not in names:
                    problems.append(f'{member} is missing')
                    continue
                sha, size = hashlib.sha256(), 0
                with zf.open(member) as fh:
                    for chunk in iter(lambda: fh.read(CHUNK), b''):
                        sha.update(chunk)
                        size += len(chunk)
                if size != meta.get('bytes') or sha.hexdigest() != meta.get('sha256'):
                    problems.append(f'{member} does not match its checksum')
                checked += 1
    except zipfile.BadZipFile:
        problems.append('The archive is damaged')
    except OSError as exc:
        problems.append(f'Read error: {exc.strerror or exc}')
    return {'ok': not problems, 'checked': checked, 'problems': problems[:20]}


def backup_path(cfg, name):
    """Resolve a backup name inside the backup folder, or raise BackupError."""
    if not isinstance(name, str) or not BACKUP_NAME_RE.match(name):
        raise BackupError('That backup does not exist.')
    full = os.path.join(cfg.backup_dir, name)
    if os.path.realpath(os.path.dirname(full)) != os.path.realpath(cfg.backup_dir) or not os.path.isfile(full):
        raise BackupError('That backup does not exist.')
    return full


def summarize(manifest):
    tables = (manifest.get('database') or {}).get('tables', {})
    files = manifest.get('files') or {}
    return {
        'created_at': manifest.get('created_at'), 'created_by': manifest.get('created_by'),
        'backend': (manifest.get('database') or {}).get('backend'),
        'students': tables.get('students', {}).get('rows'),
        'assessments': tables.get('assessments', {}).get('rows'),
        'users': tables.get('users', {}).get('rows'),
        'table_count': len(tables),
        'row_total': sum(t.get('rows', 0) for t in tables.values()),
        'file_count': sum(f.get('count', 0) for f in files.values()),
        'software': bool((manifest.get('software') or {}).get('included')),
        'logs': 'activity_logs' in tables,
    }


def list_backups(cfg):
    out = []
    if not os.path.isdir(cfg.backup_dir):
        return out
    for fn in os.listdir(cfg.backup_dir):
        if not BACKUP_NAME_RE.match(fn):
            continue
        full = os.path.join(cfg.backup_dir, fn)
        try:
            st = os.stat(full)
        except OSError:
            continue
        entry = {'name': fn, 'size': st.st_size, 'mtime': st.st_mtime, 'kind': 'imported' if fn.startswith('imported-') else 'manual',
                 'error': None, 'info': None}
        try:
            manifest = inspect_backup(full)
            entry['info'] = summarize(manifest)
            if not fn.startswith('imported-'):
                entry['kind'] = manifest.get('kind') if manifest.get('kind') in KINDS else 'manual'
        except BackupError as exc:
            entry['error'] = str(exc)
        entry['sort'] = (entry['info'] or {}).get('created_at') or dt.datetime.fromtimestamp(st.st_mtime, dt.timezone.utc).isoformat()
        out.append(entry)
    return sorted(out, key=lambda e: e['sort'], reverse=True)


def scheduled_backup_due(entries, now=None, interval=dt.timedelta(hours=24)):
    """Return whether the most recent scheduled backup is at least one interval old."""
    now = now or _utcnow()
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    latest = None
    for entry in entries:
        info = entry.get('info') or {}
        if entry.get('kind') != 'scheduled' or not info.get('created_at'):
            continue
        try:
            created = dt.datetime.fromisoformat(info['created_at'])
        except (TypeError, ValueError):
            continue
        if created.tzinfo is None:
            created = created.replace(tzinfo=dt.timezone.utc)
        if latest is None or created > latest:
            latest = created
    return latest is None or now - latest >= interval


def prune_backups(cfg, protect=()):
    """Keep the newest N backups of each type; the rest are deleted."""
    by_kind = {}
    for entry in list_backups(cfg):
        by_kind.setdefault(entry['kind'], []).append(entry)
    removed = []
    for kind, items in by_kind.items():
        keep = int(cfg.keep.get(kind, DEFAULT_KEEP.get(kind, 10)))
        for old in items[keep:]:
            if old['name'] in protect:
                continue
            try:
                os.remove(os.path.join(cfg.backup_dir, old['name']))
                removed.append(old['name'])
            except OSError:
                pass
    return removed


def delete_backup(cfg, name):
    os.remove(backup_path(cfg, name))


def adopt_upload(cfg, tmp_path):
    """Validate an uploaded file and move it into the backup folder as an 'imported' backup."""
    try:
        inspect_backup(tmp_path)
    except BackupError:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise
    name = f'imported-{_utcnow():%Y-%m-%d_%H%M%S}-{secrets.token_hex(3)}.zip'
    os.replace(tmp_path, os.path.join(cfg.backup_dir, name))
    prune_backups(cfg)
    return name


# ── restoring ────────────────────────────────────────────────────────────────

def compare_with_live(backend, manifest):
    """Rows per table in the backup vs. in the live database, for the confirmation page."""
    live = {s.name: backend.count_rows(s) for s in backend.specs()}
    backup = {t: m.get('rows', 0) for t, m in manifest['database']['tables'].items()}
    rows = []
    for name in sorted(set(live) | set(backup)):
        rows.append({'table': name, 'live': live.get(name), 'backup': backup.get(name),
                     'cleared': name in live and name not in backup})
    return rows


def restore_backup(backend, cfg, name, *, restore_files=True, restored_by='system', progress=_noop):
    path = backup_path(cfg, name)
    started = time.time()
    with backup_lock(cfg.backup_dir):
        progress(2, 'Checking the backup')
        manifest = inspect_backup(path)
        check = verify_backup(path, progress=lambda p, m: progress(2 + p // 10, m))
        if not check['ok']:
            raise BackupError('The backup failed its integrity check, so nothing was changed. '
                              + '; '.join(check['problems'][:3]))

        progress(14, 'Saving a safety copy of the current system')
        try:
            safety = _create_backup_locked(backend, cfg, 'safety', f'before restore by {_safe_label(restored_by)}',
                                           True, False, True,
                                           lambda p, m: progress(14 + p // 8, 'Safety copy: ' + m),
                                           (name,))
        except BackupError:
            raise
        except Exception as exc:
            raise BackupError(f'The safety copy of the current data could not be made, so nothing was changed ({exc}).')

        warnings = list(manifest.get('warnings') or [])
        live_specs = backend.specs()
        live_by_name = {s.name: s for s in live_specs}
        backup_tables = manifest['database']['tables']
        stage_dir = os.path.join(cfg.backup_dir, f'.stage-{secrets.token_hex(4)}')
        staged = []

        try:
            with zipfile.ZipFile(path) as zf:
                # files first (into staging) so a failure cannot leave the database half-restored
                if restore_files:
                    progress(30, 'Preparing files')
                    for label, root in cfg.file_roots.items():
                        prefix = f'{FILES_PREFIX}{label}/'
                        for member in zf.namelist():
                            if not member.startswith(prefix) or member.endswith('/'):
                                continue
                            rel = member[len(prefix):]
                            if not _safe_member(rel):
                                warnings.append(f'Skipped an unsafe file path: {member}')
                                continue
                            dest = os.path.join(stage_dir, label, *rel.split('/'))
                            os.makedirs(os.path.dirname(dest), exist_ok=True)
                            with zf.open(member) as src, open(dest, 'wb') as out:
                                shutil.copyfileobj(src, out, CHUNK)
                            staged.append((dest, os.path.join(root, *rel.split('/'))))

                # database plan
                plan = []
                for spec in live_specs:                       # dependency order
                    meta = backup_tables.get(spec.name)
                    if meta is None:
                        continue
                    b_cols = meta.get('columns', [])
                    common = [c for c in spec.columns if c in b_cols]
                    extra = [c for c in b_cols if c not in spec.columns]
                    missing = [c for c in spec.columns if c not in b_cols]
                    if extra:
                        warnings.append(f'{spec.name}: ignored columns that no longer exist ({", ".join(extra)})')
                    if missing:
                        warnings.append(f'{spec.name}: columns not in the backup were left to their defaults ({", ".join(missing)})')
                    plan.append((spec, _row_iter(zf, f'{DATA_PREFIX}{spec.name}.jsonl', spec, common)))
                for t in backup_tables:
                    if t not in live_by_name:
                        warnings.append(f'Table "{t}" is in the backup but not in this version of the software, so it was skipped.')

                clear_specs = list(reversed(live_specs))      # children before parents
                progress(40, 'Replacing the database contents')
                inserted = backend.restore(plan, clear_specs, progress=lambda p, m: progress(40 + p * 50 // 100, m))

            moved = 0
            if staged:
                progress(92, 'Putting files back')
                for src, dest in staged:
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    shutil.move(src, dest)
                    moved += 1
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)

    progress(100, 'Restore complete')
    return {'tables': inserted, 'cleared': [s.name for s in live_specs if s.name not in backup_tables],
            'files': moved, 'warnings': warnings, 'safety_backup': safety['name'],
            'seconds': round(time.time() - started, 1)}


def _row_iter(zf, member, spec, common):
    import io
    with zf.open(member) as raw:
        for line in io.TextIOWrapper(raw, encoding='utf-8'):
            line = line.strip()
            if not line:
                continue
            data = json.loads(line)
            yield {c: decode_value(spec.columns[c], data.get(c)) for c in common}


# ── job status shared between worker processes (JSON files) ──────────────────

def _job_path(cfg, job_id):
    if not re.fullmatch(r'[a-f0-9]{16}', str(job_id)):
        raise BackupError('Unknown job.')
    d = os.path.join(cfg.backup_dir, '.jobs')
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, f'{job_id}.json')


def job_write(cfg, job_id, **fields):
    path = _job_path(cfg, job_id)
    try:
        with open(path, encoding='utf-8') as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        data = {}
    data.update(fields, updated=time.time())
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def job_read(cfg, job_id):
    try:
        with open(_job_path(cfg, job_id), encoding='utf-8') as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if data.get('state') == 'running' and time.time() - data.get('updated', 0) > 900:
        data.update(state='error', message='The job stopped unexpectedly. Check the server logs, then try again.')
    return data


def job_new(cfg, label):
    job_id = secrets.token_hex(8)
    job_write(cfg, job_id, state='running', percent=1, message='Starting', label=label, started=time.time())
    d = os.path.join(cfg.backup_dir, '.jobs')
    for fn in os.listdir(d):                      # tidy up old job files
        p = os.path.join(d, fn)
        try:
            if time.time() - os.path.getmtime(p) > 86400:
                os.remove(p)
        except OSError:
            pass
    return job_id


def run_in_background(cfg, job_id, func, on_done=None):
    """Run func(progress) in a daemon thread, recording progress in the job file."""
    def progress(pct, message):
        job_write(cfg, job_id, state='running', percent=int(pct), message=str(message))

    def runner():
        try:
            result = func(progress)
            if on_done:
                on_done(result)
            job_write(cfg, job_id, state='done', percent=100, message='Finished', result=result)
        except BackupError as exc:
            job_write(cfg, job_id, state='error', message=str(exc))
        except Exception as exc:                       # never leave a job "running" forever
            import logging
            logging.getLogger(__name__).exception('Backup job failed')
            job_write(cfg, job_id, state='error', message=f'Unexpected error: {exc}')

    threading.Thread(target=runner, name=f'backup-{job_id}', daemon=True).start()


# ── the real database backend (SQLAlchemy Core; PostgreSQL and SQLite) ───────

class SqlAlchemyBackend:
    def __init__(self, db):
        self.db = db

    @property
    def engine(self):
        return self.db.engine

    @property
    def dialect(self):
        return self.engine.dialect.name

    @staticmethod
    def _kind(col_type):
        from sqlalchemy import types as T
        if isinstance(col_type, T.Boolean):
            return 'bool'
        if isinstance(col_type, T.DateTime):
            return 'datetime'
        if isinstance(col_type, T.Date):
            return 'date'
        if isinstance(col_type, T.Time):
            return 'time'
        if isinstance(col_type, T.LargeBinary):
            return 'binary'
        if isinstance(col_type, T.Numeric) and getattr(col_type, 'asdecimal', False):
            return 'decimal'
        if isinstance(col_type, T.JSON):
            return 'json'
        return 'other'

    def specs(self):
        out = []
        for t in self.db.metadata.sorted_tables:
            out.append(TableSpec(t.name, {c.name: self._kind(c.type) for c in t.columns},
                                 [c.name for c in t.primary_key.columns], t))
        return out

    @contextmanager
    def snapshot(self):
        """A single consistent read transaction across all tables."""
        conn = self.engine.connect()
        if self.dialect == 'postgresql':
            conn = conn.execution_options(isolation_level='REPEATABLE READ')
        trans = conn.begin()
        try:
            yield conn
        finally:
            trans.rollback()
            conn.close()

    def read_rows(self, conn, spec):
        result = conn.execute(spec.handle.select().execution_options(stream_results=True))
        for row in result:
            yield dict(row._mapping)

    def count_rows(self, spec):
        from sqlalchemy import func, select
        with self.engine.connect() as conn:
            return conn.execute(select(func.count()).select_from(spec.handle)).scalar() or 0

    def restore(self, plan, clear_specs, progress=_noop):
        self.db.session.remove()                      # release any locks held by the web session
        inserted = {}
        with self.engine.begin() as conn:             # one transaction: all or nothing
            for spec in clear_specs:
                conn.execute(spec.handle.delete())
            total = max(len(plan), 1)
            for i, (spec, rows) in enumerate(plan):
                progress(100 * i // total, f'Restoring table {spec.name}')
                batch, n = [], 0
                for row in rows:
                    batch.append(row)
                    n += 1
                    if len(batch) >= BATCH:
                        conn.execute(spec.handle.insert(), batch)
                        batch = []
                if batch:
                    conn.execute(spec.handle.insert(), batch)
                inserted[spec.name] = n
            if self.dialect == 'postgresql':
                self._reset_sequences(conn, [s for s, _ in plan] + list(clear_specs))
        return inserted

    def _reset_sequences(self, conn, specs):
        """After inserting explicit ids, point each serial sequence past the highest id."""
        from sqlalchemy import text
        quote = conn.dialect.identifier_preparer.quote
        seen = set()
        for spec in specs:
            if spec.name in seen or len(spec.pk) != 1:
                continue
            seen.add(spec.name)
            tbl, col = quote(spec.name), quote(spec.pk[0])
            try:
                with conn.begin_nested():
                    conn.execute(text(
                        f"SELECT setval(pg_get_serial_sequence('{tbl}', '{spec.pk[0]}'), "
                        f"COALESCE((SELECT MAX({col}) FROM {tbl}), 1), "
                        f"(SELECT MAX({col}) FROM {tbl}) IS NOT NULL)"))
            except Exception:
                pass                                   # table without a serial id: nothing to reset
