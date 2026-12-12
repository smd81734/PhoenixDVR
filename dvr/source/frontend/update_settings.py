"""Remote-operated, signed GitHub updates using the installed transaction worker."""
import datetime
import gzip
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

REPOSITORY = 'smd81734/PhoenixDVR'
RELEASES = 'https://api.github.com/repos/' + REPOSITORY + '/releases?per_page=30'
MAX_DOWNLOAD = 64 * 1024 * 1024
MAX_EXPANDED = 128 * 1024 * 1024
CHECK_TIMEOUT = 10
ASSET = re.compile(r'^phoenix-update-(\d{4})-(\d{2})-(\d{2})-build(\d+)\.tar\.gz$')
VERSION = re.compile(r'^(\d{4})\.(\d{2})\.(\d{2})-build(\d+)$')
SESSION = re.compile(r'^[0-9a-f]{32}$')
HOSTS = {'api.github.com', 'github.com', 'release-assets.githubusercontent.com', 'objects.githubusercontent.com'}
SETTINGS = Path('/mnt/recording-disk/phoenix-pvr/settings/online-update.json')
WORKER = Path('/data/phoenix/update.py')


def installed_version():
    return Path(__file__).with_name('version.txt').read_text().strip()


def version(value):
    match = VERSION.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise ValueError('Unrecognized Phoenix version; automatic updates are unavailable')
    numbers = tuple(int(v) for v in match.groups())
    datetime.date(*numbers[:3])
    return numbers


def https_url(url):
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme != 'https' or parsed.hostname not in HOSTS or parsed.username or
            parsed.password or parsed.port not in (None, 443) or parsed.fragment):
        raise ValueError('Unexpected update download address')
    return url


class SecureRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        https_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class GitHub:
    def __init__(self, opener=None):
        # Public releases only: no GitHub token, cookies or inherited proxy credentials.
        self.opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}), SecureRedirect())

    def open(self, url, timeout=20):
        request = urllib.request.Request(https_url(url), headers={
            'User-Agent': 'PhoenixDVR-on-device-updater', 'Accept': 'application/vnd.github+json' if url == RELEASES else 'application/octet-stream'})
        response = self.opener.open(request, timeout=timeout)
        try:
            https_url(response.geturl())
        except Exception:
            response.close()
            raise
        return response

    def latest(self, installed):
        current = version(installed)
        with self.open(RELEASES, timeout=CHECK_TIMEOUT) as response:
            raw = response.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            raise ValueError('Release list is too large')
        releases = json.loads(raw)
        if not isinstance(releases, list):
            raise ValueError('GitHub did not return a release list')
        candidates = []
        for release in releases:
            if not isinstance(release, dict) or release.get('draft') or release.get('prerelease') or not release.get('published_at'):
                continue
            tag = release.get('tag_name', '')
            if not isinstance(tag, str) or not re.fullmatch(r'[A-Za-z0-9._-]{1,80}', tag):
                continue
            for asset in release.get('assets', []):
                match = ASSET.fullmatch(asset.get('name', ''))
                size = asset.get('size')
                if not match or type(size) is not int or not 0 < size <= MAX_DOWNLOAD or asset.get('state') != 'uploaded':
                    continue
                y, m, d, build = match.groups()
                target = f'{y}.{m}.{d}-build{build}'
                try:
                    newer = version(target) > current
                except ValueError:
                    continue
                url = 'https://github.com/' + REPOSITORY + '/releases/download/' + tag + '/' + asset['name']
                if not newer or asset.get('browser_download_url') != url:
                    continue
                digest = asset.get('digest')
                if digest is not None and not re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
                    continue
                candidates.append({'version': target, 'url': url, 'size': size, 'digest': digest})
        if not candidates:
            return None
        newest = max(candidates, key=lambda row: version(row['version']))
        if sum(row['version'] == newest['version'] for row in candidates) != 1:
            raise ValueError('Release has ambiguous update packages')
        return newest

    def download(self, release, path, progress):
        total, digest, started = 0, hashlib.sha256(), time.monotonic()
        with self.open(release['url']) as response, path.open('xb') as output:
            os.chmod(path, 0o600)
            length = response.headers.get('Content-Length')
            if length is not None and int(length) != release['size']:
                raise ValueError('Download size differs from the release')
            while True:
                chunk = response.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > min(MAX_DOWNLOAD, release['size']) or time.monotonic() - started > 900:
                    raise ValueError('Download exceeded its size or time limit')
                output.write(chunk)
                digest.update(chunk)
                progress(total, release['size'])
            output.flush()
            os.fsync(output.fileno())
        if total != release['size']:
            raise ValueError('Download was interrupted; try again')
        result = digest.hexdigest()
        if release.get('digest') and release['digest'] != 'sha256:' + result:
            raise ValueError('Downloaded checksum differs from GitHub')
        return result


class DeviceUpdate:
    """Copy the trusted installed worker/key to RAM before it stops the frontend."""
    def __init__(self, source=WORKER):
        self.source = source
        self.directory = None
        self.module = None

    def worker(self):
        if self.directory is None:
            directory = Path(tempfile.mkdtemp(prefix='phoenix-online-update-', dir='/run'))
            directory.chmod(0o700)
            try:
                for name in ('update.py', 'update-public-key.json'):
                    target = directory/name
                    target.write_bytes(self.source.with_name(name).read_bytes())
                    target.chmod(0o600)
                spec = importlib.util.spec_from_file_location('phoenix_online_worker', directory/'update.py')
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
            except Exception:
                for name in ('update.py', 'update-public-key.json'):
                    (directory/name).unlink(missing_ok=True)
                directory.rmdir()
                raise
            self.directory, self.module = directory, module
        return self.module

    def run(self, operation, session, digest=None):
        if operation not in ('init', 'uploaded', 'stage', 'status', 'launch', 'rollback') or not SESSION.fullmatch(session):
            raise ValueError('Invalid update operation or session')
        self.worker()
        args = [sys.executable, '-I', str(self.directory/'update.py'), operation, '--session', session]
        if digest is not None:
            if not re.fullmatch(r'[0-9a-f]{64}', digest):
                raise ValueError('Invalid package checksum')
            args += ['--sha256', digest]
        result = subprocess.run(args, cwd='/', stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        try:
            data = json.loads(result.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise ValueError('The update worker did not return a status') from None
        if result.returncode or data.get('error'):
            raise ValueError(str(data.get('error') or 'Update worker failed'))
        return data

    def prepare(self, release, github, progress, remember):
        updater = self.worker()
        updater.environment()  # Do not create downloads on an absent/unverified HDD.
        parent = updater.txn_path(secrets.token_hex(16)).parent
        if shutil.disk_usage(parent).free < release['size'] + 2 * 1024**3:
            raise ValueError('At least 2 GiB of free space plus the download is required')
        with tempfile.TemporaryDirectory(prefix='online-download-', dir=parent) as temporary:
            path = Path(temporary)/'package.part'
            digest = github.download(release, path, progress)
            progress(None, None)
            # Bound gzip expansion before the transaction verifier enumerates tar members.
            try:
                expanded = 0
                with gzip.open(path, 'rb') as archive:
                    while chunk := archive.read(65536):
                        expanded += len(chunk)
                        if expanded > MAX_EXPANDED:
                            raise ValueError('Expanded update package exceeds the device limit')
            except (OSError, EOFError):
                raise ValueError('Downloaded package is not a valid update archive') from None
            manifest, files = updater.package(path)  # Pinned key; unsigned is never allowed.
            del files
            if manifest['version'] != release['version']:
                raise ValueError('Signed package version differs from the release')
            installed = installed_version()
            if version(manifest['version']) <= version(installed):
                raise ValueError('This update is not newer than the installed version')
            session = secrets.token_hex(16)
            self.run('init', session, digest)
            remember(session, manifest['version'])
            path.replace(updater.txn_path(session)/'package.part')
            self.run('uploaded', session)
            self.run('stage', session)
            return session


class UpdateSettings:
    def __init__(self, path=SETTINGS, github=None, device=None):
        self.path = path
        self.github = github or GitHub()
        self.device = device or DeviceUpdate()
        self.lock = threading.Lock()
        self.busy = False
        self.job, self.started_at = '', 0.0
        self.phase, self.message = 'idle', 'Check GitHub for a newer signed Phoenix update.'
        self.release, self.session, self.target = None, None, ''
        self.poll_at, self.tracking = 0.0, False
        self.rollback_available = False
        try:
            data = json.loads(path.read_text())
            if isinstance(data, dict) and SESSION.fullmatch(str(data.get('session', ''))):
                self.session, self.target = data['session'], str(data.get('version', ''))[:80]
                self.tracking, self.phase = True, 'restoring'
        except (OSError, ValueError):
            pass

    def set(self, phase, message):
        with self.lock:
            self.phase, self.message = phase, message

    def start(self, action):
        with self.lock:
            if self.busy:
                return
            self.busy = True
            self.job, self.started_at = getattr(action, '__name__', ''), time.monotonic()
        def run():
            try:
                action()
            except Exception as error:
                print('ONLINE_UPDATE_ERROR', type(error).__name__, str(error)[:160], flush=True)
                timed_out = isinstance(error, TimeoutError) or (isinstance(error, urllib.error.URLError) and isinstance(error.reason, TimeoutError))
                message = ('GitHub did not respond in time. Check your internet connection and choose Check again.'
                           if timed_out else str(error) if isinstance(error, ValueError) else
                           'Could not contact GitHub or the update worker. Check your network and try again.')
                self.tracking = False
                self.set('error', message[:240])
            finally:
                with self.lock:
                    self.busy = False
        threading.Thread(target=run, daemon=True).start()

    def check(self):
        with self.lock:
            prepared = self.phase == 'ready' and self.session is not None
        self.set('checking', 'Checking GitHub for updates...')
        installed = installed_version()
        release = self.github.latest(installed)
        with self.lock:
            self.release = release
        if prepared and (release is None or version(release['version']) <= version(self.target)):
            self.set('ready', 'Signature verified. Ready to install Phoenix ' + self.target + '.')
            return
        self.set('available' if release else 'current',
                 ('Phoenix ' + release['version'] + ' is available. Installed: ' + installed) if release else
                 'Installed: ' + installed + '. No newer standalone update package found.')

    def remember(self, session, target):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix('.new')
        with temporary.open('w', encoding='utf-8', newline='\n') as stream:
            os.chmod(temporary, 0o600)
            json.dump({'session': session, 'version': target}, stream)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(self.path)
        with self.lock:
            self.session, self.target, self.tracking = session, target, True

    def download(self):
        with self.lock:
            release = dict(self.release) if self.release else None
        if release is None:
            raise ValueError('Check for updates first')
        self.set('downloading', 'Downloading Phoenix ' + release['version'] + '...')
        def progress(done, total):
            self.set('verifying' if done is None else 'downloading',
                     'Verifying the Phoenix publisher signature...' if done is None else
                     f'Downloading update: {done * 100 // total}%')
        self.device.prepare(release, self.github, progress, self.remember)
        self.set('staging', 'Signature verified. Preparing the update; Phoenix stays running.')
        self.poll_at = 0

    def poll(self):
        result = self.device.run('status', self.session)
        phase = result['phase']
        self.rollback_available = phase == 'confirmed'
        if result.get('failure'):
            self.tracking = False
            self.set('error', str(result['failure'])[:240])
            return
        if phase in ('uploading', 'uploaded', 'stage-queued', 'staging'):
            boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
            if (result.get('boot_id') != boot or phase in ('uploading', 'uploaded') or
                    time.time() - result.get('updated', 0) > 3600):
                self.tracking = False
                self.set('error', 'Update preparation was interrupted. Check for updates and download again.')
                return
        messages = {'ready': 'Signature verified. Ready to install Phoenix ' + self.target + '.',
                    'confirmed': 'Phoenix ' + self.target + ' is installed and running.',
                    'rolled-back': 'The previous Phoenix version has been restored.',
                    'staging': 'Preparing the verified update. Phoenix stays running.',
                    'stage-queued': 'Preparing the verified update. Phoenix stays running.',
                    'apply-queued': 'Installing update. Phoenix will restart; keep power connected.',
                    'rollback-queued': 'Restoring the previous version. Phoenix will restart.'}
        self.set(phase, result.get('health') or messages.get(phase, 'Installing update. Phoenix will restart; keep power connected.'))
        self.tracking = phase not in ('ready', 'confirmed', 'rolled-back')

    def install(self, rollback=False):
        # launch checks recordings now; the detached worker checks again before stopping services.
        try:
            self.device.run('rollback' if rollback else 'launch', self.session)
        except ValueError as error:
            self.set('confirmed' if rollback else 'ready', str(error)[:240])
            return
        self.tracking = True
        self.poll_at = time.monotonic() + 5
        self.set('rollback-queued' if rollback else 'apply-queued', 'Phoenix will restart. Keep power and the normal boot USB connected.')

    def tick(self):
        if self.tracking and time.monotonic() >= self.poll_at:
            self.poll_at = time.monotonic() + 5
            self.start(self.poll)

    def refresh(self, menu):
        self.tick()
        with self.lock:
            phase, message, busy = self.phase, self.message, self.busy
            checking = busy and self.job == 'check'
            elapsed = max(0, int(time.monotonic() - self.started_at)) if checking else 0
        if checking:
            message = f'Checking GitHub for updates... {elapsed}s. You can press Back.'
            if elapsed >= 8:
                message = f'GitHub is taking longer to respond... {elapsed}s. You can press Back.'
        menu.title = 'PHOENIX UPDATES'
        if menu.page == 'updates-confirm':
            menu.items = [('Back', 'back'), ('Install update and restart', 'install')]
            menu.message = 'Install Phoenix ' + self.target + '? Phoenix restarts. Recordings, settings and credentials are kept.'
        elif menu.page == 'updates-rollback':
            menu.items = [('Back', 'back'), ('Restore previous version and restart', 'rollback')]
            menu.message = 'Restore the previous Phoenix version? Current recordings and settings are kept.'
        else:
            menu.items = []
            if not busy:
                if phase == 'available':
                    menu.items.append(('Download and verify update', 'download'))
                elif phase == 'ready':
                    menu.items.append(('Install update and restart', 'confirm'))
                if self.rollback_available and self.session and phase in ('confirmed', 'current', 'available', 'error'):
                    menu.items.append(('Restore previous version', 'rollback-confirm'))
                if phase in ('idle', 'available', 'current', 'ready', 'confirmed', 'rolled-back', 'error'):
                    menu.items.append(('Check again', 'check'))
            menu.items.append(('Back', 'back'))
            menu.message = message
        menu.selection = min(menu.selection, max(0, len(menu.items) - 1))

    def is_active(self):
        with self.lock:
            return self.busy or self.tracking

    def command(self, menu, cmd):
        if cmd != 'OK' or not menu.items:
            return False
        item = menu.items[menu.selection][1]
        if item == 'back':
            menu.back()
        elif item in ('confirm', 'rollback-confirm'):
            menu.enter('updates-confirm' if item == 'confirm' else 'updates-rollback')
        elif item == 'check':
            self.start(self.check)
        elif item == 'download' and self.phase == 'available':
            self.start(self.download)
        elif item in ('install', 'rollback'):
            if (self.phase == 'ready' if item == 'install' else self.rollback_available):
                menu.back()
                self.start(lambda: self.install(item == 'rollback'))
        if menu.page.startswith('updates'):
            self.refresh(menu)
        return True
