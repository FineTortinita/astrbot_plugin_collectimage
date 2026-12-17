import asyncio
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

if not __package__:
    import _bootstrap  # noqa: F401

from astrbot_plugin_collectimage.cjk_normalizer import (
    extract_name_variants, normalize_cjk_text, normalize_compact_key,
)
from astrbot_plugin_collectimage.database import Database
from astrbot_plugin_collectimage.main import CollectImagePlugin


class NormalizationTests(unittest.TestCase):
    def test_shared_keys(self):
        for left, right in [('豊川祥子', '丰川祥子'), ('樋口円香', '樋口圆香'),
                            ('神尾観铃', '神尾観鈴'), ('神尾観鈴', '神尾观铃'),
                            ('枢木 スザク', '枢木スザク'), ('ヒビキ＝フラメル', 'ヒビキ・フラメル'),
                            ('千恋＊万花', '千恋万花'), ('Ａ\u200bＢＣ', 'abc')]:
            with self.subTest(left=left):
                self.assertEqual(normalize_compact_key(left), normalize_compact_key(right))
        self.assertEqual(normalize_cjk_text('  A\ufeff\t B　 C '), 'a b c')
        self.assertEqual(normalize_compact_key('＊＊'), '**')

    def test_name_variants(self):
        for name, key in [('【オベロン娘】 リュミヴェル', 'リュミヴェル'),
                          ('初音ミク (レーシング)', '初音ミク'), ('CLANNAD -クラナド-', 'clannad'),
                          ('サクラノ刻 -櫻の森の下を歩む-', 'サクラノ刻'),
                          ('ソフィーのアトリエ２ ～不思議な夢の錬金術士～', 'ソフィーのアトリエ2')]:
            self.assertEqual(extract_name_variants(name, 'work')[1], key)


class GalleryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'file.png'
        self.path.touch()
        self.db = Database(temp.name)
        self.addCleanup(self.db.close)
        self.plugin = object.__new__(CollectImagePlugin)
        self.plugin.db = self.db
        self.plugin.config = {'enable_llm_tools': True}

    def insert(self, name, work='', description='', tags=None, ai='false'):
        index = self.db.count_images() + 1
        chars = [{'name': name, 'work': work}] if name else []
        self.assertTrue(self.db.insert_image(str(index), str(self.path), 'file.png', 'g', 's', index,
                                            character=json.dumps(chars), description=description,
                                            tags=tags, ai_detect=ai))
        return self.db.get_image_by_hash(str(index))['id']

    def test_bidirectional_search_update_and_delete(self):
        self.db.add_alias('character', '豊川祥子', '祥子')
        self.db.add_alias('character', '豊川祥子', 'Togawa Sakiko')
        image = self.insert('祥子', 'CLANNAD -クラナド-', tags={'hair': ['长发']}, ai='true')
        for keyword in ('丰川祥子', 'togawa sakiko', '祥子', '长发', 'CLANNAD'):
            self.assertEqual(self.db.search_with_alias(keyword)[1], 1)
        self.assertEqual(self.db.resolve_alias('Togawa Sakiko')['sample_gallery_names'], ['祥子'])
        self.assertTrue(self.db.update_image(image, character='[]', tags={}, description='神尾観鈴'))
        self.assertEqual(self.db.search_with_alias('祥子')[1], 0)
        self.assertEqual(self.db.search_with_alias('神尾观铃')[1], 1)
        self.assertEqual(self.db.count_images(unrecognized=True, ai_detect='true'), 1)
        self.db.update_character(image, '[{"name":"神尾观铃"}]')
        self.db.delete_image(image)
        self.assertEqual(self.db._get_connection().execute('SELECT COUNT(*) FROM image_terms').fetchone()[0], 0)

    def test_short_ascii_and_ranking(self):
        exact = self.insert('W', 'Alpha')
        self.insert('Someone', 'Wonder', 'W')
        self.assertEqual([x['id'] for x in self.db.search_all_random_with_alias('w', 10)], [exact])
        self.assertEqual(self.db.search_with_alias('work')[1], 0)
        self.assertEqual(self.db.search_with_alias('cc')[1], 0)
        self.insert('Alpha Prime')
        self.insert('', description='alpha')
        matches, count = self.db.search_with_alias('alpha')
        self.assertEqual(count, 3)
        self.assertEqual([x['id'] for x in matches], [1, 3, 4])
        self.assertEqual(len(self.db.search_images(random=True, limit=3)), 3)
        self.assertEqual(self.db.search_images(sort='oldest', limit=1)[0]['id'], 1)

    def test_expansion_cap_and_pagination(self):
        rows = [('character', f'original{i}', alias) for i in range(16) for alias in ('共享', f'sibling{i}')]
        self.assertEqual(self.db.import_aliases(rows), 32)
        self.db.add_alias('work', '原创', '共享')
        self.insert('sibling0')
        self.assertEqual(self.db.search_with_alias('共享')[1], 0)
        page = self.db.alias_page(alias_type='character', source='bangumi', search='共享', limit=5, offset=12)
        self.assertEqual((page['total'], len(page['aliases']), page['manual_count']), (16, 4, 1))
        self.assertEqual(self.db.alias_page(source='manual')['total'], 1)

    def test_old_schema_backfill(self):
        with tempfile.TemporaryDirectory() as directory:
            conn = sqlite3.connect(Path(directory) / 'collectimage.db')
            conn.executescript('''
                CREATE TABLE character_aliases(id INTEGER PRIMARY KEY,alias_type TEXT,original_name TEXT,
                    alias TEXT, UNIQUE(alias_type,original_name,alias));
                INSERT INTO character_aliases VALUES(1,'character','神尾観鈴','Misuzu');
                CREATE TABLE images(id INTEGER PRIMARY KEY,file_hash TEXT,file_path TEXT,file_name TEXT,
                    group_id TEXT,sender_id TEXT,timestamp INTEGER,character TEXT,tags TEXT,description TEXT);
                INSERT INTO images(id,character,timestamp,description) VALUES (1,'神尾观铃',1,'豊川祥子');
            ''')
            conn.close()
            db = Database(directory)
            try:
                self.assertEqual(db.get_alias_count('manual'), 1)
                self.assertEqual(db.search_with_alias('misuzu')[1], 1)
                self.assertEqual(db.count_images(description='丰川祥子'), 1)
            finally:
                db.close()

    def test_dirty_animetrace_error_records_healed_on_backfill(self):
        with tempfile.TemporaryDirectory() as directory:
            conn = sqlite3.connect(Path(directory) / 'collectimage.db')
            conn.executescript('''
                CREATE TABLE images(id INTEGER PRIMARY KEY,file_hash TEXT,file_path TEXT,file_name TEXT,
                    group_id TEXT,sender_id TEXT,timestamp INTEGER,character TEXT,tags TEXT,
                    description TEXT,confirmed INTEGER);
                INSERT INTO images(id,file_hash,file_path,file_name,group_id,sender_id,timestamp,character,confirmed)
                VALUES (1,'h1','/a','a','g','s',1,
                    '[{"name":"メール:contact@animetrace.com URL:https://www.animetrace.com","work":"当前无法识别，如果你看到本信息请联系管理员或前往AnimeTrace官方获得更多帮助"}]',1);
            ''')
            conn.close()
            db = Database(directory)
            try:
                img = db.get_image_by_id(1)
                self.assertEqual(img['character'], '[]')
                self.assertEqual(img['confirmed'], 0)
                self.assertEqual(db.get_stats(7)['top_characters'], [])
                self.assertEqual(db.get_stats(7)['unrecognized'], 1)
            finally:
                db.close()

    async def test_tools(self):
        self.db.add_alias('character', '豊川祥子', '祥子')
        self.db.add_alias('work', '作品', 'Title')
        for _ in range(6):
            self.insert('祥子', '作品', tags={'hair': ['金发']})
        self.insert('祥子', '其他')
        event = Mock(send=AsyncMock(), chain_result=lambda chain: chain)
        summary = await self.plugin.search_moe_images(event, character='丰川祥子', work='title', tag='金发', count=9)
        self.assertEqual(event.send.await_count, 5)
        self.assertEqual(json.loads(summary)['images'][0]['character'], ['豊川祥子'])
        self.assertEqual(json.loads(await self.plugin.resolve_character_alias(event, '祥子'))['matched_image_count'], 7)
        await self.plugin.search_moe_images(event, query='金发', send_image=False)
        self.assertEqual(event.send.await_count, 5)
        self.plugin.config['enable_llm_tools'] = False
        self.assertIn('未启用', await self.plugin.search_moe_images(event))
        self.assertIn('未启用', await self.plugin.resolve_character_alias(event, '祥子'))

    async def test_concurrent_inserts_keep_indexes_consistent(self):
        await asyncio.gather(*(asyncio.to_thread(self.db.insert_image, str(i), str(self.path), 'x', 'g', 's',
                                                  i, character='角色') for i in range(40)))
        self.assertEqual(self.db.count_images(character='角色'), 40)
