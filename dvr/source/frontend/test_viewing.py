"""Series promotion, recording folders and persistent live-session lifecycle."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import test_frontend
import html_frontend as hf
from test_frontend import CHANNEL, FakeAPI


class ViewingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.api = FakeAPI()
        self.rules = []
        self.finished = []
        original = self.api.rows
        self.api.rows = lambda path, **kw: (self.rules if path == 'dvr/autorec/grid' else
                self.finished if path == 'dvr/entry/grid_finished' else original(path, **kw))
        self.menu = hf.native.Menu(self.api)
        self.menu.viewing = hf.native.ViewingSettings(self.root / 'viewing.json')
        self.c = hf.Controller(self.menu)
        self.c.standby_file = self.root / 'standby'
        self.c.led = lambda *a: None
        p = patch.object(hf.native, 'when', lambda t: str(t))
        p.start(); self.addCleanup(p.stop)
        p = patch('builtins.print')
        p.start(); self.addCleanup(p.stop)

    def watch(self):
        with self.c.lock:
            self.c._begin('/stream/channel/' + CHANNEL + '?profile=pass', {'name': 'Nine'}, False)
        self.c.live_mode, self.c.live_source = 'relay', 'tuner'

    def test_second_record_promotes_and_third_deduplicates(self):
        self.assertEqual(self.menu.book(self.api.event), 'RECORDING SCHEDULED')
        self.assertEqual(self.menu.book(self.api.event), 'SERIES RECORDING SCHEDULED')
        self.assertEqual(self.menu.book(self.api.event), 'SERIES ALREADY SCHEDULED')
        self.assertEqual([c[0] for c in self.api.calls], ['dvr/entry/create_by_event', 'dvr/autorec/create'])
        conf = json.loads(self.api.calls[-1][1]['conf'])
        self.assertEqual((conf['title'], conf['channel']), ('^News$', CHANNEL))

    def test_broadcast_link_uses_series_endpoint(self):
        event = dict(self.api.event, dvrUuid='b' * 32, serieslinkUri='crid://example/series')
        self.api.call = lambda path, params, post=False: (self.api.calls.append((path, params, post)) or {'uuid': ['c' * 32]})
        self.assertEqual(self.menu.book(event), 'SERIES RECORDING SCHEDULED')
        self.assertEqual(self.api.calls[0][0], 'dvr/autorec/create_by_series')

    def test_existing_rule_deduplicates_after_restart(self):
        self.rules.append({'enabled': True, 'channel': CHANNEL, 'title': '^News$'})
        self.api.event['dvrUuid'] = 'b' * 32
        self.assertEqual(self.menu.book(self.api.event), 'SERIES ALREADY SCHEDULED')
        self.assertEqual(self.api.calls, [])

    def test_failed_series_creation_can_retry(self):
        self.api.event['dvrUuid'] = 'b' * 32
        original = self.api.call
        self.api.call = lambda *a, **kw: {'error': 'rejected'}
        with self.assertRaises(ValueError):
            self.menu.book(self.api.event)
        self.api.call = original
        self.assertEqual(self.menu.book(self.api.event), 'SERIES RECORDING SCHEDULED')

    def test_title_regex_is_literal(self):
        event = dict(self.api.event, title='A (B) + C?', dvrUuid='b' * 32)
        self.menu.book(event)
        conf = json.loads(self.api.calls[0][1]['conf'])
        import re
        self.assertIsNotNone(re.fullmatch(conf['title'], event['title']))
        self.assertIsNone(re.fullmatch(conf['title'], 'A B + C?'))

    def test_settings_toggle_persists_and_defaults_off(self):
        self.menu.enter('settings')
        self.menu.selection = next(i for i, row in enumerate(self.menu.items) if row[1] == 'resume-channel')
        self.assertIn('Off', self.menu.items[self.menu.selection][0])
        self.menu.command('OK')
        self.assertIn('On', self.menu.items[self.menu.selection][0])
        self.assertTrue(hf.native.ViewingSettings(self.menu.viewing.path).data['resume'])

    def test_guide_main_menu_retains_live_session(self):
        self.watch()
        pending = self.c.pending
        self.c.guide_key()
        view = self.c.menu_key()
        self.assertEqual(view['page'], 'home')
        self.assertTrue(view['overlay'])
        self.assertEqual(self.c.pending, pending)
        self.assertFalse(self.c.interrupt.is_set())

    def test_back_from_live_opens_home_without_stopping(self):
        self.watch()
        self.assertTrue(self.c.live_exit())
        self.assertTrue(self.c.overlay)
        self.assertEqual(self.menu.page, 'home')
        self.assertFalse(self.c.interrupt.is_set())

    def test_menu_idle_expires_but_picture_does_not(self):
        self.watch()
        self.c.menu_activity = time.monotonic() - 601
        self.c.maintenance()
        self.assertFalse(self.c.interrupt.is_set())
        self.c.guide_key()
        self.c.menu_activity = time.monotonic() - 601
        self.c.maintenance()
        self.assertTrue(self.c.interrupt.is_set())
        self.assertFalse(self.menu.viewing.data['live'])

    def test_remote_activity_resets_idle_even_after_log_limit(self):
        self.watch()
        self.c.guide_key()
        self.c.menu_activity = time.monotonic() - 601
        self.c.key_logs = 200
        self.c.log_key(40, 'ArrowDown')
        self.c.maintenance()
        self.assertFalse(self.c.interrupt.is_set())

    def test_standby_resume_and_cold_boot_restore_live_channel(self):
        self.menu.viewing.save(resume=True)
        self.watch()
        self.c.power()
        self.c.finish_playback()
        self.assertTrue(self.menu.viewing.data['live'])
        self.c.maintenance()
        self.assertIsNone(self.c.pending)
        self.c.power()
        self.c.maintenance()
        self.assertEqual(self.c.playing['channel'], CHANNEL)
        self.c.finish_playback(preserve_viewing=True)
        menu = hf.native.Menu(self.api)
        menu.viewing = hf.native.ViewingSettings(self.menu.viewing.path)
        booted = hf.Controller(menu)
        booted.maintenance()
        self.assertEqual(booted.playing['channel'], CHANNEL)

    def test_recording_prevents_live_resume(self):
        self.menu.viewing.save(resume=True)
        self.watch()
        self.c._begin('/dvrfile/' + 'b' * 32, {}, False)
        self.c.power()
        self.c.finish_playback()
        self.c.power()
        self.c.maintenance()
        self.assertIsNone(self.c.pending)
        self.assertFalse(self.menu.viewing.data['live'])

    def test_boot_is_awake_with_last_channel_resume_on_or_off(self):
        for resume in (False, True):
            with self.subTest(resume=resume):
                self.menu.viewing.save(resume=resume, live=True, channel=CHANNEL)
                self.c.standby_file.write_text('1\n')
                menu = hf.native.Menu(self.api)
                menu.viewing = hf.native.ViewingSettings(self.menu.viewing.path)
                booted = hf.Controller(menu)
                booted.standby_file = self.c.standby_file
                booted.led = lambda *a: None
                booted.wake_on_startup()
                booted.maintenance()
                self.assertNotIn('standby', booted.view())
                self.assertEqual(booted.pending is not None, resume)
                if resume:
                    self.assertEqual(booted.playing['channel'], CHANNEL)

    def test_resume_waits_for_backend_and_setup(self):
        self.menu.viewing.save(resume=True, live=True, channel=CHANNEL)
        c = hf.Controller(self.menu)
        from types import SimpleNamespace
        c.setup = SimpleNamespace(view=lambda: {'message': 'setup'})
        c.maintenance()
        self.assertIsNone(c.pending)
        c.setup = None
        original = self.api.rows
        self.api.rows = lambda *a, **kw: (_ for _ in ()).throw(OSError('starting'))
        c.maintenance()
        self.assertTrue(c.resume_due)
        self.api.rows = original
        c.resume_retry = 0
        c.maintenance()
        self.assertEqual(c.playing['channel'], CHANNEL)

    def test_disabled_resume_stays_on_menu(self):
        self.menu.viewing.save(live=True, channel=CHANNEL)
        c = hf.Controller(self.menu)
        c.maintenance()
        self.assertIsNone(c.pending)

    def test_show_season_and_episode_navigation(self):
        self.finished = [dict(uuid=f'{n:032x}', disp_title=title, start=n, episode_disp=episode)
                         for n, title, episode in [(1, 'Drama', 'Season 1.Episode 10'),
                            (2, 'Drama', 'Season 1.Episode 2'), (3, 'Drama', 's02.e01'),
                            (4, 'News', ''), (5, 'Daily', 'Episode 231')]]
        self.menu.enter('recordings')
        self.assertEqual([x[1]['show'] for x in self.menu.items], ['Daily', 'Drama', 'News'])
        self.menu.selection = 1
        self.menu.command('OK')
        self.assertEqual([x[0] for x in self.menu.items], ['Season 1', 'Season 2'])
        self.menu.command('OK')
        self.assertTrue(self.menu.items[0][0].startswith('Episode 2'))
        self.assertEqual(self.menu.command('OK'), '/dvrfile/' + f'{2:032x}')
        self.menu.command('BACK')
        self.menu.command('BACK')
        self.menu.selection = 0
        self.menu.command('OK')
        self.assertTrue(self.menu.items[0][0].startswith('Episode 231'))

    def test_unseasoned_entries_remain_accessible_with_seasons(self):
        rows = [{'uuid': 'a' * 32, 'title': 'Show', 'start': 1, 'seasonNumber': 2, 'episodeNumber': 1},
                {'uuid': 'b' * 32, 'title': 'Show', 'start': 2}]
        items = hf.native.recording_items(rows, {'show': 'Show'})
        self.assertEqual(items[0][0], 'Season 2')
        self.assertEqual(items[1][1]['uuid'], 'b' * 32)

    def test_folder_is_not_deletable(self):
        self.finished = [{'uuid': 'a' * 32, 'title': 'Show', 'start': 1}]
        self.menu.enter('recordings')
        self.c.delete_key(self.c.revision)
        self.assertEqual(self.menu.page, 'recordings')
        self.assertEqual(self.api.calls, [])


if __name__ == '__main__':
    unittest.main()
