"""Account selection never reads or mutates a different user's configuration."""
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from steam_library_core import ACCOUNT_BASE, SteamError, SteamLibrary
from steam_modern import DesktopApi
from steam_web import Organizer, Handler, CSRF_TOKEN
from tests.test_steam_organizer import make_steam_root, collection_record


A, B = '76561198000000001', '76561198000000002'


class AccountTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = make_steam_root(Path(temp.name) / 'Steam')
        self.login = self.root / 'config/loginusers.vdf'
        self.paths = {}
        for steamid, appid in ((A, 101), (B, 202)):
            folder = self.root / 'userdata' / str(int(steamid) - ACCOUNT_BASE) / 'config'
            (folder / 'librarycache').mkdir(parents=True, exist_ok=True)
            (folder / 'librarycache' / f'{appid}.json').write_text('{}')
            cloud = folder / 'cloudstorage/cloud-storage-namespace-1.json'
            cloud.parent.mkdir()
            cloud.write_text(json.dumps([collection_record('user-collections.manual', steamid, [appid])]))
            self.paths[steamid] = cloud
        self.write_login(A)
        self.organizer = Organizer(self.root)
        self.organizer.library.resolve_account()
        self.organizer.game_manager.storage = Path(temp.name) / 'workspaces'
        self.metadata = mock.patch.object(SteamLibrary, 'appinfo', return_value={
            101: {'name': 'Alpha', 'type': 'game'}, 202: {'name': 'Beta', 'type': 'game'},
        })
        self.metadata.start()
        self.addCleanup(self.metadata.stop)
        running = mock.patch('steam_web.steam_running', return_value=False)
        running.start()
        self.addCleanup(running.stop)

    def write_login(self, recent):
        # Compact formatting, Unicode, quoted braces and escaped quotes are valid.
        names = {A: '主号 {收藏} "小蓝"', B: '<img src=x onerror=alert(1)>'}
        self.login.write_text('"users" { ' + ' '.join(
            f'"{sid}" {{ "PersonaName" {json.dumps(name, ensure_ascii=False)} '
            f'"MostRecent" "{int(sid == recent)}" }}' for sid, name in names.items()
        ) + ' }', encoding='utf-8')

    def plan(self):
        return self.organizer.make_plan(['initial'], 3)

    def test_lists_nicknames_without_changing_selection(self):
        accounts = self.organizer.library.accounts()
        self.assertEqual(accounts[0]['nickname'], '主号 {收藏} "小蓝"')
        self.assertEqual([a['steamid64'] for a in accounts], [A, B])
        self.assertEqual(self.organizer.library.steamid64, A)

    def test_pin_survives_recent_login_changes_and_language_switch(self):
        self.organizer.set_account(B)
        self.write_login(A)
        self.organizer.library.resolve_account()
        self.organizer.set_language('english')
        self.assertEqual(self.organizer.library.steamid64, B)
        self.assertEqual(self.organizer.library.cached_appids(), {202})

    def test_initial_choice_is_also_pinned(self):
        self.write_login(B)
        self.organizer.library.resolve_account()
        self.assertEqual(self.organizer.library.steamid64, A)

    def test_switch_discards_all_previous_account_plans_and_caches(self):
        old = self.plan()
        importer = self.organizer.local_games
        self.organizer.session_games = {999: {'name': 'A only'}}
        self.organizer.game_manager.games = {'old': {}}
        self.organizer.game_manager.publish_plan = {'id': 'A'}
        self.organizer.artwork.matches['old'] = {}
        self.organizer.artwork.plans['old'] = {}
        self.organizer.set_account(B)
        self.assertFalse(self.organizer.session_games)
        self.assertFalse(self.organizer.plan)
        self.assertFalse(self.organizer.plans)
        self.assertFalse(self.organizer.game_manager.games)
        self.assertIsNone(self.organizer.game_manager.publish_plan)
        self.assertFalse(self.organizer.artwork.matches)
        self.assertFalse(self.organizer.artwork.plans)
        self.assertIsNot(self.organizer.local_games, importer)
        with self.assertRaisesRegex(SteamError, '失效'):
            self.organizer.apply(old['plan_id'], [g['id'] for g in old['groups']])

    def test_apply_and_restore_touch_only_the_selected_account(self):
        a_before = self.paths[A].read_bytes()
        b_before = self.paths[B].read_bytes()
        self.organizer.set_account(B)
        new = self.plan()
        self.assertEqual({i for g in new['groups'] for i in g['appids']}, {202})
        result = self.organizer.apply(new['plan_id'], [g['id'] for g in new['groups']])
        self.assertEqual(Path(result['backup']).parent, self.paths[B].parent)
        self.assertNotEqual(self.paths[B].read_bytes(), b_before)
        self.assertEqual(self.paths[A].read_bytes(), a_before)
        self.organizer.restore()
        self.assertEqual(self.paths[B].read_bytes(), b_before)
        self.assertEqual(self.paths[A].read_bytes(), a_before)

    def test_invalid_selection_leaves_working_account_and_plan_intact(self):
        old = self.plan()
        for value in (None, {}, '../123', '76561198000000999'):
            with self.subTest(value=value), self.assertRaises(SteamError):
                self.organizer.set_account(value)
            self.assertEqual(self.organizer.library.steamid64, A)
            self.assertIn(old['plan_id'], self.organizer.plans)

    def test_missing_selected_config_stops_instead_of_falling_back(self):
        self.organizer.set_account(B)
        folder = self.paths[B].parent.parent
        folder.rename(folder.with_name('config-away'))
        with self.assertRaisesRegex(SteamError, '未切换到其他账号'):
            self.organizer.library.resolve_account()
        self.assertEqual(self.organizer.library.steamid64, B)

    def test_desktop_switch_returns_fresh_selected_account_state(self):
        result = DesktopApi(self.organizer, Path('unused.log')).select_account({'steamid64': B})
        self.assertEqual(result['steamid64'], B)
        self.assertEqual(result['counts']['library'], 1)
        self.assertEqual(result['collections'][0]['name'], B)
        self.assertEqual(len(result['accounts']), 2)

    def test_an_old_local_import_plan_cannot_write_to_the_new_account(self):
        games = self.root.parent / 'Games'
        games.mkdir()
        (games / 'YuanShen.exe').write_bytes(b'MZ' + b'\0' * 100)
        old = self.organizer.local_games.scan({'roots': [str(games)], 'automatic': False})
        self.assertTrue(old['candidates'])
        self.organizer.set_account(B)
        with self.assertRaises(SteamError):
            self.organizer.local_games.apply({
                'plan_id': old['plan_id'], 'selected': [old['candidates'][0]['id']],
            })
        for path in self.paths.values():
            self.assertFalse((path.parent.parent / 'shortcuts.vdf').exists())

    def test_workspace_location_is_distinct_per_account(self):
        a = self.organizer.game_manager._location()
        self.organizer.set_account(B)
        b = self.organizer.game_manager._location()
        self.assertNotEqual(a, b)
        self.organizer.set_account(A)
        self.assertEqual(a, self.organizer.game_manager._location())

    def test_http_switch_requires_token_and_returns_selected_state(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with mock.patch('steam_web.ORGANIZER', self.organizer):
                def post(token):
                    req = urllib.request.Request(
                        f'http://127.0.0.1:{server.server_port}/api/select-account',
                        data=json.dumps({'steamid64': B}).encode(),
                        headers={'Content-Type': 'application/json', 'X-Steam-Organizer-Token': token},
                    )
                    with urllib.request.urlopen(req, timeout=5) as response:
                        return json.load(response)
                with self.assertRaises(urllib.error.HTTPError) as denied:
                    post('invalid')
                self.assertEqual(denied.exception.code, 403)
                self.assertEqual(self.organizer.library.steamid64, A)
                self.assertEqual(post(CSRF_TOKEN)['steamid64'], B)
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=3)


if __name__ == '__main__':
    unittest.main()
