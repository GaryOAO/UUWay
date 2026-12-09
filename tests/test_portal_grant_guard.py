"""Unit and live D-Bus integration tests for Portal grant preservation (#30)."""
import base64
import importlib.util
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
GUARD_SCRIPT = ROOT / 'scripts/uu-native-grant-guard.py'
PROBE_SCRIPT = ROOT / 'scripts/probe-wayland-portal.py'

_guard_spec = importlib.util.spec_from_file_location('uu_native_grant_guard', GUARD_SCRIPT)
guard_mod = importlib.util.module_from_spec(_guard_spec)
_guard_spec.loader.exec_module(guard_mod)

_probe_spec = importlib.util.spec_from_file_location('wayland_portal_probe_guard', PROBE_SCRIPT)
probe_mod = importlib.util.module_from_spec(_probe_spec)
_probe_spec.loader.exec_module(probe_mod)

Gio = GLib = None
HAS_SESSION_DBUS = False
try:
    from gi.repository import Gio as _Gio, GLib as _GLib
    Gio, GLib = _Gio, _GLib
    if os.environ.get('DBUS_SESSION_BUS_ADDRESS'):
        _bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        HAS_SESSION_DBUS = _bus is not None
except Exception:
    HAS_SESSION_DBUS = False


FAKE_STORE_SERVER = r'''
import os
import sys
from gi.repository import Gio, GLib

BUS_NAME = sys.argv[1]
PATH = '/org/freedesktop/impl/portal/PermissionStore'
IFACE = 'org.freedesktop.impl.portal.PermissionStore'
XML = f"""
<node>
  <interface name="{IFACE}">
    <method name="List">
      <arg name="table" type="s" direction="in"/>
      <arg name="ids" type="as" direction="out"/>
    </method>
    <method name="Lookup">
      <arg name="table" type="s" direction="in"/>
      <arg name="id" type="s" direction="in"/>
      <arg name="permissions" type="a{{sas}}" direction="out"/>
      <arg name="data" type="v" direction="out"/>
    </method>
    <method name="Set">
      <arg name="table" type="s" direction="in"/>
      <arg name="create" type="b" direction="in"/>
      <arg name="id" type="s" direction="in"/>
      <arg name="app_permissions" type="a{{sas}}" direction="in"/>
      <arg name="data" type="v" direction="in"/>
    </method>
    <method name="Delete">
      <arg name="table" type="s" direction="in"/>
      <arg name="id" type="s" direction="in"/>
    </method>
    <signal name="Changed">
      <arg name="table" type="s"/>
      <arg name="id" type="s"/>
      <arg name="deleted" type="b"/>
      <arg name="data" type="v"/>
      <arg name="permissions" type="a{{sas}}"/>
    </signal>
  </interface>
</node>
"""

tables = {}
bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
node_info = Gio.DBusNodeInfo.new_for_xml(XML)
iface_info = node_info.lookup_interface(IFACE)


def emit_changed(table, item_id, deleted, inner_data, perms):
    payload = GLib.Variant.new_tuple(
        GLib.Variant('s', table),
        GLib.Variant('s', item_id),
        GLib.Variant('b', deleted),
        GLib.Variant.new_variant(inner_data),
        GLib.Variant('a{sas}', perms),
    )
    bus.emit_signal(None, PATH, IFACE, 'Changed', payload)


def handle_call(connection, sender, object_path, interface_name, method_name, parameters, invocation):
    if method_name == 'List':
        table = parameters.get_child_value(0).get_string()
        ids = sorted(tables.get(table, {}).keys())
        invocation.return_value(GLib.Variant('(as)', (ids,)))
        return
    if method_name == 'Lookup':
        table = parameters.get_child_value(0).get_string()
        item_id = parameters.get_child_value(1).get_string()
        entry = tables.get(table, {}).get(item_id)
        if entry is None:
            invocation.return_dbus_error(
                'org.freedesktop.portal.Error.NotFound', f'No entry for {item_id}')
            return
        perms, inner_data = entry
        reply = GLib.Variant.new_tuple(
            GLib.Variant('a{sas}', perms),
            GLib.Variant.new_variant(inner_data),
        )
        invocation.return_value(reply)
        return
    if method_name == 'Set':
        table = parameters.get_child_value(0).get_string()
        create = parameters.get_child_value(1).get_boolean()
        item_id = parameters.get_child_value(2).get_string()
        perms = parameters.get_child_value(3).unpack()
        inner_data = parameters.get_child_value(4).get_variant()
        if table not in tables:
            if not create:
                invocation.return_dbus_error(
                    'org.freedesktop.portal.Error.NotFound', f'No table {table}')
                return
            tables[table] = {}
        tables[table][item_id] = (perms, inner_data)
        emit_changed(table, item_id, False, inner_data, perms)
        invocation.return_value(GLib.Variant('()', ()))
        return
    if method_name == 'Delete':
        table = parameters.get_child_value(0).get_string()
        item_id = parameters.get_child_value(1).get_string()
        entry = tables.get(table, {}).pop(item_id, None)
        if entry is None:
            invocation.return_dbus_error(
                'org.freedesktop.portal.Error.NotFound', f'No entry for {item_id}')
            return
        _, inner_data = entry
        # Upstream xdg-permission-store emit_deleted: full data, empty permissions.
        emit_changed(table, item_id, True, inner_data, {})
        invocation.return_value(GLib.Variant('()', ()))
        return


bus.register_object(PATH, iface_info, handle_call, None, None)
reply = bus.call_sync(
    'org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
    'RequestName', GLib.Variant('(su)', (BUS_NAME, 0)),
    GLib.VariantType.new('(u)'), Gio.DBusCallFlags.NONE, 3000, None)
if reply.unpack()[0] not in (1, 4):
    raise SystemExit('Failed to own test PermissionStore bus name')
print('READY', flush=True)
GLib.MainLoop().run()
'''


class GrantGuardCacheSecurityTests(unittest.TestCase):
    def test_cache_roundtrip_and_revocation_bounds(self):
        with tempfile.TemporaryDirectory() as temporary:
            state_dir = Path(temporary) / 'state'
            state_dir.mkdir(mode=0o700)
            cache = state_dir / guard_mod.CACHE_FILENAME
            loaded, stamp = guard_mod.load_cache_unlocked(cache)
            self.assertEqual(loaded, {'schema': 1, 'entries': {}, 'revoked': []})
            self.assertIsNone(stamp)

            raw_bytes = b'test-gvariant-payload'
            state = {
                'schema': 1,
                'entries': {
                    'screencast:tok-1': {
                        'table': 'screencast',
                        'id': 'tok-1',
                        'permissions': {'': ['yes']},
                        'data_type': 'ay',
                        'data_b64': base64.b64encode(raw_bytes).decode('ascii'),
                        'source': 'token_file',
                        'updated_at': 123.0,
                    }
                },
                'revoked': ['screencast:old-tok'],
            }
            new_stamp = guard_mod.save_cache_unlocked(cache, state)
            self.assertIsNotNone(new_stamp)
            self.assertEqual(cache.stat().st_mode & 0o777, 0o600)
            roundtrip, loaded_stamp = guard_mod.load_cache_unlocked(cache)
            self.assertEqual(roundtrip, state)
            self.assertEqual(loaded_stamp, new_stamp)
            self.assertTrue(guard_mod.is_revoked(roundtrip, 'screencast', 'old-tok'))
            self.assertFalse(guard_mod.is_revoked(roundtrip, 'remote-desktop', 'old-tok'))

    def test_cache_rejects_symlinks_insecure_permissions_and_bad_schemas(self):
        with tempfile.TemporaryDirectory() as temporary:
            state_dir = Path(temporary) / 'state'
            state_dir.mkdir(mode=0o700)
            cache = state_dir / guard_mod.CACHE_FILENAME
            guard_mod.save_cache_unlocked(cache, guard_mod.empty_state())

            cache.chmod(0o644)
            with self.assertRaises(ValueError):
                guard_mod.load_cache_unlocked(cache)
            with self.assertRaises(ValueError):
                guard_mod.save_cache_unlocked(cache, guard_mod.empty_state())
            cache.chmod(0o600)

            link = state_dir / 'symlink.json'
            link.symlink_to(cache)
            with self.assertRaises(OSError):
                guard_mod.load_cache_unlocked(link)
            with self.assertRaises(ValueError):
                guard_mod.save_cache_unlocked(link, guard_mod.empty_state())

            for bad in ({'schema': 2, 'entries': {}, 'revoked': []},
                        {'schema': 1, 'entries': {}, 'revoked': [], 'extra': 1},
                        {'schema': 1, 'entries': {'other:id': {}}, 'revoked': []}):
                with self.assertRaises(ValueError):
                    guard_mod.save_cache_unlocked(cache, bad)

    def test_offline_revoke_removes_token_files_and_marks_revoked(self):
        with tempfile.TemporaryDirectory() as temporary:
            state_dir = Path(temporary) / 'state'
            state_dir.mkdir(mode=0o700)
            screen_file = state_dir / 'portal-probe.json'
            text_file = state_dir / 'text-portal.json'
            probe_mod.save_restore_token(screen_file, 'screen-uuid-1')
            probe_mod.save_restore_token(text_file, 'text-uuid-1')
            _, token_files = guard_mod.default_token_files(
                state_dir=state_dir, restore_state=screen_file, text_restore_state=text_file)

            result = guard_mod.revoke_grants(state_dir, token_files, ['screen'], client=None)
            self.assertEqual(result['revoked'], [{'table': 'screencast', 'id': 'screen-uuid-1'}])
            self.assertFalse(screen_file.exists())
            self.assertTrue(text_file.exists())
            state, _ = guard_mod.load_cache_unlocked(state_dir / guard_mod.CACHE_FILENAME)
            self.assertTrue(guard_mod.is_revoked(state, 'screencast', 'screen-uuid-1'))
            self.assertFalse(guard_mod.is_revoked(state, 'remote-desktop', 'text-uuid-1'))

            guard_mod.unrevoke_grants(state_dir, ['screen-uuid-1'], table_filter='screencast')
            state, _ = guard_mod.load_cache_unlocked(state_dir / guard_mod.CACHE_FILENAME)
            self.assertFalse(guard_mod.is_revoked(state, 'screencast', 'screen-uuid-1'))


@unittest.skipUnless(HAS_SESSION_DBUS, 'Requires a live session D-Bus and python3-gi')
class LivePermissionStoreGrantGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state_dir = self.root / 'state'
        self.state_dir.mkdir(mode=0o700)
        self.screen_file = self.state_dir / 'portal-probe.json'
        self.text_file = self.state_dir / 'text-portal.json'
        self.bus_name = f'org.uuway.test.PermissionStore.p{os.getpid()}.s{secrets.token_hex(4)}'
        self.server = subprocess.Popen(
            [sys.executable, '-c', FAKE_STORE_SERVER, self.bus_name],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self._stop_server)
        ready = self.server.stdout.readline().strip()
        if ready != 'READY':
            err = self.server.stderr.read()
            self.fail(f'Fake PermissionStore failed to start: {ready!r} / {err}')
        self.client = guard_mod.PermissionStoreClient(bus_name=self.bus_name)
        _, self.token_files = guard_mod.default_token_files(
            state_dir=self.state_dir,
            restore_state=self.screen_file,
            text_restore_state=self.text_file,
        )

    def _stop_server(self):
        if self.server.poll() is None:
            self.server.terminate()
            try:
                self.server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.server.kill()
                self.server.wait(timeout=5)

    @staticmethod
    def pump(seconds):
        context = GLib.MainContext.default()
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            while context.pending():
                context.iteration(False)
            time.sleep(0.005)

    @staticmethod
    def sample_payload(vendor='GNOME', output='HDMI-A-1', raw=b'\x00\x01\xfe\xffbinary-edid'):
        inner = GLib.Variant('(sbaay)', (output, True, [[b for b in raw]]))
        return GLib.Variant('(suv)', (vendor, 1, inner))

    @staticmethod
    def variant_bytes(variant):
        normal = variant.get_normal_form()
        return normal.get_type_string(), normal.get_data_as_bytes().get_data()

    def test_restores_both_tables_byte_for_byte_and_ignores_unrelated_apps(self):
        screen_tok = '11111111-2222-3333-4444-555555555555'
        text_tok = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
        konsole_tok = '99999999-0000-0000-0000-111111111111'
        other_empty_tok = '88888888-0000-0000-0000-222222222222'

        probe_mod.save_restore_token(self.screen_file, screen_tok)
        probe_mod.save_restore_token(self.text_file, text_tok)

        screen_payload = self.sample_payload('GNOME', 'HDMI-A-1')
        text_payload = GLib.Variant('(su)', ('GNOME-RD', 7))
        unrelated_payload = self.sample_payload('KDE', 'DP-2')

        # Mainline GNOME host permissions use empty app_id '', identified via UUWay's token files.
        self.client.set_entry('screencast', screen_tok, {'': ['yes']}, screen_payload)
        self.client.set_entry('remote-desktop', text_tok, {'': ['yes']}, text_payload)
        # Unrelated entries in PermissionStore (Konsole and another anonymous app) must NOT be touched.
        self.client.set_entry('remote-desktop', konsole_tok, {'org.kde.konsole': ['yes']}, unrelated_payload)
        self.client.set_entry('remote-desktop', other_empty_tok, {'': ['yes']}, unrelated_payload)

        guard = guard_mod.GrantGuard(
            self.state_dir, self.token_files, client=self.client,
            bus_name=self.bus_name, grace_seconds=0.08)
        self.addCleanup(guard.close)
        guard.subscribe()
        guard.sync_and_self_heal()

        self.client.delete_entry('screencast', screen_tok)
        self.client.delete_entry('remote-desktop', text_tok)
        self.client.delete_entry('remote-desktop', konsole_tok)
        self.client.delete_entry('remote-desktop', other_empty_tok)

        self.pump(0.25)

        perms_sc, restored_sc = self.client.lookup('screencast', screen_tok)
        self.assertEqual(perms_sc, {'': ['yes']})
        self.assertEqual(self.variant_bytes(restored_sc), self.variant_bytes(screen_payload))

        perms_rd, restored_rd = self.client.lookup('remote-desktop', text_tok)
        self.assertEqual(perms_rd, {'': ['yes']})
        self.assertEqual(self.variant_bytes(restored_rd), self.variant_bytes(text_payload))

        for untouched in (konsole_tok, other_empty_tok):
            with self.assertRaises(GLib.Error) as ctx:
                self.client.lookup('remote-desktop', untouched)
            self.assertTrue(self.client.is_not_found(ctx.exception))

    def test_double_delete_and_registered_uuway_app_id_both_recover(self):
        kde_tok = '22222222-3333-4444-5555-666666666666'
        payload = self.sample_payload('KDE', 'HDMI-A-1', b'\xde\xad\xbe\xef')
        self.client.set_entry('screencast', kde_tok, {'uuway': ['yes']}, payload)

        guard = guard_mod.GrantGuard(
            self.state_dir, self.token_files, client=self.client,
            bus_name=self.bus_name, grace_seconds=0.10)
        self.addCleanup(guard.close)
        guard.subscribe()
        guard.sync_and_self_heal()

        # First delete (SelectSources) + brief recreate + second delete (session close)
        # landing inside the same grace window.
        self.client.delete_entry('screencast', kde_tok)
        self.pump(0.03)
        self.client.set_entry('screencast', kde_tok, {'uuway': ['yes']}, payload)
        self.client.delete_entry('screencast', kde_tok)
        self.pump(0.22)

        perms, restored = self.client.lookup('screencast', kde_tok)
        self.assertEqual(perms, {'uuway': ['yes']})
        self.assertEqual(self.variant_bytes(restored), self.variant_bytes(payload))

    def test_portal_recreate_within_grace_period_cancels_stale_overwrite(self):
        tok = '33333333-4444-5555-6666-777777777777'
        probe_mod.save_restore_token(self.screen_file, tok)
        old_payload = self.sample_payload('GNOME', 'HDMI-A-1', b'old')
        new_payload = self.sample_payload('GNOME', 'DP-1', b'new-updated-by-portal')
        self.client.set_entry('screencast', tok, {'': ['yes']}, old_payload)

        guard = guard_mod.GrantGuard(
            self.state_dir, self.token_files, client=self.client,
            bus_name=self.bus_name, grace_seconds=0.12)
        self.addCleanup(guard.close)
        guard.subscribe()
        guard.sync_and_self_heal()

        # SelectSources deletes old_payload, then Start succeeds and writes new_payload.
        self.client.delete_entry('screencast', tok)
        self.pump(0.03)
        self.client.set_entry('screencast', tok, {'': ['yes']}, new_payload)
        self.pump(0.20)

        _, current = self.client.lookup('screencast', tok)
        self.assertEqual(self.variant_bytes(current), self.variant_bytes(new_payload))

    def test_startup_self_heal_recovers_grant_lost_while_guard_was_offline(self):
        tok = '44444444-5555-6666-7777-888888888888'
        probe_mod.save_restore_token(self.screen_file, tok)
        payload = self.sample_payload('GNOME', 'HDMI-A-1', b'durable')
        self.client.set_entry('screencast', tok, {'': ['yes']}, payload)

        first = guard_mod.GrantGuard(
            self.state_dir, self.token_files, client=self.client, bus_name=self.bus_name)
        first.sync_and_self_heal()
        first.close()

        # Simulate crash while guard is stopped.
        self.client.delete_entry('screencast', tok)
        with self.assertRaises(GLib.Error):
            self.client.lookup('screencast', tok)

        second = guard_mod.GrantGuard(
            self.state_dir, self.token_files, client=self.client, bus_name=self.bus_name)
        self.addCleanup(second.close)
        healed = second.sync_and_self_heal()
        self.assertEqual(healed, 1)
        perms, restored = self.client.lookup('screencast', tok)
        self.assertEqual(perms, {'': ['yes']})
        self.assertEqual(self.variant_bytes(restored), self.variant_bytes(payload))

    def test_revoke_prevents_live_guard_from_restoring_deleted_grant(self):
        tok = '55555555-6666-7777-8888-999999999999'
        probe_mod.save_restore_token(self.screen_file, tok)
        payload = self.sample_payload('KDE', 'HDMI-A-1', b'revoke-me')
        self.client.set_entry('screencast', tok, {'uuway': ['yes']}, payload)

        guard = guard_mod.GrantGuard(
            self.state_dir, self.token_files, client=self.client,
            bus_name=self.bus_name, grace_seconds=0.08)
        self.addCleanup(guard.close)
        guard.subscribe()
        guard.sync_and_self_heal()

        result = guard_mod.revoke_grants(
            self.state_dir, self.token_files, [tok], bus_name=self.bus_name, client=self.client)
        self.assertTrue(any(item['id'] == tok for item in result['revoked']))
        self.assertFalse(self.screen_file.exists())

        # Pump well past the grace period: the live guard must NOT restore the revoked grant.
        self.pump(0.22)
        with self.assertRaises(GLib.Error) as ctx:
            self.client.lookup('screencast', tok)
        self.assertTrue(self.client.is_not_found(ctx.exception))

    def test_probe_snapshot_fallback_restores_on_failure_and_respects_revocation(self):
        tok = '66666666-7777-8888-9999-000000000000'
        probe_mod.save_restore_token(self.screen_file, tok)
        payload = self.sample_payload('GNOME', 'HDMI-A-1', b'probe-fallback')
        self.client.set_entry('screencast', tok, {'': ['yes']}, payload)

        snap = probe_mod.snapshot_portal_grant(
            self.client.bus, 'screencast', tok, self.state_dir, bus_name=self.bus_name)
        self.assertIsNotNone(snap)
        self.client.delete_entry('screencast', tok)
        self.assertTrue(probe_mod.restore_portal_grant(self.client.bus, snap, self.state_dir))
        _, restored = self.client.lookup('screencast', tok)
        self.assertEqual(self.variant_bytes(restored), self.variant_bytes(payload))

        # Already present -> restore_portal_grant does not overwrite.
        self.assertFalse(probe_mod.restore_portal_grant(self.client.bus, snap, self.state_dir))

        # Once revoked, probe fallback must also refuse to resurrect it.
        guard_mod.revoke_grants(
            self.state_dir, self.token_files, [tok], bus_name=self.bus_name, client=self.client)
        self.assertFalse(probe_mod.restore_portal_grant(self.client.bus, snap, self.state_dir))

    def test_daemon_subprocess_notifies_systemd_and_recovers_live_deletions(self):
        tok = '77777777-8888-9999-aaaa-bbbbbbbbbbbb'
        probe_mod.save_restore_token(self.screen_file, tok)
        payload = self.sample_payload('GNOME', 'HDMI-A-1', b'daemon-e2e')
        self.client.set_entry('screencast', tok, {'': ['yes']}, payload)

        config_dir = self.root / 'config'
        config_dir.mkdir(mode=0o700)
        config_path = config_dir / 'native-runtime.json'
        config_path.write_text(json.dumps({
            'schema': 1,
            'prefix': str(self.root / 'prefix'),
            'bundle': str(self.root / 'bundle'),
            'restore_state': str(self.screen_file),
            'state_parent': str(self.state_dir),
            'text_socket': str(self.state_dir / 'text.sock'),
            'cursor_mode': 'metadata',
        }))
        config_path.chmod(0o600)

        notify_path = self.root / 'notify.sock'
        notify_sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        notify_sock.bind(str(notify_path))
        notify_sock.setblocking(False)
        self.addCleanup(notify_sock.close)

        env = dict(os.environ, NOTIFY_SOCKET=str(notify_path))
        daemon = subprocess.Popen(
            [sys.executable, str(GUARD_SCRIPT), '--config', str(config_path),
             '--bus-name', self.bus_name, '--grace-seconds', '0.08'],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: daemon.kill() if daemon.poll() is None else None)

        messages = []
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                messages.append(notify_sock.recv(4096).decode('ascii', errors='replace'))
                if any('READY=1' in msg for msg in messages):
                    break
            except BlockingIOError:
                time.sleep(0.02)
        self.assertTrue(any('READY=1' in msg for msg in messages), messages)

        self.client.delete_entry('screencast', tok)
        restored = None
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            try:
                _, restored = self.client.lookup('screencast', tok)
                break
            except GLib.Error:
                time.sleep(0.04)
        self.assertIsNotNone(restored)
        self.assertEqual(self.variant_bytes(restored), self.variant_bytes(payload))

        status = subprocess.run(
            [sys.executable, str(GUARD_SCRIPT), '--config', str(config_path),
             '--bus-name', self.bus_name, '--status'],
            capture_output=True, text=True, check=True, timeout=5)
        parsed = json.loads(status.stdout)
        self.assertEqual(parsed['cached_count'], 1)
        self.assertTrue(parsed['permission_store_reachable'])

        daemon.send_signal(signal.SIGTERM)
        self.assertEqual(daemon.wait(timeout=5), 0)
        while True:
            try:
                messages.append(notify_sock.recv(4096).decode('ascii', errors='replace'))
            except BlockingIOError:
                break
        self.assertTrue(any('STOPPING=1' in msg for msg in messages), messages)


if __name__ == '__main__':
    unittest.main()
