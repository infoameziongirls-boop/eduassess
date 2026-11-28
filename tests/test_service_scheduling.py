import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine, insert, select, update

import backup_service as svc
from backup_service import BackupConfig, SqlAlchemyBackend


class BackupServiceTests(unittest.TestCase):
    def test_scheduled_backup_is_due_after_24_hours(self):
        now = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
        recent = [{'kind': 'scheduled', 'info': {
            'created_at': (now - timedelta(hours=23, minutes=59)).isoformat(),
        }}]
        due = [{'kind': 'scheduled', 'info': {
            'created_at': (now - timedelta(hours=24)).isoformat(),
        }}]

        self.assertFalse(svc.scheduled_backup_due(recent, now=now))
        self.assertTrue(svc.scheduled_backup_due(due, now=now))
        self.assertTrue(svc.scheduled_backup_due([], now=now))

    def test_create_and_verify_scheduled_backup(self):
        engine = create_engine('sqlite:///:memory:')
        metadata = MetaData()
        records = Table(
            'records', metadata,
            Column('id', Integer, primary_key=True),
            Column('name', String, nullable=False),
        )
        metadata.create_all(engine)
        with engine.begin() as connection:
            connection.execute(insert(records), [{'id': 1, 'name': 'sample'}])

        db = SimpleNamespace(
            engine=engine,
            metadata=metadata,
            session=SimpleNamespace(remove=lambda: None),
        )
        with tempfile.TemporaryDirectory() as backup_dir:
            cfg = BackupConfig(backup_dir=backup_dir, file_roots={})
            backend = SqlAlchemyBackend(db)
            info = svc.create_backup(
                backend, cfg, kind='scheduled',
                include_files=False, include_software=False,
            )

            verified = svc.verify_backup(info['path'])
            entries = svc.list_backups(cfg)
            with engine.begin() as connection:
                connection.execute(update(records).values(name='changed'))
            restored = svc.restore_backup(backend, cfg, info['name'], restore_files=False)
            with engine.connect() as connection:
                restored_name = connection.execute(select(records.c.name)).scalar_one()

        engine.dispose()
        self.assertTrue(verified['ok'], verified['problems'])
        self.assertEqual(info['tables'], {'records': 1})
        self.assertEqual(entries[0]['kind'], 'scheduled')
        self.assertEqual(restored_name, 'sample')
        self.assertIn('safety_backup', restored)


if __name__ == '__main__':
    unittest.main()
