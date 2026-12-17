import asyncio
import hashlib
import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

if not __package__:
    import _bootstrap  # noqa: F401

from astrbot_plugin_collectimage.bangumi_sync import BangumiSync, parse_aliases
from astrbot_plugin_collectimage.database import Database
from astrbot_plugin_collectimage.main import CollectImagePlugin


CHARACTER = dict(name=' Original ', infobox='''{{Infobox Crt
|简体中文名= 中文
|别名={
[罗马字|Name]
[昵称]
[\u200bName]
[Original]
}
|CV=Voice
|引用来源={
[anidb.net]
}
|第二中文名=A &amp; B
}}''')
SUBJECT = dict(name='千恋＊万花', name_cn='千恋万花', type=4, nsfw=True,
               infobox='|中文名=千恋万花\n|别名={\n[英文名|Senren Banka]\n}\n|引用来源={[anidb.net]}')


def make_archive(zip64=False, bad_line=False):
    buffer = io.BytesIO()
    with patch.object(zipfile, 'ZIP64_LIMIT', 10 if zip64 else zipfile.ZIP64_LIMIT):
        with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('other.bin', os.urandom(80000))
            archive.writestr('subject.jsonlines', b'bad' if bad_line else json.dumps(SUBJECT).encode())
            archive.writestr('character.jsonlines', (json.dumps(CHARACTER) + '\n') * 3)
    return buffer.getvalue()


class Response:
    def __init__(self, data, status, wait=None):
        self.status = status
        self.headers = {}
        self.data = data
        self.wait = wait
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def raise_for_status(self):
        if self.status >= 400:
            raise ValueError(self.status)

    async def json(self, **kwargs):
        return self.data

    async def readexactly(self, size):
        if len(self.data) < size:
            raise EOFError()
        return self.data[:size]

    async def iter_chunked(self, size):
        if self.wait:
            self.wait.set()
            await asyncio.Event().wait()
        for offset in range(0, len(self.data), 23):
            yield self.data[offset:offset+23]


class Mirror:
    def __init__(self, data, supports_range=True):
        self.data = data
        self.supports_range = supports_range
        self.requests = []
        self.wait = None
        self.metadata = dict(name='dump-test.zip', browser_download_url='https://mirror/archive.zip',
                             digest='sha256:' + hashlib.sha256(data).hexdigest(), size=len(data), updated_at='today')

    def get(self, url, headers=None, **kwargs):
        if url != self.metadata['browser_download_url']:
            return Response(self.metadata, 200)
        requested = (headers or {}).get('Range')
        self.requests.append(requested)
        if requested and self.supports_range:
            start, end = map(int, requested.removeprefix('bytes=').split('-'))
            return Response(self.data[start:end+1], 206, self.wait)
        return Response(self.data, 200, self.wait)


class BangumiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.plugin = object.__new__(CollectImagePlugin)
        self.plugin.plugin_dir = directory.name
        self.db = self.plugin.db = Database(directory.name)
        self.addCleanup(self.db.close)
        self.plugin.config = {}
        self.plugin.api_session = lambda: self.mirror
        self.sync = BangumiSync(self.plugin)
        self.db.add_alias('character', 'Original', '中文')
        self.db.add_alias('character', 'Old', '旧', source='bangumi')

    def test_fields(self):
        self.assertEqual([item[2] for item in parse_aliases(CHARACTER, 'character')],
                         ['中文', 'Name', '昵称', 'A & B'])
        self.assertEqual([item[2] for item in parse_aliases(SUBJECT, 'work')], ['千恋万花', 'Senren Banka'])
        self.assertEqual(parse_aliases(dict(SUBJECT, type=6), 'work'), [])
        self.assertEqual(parse_aliases(dict(CHARACTER, infobox='|昵称=' + 'x'*121), 'character'), [])

    async def test_range_zip_and_zip64(self):
        for zip64 in (False, True):
            self.mirror = Mirror(make_archive(zip64))
            await self.sync.start(check_only=True)
            self.assertTrue((await self.sync.status())['update_available'])
            self.assertEqual(self.mirror.requests, [])
            await self.sync.start()
            status = await self.sync.status()
            self.assertEqual(status['phase'], 'completed', status)
            self.assertEqual(status['processed_characters'], 3)
            self.assertEqual(status['processed_subjects'], 1)
            self.assertEqual(status['manual_alias_count'], 1)
            self.assertEqual(status['bangumi_alias_count'], 5)
            self.assertEqual(self.db.alias_page(source='manual')['aliases'][0]['alias'], '中文')
            self.assertFalse(self.db.search_alias('旧'))
            self.assertNotIn(None, self.mirror.requests)
            size = len(self.mirror.data)
            self.assertEqual(self.mirror.requests[0], f'bytes={size-65536}-{size-1}')
            self.assertFalse((await BangumiSync(self.plugin).status())['update_available'])
            self.mirror.requests.clear()
            await self.sync.start()
            self.assertFalse(self.mirror.requests)

    async def test_unsupported_range_and_cleanup(self):
        self.mirror = Mirror(make_archive(), False)
        await self.sync.start()
        self.assertEqual((await self.sync.status())['phase'], 'completed')
        self.assertIn(None, self.mirror.requests)
        self.assertFalse(list((Path(self.plugin.plugin_dir) / 'temp').iterdir()))

    async def test_broken_second_entry_preserves_prior_data(self):
        self.mirror = Mirror(make_archive(bad_line=True))
        await self.sync.start()
        self.assertEqual((await self.sync.status())['phase'], 'error')
        self.assertEqual(self.db.get_alias_count(), 2)
        self.assertEqual(self.db.get_meta('bangumi_local'), {})
        self.assertTrue(self.db.search_alias('旧'))
        self.assertFalse(self.db.search_alias('昵称'))

    async def test_stop_during_download(self):
        self.mirror = Mirror(make_archive())
        self.mirror.wait = asyncio.Event()
        task = self.sync.start()
        self.assertIs(task, self.sync.start())
        await asyncio.wait_for(self.mirror.wait.wait(), 3)
        await self.sync.stop()
        self.assertFalse(self.sync.running)
        self.assertEqual((await self.sync.status())['phase'], 'idle')
        self.assertEqual(self.db.get_alias_count(), 2)
        self.assertTrue(self.db.search_alias('旧'))

    async def test_cancel_at_publication_rolls_back_aliases_and_version(self):
        self.db.prepare_stage()
        self.db.stage_aliases([('character', 'New', '新')])
        self.sync.stopped.set()
        with self.assertRaises(InterruptedError):
            self.db.publish_stage({'name': 'new'}, self.sync.stopped)
        self.assertEqual(self.db.get_meta('bangumi_local'), {})
        self.assertEqual(self.db.get_alias_count('manual'), 1)
        self.assertTrue(self.db.search_alias('旧'))
        self.assertFalse(self.db.search_alias('新'))

    async def test_crc_failure_keeps_existing_aliases(self):
        data = bytearray(make_archive())
        offset = data.rfind(b'PK\x01\x02')
        data[offset + 16] ^= 1
        self.mirror = Mirror(bytes(data))
        await self.sync.start()
        self.assertEqual((await self.sync.status())['phase'], 'error')
        self.assertEqual(self.db.get_alias_count(), 2)
        self.assertTrue(self.db.search_alias('旧'))

    async def test_local_import_batches_and_manual_promotion(self):
        path = Path(self.plugin.plugin_dir) / 'aliases.json'
        path.write_text(json.dumps({'character': {'Original': ['中文']+[f'name{i}' for i in range(5001)]}}),
                        encoding='utf8')
        state = {}
        imported = await asyncio.to_thread(self.db.import_alias_file, path, state)
        self.assertEqual(imported, 5001)
        self.assertEqual(state['processed'], 5002)
        self.assertTrue(self.db.add_alias('character', 'Original', 'name0'))
        self.mirror = Mirror(make_archive())
        await self.sync.start()
        self.assertEqual(self.db.get_alias_count('manual'), 2)
