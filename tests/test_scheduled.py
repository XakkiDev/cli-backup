import gzip
import io
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

from botocore.exceptions import ClientError

from cli_backup.mysql import MySQLConfig, command
from cli_backup.scheduled import Settings, backup_database, databases, period_copies
from cli_backup.storage import LocalStorage, S3Storage, make_manifest


class PeriodS3:
    def __init__(self):
        self.data = {}
        self.reject = None

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch):
        if Key == self.reject:
            raise OSError('injected publication failure')
        if Key in self.data:
            raise ClientError({'Error': {'Code': 'PreconditionFailed'}}, 'PutObject')
        self.data[Key] = Body.read() if hasattr(Body, 'read') else Body

    def get_object(self, *, Bucket, Key):
        if Key not in self.data:
            raise ClientError({'Error': {'Code': 'NoSuchKey'}}, 'GetObject')
        return {'Body': io.BytesIO(self.data[Key])}

    def head_object(self, *, Bucket, Key):
        if Key not in self.data:
            raise ClientError({'Error': {'Code': '404'}}, 'HeadObject')
        return {'ContentLength': len(self.data[Key])}

    def get_paginator(self, _name): return self

    def paginate(self, *, Bucket, Prefix):
        return [{'Contents': [{'Key': k} for k in self.data if k.startswith(Prefix)]}]


S3_ENV = {'CLI_BACKUP_S3_BUCKET': 'b', 'CLI_BACKUP_S3_ENDPOINT': 'https://storage.invalid',
          'CLI_BACKUP_S3_REGION': 'test', 'CLI_BACKUP_S3_KEY': 'key', 'CLI_BACKUP_S3_SECRET': 'test'}


class ScheduledTests(unittest.TestCase):
    def settings(self, root, **more):
        env = {'CLI_BACKUP_PROJECT_NAME': 'project', 'CLI_BACKUP_DB_CONTAINER': 'mariadb',
               'CLI_BACKUP_LOCAL_ROOT': str(root), 'CLI_BACKUP_DB_NAME': 'one,two',
               'CLI_BACKUP_PERIOD_WEEKLY': 'true'}
        env.update(more)
        return Settings.from_env(env)

    def test_local_retention_config(self):
        daily = {'CLI_BACKUP_PERIOD_WEEKLY': 'false', 'CLI_BACKUP_PERIOD_MONTHLY': 'false'}
        keep = {'CLI_BACKUP_LOCAL_KEEP': '1'}
        remote = dict(S3_ENV, CLI_BACKUP_LOCAL_PERIODS='false')
        with tempfile.TemporaryDirectory() as root:
            self.settings(root, **daily, **keep)
            self.settings(root, **remote, **keep)
            self.settings(root, **remote, CLI_BACKUP_PERIOD_DAILY='false')
            self.settings(root, **daily, CLI_BACKUP_LOCAL_PERIODS='false')
            for invalid in (
                *(dict(daily, CLI_BACKUP_LOCAL_KEEP=value) for value in ('0', '-1', '1.5', 'many')),
                dict(daily, **keep, CLI_BACKUP_LOCAL_DAYS='10'),
                dict(remote, **keep, CLI_BACKUP_LOCAL_ROOT=''),
                dict(remote, **keep, CLI_BACKUP_PERIOD_DAILY='false'),
                dict(keep, CLI_BACKUP_PERIOD_MONTHLY='false'),
                dict(keep, CLI_BACKUP_PERIOD_WEEKLY='false'),
                dict(daily, CLI_BACKUP_LOCAL_PERIODS='yes'),
                {'CLI_BACKUP_LOCAL_PERIODS': 'false', 'CLI_BACKUP_PERIOD_MONTHLY': 'false'},
                {'CLI_BACKUP_LOCAL_PERIODS': 'false', 'CLI_BACKUP_PERIOD_WEEKLY': 'false'},
            ):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    self.settings(root, **invalid)

    def seed_s3(self, root, client):
        for day in ('2026-05-30', '2026-05-31'):
            artifact = root / day
            artifact.write_bytes(day.encode())
            manifest = make_manifest(artifact, 'project', 'mariadb', day + '.one.sql.gz', day + 'T03:00:00+00:00')
            S3Storage(client, 'b', 'daily').put(artifact, manifest)

    def test_remote_period_copies_do_not_require_local_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = PeriodS3()
            settings = self.settings(root, **S3_ENV, CLI_BACKUP_LOCAL_PERIODS='false')
            self.seed_s3(root, client)
            with patch('boto3.client', return_value=client):
                try:
                    period_copies(settings, 'one', date(2026, 6, 3), root)
                except ValueError as exc:
                    self.fail(f'unexpected dependency on local history: {exc}')
            self.assertEqual(client.data['weekly/project/mariadb/2026-05-30.one.sql.gz'], b'2026-05-30')
            self.assertEqual(client.data['monthly/project/mariadb/2026-05-31.one.sql.gz'], b'2026-05-31')
            self.assertFalse((root / '.state').exists())

    def test_remote_periods_without_local_period_writes(self):
        from cli_backup.scheduled import direct_period_backups
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = PeriodS3()
            settings = self.settings(root, **S3_ENV, CLI_BACKUP_LOCAL_PERIODS='false', CLI_BACKUP_PERIOD_DAILY='false')
            def capture(_settings, _cfg, _name, path, _tmp):
                path.write_bytes(b'direct')
            with patch('boto3.client', return_value=client), patch('cli_backup.scheduled.capture_source', side_effect=capture) as dump:
                for _ in range(2):
                    direct_period_backups(settings, None, 'one', root, datetime.fromisoformat('2026-06-03T03:00:00+00:00'))
                dump.assert_called_once()
            for period in ('weekly', 'monthly'):
                key = period + '/project/mariadb/2026-06-03.one.sql.gz'
                self.assertEqual(client.data[key], b'direct')
                self.assertIn(key + '.json', client.data)
                self.assertFalse((root / period).exists())

    def test_count_pruning_waits_for_last_database_and_s3_period_retry(self):
        from cli_backup.scheduled import main
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = PeriodS3()
            env = dict(S3_ENV, CLI_BACKUP_LOCAL_PERIODS='false', CLI_BACKUP_LOCAL_KEEP='1',
                       CLI_BACKUP_PROJECT_NAME='project', CLI_BACKUP_DB_CONTAINER='db',
                       CLI_BACKUP_LOCAL_ROOT=tmp, CLI_BACKUP_PERIOD_WEEKLY='true')
            daily = LocalStorage(root / 'daily')
            old = []
            for name in ('one', 'two'):
                for day in ('2026-05-30', '2026-05-31'):
                    artifact = root / 'input'
                    artifact.write_bytes((name + day).encode())
                    manifest = make_manifest(artifact, 'project', 'mariadb', f'{day}.{name}.sql.gz', day + 'T03:00:00Z')
                    daily.put(artifact, manifest)
                    S3Storage(client, 'b', 'daily').put(artifact, manifest)
                    old.append(manifest)
            def capture(_settings, _cfg, name, path, _tmp):
                path.write_bytes(name.encode())
            with (patch.dict('os.environ', env, clear=True), patch('boto3.client', return_value=client),
                  patch('cli_backup.scheduled.connection', return_value=(None, ['one', 'two'], '')),
                  patch('cli_backup.scheduled.lower_cpu_priority'), patch('cli_backup.scheduled.datetime') as clock,
                  patch('cli_backup.scheduled.capture_source', side_effect=capture) as dump,
                  patch('sys.stderr', new_callable=io.StringIO) as errors):
                clock.now.return_value.astimezone.return_value = datetime.fromisoformat('2026-06-03T03:00:00+00:00')
                client.reject = 'weekly/project/mariadb/2026-05-30.two.sql.gz'
                self.assertEqual(main(['backup']), 1)
                self.assertRegex(errors.getvalue(), 'two: .*weekly-publish.*s3')
                for manifest in old:
                    self.assertTrue(daily.verify(manifest))
                    self.assertIn(manifest, daily.list('project', 'mariadb'))
                client.reject = None
                for _ in range(2):
                    self.assertEqual(main(['backup']), 0, errors.getvalue())
                self.assertEqual(dump.call_count, 2)
            for manifest in old:
                period = 'weekly' if manifest.artifact.startswith('2026-05-30') else 'monthly'
                key = '/project/mariadb/' + manifest.artifact
                self.assertEqual(client.data[period + key], client.data['daily' + key])
                self.assertIn(period + key + '.json', client.data)
            self.assertCountEqual([m.artifact for m in daily.list('project', 'mariadb')],
                                  ['2026-06-03.one.sql.gz', '2026-06-03.two.sql.gz'])
            for folder in ('weekly', 'monthly', '.state'):
                self.assertFalse((root / folder).exists())

    def test_disabled_local_periods_still_allow_reading_history(self):
        from cli_backup.scheduled import main
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = root / 'input'
            artifact.write_bytes(b'old')
            name = '2026-05-31.one.sql.gz'
            manifest = make_manifest(artifact, 'project', 'mariadb', name, '2026-05-31T03:00:00Z')
            env = dict(S3_ENV, CLI_BACKUP_LOCAL_PERIODS='false', CLI_BACKUP_PROJECT_NAME='project',
                       CLI_BACKUP_DB_CONTAINER='db', CLI_BACKUP_LOCAL_ROOT=tmp, CLI_BACKUP_PERIOD_WEEKLY='true')
            for period in ('weekly', 'monthly'):
                LocalStorage(root / period).put(artifact, manifest)
                with (patch.dict('os.environ', env, clear=True), patch('boto3.client', return_value=PeriodS3()),
                      patch('sys.stdout', new_callable=io.StringIO) as output):
                    self.assertEqual(main(['list', '--period', period]), 0)
                    self.assertIn(name, output.getvalue())
                    self.assertEqual(main(['verify', '--period', period, '--file', name]), 0)

    def test_config_rejects_ambiguity_and_invalid_names(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaisesRegex(ValueError, 'CLI_BACKUP_PROJECT_NAME'):
                self.settings(root, CLI_BACKUP_PROJECT_NAME='')
            for extra in ({'CLI_BACKUP_DB_HOST': 'localhost'}, {'CLI_BACKUP_DB_NAME': 'one,one'},
                          {'CLI_BACKUP_DB_NAME': 'one,'}, {'CLI_BACKUP_PERIOD_WEEKLY': 'yes'},
                          {'CLI_BACKUP_DB_USER': 'user'}, {'CLI_BACKUP_DB_SERVICE_NAME': 'sqlite'}):
                with self.assertRaises(ValueError):
                    self.settings(root, **extra)
            self.assertEqual(databases('one,two'), ['one', 'two'])
            self.assertEqual(self.settings(root).project, 'project')
            settings = self.settings(root, CLI_BACKUP_PROJECT_NAME='', CLI_BACKUP_COMPOSE_PROJECT_NAME='compose')
            self.assertEqual(settings.project, 'compose')

    def test_container_resolution_uses_project_labels_and_root_credentials(self):
        import json
        import subprocess
        from cli_backup.scheduled import connection
        with tempfile.TemporaryDirectory() as root:
            settings = self.settings(root, CLI_BACKUP_COMPOSE_PROJECT_NAME='isolated', CLI_BACKUP_DB_NAME='')
            ps = subprocess.CompletedProcess([], 0, stdout='container-id\n')
            inspect = subprocess.CompletedProcess([], 0, stdout=json.dumps([{'Id': 'container-id',
                'State': {'Running': True}, 'Config': {'Image': 'db:1', 'Env':
                ['MARIADB_DATABASE=testdb', 'MARIADB_ROOT_PASSWORD=secret']}}]))
            with patch('cli_backup.scheduled.subprocess.run', side_effect=[ps, inspect]) as run:
                cfg, names, image = connection(settings)
            self.assertEqual((names, cfg.user, cfg.password, cfg.service, image),
                             (['testdb'], 'root', 'secret', 'container-id', 'db:1'))
            self.assertIn('label=com.docker.compose.project=isolated', run.call_args_list[0].args[0])
            self.assertNotIn('secret', repr(run.call_args_list))
            with patch('cli_backup.scheduled.subprocess.run', return_value=subprocess.CompletedProcess([], 0, stdout='one\ntwo\n')):
                with self.assertRaises(ValueError):
                    connection(settings)

    def test_project_file_and_cli_override_global_settings(self):
        import contextlib
        import io
        import os
        from cli_backup.scheduled import main
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'project.env'
            path.write_text('CLI_BACKUP_PROJECT_NAME=from_file\nCLI_BACKUP_DB_CONTAINER=mariadb\nCLI_BACKUP_LOCAL_ROOT=/tmp/backups\n')
            output = io.StringIO()
            with patch.dict(os.environ, {'CLI_BACKUP_PROJECT_NAME': 'from_global'}, clear=True), contextlib.redirect_stdout(output):
                self.assertEqual(main(['config-check', '--project-env', str(path), '--project-name', 'from_argument']), 0)
            self.assertIn('from_argument', output.getvalue())
            self.assertNotIn('from_global', output.getvalue())

    def test_exec_uses_container_without_secret_in_arguments(self):
        cmd = command(MySQLConfig('exec', 'one', 'root', 'secret', service='abc123'))
        self.assertEqual(cmd[:5], ['docker', 'exec', '-i', '-e', 'MYSQL_PWD'])
        self.assertNotIn('secret', cmd)
        self.assertNotIn('--host', cmd)

    def test_copy_month_first_and_prior_week_falls_back_to_saturday(self):
        # Sunday 2026-05-31 is both month-end and end of week.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = self.settings(root)
            daily = LocalStorage(root / 'daily')
            for day in ('2026-05-30', '2026-05-31'):
                artifact = root / day
                artifact.write_bytes(day.encode())
                manifest = make_manifest(artifact, 'project', 'mariadb', day + '.one.sql.gz', day + 'T03:00:00+00:00')
                daily.put(artifact, manifest)
            period_copies(settings, 'one', date(2026, 6, 3), root)
            monthly = LocalStorage(root / 'monthly').list('project', 'mariadb')
            weekly = LocalStorage(root / 'weekly').list('project', 'mariadb')
            self.assertEqual(monthly[0].artifact, '2026-05-31.one.sql.gz')
            self.assertEqual(weekly[0].artifact, '2026-05-30.one.sql.gz')
            self.assertEqual(len(daily.list('project', 'mariadb')), 2)
            period_copies(settings, 'one', date(2026, 6, 4), root)
            self.assertEqual(len(LocalStorage(root / 'monthly').list('project', 'mariadb')), 1)
            self.assertEqual(len(LocalStorage(root / 'weekly').list('project', 'mariadb')), 1)

    def test_daily_only_reads_exact_manifest_and_rejects_bad_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = self.settings(root, CLI_BACKUP_PERIOD_MONTHLY='false', CLI_BACKUP_PERIOD_WEEKLY='false')
            now = datetime.fromisoformat('2026-06-03T03:00:00+00:00')
            source = root / 'source'
            source.write_bytes(b'good')
            manifest = make_manifest(source, 'project', 'mariadb', '2026-06-03.one.sql.gz', now.isoformat())
            store = LocalStorage(root / 'daily')
            store.put(source, manifest)
            with patch.object(LocalStorage, 'list', side_effect=AssertionError('history scan')), \
                    patch('cli_backup.scheduled.capture_source') as capture:
                backup_database(settings, None, 'one', root, now)
                (store.directory(manifest) / manifest.artifact).write_bytes(b'evil')
                (root / 'retry').mkdir()
                with self.assertRaisesRegex(ValueError, 'checksum'):
                    backup_database(settings, None, 'one', root / 'retry', now)
                capture.assert_not_called()

    def test_daily_repairs_only_matching_partial_and_rejects_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = self.settings(root, CLI_BACKUP_PERIOD_MONTHLY='false', CLI_BACKUP_PERIOD_WEEKLY='false')
            now = datetime.fromisoformat('2026-06-03T03:00:00+00:00')
            source = root / 'source'
            source.write_bytes(b'good')
            manifest = make_manifest(source, 'project', 'mariadb', '2026-06-03.one.sql.gz', now.isoformat())
            original = LocalStorage(root / 'original')
            original.put(source, manifest)
            with patch('cli_backup.scheduled.capture_source') as capture:
                for case in ('match', 'mismatch', 'conflict'):
                    work = root / case
                    other = LocalStorage(work / 'other')
                    folder = other.directory(manifest)
                    folder.mkdir(parents=True)
                    artifact = folder / manifest.artifact
                    metadata = folder / (manifest.artifact + '.json')
                    content = b'good' if case == 'match' else b'evil'
                    artifact.write_bytes(content)
                    if case == 'conflict':
                        different = make_manifest(artifact, 'project', 'mariadb', manifest.artifact, now.isoformat())
                        metadata.write_bytes(different.encode())
                    with patch('cli_backup.scheduled.stores', return_value=[('local', original), ('s3', other)]):
                        if case == 'match':
                            backup_database(settings, None, 'one', work, now)
                            self.assertEqual(metadata.read_bytes(), manifest.encode())
                        else:
                            with self.assertRaisesRegex(ValueError, 'disagree' if case == 'conflict' else 'daily-publish'):
                                backup_database(settings, None, 'one', work, now)
                            if case == 'conflict':
                                self.assertEqual(metadata.read_bytes(), different.encode())
                            else:
                                self.assertFalse(metadata.exists())
                    self.assertEqual(artifact.read_bytes(), content)
                capture.assert_not_called()

    def test_safe_failure_summary_follows_last_database(self):
        import io
        from cli_backup.scheduled import main
        from botocore.exceptions import ClientError
        from unittest.mock import Mock
        from cli_backup.storage import S3Storage
        client = Mock()
        client.get_paginator.return_value.paginate.side_effect = [
            ClientError({'Error': {'Code': 'AccessDenied', 'Message': 'PRIVATE'}}, 'ListObjectsV2'), []]
        def capture(settings, cfg, name, path, tmp):
            path.write_bytes(b'dump')
        with tempfile.TemporaryDirectory() as tmp, patch.dict('os.environ', {
                'CLI_BACKUP_PROJECT_NAME': 'project', 'CLI_BACKUP_DB_CONTAINER': 'db',
                'CLI_BACKUP_LOCAL_ROOT': tmp, 'CLI_BACKUP_PERIOD_MONTHLY': 'false'}, clear=True), \
                patch('cli_backup.scheduled.lower_cpu_priority'), \
                patch('cli_backup.scheduled.connection', return_value=(None, ['one', 'two'], '')), \
                patch('cli_backup.scheduled.stores', return_value=[('s3', S3Storage(client, 'bucket'))]), \
                patch('cli_backup.scheduled.capture_source', side_effect=capture), \
                patch('cli_backup.scheduled.put_with_recovery'), patch('sys.stderr', new_callable=io.StringIO) as log, \
                patch('sys.stdout', log):
            self.assertEqual(main(['backup']), 1)
            output = log.getvalue()
            self.assertNotIn('PRIVATE', output)
            self.assertIn('two.sql.gz', output)
            self.assertRegex(output.split('two.sql.gz')[-1], 'one.*daily.*s3.*AccessDenied')

    def test_daily_idempotent_and_gzip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = self.settings(root, CLI_BACKUP_PERIOD_MONTHLY='false', CLI_BACKUP_PERIOD_WEEKLY='false')
            cfg = MySQLConfig('tcp', 'one', 'u', 'p')
            now = datetime.fromisoformat('2026-06-03T03:00:00+00:00')
            def fake_capture(_cfg, path):
                with gzip.open(path, 'wb') as f:
                    f.write(b'CREATE TABLE demo (id int);')
            with patch('cli_backup.scheduled.capture_gzip', side_effect=fake_capture) as capture, patch('cli_backup.scheduled.count_mysql_objects', return_value='1 0 0 0 0'):
                backup_database(settings, cfg, 'one', root, now)
                backup_database(settings, cfg, 'one', root, now)
                self.assertEqual(capture.call_count, 1)
            path = root / 'daily/project/mariadb/2026-06-03.one.sql.gz'
            with gzip.open(path, 'rb') as f:
                self.assertIn(b'CREATE TABLE', f.read())

    def test_without_daily_creates_due_periods_once_without_daily(self):
        from cli_backup.scheduled import direct_period_backups
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = self.settings(root, CLI_BACKUP_PERIOD_DAILY='false')
            cfg = MySQLConfig('tcp', 'one', 'u', 'p')
            def fake_capture(_cfg, path):
                with gzip.open(path, 'wb') as f:
                    f.write(b'dump')
            with patch('cli_backup.scheduled.capture_gzip', side_effect=fake_capture) as capture, patch('cli_backup.scheduled.count_mysql_objects', return_value='1 0 0 0 0'):
                direct_period_backups(settings, cfg, 'one', root, datetime.fromisoformat('2026-06-01T03:00:00+00:00'))
                self.assertEqual(capture.call_count, 0)
                direct_period_backups(settings, cfg, 'one', root, datetime.fromisoformat('2026-06-03T03:00:00+00:00'))
                self.assertEqual(capture.call_count, 1)
                direct_period_backups(settings, cfg, 'one', root, datetime.fromisoformat('2026-06-04T03:00:00+00:00'))
                self.assertEqual(capture.call_count, 1)
            self.assertFalse((root / 'daily').exists())
            for period in ('monthly', 'weekly'):
                items = LocalStorage(root / period).list('project', 'mariadb')
                self.assertEqual([m.artifact for m in items], ['2026-06-03.one.sql.gz'])

    def test_local_retention_preserves_current_period_markers(self):
        from cli_backup.scheduled import prune_local_periods
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = self.settings(root)
            for period, day in [('daily', '2026-06-24'), ('weekly', '2026-06-28'), ('monthly', '2026-06-01')]:
                artifact = root / period
                artifact.write_bytes(b'dump')
                manifest = make_manifest(artifact, 'project', 'mariadb', day + '.one.sql.gz', day + 'T03:00:00+00:00')
                LocalStorage(root / (period + '-store')).put(artifact, manifest)
                (root / period).unlink()
                (root / (period + '-store')).rename(root / period)
            from dataclasses import replace
            settings = replace(settings, local_days='3')
            prune_local_periods(settings, datetime.fromisoformat('2026-07-04T03:00:00+00:00'))
            for period in ('daily', 'weekly', 'monthly'):
                self.assertEqual(len(LocalStorage(root / period).list('project', 'mariadb')), 1)

    def test_s3_period_copies_are_verified_and_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = self.settings(root)
            client = PeriodS3()
            self.seed_s3(root, client)
            def fake_stores(_settings, period): return [('s3', S3Storage(client, 'b', period))]
            with patch('cli_backup.scheduled.stores', side_effect=fake_stores):
                period_copies(settings, 'one', date(2026, 6, 3), root)
                period_copies(settings, 'one', date(2026, 6, 4), root)
            self.assertIn('monthly/project/mariadb/2026-05-31.one.sql.gz', client.data)
            self.assertIn('weekly/project/mariadb/2026-05-30.one.sql.gz', client.data)
            self.assertIn('daily/project/mariadb/2026-05-31.one.sql.gz', client.data)

    def test_no_previous_month_is_reported_without_deleting_daily(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.settings(tmp, CLI_BACKUP_PERIOD_WEEKLY='false')
            with self.assertRaises(ValueError):
                period_copies(settings, 'one', date(2026, 6, 3), Path(tmp))


if __name__ == '__main__':
    unittest.main()

class RecoveryAndDestinationsTests(unittest.TestCase):
    def test_list_and_verify_do_not_contact_stopped_source(self):
        import contextlib
        import io
        import os
        from cli_backup.scheduled import main
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = root / 'input'
            artifact.write_bytes(b'backup bytes')
            name = '2026-06-03.one.sql.gz'
            manifest = make_manifest(artifact, 'project', 'mariadb', name, '2026-06-03T03:00:00+00:00')
            LocalStorage(root / 'daily').put(artifact, manifest)
            env = {'CLI_BACKUP_PROJECT_NAME': 'project', 'CLI_BACKUP_DB_CONTAINER': 'db',
                   'CLI_BACKUP_LOCAL_ROOT': str(root)}
            with patch.dict(os.environ, env, clear=True), patch('cli_backup.scheduled.connection', side_effect=AssertionError('source accessed')), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(['list']), 0)
                self.assertEqual(main(['verify', '--file', name]), 0)

    def test_restore_test_uses_explicit_image_and_podman_without_source(self):
        import contextlib
        import io
        import os
        from cli_backup.scheduled import main
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = root / 'input.gz'
            with gzip.open(artifact, 'wb') as stream:
                stream.write(b'SELECT 1;')
            name = '2026-06-03.one.sql.gz'
            manifest = make_manifest(artifact, 'project', 'mariadb', name, '2026-06-03T03:00:00+00:00', '1 0 0 0 0')
            LocalStorage(root / 'daily').put(artifact, manifest)
            env = {'CLI_BACKUP_PROJECT_NAME': 'project', 'CLI_BACKUP_DB_CONTAINER': 'db',
                   'CLI_BACKUP_LOCAL_ROOT': str(root), 'CLI_BACKUP_TEST_MYSQL_IMAGE': 'mariadb:test',
                   'CLI_BACKUP_CONTAINER_RUNTIME': 'podman'}
            with patch.dict(os.environ, env, clear=True), patch('cli_backup.scheduled.container_info', side_effect=AssertionError('source accessed')), patch('cli_backup.scheduled.rehearse_mysql', return_value='1 0 0 0 0') as rehearsal, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(['restore-test', '--file', name]), 0)
                self.assertEqual(rehearsal.call_args.kwargs['runtime'], 'podman')

    def test_s3_prefix_covers_period_and_state(self):
        from cli_backup.scheduled import stores, period_start
        from cli_backup.storage import make_manifest
        from types import SimpleNamespace
        from botocore.exceptions import ClientError
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings.from_env({'CLI_BACKUP_PROJECT_NAME': 'project', 'CLI_BACKUP_DB_CONTAINER': 'db',
                'CLI_BACKUP_S3_BUCKET': 'bucket', 'CLI_BACKUP_S3_ENDPOINT': 'https://example.com',
                'CLI_BACKUP_S3_REGION': 'us-east-1', 'CLI_BACKUP_S3_KEY': 'key', 'CLI_BACKUP_S3_SECRET': 'secret',
                'CLI_BACKUP_S3_PREFIX': 'tenant/backups'})
            with patch('boto3.client') as factory:
                client = factory.return_value
                client.get_object.side_effect = ClientError({'Error': {'Code': 'NoSuchKey'}}, 'GetObject')
                for period in ('daily', 'weekly', 'monthly'):
                    store = dict(stores(settings, period))['s3']
                    self.assertEqual(store.prefix, 'tenant/backups/' + period)
                store = dict(stores(settings, 'daily'))['s3']
                period_start(store, 'project', 'mariadb', 'one', [SimpleNamespace(timestamp='2026-06-03T00:00:00Z')])
                self.assertEqual(client.put_object.call_args.kwargs['Key'], 'tenant/backups/.state/project/mariadb/.cli-backup-start-one')

    def test_weekly_attempts_other_destinations_on_failure(self):
        import contextlib
        import io
        from cli_backup.scheduled import direct_period_backups
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = Settings.from_env({'CLI_BACKUP_PROJECT_NAME': 'project', 'CLI_BACKUP_DB_CONTAINER': 'db',
                'CLI_BACKUP_LOCAL_ROOT': tmp, 'CLI_BACKUP_PERIOD_DAILY': 'false',
                'CLI_BACKUP_PERIOD_WEEKLY': 'true', 'CLI_BACKUP_PERIOD_MONTHLY': 'false'})
            attempted = []
            def put(store, artifact, manifest):
                attempted.append(store)
                if store == 'local':
                    raise OSError('failure')
            def capture(_settings, _cfg, _name, path, _tmp):
                path.write_bytes(b'dump')
                return None
            with patch('cli_backup.scheduled.stores', return_value=[('local', 'local'), ('s3', 's3')]), patch('cli_backup.scheduled.list_store', return_value=[]), patch('cli_backup.scheduled.capture_source', side_effect=capture), patch('cli_backup.scheduled.put_with_recovery', side_effect=put), contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(ValueError, 'incomplete'):
                    direct_period_backups(settings, None, 'one', root, datetime.fromisoformat('2026-06-03T03:00:00+00:00'))
            self.assertEqual(attempted, ['local', 's3'])

    def test_daily_and_weekly_continue_when_other_storage_listing_fails(self):
        import contextlib
        import io
        from cli_backup.scheduled import direct_period_backups
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for direct in (False, True):
                settings = Settings.from_env({'CLI_BACKUP_PROJECT_NAME': 'project', 'CLI_BACKUP_DB_CONTAINER': 'db',
                    'CLI_BACKUP_LOCAL_ROOT': tmp, 'CLI_BACKUP_PERIOD_DAILY': str(not direct).lower(),
                    'CLI_BACKUP_PERIOD_WEEKLY': str(direct).lower(), 'CLI_BACKUP_PERIOD_MONTHLY': 'false'})
                writes = []
                def listing(store, *_):
                    if store == 's3':
                        raise OSError('unavailable')
                    return []
                def capture(_settings, _cfg, _name, path, _tmp):
                    path.write_bytes(b'dump')
                    return None
                with patch('cli_backup.scheduled.stores', return_value=[('s3', 's3'), ('local', 'local')]), patch('cli_backup.scheduled.list_store', side_effect=listing), patch('cli_backup.scheduled.lookup_daily', side_effect=lambda store, *args: listing(store, *args) or None), patch('cli_backup.scheduled.capture_source', side_effect=capture), patch('cli_backup.scheduled.put_with_recovery', side_effect=lambda store, *_: writes.append(store)), contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaisesRegex(ValueError, 'incomplete'):
                        (direct_period_backups if direct else backup_database)(settings, None, 'one', root, datetime.fromisoformat('2026-06-03T03:00:00+00:00'))
                self.assertEqual(writes, ['local'])

    def test_restore_test_without_file_requires_database_when_source_unknown_and_multiple_exist(self):
        import contextlib
        import io
        import os
        from cli_backup.scheduled import main
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('one', 'two'):
                artifact = root / (name + '.gz')
                with gzip.open(artifact, 'wb') as stream:
                    stream.write(b'SELECT 1;')
                filename = '2026-06-03.' + name + '.sql.gz'
                manifest = make_manifest(artifact, 'project', 'mariadb', filename, '2026-06-03T03:00:00+00:00', '1 0 0 0 0')
                LocalStorage(root / 'daily').put(artifact, manifest)
            env = {'CLI_BACKUP_PROJECT_NAME': 'project', 'CLI_BACKUP_DB_CONTAINER': 'db',
                   'CLI_BACKUP_LOCAL_ROOT': str(root), 'CLI_BACKUP_TEST_MYSQL_IMAGE': 'mariadb:test'}
            with patch.dict(os.environ, env, clear=True), patch('cli_backup.scheduled.rehearse_mysql') as rehearsal, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(main(['restore-test']), 2)
                self.assertIn('--database is required', errors.getvalue())
                rehearsal.assert_not_called()