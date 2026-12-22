import json
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from datetime import datetime
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import sync


def item(bv):
    return dict(bvid=bv, owner={'name': '测试'}, title='标题:1/2', pubdate=1700000000,
                state=0, rights=dict(pay=0, download=1), is_upower_exclusive=False,
                videos=1, pages=[dict(page=1, duration=2)])


class WorkerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.enterContext(patch.object(sync, 'STATE', self.tmp))
        self.enterContext(patch.object(sync, 'ROOT', self.tmp / 'rw'))
        self.listing = self.enterContext(patch.object(sync, 'uploads', return_value=['a', 'b', 'c']))
        self.detail = self.enterContext(patch.object(sync, 'details', side_effect=item))
        self.save = self.enterContext(patch.object(sync, 'download'))
        self.state = self.tmp / '1.json'

    def test_optional_cookiefile_is_domain_scoped(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        with patch.object(sync, 'STATE', Path(temp.name)):
            path = Path(sync.write_cookiefile('SESSDATA=secret; bili_jct=csrf'))
            content = path.read_text(encoding='utf-8')
            self.assertIn('.bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\tsecret', content)
            self.assertIn('.bilibili.com\tTRUE\t/\tTRUE\t0\tbili_jct\tcsrf', content)
            self.assertNotIn('other.example', content)

    def test_uid_env(self):
        with patch.dict('os.environ', {'BILIBILI_UP_UIDS': '946974, https://space.bilibili.com/123456/'}):
            self.assertEqual(sync.settings()[0], ['946974', '123456'])
        with patch.dict('os.environ', {'BILIBILI_UP_UIDS': '   '}):
            self.assertEqual(sync.settings()[0], [])

    def test_uid(self):
        self.assertEqual(sync.uid('https://space.bilibili.com/123/video?x=1'), '123')
        for bad in ('0', '../1', '123abc', 'https://other/123'):
            with self.assertRaises(ValueError):
                sync.uid(bad)

    def test_paid(self):
        for flag in ('is_upower_exclusive', 'is_upower_preview', 'is_upower_exclusive_with_qa', 'is_chargeable_season'):
            self.assertTrue(sync.restricted({**item('a'), flag: True}))
        for flag in ('pay', 'ugc_pay', 'ugc_pay_preview', 'arc_pay'):
            info = item('a')
            info['rights'][flag] = 1
            self.assertTrue(sync.restricted(info))
        info = item('a')
        del info['is_upower_exclusive']
        with self.assertRaises(ValueError):
            sync.restricted(info)

    def test_latest_free_then_only_new(self):
        self.detail.side_effect = lambda bv: dict(item(bv), is_upower_exclusive=bv == 'a')
        sync.sync_user('1', 1, False)
        self.save.assert_called_once_with('1', item('b'))
        self.save.reset_mock()
        sync.sync_user('1', 1, False)
        self.save.assert_not_called()
        self.listing.return_value = ['e', 'd', 'b', 'c']
        sync.sync_user('1', 1, False)
        self.assertEqual([x.args[1]['bvid'] for x in self.save.call_args_list], ['e', 'd'])

    def test_no_backfill_and_preview(self):
        sync.sync_user('1', 1, True)
        self.assertFalse(self.state.exists())
        sync.sync_user('1', 0, False)
        self.save.assert_not_called()
        self.listing.return_value = ['d', 'a']
        sync.sync_user('1', 0, False)
        self.save.assert_called_once_with('1', item('d'))

    def test_failure_and_retry(self):
        self.save.side_effect = IOError('disk')
        with self.assertLogs('bili', 'ERROR'):
            self.assertFalse(sync.sync_user('1', 1, False))
        self.assertEqual(json.loads(self.state.read_text())['pending'], {'a': 0})
        prev = self.state.read_bytes()
        self.listing.side_effect = RuntimeError('412')
        with self.assertLogs('bili', 'ERROR'):
            self.assertFalse(sync.sync_user('1', 1, False))
        self.assertEqual(prev, self.state.read_bytes())
        self.listing.side_effect = self.save.side_effect = None
        self.assertTrue(sync.sync_user('1', 1, False))
        self.assertEqual(self.save.call_count, 2)
        self.assertFalse(json.loads(self.state.read_text())['pending'])

    def test_daily(self):
        tz = ZoneInfo('Asia/Shanghai')
        at = '03:00'
        a = datetime(2026, 1, 1, 2, 59, tzinfo=tz)
        b = a.replace(hour=3, minute=0)
        self.assertNotEqual(sync.slot(a, at), sync.slot(b, at))
        self.assertEqual(sync.slot(b, at), sync.slot(a.replace(day=2), at))
        config = (['1', '2'], 1, at, tz)
        for _ in range(2):
            sync.run('serve', [], config)
        self.assertEqual(self.listing.call_count, 2)
        sync.run('serve', ['1', '2', '3'], config)
        self.assertEqual(self.listing.call_count, 3)


class MediaTest(unittest.TestCase):
    def test_local_download_and_merge(self):
        # Serve our own test pattern and tone. Only Bili's metadata extraction is mocked.
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        self.enterContext(patch.object(sync, 'ROOT', folder / 'rw'))
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=size=160x90:duration=2',
                        '-f', 'lavfi', '-i', 'sine=duration=2', '-map', '0:v', '-c:v', 'libx264',
                        str(folder / 'test.mp4'), '-map', '1:a', '-c:a', 'aac', str(folder / 'test.m4a')], check=True)
        handler = partial(SimpleHTTPRequestHandler, directory=str(folder))
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f'http://127.0.0.1:{server.server_port}/test.'
        bv = 'BV1234567890'
        data = item(bv)
        data.update(videos=2, pages=[dict(page=n, duration=2) for n in (1, 2)])
        def extract(self, url):
            return dict(id=bv, title='sample', formats=[
                dict(format_id='v', url=base+'mp4', ext='mp4', vcodec='h264', acodec='none'),
                dict(format_id='a', url=base+'m4a', ext='m4a', vcodec='none', acodec='aac')])
        with patch('yt_dlp.extractor.bilibili.BiliBiliIE._real_extract', extract):
            sync.download('1', data)
            files = list((sync.ROOT / '1').glob('*.mp4'))
            self.assertEqual(len(files), 2)
            self.assertTrue(all('标题_1_2' in p.name for p in files))
            with self.assertRaises(ValueError):
                sync.verify(files[0], 60)
            with patch.object(sync.YoutubeDL, 'extract_info', side_effect=AssertionError('重复下载')):
                sync.download('1', data)

    def test_space_stops_at_one_page(self):
        videos = [dict(bvid=f'BV{i:010d}') for i in range(30)]
        page = patch.object(sync, 'upload_page', return_value={'list': {'vlist': videos}})
        with (patch.object(sync, 'visitor_session', return_value=('anon', 'wbi')),
              page as fetch):
            self.assertEqual(len(sync.uploads('123', set())), 30)
            fetch.assert_called_once_with('123', 1, 'anon', 'wbi')

    def test_uploads_falls_back_when_wbi_is_blocked(self):
        bv = 'BV1234567890'
        with (patch.object(sync, 'visitor_session', return_value=('anon', 'key')),
              patch.object(sync, 'upload_page', side_effect=RuntimeError('投稿列表接口失败: -352')),
              patch.object(sync, 'dynamic_uploads', return_value=[bv]) as dynamic,
              patch.object(sync, 'archive_search_uploads') as archive,
              self.assertLogs('bili', 'WARNING')):
            self.assertEqual(sync.uploads('123', set()), [bv])
        dynamic.assert_called_once_with('123', 'anon')
        archive.assert_not_called()

    def test_uploads_falls_back_to_public_browser(self):
        bv = 'BV1234567890'
        with (patch.object(sync, 'visitor_session', side_effect=RuntimeError('412')),
              patch.object(sync, 'dynamic_uploads', side_effect=RuntimeError('-352')),
              patch.object(sync, 'archive_search_uploads', side_effect=RuntimeError('412')),
              patch.object(sync, 'browser_uploads', return_value=[bv]) as browser,
              self.assertLogs('bili', 'WARNING')):
            self.assertEqual(sync.uploads('123', set()), [bv])
        browser.assert_called_once_with('123')

    def test_dynamic_feed_filters_non_video_and_pinned_items(self):
        def post(bv, kind='DYNAMIC_TYPE_AV', tag=None):
            return {'type': kind, 'modules': {
                'module_tag': {'text': tag} if tag else None,
                'module_dynamic': {'major': {'archive': {'bvid': bv}}},
            }}
        payload = {'code': 0, 'data': {'items': [
            post('BV1234567890'), post('BV1234567891', tag='置顶'),
            post('BV1234567892', kind='DYNAMIC_TYPE_DRAW'),
        ]}}
        with patch.object(sync, 'request_json', return_value=payload):
            self.assertEqual(sync.dynamic_uploads('123'), ['BV1234567890'])

    def test_failure_backoff_and_legacy_schedule_migration(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        state_dir = Path(temp.name)
        (state_dir / 'schedule.json').write_text(
            json.dumps({'1': 'Asia/Shanghai/2026-12-17/03:00'}), encoding='utf-8')
        config = (['1'], 1, '03:00', ZoneInfo('Asia/Shanghai'))
        clock = SimpleNamespace(time=lambda: current[0])
        current = [100000]
        with (patch.object(sync, 'STATE', state_dir),
              patch.object(sync, 'sync_user', side_effect=[False, True]) as worker,
              patch.object(sync, 'time', clock)):
            self.assertFalse(sync.run('serve', [], config))
            saved = json.loads((state_dir / 'schedule.json').read_text(encoding='utf-8'))
            self.assertEqual(saved['failures'], {'1': 1})
            current[0] = 100100
            self.assertTrue(sync.run('serve', [], config))
            self.assertEqual(worker.call_count, 1)
            current[0] = 100901
            self.assertTrue(sync.run('serve', [], config))
            self.assertEqual(worker.call_count, 2)
            self.assertFalse(json.loads((state_dir / 'schedule.json').read_text())['failures'])

    def test_space_pages_until_checkpoint(self):
        first = [dict(bvid=f'BV{i:010d}') for i in range(30)]
        second = [dict(bvid='BV9999999999')]
        with (patch.object(sync, 'visitor_session', return_value=('anon', 'wbi')),
              patch.object(sync, 'upload_page', side_effect=[{'list': {'vlist': first}},
                                                             {'list': {'vlist': second}}]) as fetch):
            result = sync.uploads('123', {'BV9999999999'})
            self.assertEqual(len(result), 31)
            self.assertEqual(fetch.call_count, 2)


