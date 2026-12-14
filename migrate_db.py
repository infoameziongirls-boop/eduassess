"""
migrate_db.py  -  RESET the database (destroys all data).

AUDIT - what was wrong with the old version
  1. One "y" erased EVERYTHING, including a live PostgreSQL database, with no
     backup and no check of which database it was pointed at.
  2. It printed the default admin password ("Admin@123") on screen and left it
     active forever; the account was never forced to change it.
  3. The Admin@123 default was hard-coded and guessable.

THIS VERSION
  * Takes a full backup first (backup_service) and refuses to continue if that fails.
  * Needs you to type the database name before it erases anything.
  * Refuses to touch a non-SQLite (production) database unless --allow-production is given.
  * The admin password comes from ADMIN_PASSWORD (or is generated), is shown once,
    and the account must change it at first sign-in.

Usage:   python migrate_db.py [--allow-production] [--skip-backup]
"""

import argparse
import os
import secrets
import sys

sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from app import app, bcrypt, db                      # noqa: E402
from models import User                              # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--allow-production', action='store_true', help='permit a non-SQLite database')
    parser.add_argument('--skip-backup', action='store_true', help='do NOT back up first (not recommended)')
    args = parser.parse_args()

    with app.app_context():
        from sqlalchemy.engine import make_url
        url = make_url(str(db.engine.url))
        target = f'{url.get_backend_name()}:{url.database or "(memory)"}'

        if url.get_backend_name() != 'sqlite' and not args.allow_production:
            sys.exit(f'Refusing to erase {target}: it is not a local SQLite file.\n'
                     'If you really mean to reset this database, run again with --allow-production.')

        print(f'This will ERASE ALL DATA in {target}.')
        if input(f'Type the database name ({url.database}) to continue: ').strip() != str(url.database):
            sys.exit('Cancelled. Nothing was changed.')

        if not args.skip_backup:
            try:
                import backup_service as svc
                from backup_routes import _cfg
                info = svc.create_backup(svc.SqlAlchemyBackend(db), _cfg(), kind='safety',
                                         created_by='migrate_db', include_software=False)
                print(f"Backup saved: {info['path']}")
            except Exception as exc:
                sys.exit(f'The backup failed ({exc}). Nothing was erased. Fix that, or use --skip-backup.')

        db.drop_all()
        db.create_all()

        username = app.config.get('DEFAULT_ADMIN_USERNAME', 'admin')
        password = os.environ.get('ADMIN_PASSWORD') or secrets.token_urlsafe(12)
        db.session.add(User(username=username, role='admin', must_change_password=True,
                            password_hash=bcrypt.generate_password_hash(password).decode('utf-8')))
        db.session.commit()

        print('Database reset.')
        print(f'Administrator: {username}')
        if not os.environ.get('ADMIN_PASSWORD'):
            print(f'Temporary password (shown once): {password}')
        print('You will be asked to choose a new password at first sign-in.')


if __name__ == '__main__':
    main()
