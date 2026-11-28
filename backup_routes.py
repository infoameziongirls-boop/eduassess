"""
backup_routes.py  -  Admin "Backup & Restore"
═════════════════════════════════════════════
One-click backup of the whole system (database, uploaded files, Excel
templates and a software snapshot), plus safe import/restore. Admin only.

INSTALLATION (3 steps)
  1. app.py, next to the other blueprint imports:
         from backup_routes import backup_bp
  2. app.py, after  app.register_blueprint(raw_scores_bp)  (or the other blueprints):
         app.register_blueprint(backup_bp)
  3. Copy into templates/:
         admin_backup.html
         admin_backup_restore.html
         base.html            (your base.html plus the admin sidebar links)
     and copy backup_service.py next to app.py.

OPTIONAL SETTINGS (app.config / environment)
  BACKUP_FOLDER          where backups are kept   (default: <PERSISTENT_DIR>/backups)
  BACKUP_MAX_UPLOAD_MB   largest backup that can be imported (default 1024)
  BACKUP_KEEP            {'manual': 20, 'scheduled': 14, 'safety': 5, 'imported': 5}

AUTOMATIC BACKUPS
  The Render service starts backup_scheduler.py, which creates a full backup
  immediately when none exists and then at 24-hour intervals. Run
      python backup_scheduler.py
  as a separate long-running process on other deployments. For a one-off
  scheduled backup, use `flask backup create`; old backups are pruned.

IMPORTANT: the backup folder lives on the same disk as the live data. Download
backups regularly and keep a copy somewhere else (a USB drive, Google Drive...).
"""

from __future__ import annotations

import datetime as dt
import os
import secrets
import shutil
import time

import click
from flask import (Blueprint, abort, current_app, flash, jsonify, redirect, render_template,
                   request, send_file, url_for)
from flask_login import current_user, logout_user
from sqlalchemy.exc import SQLAlchemyError

import backup_service as svc
from backup_service import BackupConfig, BackupError, SqlAlchemyBackend
from db import db
from models import ActivityLog, User

backup_bp = Blueprint('backup', __name__, url_prefix='/admin/backup')

RESTORE_PHRASE = 'RESTORE'
_failed_passwords = {}          # user id -> [timestamps]   (per process; enough to slow guessing)


# ── access control ───────────────────────────────────────────────────────────

@backup_bp.before_request
def _admin_only():
    if request.endpoint == 'backup.after_restore':
        return None                                   # runs when the old session may no longer be valid
    if not current_user.is_authenticated:
        return current_app.login_manager.unauthorized()
    is_admin = getattr(current_user, 'is_admin', None)
    if not callable(is_admin) or not is_admin():
        abort(403)
    if request.endpoint == 'backup.upload':
        try:
            request.max_content_length = int(current_app.config.get('BACKUP_MAX_UPLOAD_MB', 1024)) * 1024 * 1024
        except AttributeError:                        # older Flask: the global MAX_CONTENT_LENGTH applies
            pass


@backup_bp.errorhandler(413)
def _too_large(_err):
    limit = int(current_app.config.get('MAX_CONTENT_LENGTH') or 0) // (1024 * 1024)
    msg = (f'That file is larger than the server allows ({limit} MB). Ask the developer to raise '
           'MAX_CONTENT_LENGTH, or upgrade Flask so backups can use BACKUP_MAX_UPLOAD_MB.')
    return jsonify(ok=False, error=msg), 413


@backup_bp.after_request
def _no_store(response):
    response.headers['Cache-Control'] = 'no-store'
    return response


# ── helpers ──────────────────────────────────────────────────────────────────

def _cfg():
    app = current_app
    persistent = os.path.dirname(app.config['UPLOAD_FOLDER'])
    keep = dict(svc.DEFAULT_KEEP)
    keep.update(app.config.get('BACKUP_KEEP') or {})
    return BackupConfig(
        backup_dir=app.config.get('BACKUP_FOLDER') or os.path.join(persistent, 'backups'),
        file_roots={'uploads': app.config['UPLOAD_FOLDER'],
                    'templates_excel': app.config.get('TEMPLATE_FOLDER') or ''},
        software_root=app.root_path,
        exclude_paths=(persistent,),
        app_name=app.config.get('APP_NAME', 'EduAssess'),
        keep=keep,
    )


def _backend():
    return SqlAlchemyBackend(db)


def _log(user_id, action, details, ip=None):
    """Write to the activity log; never let logging break a backup."""
    try:
        if user_id is None or db.session.get(User, user_id) is None:
            return
        db.session.add(ActivityLog(user_id=user_id, action=action, details=details[:500], ip_address=ip))
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()


def _fail(message, status=400):
    return jsonify(ok=False, error=message), status


def _size(n):
    n = float(n or 0)
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            return f'{n:.0f} {unit}' if unit == 'B' else f'{n:.1f} {unit}'
        n /= 1024


def _when(iso):
    try:
        t = dt.datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return '', ''
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    secs = (dt.datetime.now(dt.timezone.utc) - t).total_seconds()
    if secs < 90:
        ago = 'just now'
    elif secs < 3600:
        ago = f'{int(secs // 60)} minutes ago'
    elif secs < 86400:
        h = int(secs // 3600)
        ago = f'{h} hour{"" if h == 1 else "s"} ago'
    elif secs < 86400 * 45:
        d = int(secs // 86400)
        ago = f'{d} day{"" if d == 1 else "s"} ago'
    else:
        ago = t.strftime('%d %b %Y')
    return t.strftime('%d %b %Y, %H:%M UTC'), ago


KIND_LABEL = {'manual': 'Manual', 'scheduled': 'Scheduled', 'safety': 'Safety copy', 'imported': 'Imported'}


def _entry_view(entry):
    info = entry.get('info') or {}
    when, ago = _when(info.get('created_at'))
    return {**entry, 'when': when, 'ago': ago, 'size_label': _size(entry['size']),
            'kind_label': KIND_LABEL.get(entry['kind'], entry['kind'].title()),
            'created_by': info.get('created_by') or ''}


def _humanize(name):
    return name.replace('_', ' ').capitalize()


# ── dashboard ────────────────────────────────────────────────────────────────

@backup_bp.get('/')
def index():
    cfg = _cfg()
    os.makedirs(cfg.backup_dir, exist_ok=True)
    backend = _backend()
    entries = [_entry_view(e) for e in svc.list_backups(cfg)]

    live = [{'name': _humanize(s.name), 'rows': backend.count_rows(s)} for s in backend.specs()]
    live.sort(key=lambda r: -r['rows'])
    file_bytes = svc.estimate_file_bytes(cfg, True)

    recent = [e for e in entries if e['kind'] in ('manual', 'scheduled') and e['info']]
    last = recent[0] if recent else None
    age_days = None
    if last and last['info'].get('created_at'):
        try:
            t = dt.datetime.fromisoformat(last['info']['created_at'])
            age_days = (dt.datetime.now(dt.timezone.utc) - (t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc))).days
        except ValueError:
            pass
    status = 'none' if last is None else ('stale' if (age_days is not None and age_days >= 1) else 'good')

    return render_template(
        'admin_backup.html',
        entries=entries, live=live, live_total=sum(r['rows'] for r in live),
        file_size=_size(file_bytes), last=last, status=status,
        free=_size(shutil.disk_usage(cfg.backup_dir).free),
        folder=cfg.backup_dir, db_backend=backend.dialect,
        new_name=request.args.get('new', ''), busy=svc.is_busy(cfg.backup_dir),
        keep=cfg.keep, max_upload=int(current_app.config.get('BACKUP_MAX_UPLOAD_MB', 1024)),
    )


# ── background jobs ──────────────────────────────────────────────────────────

@backup_bp.post('/create')
def create():
    data = request.get_json(silent=True) or {}
    cfg = _cfg()
    if svc.is_busy(cfg.backup_dir):
        return _fail('Another backup or restore is already running. Please wait a few minutes and try again.', 409)

    options = dict(include_files=bool(data.get('files', True)), include_software=bool(data.get('software', True)),
                   include_logs=bool(data.get('logs', True)))
    app = current_app._get_current_object()
    user_id, username, ip = current_user.id, current_user.username, request.remote_addr
    job_id = svc.job_new(cfg, 'create')

    def work(progress):
        with app.app_context():
            info = svc.create_backup(_backend(), cfg, kind='manual', created_by=username, progress=progress, **options)
            _log(user_id, 'backup_created', f"{info['name']} ({_size(info['size'])}, {info['seconds']}s)", ip)
            return {'name': info['name'], 'size': _size(info['size']), 'seconds': info['seconds'],
                    'warnings': info['warnings'][:10]}

    svc.run_in_background(cfg, job_id, work)
    return jsonify(ok=True, job_id=job_id)


@backup_bp.get('/job/<job_id>')
def job(job_id):
    try:
        data = svc.job_read(_cfg(), job_id)
    except BackupError:
        data = None
    if data is None:
        return _fail('Unknown job.', 404)
    return jsonify(ok=True, **{k: data.get(k) for k in ('state', 'percent', 'message', 'result', 'label')})


@backup_bp.post('/verify/<name>')
def verify(name):
    cfg = _cfg()
    try:
        path = svc.backup_path(cfg, name)
    except BackupError as exc:
        return _fail(str(exc), 404)
    job_id = svc.job_new(cfg, 'verify')
    svc.run_in_background(cfg, job_id, lambda progress: svc.verify_backup(path, progress=progress))
    return jsonify(ok=True, job_id=job_id)


# ── download / delete / upload ───────────────────────────────────────────────

@backup_bp.get('/download/<name>')
def download(name):
    cfg = _cfg()
    try:
        path = svc.backup_path(cfg, name)
    except BackupError:
        abort(404)
    _log(current_user.id, 'backup_downloaded', name, request.remote_addr)
    return send_file(path, as_attachment=True, download_name=name, mimetype='application/zip', max_age=0)


@backup_bp.post('/delete/<name>')
def delete(name):
    cfg = _cfg()
    try:
        svc.delete_backup(cfg, name)
    except BackupError as exc:
        flash(str(exc), 'danger')
    except OSError:
        flash('That backup could not be deleted.', 'danger')
    else:
        _log(current_user.id, 'backup_deleted', name, request.remote_addr)
        flash('Backup deleted.', 'success')
    return redirect(url_for('backup.index'))


@backup_bp.post('/upload')
def upload():
    cfg = _cfg()
    file = request.files.get('backup')
    if file is None or not (file.filename or '').lower().endswith('.zip'):
        return _fail('Choose a backup file (a .zip created by this system).')
    if svc.is_busy(cfg.backup_dir):
        return _fail('A backup or restore is running. Please try again in a few minutes.', 409)
    os.makedirs(cfg.backup_dir, exist_ok=True)
    tmp = os.path.join(cfg.backup_dir, f'.upload-{secrets.token_hex(6)}.tmp')
    try:
        file.save(tmp)
        name = svc.adopt_upload(cfg, tmp)
    except BackupError as exc:
        return _fail(str(exc))
    except OSError as exc:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return _fail(f'The file could not be saved: {exc.strerror or exc}', 500)
    _log(current_user.id, 'backup_imported', name, request.remote_addr)
    return jsonify(ok=True, redirect=url_for('backup.restore_page', name=name))


# ── restore ──────────────────────────────────────────────────────────────────

@backup_bp.get('/restore/<name>')
def restore_page(name):
    cfg = _cfg()
    try:
        path = svc.backup_path(cfg, name)
        manifest = svc.inspect_backup(path)
    except BackupError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('backup.index'))
    info = svc.summarize(manifest)
    when, ago = _when(info['created_at'])
    compare = svc.compare_with_live(_backend(), manifest)
    return render_template(
        'admin_backup_restore.html', name=name, manifest=manifest, info=info, when=when, ago=ago,
        compare=compare, size=_size(os.path.getsize(path)), phrase=RESTORE_PHRASE,
        has_files=bool(manifest.get('files')), file_count=info['file_count'],
        kind=KIND_LABEL.get(manifest.get('kind'), 'Backup'), warnings=manifest.get('warnings') or [],
        cleared=[r['table'] for r in compare if r['cleared']],
        db_backend=_backend().dialect, humanize=_humanize,
    )


def _password_throttled(user_id):
    now = time.time()
    recent = [t for t in _failed_passwords.get(user_id, []) if now - t < 600]
    _failed_passwords[user_id] = recent
    return len(recent) >= 5


@backup_bp.post('/restore/<name>')
def restore(name):
    cfg = _cfg()
    data = request.get_json(silent=True) or {}
    try:
        svc.backup_path(cfg, name)
    except BackupError as exc:
        return _fail(str(exc), 404)

    if str(data.get('confirm', '')).strip() != RESTORE_PHRASE:
        return _fail(f'Type {RESTORE_PHRASE} in capital letters to confirm.')
    if _password_throttled(current_user.id):
        return _fail('Too many wrong passwords. Wait ten minutes and try again.', 429)

    from flask_bcrypt import Bcrypt
    password = str(data.get('password') or '')
    if not password or not current_user.check_password(password, Bcrypt(current_app._get_current_object())):
        _failed_passwords.setdefault(current_user.id, []).append(time.time())
        _log(current_user.id, 'restore_denied', f'wrong password for {name}', request.remote_addr)
        return _fail('That password is not correct.', 403)
    _failed_passwords.pop(current_user.id, None)

    if svc.is_busy(cfg.backup_dir):
        return _fail('Another backup or restore is already running. Please wait a few minutes.', 409)

    restore_files = bool(data.get('files', True))
    app = current_app._get_current_object()
    user_id, username, ip = current_user.id, current_user.username, request.remote_addr
    next_url = url_for('backup.after_restore')
    _log(user_id, 'restore_started', f'{name} (files={restore_files})', ip)
    job_id = svc.job_new(cfg, 'restore')

    def work(progress):
        with app.app_context():
            report = svc.restore_backup(_backend(), cfg, name, restore_files=restore_files,
                                        restored_by=username, progress=progress)
            _log(user_id, 'restore_completed',
                 f"{name}; safety copy {report['safety_backup']}; {sum(report['tables'].values())} rows", ip)
            return {'rows': sum(report['tables'].values()), 'tables': len(report['tables']), 'files': report['files'],
                    'safety_backup': report['safety_backup'], 'warnings': report['warnings'][:15],
                    'cleared': report['cleared'], 'seconds': report['seconds'], 'redirect': next_url}

    svc.run_in_background(cfg, job_id, work)
    return jsonify(ok=True, job_id=job_id)


@backup_bp.get('/after-restore')
def after_restore():
    """The restored data replaces the user accounts, so everyone signs in again."""
    logout_user()
    flash('The restore is complete. Please sign in with the restored accounts.', 'success')
    return redirect(url_for(current_app.login_manager.login_view or 'login'))


# ── command line:  flask backup create | list | prune ────────────────────────

@backup_bp.cli.command('create')
@click.option('--kind', type=click.Choice(['manual', 'scheduled']), default='scheduled', show_default=True)
@click.option('--no-files', is_flag=True, help='Leave out uploaded files and Excel templates.')
@click.option('--no-software', is_flag=True, help='Leave out the software snapshot.')
@click.option('--no-logs', is_flag=True, help='Leave out the activity log.')
def cli_create(kind, no_files, no_software, no_logs):
    """Create a backup now (use this for scheduled/cron backups)."""
    cfg = _cfg()
    try:
        info = svc.create_backup(_backend(), cfg, kind=kind, created_by='command line',
                                 include_files=not no_files, include_software=not no_software,
                                 include_logs=not no_logs,
                                 progress=lambda p, m: click.echo(f'[{p:3d}%] {m}'))
    except BackupError as exc:
        raise click.ClickException(str(exc))
    click.echo(f"Created {info['path']} ({_size(info['size'])} in {info['seconds']}s)")


@backup_bp.cli.command('list')
def cli_list():
    """List the backups stored on this server."""
    for e in svc.list_backups(_cfg()):
        info = e.get('info') or {}
        click.echo(f"{e['name']:<62} {_size(e['size']):>9}  {e['kind']:<10} {info.get('created_at', e.get('error') or '')}")


@backup_bp.cli.command('prune')
def cli_prune():
    """Delete backups beyond the retention limits."""
    removed = svc.prune_backups(_cfg())
    click.echo(f'Removed {len(removed)} old backup(s).')
