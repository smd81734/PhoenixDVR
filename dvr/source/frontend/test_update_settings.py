"""No-network/no-device coverage for release discovery and the on-device update UI."""
import hashlib
import gzip
import importlib.util
import io
import json
from pathlib import Path
import tarfile
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_frontend
import update_settings as us

CURRENT, TARGET = '2026.12.12-build38', '2026.12.13-build39'
URL = 'https://github.com/smd81734/PhoenixDVR/releases/download/39/phoenix-update-2026-12-13-build39.tar.gz'


def release(target=39, **changes):
    name = f'phoenix-update-2026-12-13-build{target}.tar.gz'
    row = {'tag_name': str(target), 'published_at': '2026-12-13T00:00:00Z', 'draft': False, 'prerelease': False,
           'assets': [{'name': name, 'size': 4, 'state': 'uploaded',
                       'browser_download_url': 'https://github.com/' + us.REPOSITORY + '/releases/download/' + str(target) + '/' + name}]}
    row.update(changes)
    return row


class Response(io.BytesIO):
    def __init__(self, data, url=us.RELEASES, headers=None):
        super().__init__(data)
        self.url, self.headers = url, headers or {}

    def geturl(self):
        return self.url


class GitHubTests(unittest.TestCase):
    def check(self, rows, installed=CURRENT):
        client = us.GitHub(Mock())
        client.open = Mock(return_value=Response(json.dumps(rows).encode()))
        return client.latest(installed)

    def test_numeric_versions_and_real_dates(self):
        self.assertGreater(us.version('2026.12.12-build100'), us.version('2026.12.12-build99'))
        for bad in ('unknown', '2026.02.30-build39', '2026.12.12-build39-draft'):
            with self.assertRaises(ValueError):
                us.version(bad)

    def test_newest_published_stable_asset_is_selected(self):
        rows = [release(39), release(40), release(42, prerelease=True), release(43, draft=True), release(44, published_at=None)]
        self.assertEqual(self.check(rows)['version'], '2026.12.13-build40')

    def test_same_and_older_versions_are_not_updates(self):
        self.assertIsNone(self.check([release()], TARGET))
        self.assertIsNone(self.check([release()], '2026.12.14-build40'))

    def test_installer_and_source_zips_are_ignored(self):
        row = release()
        row['assets'][0]['name'] = 'phoenix-dvr-2026-12-13-build39.zip'
        self.assertIsNone(self.check([row]))

    def test_missing_asset_is_not_an_installable_update(self):
        self.assertIsNone(self.check([release(assets=[])]))

    def test_oversized_unfinished_and_foreign_assets_are_ignored(self):
        for change in ({'size': us.MAX_DOWNLOAD + 1}, {'size': -1}, {'size': True},
                       {'state': 'new'}, {'browser_download_url': 'https://evil.example/package'},
                       {'digest': 'sha256:bad'}):
            row = release()
            row['assets'][0].update(change)
            self.assertIsNone(self.check([row]))

    def test_duplicate_newest_packages_fail_closed(self):
        row = release()
        row['assets'] *= 2
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            self.check([row])

    def test_redirects_require_github_https(self):
        for bad in ('http://github.com/file', 'https://evil.example/file', 'https://github.com.evil.example/file',
                    'https://user:pass@github.com/file', 'https://github.com:444/file', 'file:///tmp/file'):
            with self.assertRaises(ValueError):
                us.https_url(bad)
            with self.assertRaises(ValueError):
                us.SecureRedirect().redirect_request(None, None, 302, '', {}, bad)
        self.assertEqual(us.https_url('https://release-assets.githubusercontent.com/a?sig=abc'),
                         'https://release-assets.githubusercontent.com/a?sig=abc')

    def test_json_size_and_shape_limits(self):
        for raw in (b'x' * (2 * 1024 * 1024 + 1), b'{}'):
            client = us.GitHub(Mock())
            client.open = Mock(return_value=Response(raw))
            with self.assertRaises(ValueError):
                client.latest(CURRENT)

    def test_open_revalidates_final_address(self):
        response = Response(b'data', 'https://evil.example/file')
        client = us.GitHub(SimpleNamespace(open=lambda *a, **kw: response))
        with self.assertRaises(ValueError):
            client.open(URL)
        self.assertTrue(response.closed)

    def test_release_check_has_a_shorter_network_timeout_than_download(self):
        opener = Mock()
        opener.open.return_value = Response(b'[]')
        client = us.GitHub(opener)
        self.assertIsNone(client.latest(CURRENT))
        self.assertEqual(opener.open.call_args.kwargs['timeout'], us.CHECK_TIMEOUT)
        opener.open.return_value = Response(b'data', URL)
        client.open(URL).close()
        self.assertEqual(opener.open.call_args.kwargs['timeout'], 20)

    def test_download_is_streamed_and_digest_checked(self):
        with tempfile.TemporaryDirectory() as temporary:
            client = us.GitHub(Mock())
            client.open = Mock(return_value=Response(b'data', URL, {'Content-Length': '4'}))
            selected = {'url': URL, 'size': 4, 'digest': 'sha256:' + hashlib.sha256(b'data').hexdigest()}
            progress = []
            path = Path(temporary)/'download'
            self.assertEqual(client.download(selected, path, lambda *args: progress.append(args)), hashlib.sha256(b'data').hexdigest())
            self.assertEqual(path.read_bytes(), b'data')
            self.assertEqual(progress, [(4, 4)])

    def test_truncation_size_overrun_and_hash_mismatch_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            for n, (raw, size, headers, digest) in enumerate([
                    (b'dat', 4, {}, None), (b'data!', 4, {}, None),
                    (b'data', 4, {'Content-Length': '9'}, None), (b'data', 4, {}, 'sha256:'+'0'*64)]):
                client = us.GitHub(Mock())
                client.open = Mock(return_value=Response(raw, URL, headers))
                with self.assertRaises(ValueError):
                    client.download({'url': URL, 'size': size, 'digest': digest}, Path(temporary)/str(n), lambda *a: None)


class DeviceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.parent = self.root/'sessions'
        self.parent.mkdir()
        self.calls = []
        self.updater = SimpleNamespace(environment=Mock(), txn_path=lambda session: self.parent/session,
                package=Mock(return_value=({'version': TARGET}, {})))
        self.device = us.DeviceUpdate()
        self.device.worker = Mock(return_value=self.updater)
        def command(operation, session, digest=None):
            self.calls.append(operation)
            if operation == 'init':
                (self.parent/session).mkdir()
            return {}
        self.device.run = command
        def download(selected, path, progress):
            raw = gzip.compress(b'data')
            path.write_bytes(raw)
            return hashlib.sha256(raw).hexdigest()
        self.github = SimpleNamespace(download=download)
        self.selected = {'url': URL, 'size': 4, 'version': TARGET}
        p = patch.object(us, 'installed_version', return_value=CURRENT)
        p.start(); self.addCleanup(p.stop)
        p = patch.object(us.shutil, 'disk_usage', return_value=SimpleNamespace(free=8*1024**3))
        p.start(); self.addCleanup(p.stop)

    def test_verified_download_uses_existing_transaction_commands(self):
        remembered = []
        session = self.device.prepare(self.selected, self.github, Mock(), lambda *a: remembered.append(a))
        self.assertEqual(self.calls, ['init', 'uploaded', 'stage'])
        self.assertEqual(remembered, [(session, TARGET)])
        self.updater.package.assert_called_once()
        self.assertEqual(self.updater.package.call_args.kwargs, {})  # no unsigned override/custom key
        self.assertTrue((self.parent/session/'package.part').is_file())
        self.assertFalse(any(p.name.startswith('online-download-') for p in self.parent.iterdir()))

    def test_signature_failure_never_initializes_or_stages(self):
        self.updater.package.side_effect = ValueError('Update signature rejected')
        with self.assertRaisesRegex(ValueError, 'signature rejected'):
            self.device.prepare(self.selected, self.github, Mock(), Mock())
        self.assertEqual(self.calls, [])
        self.assertEqual(list(self.parent.iterdir()), [])

    def test_excessive_expansion_is_rejected_before_tar_verification(self):
        self.github.download = lambda release, path, progress: (path.write_bytes(gzip.compress(b'x'*1025)) or '')
        with patch.object(us, 'MAX_EXPANDED', 1024):
            with self.assertRaisesRegex(ValueError, 'Expanded update'):
                self.device.prepare(self.selected, self.github, Mock(), Mock())
        self.updater.package.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_signed_version_must_match_release_and_be_newer(self):
        for signed in ('2026.12.14-build40', CURRENT):
            self.updater.package.return_value = ({'version': signed}, {})
            selected = dict(self.selected, version=signed) if signed == CURRENT else self.selected
            with self.assertRaises(ValueError):
                self.device.prepare(selected, self.github, Mock(), Mock())
            self.assertEqual(self.calls, [])

    def test_environment_and_space_fail_before_download(self):
        self.updater.environment.side_effect = ValueError('wrong disk')
        self.github.download = Mock()
        with self.assertRaisesRegex(ValueError, 'wrong disk'):
            self.device.prepare(self.selected, self.github, Mock(), Mock())
        self.github.download.assert_not_called()
        self.updater.environment.side_effect = None
        with patch.object(us.shutil, 'disk_usage', return_value=SimpleNamespace(free=1)):
            with self.assertRaisesRegex(ValueError, 'free space'):
                self.device.prepare(self.selected, self.github, Mock(), Mock())
        self.github.download.assert_not_called()

    def test_actual_verifier_rejects_unsigned_and_invalid_signature(self):
        source = Path(__file__).resolve().parents[1]/'provision/update.py'
        spec = importlib.util.spec_from_file_location('real_update_for_online_test', source)
        worker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(worker)
        for signature in (None, bytes(384)):
            package = self.root/'invalid.tar.gz'
            with tarfile.open(package, 'w:gz') as archive:
                for name, data in {'manifest.json': b'{}', **({'signature.bin': signature} if signature is not None else {})}.items():
                    member = tarfile.TarInfo(name)
                    member.size = len(data)
                    archive.addfile(member, io.BytesIO(data))
            self.github.download = lambda selected, path, progress: (path.write_bytes(package.read_bytes()) or '')
            self.updater.package = worker.package
            with self.assertRaisesRegex(ValueError, 'Unsigned|signature rejected'):
                self.device.prepare(self.selected, self.github, Mock(), Mock())
            self.assertEqual(self.calls, [])

    def test_commands_use_isolated_ram_worker_without_shell(self):
        device = us.DeviceUpdate()
        device.directory = self.root/'ram'
        device.worker = Mock()
        success = SimpleNamespace(returncode=0, stdout='{"phase":"ready"}\n')
        with patch.object(us.subprocess, 'run', return_value=success) as command:
            self.assertEqual(device.run('launch', 'a'*32)['phase'], 'ready')
        args = command.call_args.args[0]
        self.assertEqual(args[:3], [us.sys.executable, '-I', str(device.directory/'update.py')])
        self.assertNotIn('--allow-unsigned', args)
        self.assertNotIn('shell', command.call_args.kwargs)
        with self.assertRaises(ValueError):
            device.run('launch', '../bad')

    def test_worker_and_publisher_key_are_copied_together_to_ram(self):
        ram = self.root/'ram-copy'
        ram.mkdir()
        source = Path(__file__).resolve().parents[1]/'provision/update.py'
        device = us.DeviceUpdate(source)
        with patch.object(us.tempfile, 'mkdtemp', return_value=str(ram)) as mkdir:
            worker = device.worker()
        self.assertEqual(mkdir.call_args.kwargs['dir'], '/run')
        self.assertEqual(worker.KEY, ram/'update-public-key.json')
        self.assertEqual((ram/'update-public-key.json').read_bytes(), source.with_name('update-public-key.json').read_bytes())
        self.assertEqual((ram/'update.py').read_bytes(), source.read_bytes())


class MenuTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name)/'online-update.json'
        self.device, self.github = Mock(), Mock()
        self.settings = us.UpdateSettings(self.path, self.github, self.device)
        self.menu = test_frontend.Menu(test_frontend.FakeAPI())
        self.menu.update_settings = self.settings
        self.settings.start = lambda action: action()  # deterministic UI tests

    def test_settings_entry_checks_without_installing(self):
        self.github.latest.return_value = {'version': TARGET}
        with patch.object(us, 'installed_version', return_value=CURRENT):
            self.menu.enter('settings')
            self.menu.selection = next(i for i, item in enumerate(self.menu.items) if item[1] == 'updates')
            self.menu.command('OK')
        self.assertEqual(self.menu.page, 'updates')
        self.assertEqual(self.menu.items[0][1], 'download')
        self.device.run.assert_not_called()

    def test_install_has_separate_default_back_confirmation(self):
        self.settings.session, self.settings.target = 'a'*32, TARGET
        self.settings.set('ready', 'verified')
        self.menu.enter('updates')
        self.menu.command('OK')
        self.assertEqual(self.menu.page, 'updates-confirm')
        self.assertEqual(self.menu.items[0][1], 'back')
        self.device.run.assert_not_called()
        self.menu.command('DOWN')
        self.menu.command('OK')
        self.device.run.assert_called_once_with('launch', 'a'*32)
        self.assertEqual(self.settings.phase, 'apply-queued')

    def test_recording_guard_leaves_staged_update_ready_to_retry(self):
        self.settings.session = 'a'*32
        self.device.run.side_effect = ValueError('Update deferred: recording active or scheduled within five minutes')
        self.settings.install()
        self.assertEqual(self.settings.phase, 'ready')
        self.assertIn('recording active', self.settings.message)

    def test_reentering_updates_preserves_the_ready_transaction(self):
        self.settings.session, self.settings.target = 'a'*32, TARGET
        self.settings.set('ready', 'verified')
        self.menu.enter('settings')
        self.menu.selection = next(i for i, item in enumerate(self.menu.items) if item[1] == 'updates')
        self.menu.command('OK')
        self.assertEqual(self.menu.items[0][1], 'confirm')
        self.github.latest.assert_not_called()

    def test_check_again_keeps_an_already_prepared_release(self):
        self.settings.session, self.settings.target = 'a'*32, TARGET
        self.settings.set('ready', 'verified')
        self.github.latest.return_value = {'version': TARGET}
        with patch.object(us, 'installed_version', return_value=CURRENT):
            self.settings.check()
        self.assertEqual(self.settings.phase, 'ready')

    def test_progress_polling_does_not_auto_install(self):
        self.settings.remember('a'*32, TARGET)
        self.device.run.return_value = {'phase': 'ready'}
        self.settings.poll()
        self.assertEqual(self.settings.phase, 'ready')
        self.assertFalse(self.settings.tracking)
        self.device.run.assert_called_once_with('status', 'a'*32)

    def test_restart_recovers_session_and_confirms_health(self):
        self.settings.remember('a'*32, TARGET)
        restored = us.UpdateSettings(self.path, self.github, self.device)
        self.assertTrue(restored.tracking)
        self.device.run.return_value = {'phase': 'awaiting-reboot', 'health': 'Waiting for Phoenix UI and Tvheadend'}
        restored.poll()
        self.assertTrue(restored.tracking)
        self.assertIn('Waiting', restored.message)
        self.device.run.return_value = {'phase': 'confirmed'}
        restored.poll()
        self.assertFalse(restored.tracking)
        self.assertTrue(restored.rollback_available)

    def test_interrupted_staging_and_worker_failure_are_reported(self):
        self.settings.session = 'a'*32
        for state in ({'phase': 'staging', 'boot_id': 'old-boot', 'updated': time.time()},
                      {'phase': 'staging', 'failure': 'Insufficient disk space'}):
            self.device.run.return_value = state
            with patch.object(us.Path, 'read_text', return_value='new-boot'):
                self.settings.poll()
            self.assertEqual(self.settings.phase, 'error')
            self.assertFalse(self.settings.tracking)

    def test_same_boot_staging_keeps_polling(self):
        self.settings.session = 'a'*32
        self.device.run.return_value = {'phase': 'staging', 'boot_id': 'boot', 'updated': time.time()}
        with patch.object(us.Path, 'read_text', return_value='boot'):
            self.settings.poll()
        self.assertTrue(self.settings.tracking)

    def test_busy_jobs_ignore_duplicate_presses_and_do_not_block_menu(self):
        settings = us.UpdateSettings(self.path, self.github, self.device)
        started, finish = threading.Event(), threading.Event()
        self.addCleanup(finish.set)
        calls = []
        def slow():
            calls.append(1)
            started.set()
            finish.wait(5)
        settings.start(slow)
        self.assertTrue(started.wait(1))
        settings.start(slow)
        self.menu.page = 'updates'
        settings.refresh(self.menu)
        self.assertEqual(self.menu.items, [('Back', 'back')])
        self.assertEqual(calls, [1])
        finish.set()

    def test_slow_check_reports_elapsed_time_and_allows_back_without_duplicate_jobs(self):
        settings = us.UpdateSettings(self.path, self.github, self.device)
        entered, finish = threading.Event(), threading.Event()
        self.addCleanup(finish.set)
        def slow(installed):
            entered.set()
            finish.wait(5)
            return None
        self.github.latest.side_effect = slow
        self.menu.update_settings = settings
        self.menu.enter('updates')
        with patch.object(us, 'installed_version', return_value=CURRENT):
            settings.start(settings.check)
            self.assertTrue(entered.wait(1))
            settings.start(settings.check)
            with patch.object(us.time, 'monotonic', return_value=settings.started_at + 9.5):
                settings.refresh(self.menu)
            self.assertTrue(settings.is_active())
            self.assertIn('longer to respond', self.menu.message)
            self.assertIn('9s', self.menu.message)
            self.assertEqual(self.menu.items, [('Back', 'back')])
            self.github.latest.assert_called_once_with(CURRENT)
            finish.set()
            limit = time.monotonic() + 2
            while settings.is_active() and time.monotonic() < limit:
                time.sleep(.01)
        self.assertFalse(settings.is_active())
        settings.refresh(self.menu)
        self.assertIn('No newer', self.menu.message)
        self.assertEqual(self.menu.items, [('Check again', 'check'), ('Back', 'back')])

    def test_check_timeout_shows_actionable_error_and_can_retry(self):
        settings = us.UpdateSettings(self.path, self.github, self.device)
        self.github.latest.side_effect = us.urllib.error.URLError(TimeoutError())
        with patch.object(us, 'installed_version', return_value=CURRENT):
            settings.start(settings.check)
            limit = time.monotonic() + 2
            while settings.is_active() and time.monotonic() < limit:
                time.sleep(.01)
        settings.refresh(self.menu)
        self.assertEqual(settings.phase, 'error')
        self.assertIn('did not respond in time', self.menu.message)
        self.assertIn(('Check again', 'check'), self.menu.items)
        self.assertFalse(settings.is_active())

    def test_check_is_visible_before_background_thread_is_scheduled(self):
        settings = us.UpdateSettings(self.path, self.github, self.device)
        self.menu.page = 'updates'
        with patch.object(us.threading, 'Thread'):
            settings.start(settings.check)
        settings.refresh(self.menu)
        self.assertTrue(settings.is_active())
        self.assertIn('Checking GitHub', self.menu.message)
        self.assertEqual(self.menu.items, [('Back', 'back')])
        self.github.latest.assert_not_called()

    def test_rollback_uses_existing_guarded_worker_after_confirmation(self):
        self.settings.session = 'a'*32
        self.settings.rollback_available = True
        self.settings.set('current', 'No newer package')
        self.menu.enter('updates')
        self.menu.command('OK')
        self.assertEqual(self.menu.page, 'updates-rollback')
        self.device.run.assert_not_called()
        self.menu.command('DOWN')
        self.menu.command('OK')
        self.device.run.assert_called_once_with('rollback', 'a'*32)


if __name__ == '__main__':
    unittest.main()
