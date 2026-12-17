import asyncio
import json
import tempfile
import time
import unittest
from email.utils import formatdate
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

if not __package__:
    import _bootstrap  # noqa: F401

from astrbot_plugin_collectimage.bangumi_sync import BangumiSync
from astrbot_plugin_collectimage.database import Database
from astrbot_plugin_collectimage.main import CollectImagePlugin
from astrbot_plugin_collectimage.web_server import WebServer


BOX = {'box_id': '1', 'character': [{'character': '神尾観鈴', 'work': 'AIR'}]}


class TraceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.plugin = object.__new__(CollectImagePlugin)
        self.plugin.plugin_dir = directory.name
        self.plugin.images_dir = directory.name
        self.plugin.config = {}
        self.plugin.db = Database(directory.name)
        self.addCleanup(self.plugin.db.close)
        self.path = Path(directory.name) / 'art.png'
        Image.new('RGB', (128, 128)).save(self.path)

    async def test_retry_after_and_soft_limits(self):
        response = MagicMock(status=429)
        self.plugin.api_session = MagicMock()
        self.plugin.api_session().post.return_value.__aenter__.return_value = response
        for value, seconds in [('7', 7), ('1.5', 1.5), ('invalid', 0), (formatdate(time.time()+40, usegmt=True), 40)]:
            response.headers = {'Retry-After': value}
            kind, reason, delay = await self.plugin._anime_trace_post_once({})
            self.assertEqual((kind, reason), ('rate_limited', 'HTTP 429'))
            self.assertAlmostEqual(delay, seconds, delta=1.1)
        response.status = 200
        response.json = AsyncMock(return_value={'code': 0, 'data': [{'box_id': 'error'}]})
        self.plugin.config['anime_trace_max_retries'] = 0
        result = await self.plugin.identify_characters(self.path)
        self.assertEqual(result['source'], 'rate_limited')
        self.assertTrue(result['rate_limited'])
        self.assertEqual(self.plugin.get_animetrace_stats()['counters']['rate_limit_box_count'], 1)
        response.json.return_value = {'code': 5, 'message': '服务繁忙'}
        self.assertEqual((await self.plugin._anime_trace_post_once({}))[0], 'rate_limited')
        response.json.return_value = {'code': 0, 'data': [BOX, {'box_id': 'error'}]}
        self.assertEqual((await self.plugin._anime_trace_post_once({}))[1]['data'], [BOX])

    async def test_exponential_retry_stats_and_restart(self):
        self.plugin._anime_trace_post_once = AsyncMock(side_effect=[
            ('rate_limited', 'HTTP 429', 1), ('rate_limited', 'HTTP 429', 20),
            ('retryable', 'timeout', 150), ('ok', {'ai': 'true', 'data': [BOX]}, 0)])
        observed = []

        async def delay(seconds):
            if seconds > 3:
                observed.append((seconds, self.plugin.get_animetrace_stats()['status']))

        with patch('asyncio.sleep', delay), patch('random.uniform', return_value=0.5):
            result = await self.plugin.identify_characters(self.path)
        self.assertEqual(observed, [(6.5, 'retrying'), (20.5, 'retrying'), (90.5, 'retrying')])
        self.assertEqual((result['source'], result['confirmed'], result['ai_detect']), ('animetrace', 1, 'true'))
        self.plugin.db.close()
        self.plugin.db = Database(self.plugin.plugin_dir)
        self.addCleanup(self.plugin.db.close)
        del self.plugin._anime_trace_rt
        stats = self.plugin.get_animetrace_stats()
        self.assertEqual(stats['status'], 'healthy')
        counts = stats['counters']
        self.assertEqual((counts['total_requests'], counts['http_429_count'], counts['retry_count']), (4, 2, 3))
        self.assertEqual((counts['other_error_count'], counts['retry_recovered_count']), (1, 1))
        self.assertEqual(len(stats['hourly']), 24)
        self.assertEqual(sum(hour['requests'] for hour in stats['hourly']), 4)
        self.assertEqual(sum(hour['rate_limited'] for hour in stats['hourly']), 2)

    async def test_empty_without_vlm_and_combined_content(self):
        self.plugin._anime_trace_post_once = AsyncMock(return_value=('ok', {'data': [], 'ai': 'false'}, 0))
        self.plugin._get_provider_id = AsyncMock(side_effect=AssertionError('unexpected provider'))
        result = await self.plugin.identify_characters(self.path, '猜测角色')
        self.plugin._get_provider_id.assert_not_awaited()
        self.assertEqual((result['character'], result['confirmed'], result['source']), ('[]', 0, 'none'))
        self.assertEqual(self.plugin.get_animetrace_stats()['counters']['empty_count'], 1)
        self.plugin.tags_library = {'hair': [{'name': 'gold', 'cn': '金发'}]}
        self.plugin._llm_generate_with_retry = AsyncMock(side_effect=[
            '{"tags":{"hair":["金发"]},"description":"测试"}', 'bad data', '{"hair":["金发"]}', '测试'])
        for count in (1, 4):
            self.assertEqual(await self.plugin._analyze_image_content('provider', 'art'),
                             {'tags': {'hair': ['金发']}, 'description': '测试'})
            self.assertEqual(self.plugin._llm_generate_with_retry.await_count, count)

    async def client(self):
        self.plugin.bangumi_sync = BangumiSync(self.plugin)
        with patch.object(WebServer, '_load_server_secret', return_value=b'key'):
            server = WebServer(self.plugin)
        self.addAsyncCleanup(server.stop)
        client = TestClient(TestServer(server.app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        client.session.cookie_jar.update_cookies({server._cookie_name: server._issue_token()})
        return client

    async def test_cooldown_reset_endpoints(self):
        self.plugin.config['anime_trace_max_retries'] = 0
        self.plugin._anime_trace_post_once = AsyncMock(return_value=('rate_limited', 'HTTP 429', 0))
        await self.plugin.identify_characters(self.path)
        skipped = await self.plugin.identify_characters(self.path)
        self.assertEqual(skipped['source'], 'cooldown')
        self.assertGreater(skipped['cooldown_remaining_s'], 0)
        self.plugin._anime_trace_post_once.assert_awaited_once()
        client = await self.client()
        stats = await (await client.get('/api/animetrace/stats')).json()
        self.assertEqual(stats['status'], 'cooldown')
        for field in ('cooldown_trigger_count', 'cooldown_skipped_count', 'exhausted_count'):
            self.assertEqual(stats['counters'][field], 1)
        url = '/api/animetrace/reset_cooldown'
        stats = await (await client.post(url)).json()
        self.assertFalse(stats['cooldown_active'])
        self.assertEqual(stats['counters']['total_requests'], 1)
        stats = await (await client.post(url, json={'reset_counters': True})).json()
        self.assertFalse(any(stats['counters'].values()))
        self.assertFalse(any(item['requests'] for item in stats['hourly']))

    async def test_upload_reanalyze_and_recognize(self):
        client = await self.client()
        self.plugin._get_provider_id = AsyncMock(return_value=None)
        self.plugin.analyze_image = AsyncMock()
        self.plugin.recognize_character_from_file = AsyncMock(return_value={'all_results': [BOX], 'ai_detect': True})
        data = aiohttp.FormData()
        data.add_field('file', self.path.read_bytes(), filename='image.png')
        uploaded = await (await client.post('/api/images/upload', data=data)).json()
        self.assertTrue(uploaded['success'], uploaded)
        self.plugin.analyze_image.assert_not_awaited()
        image_id = uploaded['image_id']
        url = f'/api/images/{image_id}'
        original = self.plugin.db.get_image_by_id(image_id)
        self.assertEqual((original['confirmed'], original['ai_detect']), (1, 'true'))
        self.plugin.reanalyze_image = AsyncMock(return_value=dict(character='其他', tags={}, description='描述'))
        self.assertEqual((await client.post(url+'/reanalyze')).status, 200)
        self.plugin.recognize_character_from_file.return_value = {'all_results': [], 'source': 'cooldown',
                                                                 'cooldown_remaining_s': 42}
        result = await (await client.post(url+'/recognize_character')).json()
        self.assertEqual((result['source'], result['rate_limited'], result['cooldown_remaining_s']),
                         ('cooldown', True, 42))
        current = self.plugin.db.get_image_by_id(image_id)
        self.assertEqual(current['character'], original['character'])
        self.assertEqual(current['description'], '描述')
        self.plugin.db.add_alias('character', '神尾観鈴', 'Misuzu')
        page = await (await client.get('/api/images/search?keyword=misuzu&ai_detect=true&sort=random')).json()
        self.assertEqual((page['total'], len(page['matched_entities'])), (1, 1))
        self.assertEqual(page['matched_entities'][0]['type'], 'character')
        self.assertIn('Misuzu', page['matched_entities'][0]['matched_aliases'])
        stats = await (await client.get('/api/stats')).json()
        self.assertEqual(stats['top_works'], [{'name': 'AIR', 'count': 1}])
        self.assertEqual(stats['ai_count'], 1)
        self.assertIn('animetrace', stats)
        self.plugin.recognize_character_from_file.return_value = {'all_results': [dict(BOX, not_confident=True)]}
        self.assertEqual((await client.post(url+'/recognize_character')).status, 200)
        current = self.plugin.db.get_image_by_id(image_id)
        self.assertEqual((current['confirmed'], current['ai_detect']), (0, 'false'))

    async def test_thumb_etag_and_eviction(self):
        client = await self.client()
        self.plugin.config['thumbnail_cache_size'] = 1
        cache = self.path.parent / 'thumbs'
        cache.mkdir()
        with patch('astrbot_plugin_collectimage.web_server.THUMBNAIL_CACHE_DIR', cache):
            url = '/images/art.png?size=thumb'
            first = await client.get(url)
            self.assertEqual(first.status, 200)
            cached = next(cache.glob('*.jpg'))
            response = await client.get(url, headers={'If-None-Match': first.headers['ETag']})
            self.assertEqual(response.status, 304)
            (self.path.parent / 'other.png').write_bytes(self.path.read_bytes())
            self.assertEqual((await client.get('/images/other.png?size=thumb')).status, 200)
            self.assertFalse(cached.exists())
            self.assertEqual(len(list(cache.glob('*.jpg'))), 1)

    async def test_session_lifecycle(self):
        self.plugin.bangumi_sync = BangumiSync(self.plugin)
        self.plugin._init_task = self.plugin._worker_task = self.plugin._sync_scheduler = None
        self.plugin.web_server = None
        first, second = self.plugin.api_session(), self.plugin.download_session()
        self.assertIs(first, self.plugin.api_session())
        self.assertIsNot(first, second)
        await self.plugin.terminate()
        self.assertTrue(first.closed and second.closed)

    async def test_queue_state_on_cancel(self):
        entered = asyncio.Event()

        async def blocked(fields):
            entered.set()
            await asyncio.Event().wait()

        self.plugin._anime_trace_post_once = blocked
        active = asyncio.create_task(self.plugin.recognize_character(image_base64='a'))
        await entered.wait()
        waiting = asyncio.create_task(self.plugin.recognize_character(image_base64='b'))
        await asyncio.sleep(0)
        self.assertEqual(self.plugin.get_animetrace_stats()['queue_depth'], 1)
        waiting.cancel()
        active.cancel()
        await asyncio.gather(waiting, active, return_exceptions=True)
        self.assertEqual(self.plugin.get_animetrace_stats()['queue_depth'], 0)
        self.assertFalse(self.plugin._anime_trace_state()['lock'].locked())

    async def test_sync_and_alias_routes(self):
        client = await self.client()
        sync = self.plugin.bangumi_sync
        sync._metadata = AsyncMock(return_value=dict(name='dump-test.zip', digest='hash', size=80,
                                                     checked=123, updated_at='date', browser_download_url='url'))
        response = await client.post('/api/aliases', json=dict(original_name='神尾観鈴', alias='Misuzu',
                                                              source='bangumi'))
        self.assertTrue((await response.json())['success'])
        status = await (await client.post('/api/aliases/sync/check')).json()
        self.assertEqual((status['remote_version'], status['manual_alias_count']), ('dump-test.zip', 1))
        self.assertTrue(status['update_available'])
        result = await (await client.get('/api/aliases/resolve?q=misuzu')).json()
        self.assertEqual(result['matched_entities'][0]['original_name'], '神尾観鈴')
        page = await (await client.get('/api/aliases?type=character&source=manual&search=misu')).json()
        self.assertEqual((page['total'], page['manual_count'], page['bangumi_count']), (1, 1, 0))
        sync._metadata = asyncio.Event().wait
        status = await (await client.post('/api/aliases/sync/start', json={'force': True})).json()
        self.assertTrue(status['running'])
        status = await (await client.post('/api/aliases/sync/stop')).json()
        self.assertFalse(status['running'])
        self.assertEqual(status['phase'], 'idle')

    def test_config_boundaries(self):
        schema = WebServer._load_config_schema()
        for key, maximum in [('anime_trace_max_retries', 8), ('phash_threshold', 128)]:
            for value in (0, maximum):
                self.assertEqual(WebServer._validate_config_value(key, value, schema[key]), value)
            for value in (-1, maximum + 1):
                with self.assertRaises(ValueError):
                    WebServer._validate_config_value(key, value, schema[key])
        for key in ('enable_llm_tools', 'bangumi_sync_enabled', 'bangumi_sync_interval_hours',
                    'bangumi_archive_meta_url'):
            WebServer._validate_config_value(key, schema[key]['default'], schema[key])
