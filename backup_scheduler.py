#!/usr/bin/env python3
"""Run durable daily backups alongside the web service."""

import os
import sys
import time
from datetime import timedelta

sys.path.insert(0, os.path.dirname(__file__))
os.environ['EDUASSESS_MIGRATION_MODE'] = '1'

from app import app, db
import backup_service as svc
from backup_service import BackupConfig, SqlAlchemyBackend
from db_health_check import check_database_health


BACKUP_INTERVAL = timedelta(hours=int(os.environ.get('BACKUP_INTERVAL_HOURS', '24')))
HEALTH_CHECK_INTERVAL = timedelta(hours=int(os.environ.get('HEALTH_CHECK_INTERVAL_HOURS', '12')))


def _backup_config():
    persistent = os.path.dirname(app.config['UPLOAD_FOLDER'])
    keep = dict(svc.DEFAULT_KEEP)
    keep.update(app.config.get('BACKUP_KEEP') or {})
    return BackupConfig(
        backup_dir=app.config.get('BACKUP_FOLDER') or os.path.join(persistent, 'backups'),
        file_roots={
            'uploads': app.config['UPLOAD_FOLDER'],
            'templates_excel': app.config.get('TEMPLATE_FOLDER') or '',
        },
        software_root=app.root_path,
        exclude_paths=(persistent,),
        app_name=app.config.get('APP_NAME', 'EduAssess'),
        keep=keep,
    )


def run_backup_job():
    """Create one complete, scheduled backup."""
    with app.app_context():
        cfg = _backup_config()
        info = svc.create_backup(
            SqlAlchemyBackend(db), cfg, kind='scheduled', created_by='scheduler',
            include_files=True, include_software=True, include_logs=True,
        )
        print(f"[{time.strftime('%Y-%m-%dT%H:%M:%S%z')}] "
              f"Backup completed: {info['name']} ({info['size']} bytes)", flush=True)
        return True


def run_backup_job_sync():
    """Synchronous entry point used by Celery."""
    return run_backup_job()


def run_health_check_job():
    try:
        with app.app_context():
            check_database_health()
        return True
    except Exception:
        app.logger.exception('Scheduled database health check failed')
        return False


def main():
    if BACKUP_INTERVAL.total_seconds() <= 0 or HEALTH_CHECK_INTERVAL.total_seconds() <= 0:
        raise ValueError('Backup and health-check intervals must be positive.')

    print('EduAssess daily backup scheduler started.', flush=True)
    last_health_check = 0
    while True:
        try:
            with app.app_context():
                cfg = _backup_config()
                due = svc.scheduled_backup_due(svc.list_backups(cfg), interval=BACKUP_INTERVAL)
            if due:
                run_backup_job()
        except Exception:
            app.logger.exception('Scheduled backup failed; it will be retried on the next check.')

        now = time.monotonic()
        if now - last_health_check >= HEALTH_CHECK_INTERVAL.total_seconds():
            run_health_check_job()
            last_health_check = now
        time.sleep(60)


if __name__ == '__main__':
    main()
