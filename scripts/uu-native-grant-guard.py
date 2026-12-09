#!/usr/bin/python3
"""Preserve UUWay's authorized Portal restore grants across transient failures.

xdg-desktop-portal deletes a persistent restore token from PermissionStore as
soon as SelectSources/SelectDevices reads it, and only writes it back if Start
succeeds; a failed or interrupted Start deletes it a second time on session
close. This user daemon caches only UUWay-owned screencast and remote-desktop
entries and restores them after a short grace period when Start fails, while
providing explicit revocation so user-initiated revocations remain effective.
"""
import argparse
import base64
import contextlib
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import stat
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))

from native_runtime_state import notify, read_private  # noqa: E402

_probe_spec = importlib.util.spec_from_file_location(
    'grant_guard_portal_probe', Path(__file__).with_name('probe-wayland-portal.py'))
_probe = importlib.util.module_from_spec(_probe_spec)
_probe_spec.loader.exec_module(_probe)

PERMISSION_STORE = 'org.freedesktop.impl.portal.PermissionStore'
PERMISSION_STORE_PATH = '/org/freedesktop/impl/portal/PermissionStore'
PERMISSION_STORE_IFACE = 'org.freedesktop.impl.portal.PermissionStore'
DBUS_SERVICE = 'org.freedesktop.DBus'
DBUS_PATH = '/org/freedesktop/DBus'
DBUS_IFACE = 'org.freedesktop.DBus'
TABLES = ('screencast', 'remote-desktop')
TABLE_ALIASES = {
    'screen': 'screencast',
    'screencast': 'screencast',
    'text': 'remote-desktop',
    'remote-desktop': 'remote-desktop',
}
DEFAULT_GRACE_SECONDS = 1.5
CACHE_SCHEMA = 1
CACHE_FILENAME = 'portal-grant-guard.json'
CACHE_LOCK_FILENAME = 'portal-grant-guard.lock'
DAEMON_LOCK_FILENAME = 'grant-guard.lock'
MAX_CACHE_BYTES = 1024 * 1024
MAX_VARIANT_BYTES = 256 * 1024
MAX_CACHED_ENTRIES = 32
MAX_REVOKED_ENTRIES = 256
MAX_TOKEN_LENGTH = 4096


def log_event(event, **fields):
    print(json.dumps(dict(event=event, **fields), sort_keys=True), flush=True)


def token_fingerprint(token_id):
    return hashlib.sha256(token_id.encode('utf-8', errors='surrogatepass')).hexdigest()[:12]


def ensure_private_dir(path):
    path = Path(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError(f'Expected an owner-only directory: {path}')
    return path


def empty_state():
    return {'schema': CACHE_SCHEMA, 'entries': {}, 'revoked': []}


def _valid_token_id(value):
    return isinstance(value, str) and 0 < len(value) <= MAX_TOKEN_LENGTH and '\0' not in value


def _valid_permissions(value):
    if not isinstance(value, dict) or not 0 < len(value) <= 16:
        return False
    for app_id, perms in value.items():
        if not isinstance(app_id, str) or len(app_id) > 256:
            return False
        if not isinstance(perms, list) or len(perms) > 16:
            return False
        if any(not isinstance(item, str) or len(item) > 64 for item in perms):
            return False
    return True


def _validate_state(raw):
    if not isinstance(raw, dict) or raw.get('schema') != CACHE_SCHEMA:
        raise ValueError('Invalid grant-guard cache schema')
    if set(raw) - {'schema', 'entries', 'revoked'}:
        raise ValueError('Unexpected grant-guard cache fields')
    entries = raw.get('entries', {})
    revoked = raw.get('revoked', [])
    if not isinstance(entries, dict) or len(entries) > MAX_CACHED_ENTRIES:
        raise ValueError('Invalid grant-guard entries table')
    if not isinstance(revoked, list) or len(revoked) > MAX_REVOKED_ENTRIES:
        raise ValueError('Invalid grant-guard revoked list')
    validated_entries = {}
    for key, item in entries.items():
        if not isinstance(key, str) or not isinstance(item, dict):
            raise ValueError('Invalid grant-guard entry')
        table = item.get('table')
        token_id = item.get('id')
        perms = item.get('permissions')
        data_type = item.get('data_type')
        data_b64 = item.get('data_b64')
        source = item.get('source', 'token_file')
        updated_at = item.get('updated_at', 0)
        if (table not in TABLES or not _valid_token_id(token_id) or key != f'{table}:{token_id}' or
                not _valid_permissions(perms) or source not in ('token_file', 'app_id') or
                not isinstance(data_type, str) or not 0 < len(data_type) <= 512 or
                not isinstance(data_b64, str) or not 0 < len(data_b64) <= MAX_VARIANT_BYTES * 2 or
                type(updated_at) not in (int, float)):
            raise ValueError('Malformed grant-guard entry record')
        try:
            decoded = base64.b64decode(data_b64.encode('ascii'), validate=True)
        except (ValueError, UnicodeEncodeError) as error:
            raise ValueError('Invalid base64 payload in grant-guard cache') from error
        if not 0 < len(decoded) <= MAX_VARIANT_BYTES:
            raise ValueError('Grant-guard payload size out of bounds')
        validated_entries[key] = {
            'table': table,
            'id': token_id,
            'permissions': {str(k): [str(v) for v in vals] for k, vals in perms.items()},
            'data_type': data_type,
            'data_b64': data_b64,
            'source': source,
            'updated_at': float(updated_at),
        }
    validated_revoked = []
    seen_revoked = set()
    for item in revoked:
        if not isinstance(item, str) or not 0 < len(item) <= MAX_TOKEN_LENGTH + 32 or '\0' in item:
            raise ValueError('Invalid revoked grant identifier')
        if item not in seen_revoked:
            seen_revoked.add(item)
            validated_revoked.append(item)
    return {'schema': CACHE_SCHEMA, 'entries': validated_entries, 'revoked': validated_revoked}


def load_cache_unlocked(cache_path):
    cache_path = Path(cache_path)
    try:
        fd = os.open(cache_path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return empty_state(), None
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
                info.st_mode & 0o077 or not 0 < info.st_size <= MAX_CACHE_BYTES):
            raise ValueError('Unsafe or oversized grant-guard cache file')
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            raw = json.load(stream)
        stamp = (info.st_dev, info.st_ino, info.st_mtime_ns)
    finally:
        os.close(fd)
    return _validate_state(raw), stamp


def save_cache_unlocked(cache_path, state):
    cache_path = Path(cache_path)
    ensure_private_dir(cache_path.parent)
    validated = _validate_state(state)
    if cache_path.exists() or cache_path.is_symlink():
        info = cache_path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('Refusing to overwrite unsafe grant-guard cache file')
    payload = (json.dumps(validated, sort_keys=True, separators=(',', ':')) + '\n').encode('utf-8')
    if len(payload) > MAX_CACHE_BYTES:
        raise ValueError('Grant-guard cache exceeds size limit')
    fd, temporary = tempfile.mkstemp(prefix='.grant-guard-', dir=cache_path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, cache_path)
        dir_fd = os.open(cache_path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    info = cache_path.lstat()
    return (info.st_dev, info.st_ino, info.st_mtime_ns)


@contextlib.contextmanager
def cache_lock(state_dir):
    ensure_private_dir(state_dir)
    lock_path = Path(state_dir) / CACHE_LOCK_FILENAME
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('Unsafe grant-guard lock file')
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def is_revoked(state, table, token_id):
    revoked = set(state.get('revoked', ()))
    return token_id in revoked or f'{table}:{token_id}' in revoked


def add_revoked(state, key):
    revoked = list(state.get('revoked', ()))
    if key in revoked:
        revoked.remove(key)
    revoked.append(key)
    if len(revoked) > MAX_REVOKED_ENTRIES:
        revoked = revoked[-MAX_REVOKED_ENTRIES:]
    state['revoked'] = revoked


def clear_revoked_token(state, token_id, table=None):
    targets = {token_id}
    if table:
        targets.add(f'{table}:{token_id}')
    else:
        targets.update(f'{t}:{token_id}' for t in TABLES)
    before = list(state.get('revoked', ()))
    state['revoked'] = [item for item in before if item not in targets]
    return len(state['revoked']) != len(before)


def encode_inner_variant(inner_variant):
    normal = inner_variant.get_normal_form()
    data_type = normal.get_type_string()
    gbytes = normal.get_data_as_bytes()
    raw = gbytes.get_data() if gbytes is not None else b''
    if not 0 < len(raw) <= MAX_VARIANT_BYTES:
        raise ValueError('PermissionStore payload size outside allowed bounds')
    return data_type, base64.b64encode(raw).decode('ascii')


def decode_inner_variant(GLib, data_type, data_b64):
    if not GLib.VariantType.string_is_valid(data_type):
        raise ValueError('Invalid GVariant type string in cache')
    raw = base64.b64decode(data_b64.encode('ascii'), validate=True)
    if not 0 < len(raw) <= MAX_VARIANT_BYTES:
        raise ValueError('Cached GVariant payload out of bounds')
    variant = GLib.Variant.new_from_bytes(GLib.VariantType.new(data_type), GLib.Bytes.new(raw), False)
    return variant.get_normal_form()


def default_token_files(config_path=None, state_dir=None, restore_state=None,
                        text_restore_state=None, extra_token_files=()):
    resolved_config = None
    if config_path is not None:
        cfg_path = Path(config_path)
        if cfg_path.exists() or cfg_path.is_symlink():
            resolved_config = read_private(cfg_path)
    if state_dir is not None:
        base_state_dir = Path(state_dir)
    elif resolved_config and isinstance(resolved_config.get('state_parent'), str):
        base_state_dir = Path(resolved_config['state_parent'])
    else:
        base_state_dir = Path.home() / '.local/state/uurb'

    if restore_state is not None:
        screencast_file = Path(restore_state)
    elif resolved_config and isinstance(resolved_config.get('restore_state'), str):
        screencast_file = Path(resolved_config['restore_state'])
    else:
        screencast_file = base_state_dir / 'portal-probe.json'

    if text_restore_state is not None:
        remote_file = Path(text_restore_state)
    else:
        remote_file = screencast_file.with_name('text-portal.json')

    mapping = {
        'screencast': [screencast_file],
        'remote-desktop': [remote_file],
    }
    for entry in extra_token_files:
        if '=' not in entry:
            raise ValueError(f'Expected TABLE=PATH for --token-file, got: {entry}')
        raw_table, raw_path = entry.split('=', 1)
        table = TABLE_ALIASES.get(raw_table.strip())
        if table not in TABLES or not raw_path.strip():
            raise ValueError(f'Unsupported table or path in --token-file: {entry}')
        path = Path(raw_path.strip())
        if not path.is_absolute():
            raise ValueError('--token-file requires an absolute path')
        if path not in mapping[table]:
            mapping[table].append(path)
    return base_state_dir, mapping


def read_token_files(token_files):
    """Return ({table: {token_id, ...}}, {path: (st_dev, st_ino, st_mtime_ns) or None})."""
    tokens = {table: set() for table in TABLES}
    stamps = {}
    for table, paths in token_files.items():
        for path in paths:
            path = Path(path)
            try:
                info = path.lstat()
                stamps[path] = (info.st_dev, info.st_ino, info.st_mtime_ns)
                token = _probe.load_restore_token(path)
            except (OSError, RuntimeError, ValueError):
                if path not in stamps:
                    stamps[path] = None
                continue
            if token:
                tokens[table].add(token)
    return tokens, stamps


def remove_matching_token_files(token_files, targets_by_table):
    """Remove owned token files whose stored restore_token was just revoked."""
    removed = []
    for table, paths in token_files.items():
        revoked_ids = targets_by_table.get(table, set())
        if not revoked_ids:
            continue
        for path in paths:
            path = Path(path)
            try:
                token = _probe.load_restore_token(path)
            except (OSError, RuntimeError, ValueError):
                continue
            if token and token in revoked_ids:
                try:
                    path.unlink()
                    removed.append(str(path))
                except FileNotFoundError:
                    pass
    return removed


class PermissionStoreClient:
    def __init__(self, bus=None, bus_name=PERMISSION_STORE):
        from gi.repository import Gio, GLib
        self.Gio = Gio
        self.GLib = GLib
        self.bus = bus or Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.bus_name = bus_name

    def is_not_found(self, error):
        remote = self.Gio.DBusError.get_remote_error(error) or ''
        if remote.endswith('.NotFound'):
            return True
        message = getattr(error, 'message', str(error))
        return 'No entry for ' in message or 'not found' in message.lower()

    def is_service_unavailable(self, error):
        remote = self.Gio.DBusError.get_remote_error(error) or ''
        return any(remote.endswith(suffix) for suffix in (
            '.ServiceUnknown', '.NameHasNoOwner', '.Spawn.ServiceNotFound', '.TimedOut', '.NoReply'))

    def list_ids(self, table):
        reply = self.bus.call_sync(
            self.bus_name, PERMISSION_STORE_PATH, PERMISSION_STORE_IFACE, 'List',
            self.GLib.Variant('(s)', (table,)), self.GLib.VariantType.new('(as)'),
            self.Gio.DBusCallFlags.NONE, 3000, None)
        return list(reply.unpack()[0])

    def lookup(self, table, token_id):
        reply = self.bus.call_sync(
            self.bus_name, PERMISSION_STORE_PATH, PERMISSION_STORE_IFACE, 'Lookup',
            self.GLib.Variant('(ss)', (table, token_id)), self.GLib.VariantType.new('(a{sas}v)'),
            self.Gio.DBusCallFlags.NONE, 3000, None)
        permissions = reply.get_child_value(0).unpack()
        inner_data = reply.get_child_value(1).get_variant()
        return permissions, inner_data

    def set_entry(self, table, token_id, permissions, inner_data):
        arguments = self.GLib.Variant.new_tuple(
            self.GLib.Variant('s', table),
            self.GLib.Variant('b', True),
            self.GLib.Variant('s', token_id),
            self.GLib.Variant('a{sas}', permissions),
            self.GLib.Variant.new_variant(inner_data),
        )
        self.bus.call_sync(
            self.bus_name, PERMISSION_STORE_PATH, PERMISSION_STORE_IFACE, 'Set',
            arguments, None, self.Gio.DBusCallFlags.NONE, 3000, None)

    def delete_entry(self, table, token_id):
        self.bus.call_sync(
            self.bus_name, PERMISSION_STORE_PATH, PERMISSION_STORE_IFACE, 'Delete',
            self.GLib.Variant('(ss)', (table, token_id)), None,
            self.Gio.DBusCallFlags.NONE, 3000, None)


class GrantGuard:
    def __init__(self, state_dir, token_files, *, client=None, bus_name=PERMISSION_STORE,
                 grace_seconds=DEFAULT_GRACE_SECONDS):
        if not 0.05 <= grace_seconds <= 30.0:
            raise ValueError('Grace period must be between 0.05 and 30 seconds')
        self.state_dir = ensure_private_dir(state_dir)
        self.cache_path = self.state_dir / CACHE_FILENAME
        self.token_files = token_files
        self.client = client or PermissionStoreClient(bus_name=bus_name)
        self.grace_seconds = float(grace_seconds)
        self.state = empty_state()
        self.cache_stamp = None
        self.file_tokens = {table: set() for table in TABLES}
        self.file_stamps = {}
        self.pending_timers = {}
        self.subscriptions = []
        self.store_available = True

    def _reload_locked(self):
        try:
            info = self.cache_path.lstat()
            current_stamp = (info.st_dev, info.st_ino, info.st_mtime_ns)
        except FileNotFoundError:
            self.state = empty_state()
            self.cache_stamp = None
            return
        if current_stamp != self.cache_stamp:
            self.state, self.cache_stamp = load_cache_unlocked(self.cache_path)

    def _save_locked(self):
        if len(self.state['entries']) > MAX_CACHED_ENTRIES:
            ordered = sorted(self.state['entries'].items(), key=lambda kv: kv[1].get('updated_at', 0))
            for key, _ in ordered[:len(self.state['entries']) - MAX_CACHED_ENTRIES]:
                self.state['entries'].pop(key, None)
        self.cache_stamp = save_cache_unlocked(self.cache_path, self.state)

    def refresh_token_files(self):
        tokens, stamps = read_token_files(self.token_files)
        changed = tokens != self.file_tokens or stamps != self.file_stamps
        self.file_tokens = tokens
        self.file_stamps = stamps
        if changed:
            with cache_lock(self.state_dir):
                self._reload_locked()
                dirty = self._prune_rotated_file_entries_locked()
                if dirty:
                    self._save_locked()
        return changed

    def _prune_rotated_file_entries_locked(self):
        """Drop token_file cache entries superseded by a new restore_token in that table's file."""
        dirty = False
        for key, item in list(self.state['entries'].items()):
            table = item['table']
            active = self.file_tokens.get(table, set())
            if item.get('source') == 'token_file' and 'uuway' not in item.get('permissions', {}):
                if active and item['id'] not in active:
                    self.state['entries'].pop(key, None)
                    self._cancel_timer(table, item['id'])
                    dirty = True
        return dirty

    def _cancel_timer(self, table, token_id):
        source_id = self.pending_timers.pop((table, token_id), None)
        if source_id is not None:
            context = self.client.GLib.MainContext.default()
            if context.find_source_by_id(source_id):
                self.client.GLib.source_remove(source_id)

    def cancel_all_timers(self):
        for table, token_id in list(self.pending_timers):
            self._cancel_timer(table, token_id)

    def _default_permissions(self):
        desktops = os.environ.get('XDG_CURRENT_DESKTOP', '').upper().split(':')
        if 'KDE' in desktops and self.client.Gio.DesktopAppInfo.new('uuway.desktop') is not None:
            return {'uuway': ['yes']}
        return {'': ['yes']}

    def _cache_entry_locked(self, table, token_id, permissions, inner_data, source):
        data_type, data_b64 = encode_inner_variant(inner_data)
        key = f'{table}:{token_id}'
        record = {
            'table': table,
            'id': token_id,
            'permissions': {str(k): [str(v) for v in vals] for k, vals in permissions.items()},
            'data_type': data_type,
            'data_b64': data_b64,
            'source': source,
            'updated_at': time.time(),
        }
        existing = self.state['entries'].get(key)
        if (existing and existing['permissions'] == record['permissions'] and
                existing['data_type'] == record['data_type'] and
                existing['data_b64'] == record['data_b64'] and
                existing['source'] == record['source']):
            return False
        self.state['entries'][key] = record
        return True

    def sync_and_self_heal(self):
        """Sync owned tokens from PermissionStore and self-heal entries lost while offline."""
        GLib = self.client.GLib
        self.refresh_token_files()
        seen_live = set()
        healed = 0
        with cache_lock(self.state_dir):
            self._reload_locked()
            dirty = self._prune_rotated_file_entries_locked()

            for table in TABLES:
                for token_id in sorted(self.file_tokens.get(table, ())):
                    if is_revoked(self.state, table, token_id):
                        continue
                    try:
                        perms, inner = self.client.lookup(table, token_id)
                        self.store_available = True
                    except GLib.Error as error:
                        if self.client.is_not_found(error):
                            self.store_available = True
                            cached = self.state['entries'].get(f'{table}:{token_id}')
                            if cached:
                                if self._write_cached_entry(cached, event_name='grant_guard_self_healed'):
                                    healed += 1
                                    seen_live.add((table, token_id))
                            continue
                        if self.client.is_service_unavailable(error):
                            if self.store_available:
                                log_event('grant_guard_store_unavailable')
                                self.store_available = False
                            if dirty:
                                self._save_locked()
                            return healed
                        raise
                    if _valid_permissions(perms):
                        source = 'app_id' if 'uuway' in perms else 'token_file'
                        dirty |= self._cache_entry_locked(table, token_id, perms, inner, source)
                        seen_live.add((table, token_id))

                try:
                    ids = self.client.list_ids(table)
                    self.store_available = True
                except GLib.Error as error:
                    if self.client.is_service_unavailable(error) or self.client.is_not_found(error):
                        continue
                    raise

                for token_id in ids:
                    if (table, token_id) in seen_live or not _valid_token_id(token_id):
                        continue
                    if is_revoked(self.state, table, token_id):
                        continue
                    try:
                        perms, inner = self.client.lookup(table, token_id)
                    except GLib.Error:
                        continue
                    if _valid_permissions(perms) and 'uuway' in perms:
                        dirty |= self._cache_entry_locked(table, token_id, perms, inner, 'app_id')
                        seen_live.add((table, token_id))

            for key, cached in list(self.state['entries'].items()):
                table, token_id = cached['table'], cached['id']
                if (table, token_id) in seen_live or is_revoked(self.state, table, token_id):
                    continue
                if cached.get('source') == 'app_id' and 'uuway' in cached.get('permissions', {}):
                    try:
                        perms, inner = self.client.lookup(table, token_id)
                        if _valid_permissions(perms):
                            dirty |= self._cache_entry_locked(table, token_id, perms, inner, 'app_id')
                            continue
                    except GLib.Error as error:
                        if not self.client.is_not_found(error):
                            continue
                    if self._write_cached_entry(cached, event_name='grant_guard_self_healed'):
                        healed += 1

            if dirty:
                self._save_locked()
        return healed

    def _write_cached_entry(self, cached, *, event_name):
        GLib = self.client.GLib
        table, token_id = cached['table'], cached['id']
        try:
            inner = decode_inner_variant(GLib, cached['data_type'], cached['data_b64'])
            self.client.set_entry(table, token_id, cached['permissions'], inner)
            log_event(event_name, table=table, token_sha256_12=token_fingerprint(token_id))
            return True
        except (ValueError, GLib.Error) as error:
            log_event('grant_guard_restore_failed', table=table,
                      token_sha256_12=token_fingerprint(token_id),
                      error_type=type(error).__name__)
            return False

    def handle_changed_signal(self, table, token_id, deleted, inner_data, permissions):
        if table not in TABLES or not _valid_token_id(token_id):
            return
        self.refresh_token_files()
        key = f'{table}:{token_id}'
        in_file = token_id in self.file_tokens.get(table, ())

        with cache_lock(self.state_dir):
            self._reload_locked()
            if is_revoked(self.state, table, token_id):
                self._cancel_timer(table, token_id)
                if self.state['entries'].pop(key, None) is not None:
                    self._save_locked()
                return

            if not deleted:
                self._cancel_timer(table, token_id)
                has_uuway = isinstance(permissions, dict) and 'uuway' in permissions
                if _valid_permissions(permissions) and (in_file or has_uuway):
                    source = 'app_id' if has_uuway else 'token_file'
                    try:
                        if self._cache_entry_locked(table, token_id, permissions, inner_data, source):
                            self._save_locked()
                    except ValueError:
                        pass
                return

            # deleted == True: PermissionStore sends empty permissions in Changed,
            # while carrying the full pre-deletion payload in inner_data.
            cached = self.state['entries'].get(key)
            has_uuway = isinstance(permissions, dict) and 'uuway' in permissions
            if cached is None and not in_file and not has_uuway:
                return

            if _valid_permissions(permissions) and (in_file or has_uuway):
                restore_perms = permissions
                source = 'app_id' if has_uuway else 'token_file'
            elif cached is not None and _valid_permissions(cached.get('permissions')):
                restore_perms = cached['permissions']
                source = cached.get('source', 'token_file')
            else:
                restore_perms = self._default_permissions()
                source = 'app_id' if 'uuway' in restore_perms else 'token_file'

            try:
                if self._cache_entry_locked(table, token_id, restore_perms, inner_data, source):
                    self._save_locked()
            except ValueError:
                if cached is None:
                    return

        self._schedule_restore(table, token_id)

    def _schedule_restore(self, table, token_id):
        self._cancel_timer(table, token_id)
        delay_ms = max(1, round(self.grace_seconds * 1000))
        source_id = self.client.GLib.timeout_add(
            delay_ms, self._on_grace_expired, table, token_id)
        self.pending_timers[(table, token_id)] = source_id

    def _on_grace_expired(self, table, token_id):
        self.pending_timers.pop((table, token_id), None)
        self.restore_if_missing(table, token_id)
        return False

    def restore_if_missing(self, table, token_id):
        GLib = self.client.GLib
        self.refresh_token_files()
        key = f'{table}:{token_id}'
        with cache_lock(self.state_dir):
            self._reload_locked()
            if is_revoked(self.state, table, token_id):
                if self.state['entries'].pop(key, None) is not None:
                    self._save_locked()
                log_event('grant_guard_revoked_skip', table=table,
                          token_sha256_12=token_fingerprint(token_id))
                return False
            if self._prune_rotated_file_entries_locked():
                self._save_locked()
            cached = self.state['entries'].get(key)
            if cached is None:
                return False
            try:
                live_perms, live_inner = self.client.lookup(table, token_id)
            except GLib.Error as error:
                if not self.client.is_not_found(error):
                    log_event('grant_guard_lookup_failed', table=table,
                              token_sha256_12=token_fingerprint(token_id))
                    return False
            else:
                if _valid_permissions(live_perms):
                    source = 'app_id' if 'uuway' in live_perms else cached.get('source', 'token_file')
                    try:
                        if self._cache_entry_locked(table, token_id, live_perms, live_inner, source):
                            self._save_locked()
                    except ValueError:
                        pass
                    log_event('grant_guard_recreated_by_portal', table=table,
                              token_sha256_12=token_fingerprint(token_id))
                    return False
            return self._write_cached_entry(cached, event_name='grant_guard_restored')

    def _on_dbus_changed(self, connection, sender, object_path, interface, signal_name, parameters, user_data):
        if parameters.n_children() != 5:
            return
        table = parameters.get_child_value(0).get_string()
        token_id = parameters.get_child_value(1).get_string()
        deleted = parameters.get_child_value(2).get_boolean()
        inner_data = parameters.get_child_value(3).get_variant()
        permissions = parameters.get_child_value(4).unpack()
        self.handle_changed_signal(table, token_id, deleted, inner_data, permissions)

    def _on_name_owner_changed(self, connection, sender, object_path, interface, signal_name, parameters, user_data):
        _, _, new_owner = parameters.unpack()
        if new_owner:
            try:
                self.sync_and_self_heal()
            except Exception as error:
                log_event('grant_guard_resync_failed', error_type=type(error).__name__)

    def subscribe(self):
        Gio = self.client.Gio
        bus = self.client.bus
        self.subscriptions.append(bus.signal_subscribe(
            self.client.bus_name, PERMISSION_STORE_IFACE, 'Changed',
            PERMISSION_STORE_PATH, None, Gio.DBusSignalFlags.NONE,
            self._on_dbus_changed, None))
        self.subscriptions.append(bus.signal_subscribe(
            DBUS_SERVICE, DBUS_IFACE, 'NameOwnerChanged',
            DBUS_PATH, self.client.bus_name, Gio.DBusSignalFlags.NONE,
            self._on_name_owner_changed, None))

    def close(self):
        self.cancel_all_timers()
        for subscription in self.subscriptions:
            self.client.bus.signal_unsubscribe(subscription)
        self.subscriptions.clear()


def revoke_grants(state_dir, token_files, targets, *, table_filter=None, bus_name=PERMISSION_STORE, client=None):
    """Revoke matching UUWay grants: mark revoked, drop cache/token files, and Delete from store."""
    ensure_private_dir(state_dir)
    cache_path = Path(state_dir) / CACHE_FILENAME
    tables = (table_filter,) if table_filter else TABLES
    file_tokens, _ = read_token_files(token_files)

    if client is None:
        try:
            client = PermissionStoreClient(bus_name=bus_name)
        except Exception:
            client = None

    resolved = {table: set() for table in TABLES}
    raw_token_ids = set()

    with cache_lock(state_dir):
        state, _ = load_cache_unlocked(cache_path)
        for raw_target in targets:
            target = raw_target.strip()
            if not target:
                continue
            if target == 'all':
                target_tables = tables
                for table in target_tables:
                    resolved[table].update(file_tokens.get(table, ()))
                for item in state['entries'].values():
                    if item['table'] in target_tables:
                        resolved[item['table']].add(item['id'])
                if client is not None:
                    for table in target_tables:
                        with contextlib.suppress(Exception):
                            for token_id in client.list_ids(table):
                                perms, _ = client.lookup(table, token_id)
                                if isinstance(perms, dict) and 'uuway' in perms:
                                    resolved[table].add(token_id)
            elif target in TABLE_ALIASES:
                mapped = TABLE_ALIASES[target]
                if table_filter and mapped != table_filter:
                    continue
                resolved[mapped].update(file_tokens.get(mapped, ()))
                for item in state['entries'].values():
                    if item['table'] == mapped:
                        resolved[mapped].add(item['id'])
                if client is not None:
                    with contextlib.suppress(Exception):
                        for token_id in client.list_ids(mapped):
                            perms, _ = client.lookup(mapped, token_id)
                            if isinstance(perms, dict) and 'uuway' in perms:
                                resolved[mapped].add(token_id)
            else:
                if not _valid_token_id(target):
                    raise ValueError('Invalid token identifier for --revoke')
                raw_token_ids.add(target)
                for table in tables:
                    resolved[table].add(target)

        # Persist revoked markers and clear cached entries BEFORE calling Delete
        # so a live guard daemon never restores the entry we are revoking.
        for token_id in sorted(raw_token_ids):
            if table_filter:
                add_revoked(state, f'{table_filter}:{token_id}')
            else:
                add_revoked(state, token_id)
        for table, ids in resolved.items():
            for token_id in sorted(ids):
                state['entries'].pop(f'{table}:{token_id}', None)
                if token_id not in raw_token_ids or table_filter:
                    add_revoked(state, f'{table}:{token_id}')
        save_cache_unlocked(cache_path, state)

    removed_files = remove_matching_token_files(token_files, resolved)
    deleted_from_store = []
    if client is not None:
        for table in tables:
            for token_id in sorted(resolved[table]):
                try:
                    client.delete_entry(table, token_id)
                    deleted_from_store.append({'table': table, 'id': token_id})
                except client.GLib.Error as error:
                    if not client.is_not_found(error) and not client.is_service_unavailable(error):
                        raise

    revoked_items = [
        {'table': table, 'id': token_id}
        for table in tables
        for token_id in sorted(resolved[table])
    ]
    return {
        'revoked': revoked_items,
        'deleted_from_store': deleted_from_store,
        'removed_token_files': removed_files,
    }


def unrevoke_grants(state_dir, tokens=(), *, clear_all=False, table_filter=None):
    ensure_private_dir(state_dir)
    cache_path = Path(state_dir) / CACHE_FILENAME
    changed = False
    with cache_lock(state_dir):
        state, _ = load_cache_unlocked(cache_path)
        if clear_all:
            if state['revoked']:
                state['revoked'] = []
                changed = True
        else:
            for token_id in tokens:
                if not _valid_token_id(token_id):
                    raise ValueError('Invalid token identifier')
                changed |= clear_revoked_token(state, token_id, table=table_filter)
        if changed:
            save_cache_unlocked(cache_path, state)
    return {'changed': changed, 'revoked_count': len(state['revoked'])}


def collect_status(state_dir, token_files, *, bus_name=PERMISSION_STORE, client=None):
    cache_path = Path(state_dir) / CACHE_FILENAME
    file_tokens, _ = read_token_files(token_files)
    if cache_path.exists() or cache_path.is_symlink():
        with cache_lock(state_dir):
            state, _ = load_cache_unlocked(cache_path)
    else:
        state = empty_state()

    if client is None:
        try:
            client = PermissionStoreClient(bus_name=bus_name)
        except Exception:
            client = None

    store_reachable = False
    live_status = {}
    if client is not None:
        for table in TABLES:
            candidates = set(file_tokens.get(table, ()))
            candidates.update(
                item['id'] for item in state['entries'].values() if item['table'] == table)
            table_live = {}
            for token_id in sorted(candidates):
                try:
                    perms, _ = client.lookup(table, token_id)
                    store_reachable = True
                    table_live[token_id] = bool(_valid_permissions(perms))
                except client.GLib.Error as error:
                    if client.is_not_found(error):
                        store_reachable = True
                        table_live[token_id] = False
            if not candidates:
                try:
                    client.list_ids(table)
                    store_reachable = True
                except client.GLib.Error as error:
                    if client.is_not_found(error):
                        store_reachable = True
            live_status[table] = table_live

    items = []
    for table in TABLES:
        known = set(file_tokens.get(table, ()))
        known.update(item['id'] for item in state['entries'].values() if item['table'] == table)
        for token_id in sorted(known):
            key = f'{table}:{token_id}'
            items.append({
                'table': table,
                'token_sha256_12': token_fingerprint(token_id),
                'in_token_file': token_id in file_tokens.get(table, ()),
                'cached': key in state['entries'],
                'in_permission_store': live_status.get(table, {}).get(token_id),
                'revoked': is_revoked(state, table, token_id),
            })

    return {
        'state_dir': str(state_dir),
        'cache_file': str(cache_path),
        'permission_store_reachable': store_reachable,
        'token_files': {
            table: [str(path) for path in paths]
            for table, paths in token_files.items()
        },
        'cached_count': len(state['entries']),
        'revoked_count': len(state['revoked']),
        'grants': items,
    }


def run_daemon(state_dir, token_files, *, bus_name=PERMISSION_STORE, grace_seconds=DEFAULT_GRACE_SECONDS):
    ensure_private_dir(state_dir)
    lock_fd = os.open(
        Path(state_dir) / DAEMON_LOCK_FILENAME,
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    guard = None
    stopping = False
    previous = {}

    def request_stop(*unused):
        nonlocal stopping
        stopping = True

    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous[sig] = signal.signal(sig, request_stop)
        guard = GrantGuard(state_dir, token_files, bus_name=bus_name, grace_seconds=grace_seconds)
        guard.subscribe()
        healed = guard.sync_and_self_heal()
        log_event('native_grant_guard_ready', grace_seconds=guard.grace_seconds, self_healed=healed)
        notify('READY=1\nSTATUS=Portal grant guard active')

        context = guard.client.GLib.MainContext.default()
        next_watchdog = 0.0
        next_file_poll = time.monotonic() + 2.0
        while not stopping:
            for _ in range(32):
                if not context.pending():
                    break
                context.iteration(False)
            now = time.monotonic()
            if now >= next_watchdog:
                notify('WATCHDOG=1')
                next_watchdog = now + 5.0
            if now >= next_file_poll:
                if guard.refresh_token_files():
                    with contextlib.suppress(Exception):
                        guard.sync_and_self_heal()
                next_file_poll = now + 2.0
            if not stopping and not context.pending():
                time.sleep(0.05)
    finally:
        notify('STOPPING=1')
        if guard is not None:
            guard.close()
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        os.close(lock_fd)


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=Path.home() / '.config/uurb/native-runtime.json',
                        help='Private native-runtime.json config path')
    parser.add_argument('--state-dir', type=Path, help='Override private state directory')
    parser.add_argument('--restore-state', type=Path, help='Override screencast restore-state file')
    parser.add_argument('--text-restore-state', type=Path, help='Override remote-desktop restore-state file')
    parser.add_argument('--token-file', action='append', default=[], metavar='TABLE=PATH',
                        help='Additional owned restore-token file to guard')
    parser.add_argument('--grace-seconds', type=float, default=DEFAULT_GRACE_SECONDS,
                        help='Seconds to wait before restoring a deleted grant (default: 1.5)')
    parser.add_argument('--bus-name', default=PERMISSION_STORE, help=argparse.SUPPRESS)
    parser.add_argument('--table', choices=tuple(TABLE_ALIASES),
                        help='Limit --revoke / --unrevoke to one PermissionStore table')
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--status', action='store_true', help='Inspect guarded Portal grants as JSON')
    action.add_argument('--revoke', action='append', metavar='TARGET',
                        help='Revoke all, screen, text, or a specific restore <token-id>')
    action.add_argument('--unrevoke', action='append', metavar='TOKEN_ID',
                        help='Remove a token identifier from the local revoked list')
    action.add_argument('--clear-revoked', action='store_true',
                        help='Clear the local revoked token list')
    action.add_argument('--sync-once', action='store_true',
                        help='Run one PermissionStore sync and self-heal pass, then exit')
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    table_filter = TABLE_ALIASES[args.table] if args.table else None
    state_dir, token_files = default_token_files(
        config_path=args.config,
        state_dir=args.state_dir,
        restore_state=args.restore_state,
        text_restore_state=args.text_restore_state,
        extra_token_files=args.token_file,
    )
    if args.status:
        print(json.dumps(collect_status(state_dir, token_files, bus_name=args.bus_name),
                         ensure_ascii=False, indent=2))
        return 0
    if args.revoke:
        result = revoke_grants(state_dir, token_files, args.revoke,
                               table_filter=table_filter, bus_name=args.bus_name)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.unrevoke or args.clear_revoked:
        result = unrevoke_grants(state_dir, args.unrevoke or (),
                                 clear_all=args.clear_revoked, table_filter=table_filter)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.sync_once:
        guard = GrantGuard(state_dir, token_files, bus_name=args.bus_name, grace_seconds=args.grace_seconds)
        try:
            healed = guard.sync_and_self_heal()
        finally:
            guard.close()
        print(json.dumps({'synced': True, 'self_healed': healed}))
        return 0
    run_daemon(state_dir, token_files, bus_name=args.bus_name, grace_seconds=args.grace_seconds)
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception as error:
        log_event('native_grant_guard_failed', error_type=type(error).__name__)
        raise SystemExit(1)
