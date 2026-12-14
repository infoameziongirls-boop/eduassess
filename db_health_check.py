#!/usr/bin/env python3
"""
Database health check (Linux / Render compatible).

AUDIT - what was wrong with the old version
  1. The SQLite path was found by string-replacing 'sqlite:///', so relative paths
     were looked up from the wrong folder and "Database Exists" could say NO for a
     database that was working.
  2. An exception object was passed to redact_database_url(), which expects a string.
  3. Importing the app could crash the script before any message was printed.
  4. Needless nested application contexts.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def check_database_health():
    try:
        from app import app
        from db import db, redact_database_url
        from models import Assessment, Student, User
        from sqlalchemy.engine import make_url
    except Exception as exc:                                   # a broken import is itself the health problem
        print(f'[FAIL] The application could not be loaded: {exc}')
        return 1

    with app.app_context():
        uri = str(app.config.get('SQLALCHEMY_DATABASE_URI', ''))
        print('\n' + '=' * 60 + '\nDATABASE HEALTH CHECK\n' + '=' * 60)
        print(f'Database URI: {redact_database_url(uri) if uri else "Not configured"}\n')
        url = make_url(uri) if uri else None

        if url is not None and url.get_backend_name() == 'sqlite' and url.database not in (None, ':memory:'):
            path = url.database
            if not os.path.isabs(path):                        # Flask-SQLAlchemy keeps relative files in instance/
                candidate = os.path.join(app.instance_path, path)
                path = candidate if os.path.exists(candidate) else os.path.abspath(path)
            exists = os.path.exists(path)
            print('Database type: SQLite (local file)')
            print(f'Database path: {path}')
            print(f'Database exists: {"[YES]" if exists else "[NO] - a new database will be created"}')
            if exists:
                size = os.path.getsize(path)
                print(f'Database size: {size:,} bytes ({size / (1024 * 1024):.2f} MB)')
        elif url is not None and url.get_backend_name().startswith('postgres'):
            print('Database type: PostgreSQL (cloud)')
            print('[OK] Persistent cloud database: data survives deployments')

        try:
            users, students, assessments = User.query.count(), Student.query.count(), Assessment.query.count()
            print(f'\nData summary:\n  Users: {users}\n  Students: {students}\n  Assessments: {assessments}')
            print('\n[OK] Database connection successful!')
            status = 0
        except Exception as exc:
            print(f'\n[FAIL] Database connection failed: {redact_database_url(str(exc))}')
            print('This usually means the database has not been initialised yet.')
            status = 1
        print('=' * 60 + '\n')
        return status


if __name__ == '__main__':
    sys.exit(check_database_health())
