import json
import os
import random as sampling
import sqlite3
import threading
from functools import wraps
from itertools import islice
from datetime import datetime, timedelta
from typing import Optional

from astrbot.api import logger

from .cjk_normalizer import extract_name_variants, normalize_compact_key


def locked(method):
    """Serialize entire operations, including transactions and the phash cache."""
    @wraps(method)
    def call(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return call


def _decoded(value):
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except ValueError:
        return value


_ERROR_CHARACTER_MARKERS = (
    'contact@animetrace.com',
    'animetrace.com',
    '当前无法识别',
    '请联系管理员',
)


def _is_error_character_text(value) -> bool:
    if not isinstance(value, str) or not value:
        return False
    lowered = value.lower()
    return any(marker in lowered for marker in _ERROR_CHARACTER_MARKERS)


def _terms(row):
    characters = _decoded(row['character'])
    for item in characters if isinstance(characters, list) else [characters]:
        if isinstance(item, dict):
            name = item.get('name') or item.get('character')
            work = item.get('work')
            if not _is_error_character_text(name) and not _is_error_character_text(work):
                yield 'character', name
                yield 'work', work
        elif isinstance(item, str) and not _is_error_character_text(item):
            yield 'character', item
    tags = _decoded(row['tags'])
    for group in tags.values() if isinstance(tags, dict) else [tags]:
        for tag in group if isinstance(group, list) else [group]:
            yield 'tag', tag


def _index_rows(row):
    for kind, raw in _terms(row):
        if isinstance(raw, str) and raw.strip():
            for key in extract_name_variants(raw, kind):
                yield row['id'], kind, raw.strip(), key


def _alias_rows(items):
    for kind, name, alias in items:
        if kind in ('character', 'work') and name and alias:
            yield kind, name, alias, normalize_compact_key(name), normalize_compact_key(alias)


_ALIAS_COLUMNS = 'alias_type, original_name, alias, original_norm, alias_norm'
_INSERT_TERMS = 'INSERT OR IGNORE INTO image_terms VALUES (?, ?, ?, ?)'
_UNRECOGNIZED = "NOT EXISTS (SELECT 1 FROM image_terms WHERE image_id=images.id AND term_type='character')"


class Database:
    # 感知哈希（phash）编码：8x8 dHash(64bit, 16 hex) + 16x16 dHash(256bit, 64 hex) = 80 hex
    PHASH_LENGTH = 80

    def __init__(self, db_dir: str, *, defer_backfill=False):
        self._lock = threading.RLock()
        self._stage_lock = threading.RLock()
        self._stage = None
        self.db_path = os.path.join(db_dir, "collectimage.db")
        self._conn: Optional[sqlite3.Connection] = None
        self._phash_cache: Optional[list] = None  # [(id, d64, d256), ...]
        self._init_db()
        if not defer_backfill:
            self.backfill_indexes()

    def _get_connection(self) -> sqlite3.Connection:
        """获取持久化数据库连接（WAL 模式，复用连接）"""
        if self._conn is None:
            self._conn = sqlite3.connect(
                self.db_path, check_same_thread=False
            )
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=15000")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA temp_store=MEMORY")
            self._conn.execute("PRAGMA cache_size=-32000")
            self._conn.execute("PRAGMA foreign_keys=ON")
        return self._conn

    def _init_db(self):
        conn = self._get_connection()
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS images (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_hash TEXT UNIQUE NOT NULL,
                file_path TEXT NOT NULL,
                file_name TEXT NOT NULL,
                group_id TEXT NOT NULL,
                sender_id TEXT NOT NULL,
                timestamp INTEGER NOT NULL,
                tags TEXT,
                character TEXT,
                description TEXT,
                ai_detect TEXT,
                confirmed INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute("""CREATE TABLE IF NOT EXISTS character_aliases (
            id INTEGER PRIMARY KEY AUTOINCREMENT, alias_type TEXT NOT NULL,
            original_name TEXT NOT NULL, alias TEXT NOT NULL,
            UNIQUE(alias_type, original_name, alias))""")
        migrations = {
            'images': {'ai_detect': 'TEXT', 'confirmed': 'INTEGER DEFAULT 0',
                       'phash': 'TEXT', 'description_norm': 'TEXT'},
            'character_aliases': {'original_norm': 'TEXT', 'alias_norm': 'TEXT',
                                  'source': "TEXT NOT NULL DEFAULT 'manual'"},
        }
        with conn:
            conn.execute('BEGIN')
            for table, definitions in migrations.items():
                columns = {r[1] for r in conn.execute(f'PRAGMA table_info({table})')}
                for name, definition in definitions.items():
                    if name not in columns:
                        conn.execute(f'ALTER TABLE {table} ADD COLUMN {name} {definition}')
                        if name == 'source' and self.get_alias_count() > 1000:
                            conn.execute("UPDATE character_aliases SET source='bangumi'")
        conn.executescript("""
            CREATE INDEX IF NOT EXISTS idx_images_phash ON images(phash);
            CREATE INDEX IF NOT EXISTS idx_images_timestamp ON images(timestamp DESC);
            CREATE INDEX IF NOT EXISTS idx_images_confirmed_ts ON images(confirmed, timestamp DESC);
            CREATE INDEX IF NOT EXISTS idx_images_group_ts ON images(group_id, timestamp DESC);
            CREATE INDEX IF NOT EXISTS idx_aliases_type_orig ON character_aliases(alias_type, original_name);
            CREATE INDEX IF NOT EXISTS idx_aliases_source ON character_aliases(source);
            CREATE TABLE IF NOT EXISTS image_terms (
                image_id INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE,
                term_type TEXT NOT NULL, raw_term TEXT NOT NULL, norm_term TEXT NOT NULL,
                PRIMARY KEY(image_id, term_type, norm_term));
            CREATE INDEX IF NOT EXISTS idx_image_terms_norm ON image_terms(norm_term, term_type);
            CREATE INDEX IF NOT EXISTS idx_image_terms_image ON image_terms(image_id);
            CREATE TABLE IF NOT EXISTS system_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS animetrace_hourly_stats (
                hour_ts INTEGER PRIMARY KEY, requests INTEGER, succeeded INTEGER,
                rate_limited INTEGER, retries INTEGER);
        """)

    @locked
    def backfill_indexes(self):
        conn = self._get_connection()
        with conn:
            aliases = conn.execute('''SELECT id, original_name, alias FROM character_aliases NOT INDEXED
                WHERE original_norm IS NULL OR alias_norm IS NULL OR original_norm='' OR alias_norm='' ''')
            while batch := aliases.fetchmany(5000):
                conn.executemany('''UPDATE character_aliases SET original_norm=?, alias_norm=?
                    WHERE id=?''', ((normalize_compact_key(name), normalize_compact_key(alias), key)
                                   for key, name, alias in batch))
            # Build the two lookup indexes once after migrating legacy rows.
            conn.execute('CREATE INDEX IF NOT EXISTS idx_aliases_alias_norm ON character_aliases(alias_norm, alias_type)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_aliases_orig_norm ON character_aliases(original_norm, alias_type)')
            # Clean historical dirty AnimeTrace error-box records polluted before error-box filtering.
            dirty_rows = conn.execute(
                "SELECT id, character, tags FROM images "
                "WHERE character LIKE '%animetrace.com%' "
                "OR character LIKE '%当前无法识别%' "
                "OR character LIKE '%请联系管理员%'"
            ).fetchall()
            for row in dirty_rows:
                parsed = _decoded(row['character'])
                cleaned_chars = []
                if isinstance(parsed, list):
                    for item in parsed:
                        if isinstance(item, dict):
                            n = str(item.get('name') or item.get('character') or '').strip()
                            w = str(item.get('work') or '').strip()
                            if n and not _is_error_character_text(n) and not _is_error_character_text(w):
                                cleaned_chars.append({'name': n, 'work': w})
                new_char = json.dumps(cleaned_chars, ensure_ascii=False) if cleaned_chars else '[]'
                if cleaned_chars:
                    conn.execute('UPDATE images SET character=? WHERE id=?', (new_char, row['id']))
                else:
                    conn.execute('UPDATE images SET character=?, confirmed=0 WHERE id=?', ('[]', row['id']))
                conn.execute('DELETE FROM image_terms WHERE image_id=?', (row['id'],))
                clean_row = {'id': row['id'], 'character': new_char, 'tags': row['tags']}
                conn.executemany(_INSERT_TERMS, _index_rows(clean_row))

            images = conn.execute('''SELECT id, description, character, tags FROM images
                WHERE description_norm IS NULL OR NOT EXISTS
                (SELECT 1 FROM image_terms WHERE image_id=images.id)''')
            while batch := images.fetchmany(500):
                conn.executemany('UPDATE images SET description_norm=? WHERE id=?',
                                 ((normalize_compact_key(row['description']), row['id']) for row in batch))
                conn.executemany(_INSERT_TERMS, (term for row in batch for term in _index_rows(row)))

    @locked
    def is_hash_exists(self, file_hash: str) -> bool:
        conn = self._get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT 1 FROM images WHERE file_hash = ? LIMIT 1", (file_hash,))
        return cursor.fetchone() is not None

    # ------------------------------------------------------------------
    # 感知哈希（phash）去重
    # ------------------------------------------------------------------
    @classmethod
    def _split_phash(cls, phash: str):
        """将 80 位 hex 的 phash 拆成 (d64, d256) 两个整数；格式非法返回 None。"""
        if not phash or len(phash) != cls.PHASH_LENGTH:
            return None
        try:
            return int(phash[:16], 16), int(phash[16:], 16)
        except ValueError:
            return None

    def _load_phash_cache(self) -> list:
        """把全库有效 phash 载入内存缓存 [(id, d64, d256), ...]。"""
        conn = self._get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, phash FROM images WHERE phash IS NOT NULL AND phash != ''"
        )
        cache = []
        for row in cursor.fetchall():
            parts = self._split_phash(row[1])
            if parts is not None:
                cache.append((row[0], parts[0], parts[1]))
        self._phash_cache = cache
        return cache

    def _get_phash_cache(self) -> list:
        if self._phash_cache is None:
            return self._load_phash_cache()
        return self._phash_cache

    @locked
    def invalidate_phash_cache(self) -> None:
        self._phash_cache = None

    def _append_phash_cache(self, image_id, phash) -> None:
        if self._phash_cache is None or not image_id:
            return
        parts = self._split_phash(phash)
        if parts is not None:
            self._phash_cache.append((image_id, parts[0], parts[1]))

    @locked
    def find_similar_phash(
        self,
        phash: str,
        threshold: int = 24,
        d64_threshold: int = 8,
    ) -> Optional[dict]:
        """在已收录图片中查找与给定 phash 视觉相近（汉明距离）的图片。

        判定条件（两者同时满足才视为重复）：
          - 16x16 dHash 汉明距离 <= threshold（默认 24/256）
          - 8x8  dHash 汉明距离 <= d64_threshold（默认 8/64）

        这样既能命中重编码/缩放/加水印后的近重复图片，又不会把仅版式相同但
        内容不同的图片（如角色介绍卡片）误判为重复。
        """
        parts = self._split_phash(phash)
        if parts is None:
            return None
        d64, d256 = parts
        best_id = None
        best_dist = None
        for img_id, e64, e256 in self._get_phash_cache():
            if (d64 ^ e64).bit_count() > d64_threshold:
                continue
            dist = (d256 ^ e256).bit_count()
            if dist <= threshold and (best_dist is None or dist < best_dist):
                best_dist = dist
                best_id = img_id
        if best_id is None:
            return None
        return self.get_image_by_id(best_id)

    @locked
    def update_phash(self, image_id: int, phash: str) -> bool:
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("UPDATE images SET phash = ? WHERE id = ?", (phash, image_id))
            conn.commit()
            ok = cursor.rowcount > 0
        except Exception:
            conn.rollback()
            return False
        if ok and self._phash_cache is not None:
            parts = self._split_phash(phash)
            self._phash_cache = [e for e in self._phash_cache if e[0] != image_id]
            if parts is not None:
                self._phash_cache.append((image_id, parts[0], parts[1]))
        return ok

    @locked
    def get_images_without_phash(self, limit: int = 100) -> list:
        """取出尚无有效 phash 的图片（含旧版 16 位 hex 格式，需重算）。"""
        conn = self._get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, file_path FROM images "
            "WHERE phash IS NULL OR phash = '' OR length(phash) != ? LIMIT ?",
            (self.PHASH_LENGTH, limit),
        )
        return [{"id": row[0], "file_path": row[1]} for row in cursor.fetchall()]

    @locked
    def count_images_without_valid_phash(self) -> int:
        conn = self._get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT COUNT(*) FROM images "
            "WHERE phash IS NULL OR phash = '' OR length(phash) != ?",
            (self.PHASH_LENGTH,),
        )
        return cursor.fetchone()[0]

    def find_duplicate_groups(
        self,
        threshold: int = 24,
        d64_threshold: int = 8,
    ) -> list:
        """全库两两比对，返回近重复图片分组（每组为图片字典列表，>=2 张）。

        采用抽屉原理多索引哈希（5 段 64-bit 切分，对 d64_threshold<=9 保证 100% 精确零漏检）
        配合 C 级 int.bit_count() 与并查集聚类，2 万+图片仅需 ~0.2 秒且不长时间占用数据库锁。
        """
        with self._lock:
            conn = self._get_connection()
            raw_rows = conn.execute(
                "SELECT id, phash, file_path, timestamp, confirmed FROM images "
                "WHERE phash IS NOT NULL AND phash != ''"
            ).fetchall()

        rows = []
        for row in raw_rows:
            parts = self._split_phash(row[1])
            if parts is not None:
                rows.append(
                    {
                        "id": row[0],
                        "d64": parts[0],
                        "d256": parts[1],
                        "file_path": row[2],
                        "timestamp": row[3],
                        "confirmed": row[4],
                    }
                )
        n = len(rows)
        if n < 2:
            return []

        parent = list(range(n))

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a, b):
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[ra] = rb

        d64s = [r["d64"] for r in rows]
        d256s = [r["d256"] for r in rows]

        if d64_threshold <= 9:
            # 64 bits 划分为 5 个不相交段 (13+13+13+13+12=64)。
            # 若总汉明距离 <= 9，则至少有一段汉明距离 <= 1（否则 2*5=10 > 9）。
            slices = (
                (0, 13, 0x1FFF),
                (13, 13, 0x1FFF),
                (26, 13, 0x1FFF),
                (39, 13, 0x1FFF),
                (52, 12, 0xFFF),
            )
            buckets = [{} for _ in slices]
            for i in range(n):
                v64 = d64s[i]
                v256 = d256s[i]
                candidates = set()
                for b_idx, (shift, width, mask) in enumerate(slices):
                    bmap = buckets[b_idx]
                    part = (v64 >> shift) & mask
                    hit = bmap.get(part)
                    if hit:
                        candidates.update(hit)
                    for bit in range(width):
                        hit = bmap.get(part ^ (1 << bit))
                        if hit:
                            candidates.update(hit)
                for j in candidates:
                    if (v64 ^ d64s[j]).bit_count() <= d64_threshold and (v256 ^ d256s[j]).bit_count() <= threshold:
                        union(i, j)
                for b_idx, (shift, _, mask) in enumerate(slices):
                    buckets[b_idx].setdefault((v64 >> shift) & mask, []).append(i)
        else:
            for i in range(n):
                v64 = d64s[i]
                v256 = d256s[i]
                for j in range(i + 1, n):
                    if (v64 ^ d64s[j]).bit_count() <= d64_threshold and (v256 ^ d256s[j]).bit_count() <= threshold:
                        union(i, j)

        groups_map = {}
        for i in range(n):
            groups_map.setdefault(find(i), []).append(i)
        groups = []
        for idxs in groups_map.values():
            if len(idxs) > 1:
                groups.append([rows[i] for i in idxs])
        groups.sort(key=len, reverse=True)
        return groups

    @locked
    def add_image(self, image_data: dict) -> bool:
        conn = self._get_connection()
        data = {'confirmed': 0, 'phash': None, 'ai_detect': None, 'tags': None,
                'character': None, 'description': None, **image_data}
        for field in ('tags', 'character'):
            if isinstance(data[field], (dict, list)):
                data[field] = json.dumps(data[field], ensure_ascii=False)
        data['description_norm'] = normalize_compact_key(data['description'])
        try:
            with conn:
                cursor = conn.execute('''INSERT INTO images
                    (file_hash, file_path, file_name, group_id, sender_id, timestamp, tags,
                     character, description, ai_detect, confirmed, phash, description_norm)
                    VALUES (:file_hash, :file_path, :file_name, :group_id, :sender_id, :timestamp,
                            :tags, :character, :description, :ai_detect, :confirmed, :phash, :description_norm)''', data)
                data['id'] = cursor.lastrowid
                conn.executemany(_INSERT_TERMS, _index_rows(data))
        except sqlite3.IntegrityError:
            return False
        self._append_phash_cache(data['id'], data['phash'])
        return True

    def insert_image(
        self,
        file_hash: str,
        file_path: str,
        file_name: str,
        group_id: str,
        sender_id: str,
        timestamp: int,
        tags: Optional[dict] = None,
        character: Optional[str] = None,
        description: Optional[str] = None,
        ai_detect: Optional[str] = None,
        confirmed: int = 0,
        phash: Optional[str] = None,
    ) -> bool:
        return self.add_image(dict(file_hash=file_hash, file_path=file_path, file_name=file_name,
                                   group_id=group_id, sender_id=sender_id, timestamp=timestamp,
                                   tags=tags, character=character, description=description,
                                   ai_detect=ai_detect, confirmed=confirmed, phash=phash))

    def get_all_images(self, limit=100, offset=0):
        return self.search_images(limit=limit, offset=offset)

    def search_by_tag(self, tag, limit=50):
        return self.search_images(tag=tag, limit=limit)

    def search_by_character(self, character, limit=50):
        return self.search_images(character=character, limit=limit)

    @locked
    def get_image_by_hash(self, file_hash: str) -> Optional[dict]:
        conn = self._get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM images WHERE file_hash = ?", (file_hash,))
        row = cursor.fetchone()
        return dict(row) if row else None

    @locked
    def get_image_by_id(self, image_id: int) -> Optional[dict]:
        conn = self._get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM images WHERE id = ?", (image_id,))
        row = cursor.fetchone()
        return dict(row) if row else None

    @locked
    def update_image(self, image_id: int, tags=None, character=None, description=None,
                     confirmed=None, ai_detect=None) -> bool:
        fields = dict(tags=tags, character=character, description=description,
                      confirmed=confirmed, ai_detect=ai_detect)
        fields = {key: value for key, value in fields.items() if value is not None}
        if not fields:
            return False
        if description is not None:
            fields['description_norm'] = normalize_compact_key(description)
        for key in ('tags', 'character'):
            if isinstance(fields.get(key), (list, dict)):
                fields[key] = json.dumps(fields[key], ensure_ascii=False)
        conn = self._get_connection()
        assignments = ', '.join(f'{key}=?' for key in fields)
        with conn:
            cursor = conn.execute(f'UPDATE images SET {assignments} WHERE id=?',
                                  (*fields.values(), image_id))
            if not cursor.rowcount:
                return False
            if tags is not None or character is not None:
                row = self.get_image_by_id(image_id)
                conn.execute('DELETE FROM image_terms WHERE image_id=?', (image_id,))
                conn.executemany(_INSERT_TERMS, _index_rows(row))
        return True

    def update_character(self, image_id: int, character: str) -> bool:
        return self.update_image(image_id, character=character)

    def update_confirmed(self, image_id: int, confirmed: int) -> bool:
        return self.update_image(image_id, confirmed=confirmed)

    @locked
    def delete_image(self, image_id: int) -> bool:
        conn = self._get_connection()
        with conn:
            deleted = conn.execute('DELETE FROM images WHERE id=?', (image_id,)).rowcount
        if self._phash_cache is not None:
            self._phash_cache = [e for e in self._phash_cache if e[0] != image_id]
        return bool(deleted)

    @locked
    def cleanup_missing_files(self) -> int:
        """清理数据库中有记录但文件不存在的条目，返回清理数量"""
        cleaned = 0
        try:
            conn = self._get_connection()
            cursor = conn.cursor()
            cursor.execute("SELECT id, file_path FROM images")
            rows = cursor.fetchall()

            for row in rows:
                image_id = row[0]
                file_path = row[1]
                if file_path and not os.path.exists(file_path):
                    cursor.execute("DELETE FROM images WHERE id = ?", (image_id,))
                    cleaned += 1

            conn.commit()
            if cleaned:
                self.invalidate_phash_cache()
        except Exception as e:
            conn.rollback()
            logger.error(f"[CollectImage] 清理缺失文件失败: {e}")
        return cleaned

    @locked
    def cleanup_orphaned_files(self, images_dir: str) -> int:
        """清理images目录下没有数据库记录的文件，返回清理数量"""
        cleaned = 0
        try:
            conn = self._get_connection()
            cursor = conn.cursor()

            # 获取所有数据库中的文件路径
            cursor.execute("SELECT file_path FROM images")
            db_paths = {row[0] for row in cursor.fetchall() if row[0]}

            # 扫描images目录
            if os.path.exists(images_dir):
                for filename in os.listdir(images_dir):
                    file_path = os.path.join(images_dir, filename)
                    if os.path.isfile(file_path) and file_path not in db_paths:
                        try:
                            os.remove(file_path)
                            cleaned += 1
                        except OSError as e:
                            logger.warning(f"[CollectImage] 删除孤立文件失败: {file_path}, {e}")
        except Exception as e:
            logger.error(f"[CollectImage] 清理孤立文件失败: {e}")
        return cleaned

    def _resolve(self, keyword, kind=None):
        conn = self._get_connection()
        variants = extract_name_variants(keyword, kind or 'work')
        keys = dict.fromkeys(variants)
        if kind == 'tag' or not keys:
            return list(keys), []
        marks = ','.join('?' for _ in keys)
        sql = f'''SELECT DISTINCT alias_type, original_norm, original_name FROM character_aliases
                  WHERE (alias_norm IN ({marks}) OR original_norm IN ({marks}))'''
        params = [*keys, *keys]
        if kind:
            sql += ' AND alias_type=?'
            params.append(kind)
        matches = conn.execute(sql, params).fetchall()
        expand = len({row['original_norm'] for row in matches}) <= 15
        entities = []
        for alias_type, original, name in matches:
            keys[original] = None
            aliases = []
            matched_aliases = []
            if expand:
                rows = conn.execute('''SELECT alias, alias_norm, source FROM character_aliases
                    WHERE original_norm=? AND alias_type=? ORDER BY id''', (original, alias_type))
                for alias, norm, source in rows:
                    keys[norm] = None
                    aliases.append({'alias': alias, 'source': source})
                    matched_aliases.append(alias)
                    for key in extract_name_variants(alias, alias_type):
                        keys[key] = None
                for key in extract_name_variants(name, alias_type):
                    keys[key] = None
            entities.append(dict(
                type=alias_type,
                alias_type=alias_type,
                original_name=name,
                aliases=aliases,
                matched_aliases=matched_aliases,
            ))
        return [key for key in keys if key], entities

    @locked
    def matched_entities(self, query, kind=None):
        return self._resolve(query, kind)[1]

    @locked
    def image_summary(self, image):
        names = {'character': [], 'work': []}
        for kind, raw in _terms(image):
            if kind not in names or not isinstance(raw, str) or not raw:
                continue
            matches = self.matched_entities(raw, kind)
            name = matches[0]['original_name'] if len(matches) == 1 else raw
            if name not in names[kind]:
                names[kind].append(name)
        return dict(**names, tags=_decoded(image['tags']) or {})

    @locked
    def resolve_alias(self, query):
        keys, entities = self._resolve(query)
        names = []
        count = 0
        if keys:
            sql = f'''FROM image_terms WHERE term_type IN ('character','work')
                      AND norm_term IN ({','.join('?' for _ in keys)})'''
            conn = self._get_connection()
            count = conn.execute('SELECT COUNT(DISTINCT image_id) '+sql, keys).fetchone()[0]
            names = [r[0] for r in conn.execute('SELECT DISTINCT raw_term '+sql+' LIMIT 10', keys)]
        return dict(query=query, norm_key=normalize_compact_key(query), variants=keys,
                    matched_entities=entities, matched_image_count=count, sample_gallery_names=names)

    def _match_sql(self, text, kind):
        keys, _ = self._resolve(text, kind)
        key = normalize_compact_key(text)
        short = len(key) <= 2 and key.isascii() and key.isalnum()
        type_filter = f" AND term_type='{kind}'" if kind else ''
        base = 'SELECT image_id, {} AS tier FROM image_terms WHERE '
        marks = ','.join('?' for _ in keys)
        parts = [base.format(1) + f'norm_term IN ({marks})' + type_filter]
        params = list(keys)
        if len(key) >= 2 and not short:
            parts.append(base.format(2) + 'instr(norm_term, ?) > 0' + type_filter)
            params.append(key)
        if not kind and not short:
            parts.append('SELECT id, 3 FROM images WHERE instr(description_norm, ?) > 0')
            params.append(key)
        return ('SELECT image_id, MIN(tier) AS score FROM (' + ' UNION ALL '.join(parts)
                + ') GROUP BY image_id'), params

    @locked
    def image_page(self, *, keyword='', tag=None, character=None, work=None, description=None,
                   group_id=None, confirmed=None, unrecognized=False, ai_detect=None,
                   limit=50, offset=0, sort='newest', count_only=False, entities_only=False):
        conn = self._get_connection()
        joins, scores, conditions, params = [], [], [], []
        for text, kind in ((keyword, None), (character, 'character'), (work, 'work'), (tag, 'tag')):
            if not normalize_compact_key(text):
                continue
            sql, values = self._match_sql(text, kind)
            table = f'match{len(joins)}'
            joins.append(f'JOIN ({sql}) {table} ON {table}.image_id=images.id')
            scores.append(f'{table}.score')
            params.extend(values)
        if entities_only:
            conditions.append("match0.score < 3")
        if description:
            conditions.append('instr(description_norm, ?) > 0')
            params.append(normalize_compact_key(description))
        if group_id:
            conditions.append('group_id=?')
            params.append(group_id)
        if confirmed is not None:
            conditions.append('confirmed=?')
            params.append(confirmed)
        if unrecognized:
            conditions.append(_UNRECOGNIZED)
        if ai_detect in ('true', 'false', True, False):
            conditions.append('ai_detect=?')
            params.append(str(ai_detect).lower())
        sql = ' FROM images ' + ' '.join(joins)
        if conditions:
            sql += ' WHERE ' + ' AND '.join(conditions)
        score = ' + '.join(scores) or '0'
        if sort == 'random' and not count_only:
            groups = {}
            for image_id, rank in conn.execute('SELECT images.id, '+score+sql, params):
                groups.setdefault(rank, []).append(image_id)
            total = sum(map(len, groups.values()))
            remaining = min(limit, max(0, total - offset))
            chosen = []
            for rank in sorted(groups):
                pool = groups[rank]
                take = min(max(0, len(pool) - offset), remaining)
                offset = max(0, offset - len(pool))
                chosen.extend(sampling.sample(pool, take))
                remaining -= take
                if not remaining:
                    break
            if not chosen:
                return [], total
            marks = ','.join('?' for _ in chosen)
            rows = conn.execute(f'SELECT * FROM images WHERE id IN ({marks})', chosen)
            by_id = {r['id']: dict(r) for r in rows}
            return [by_id[i] for i in chosen], total
        total = conn.execute('SELECT COUNT(*)'+sql, params).fetchone()[0]
        if count_only or not total:
            return [], total
        order = 'timestamp ASC, id ASC' if sort == 'oldest' else 'timestamp DESC, id DESC'
        if sort == 'relevance' and scores:
            order = score + ', ' + order
        rows = conn.execute('SELECT images.*'+sql+' ORDER BY '+order+' LIMIT ? OFFSET ?',
                            (*params, limit, offset))
        return [dict(row) for row in rows], total

    def search_images(self, tag=None, character=None, description=None, group_id=None,
                      confirmed=None, limit=50, offset=0, random=False, sort='newest', **filters):
        return self.image_page(tag=tag, character=character, description=description,
                               group_id=group_id, confirmed=confirmed, limit=limit, offset=offset,
                               sort='random' if random else sort, **filters)[0]

    def count_images(self, tag=None, character=None, description=None, group_id=None,
                     confirmed=None, **filters):
        return self.image_page(tag=tag, character=character, description=description,
                               group_id=group_id, confirmed=confirmed, count_only=True, **filters)[1]

    def search_with_alias(self, keyword, limit=50, offset=0, confirmed=None, sort='relevance', **filters):
        return self.image_page(keyword=keyword, limit=limit, offset=offset, confirmed=confirmed,
                               sort=sort, **filters)

    def search_character_random_with_alias(self, keyword, limit=1):
        return self.search_images(keyword=keyword, limit=limit, random=True,
                                  entities_only=bool(normalize_compact_key(keyword)))

    def search_all_random_with_alias(self, keyword, limit=1):
        return self.search_images(keyword=keyword, limit=limit, random=True)

    search_character_random = search_character_random_with_alias
    search_all_random = search_all_random_with_alias

    @locked
    def get_stats(self, days: int = 7) -> dict:
        """获取统计信息"""
        conn = self._get_connection()
        cursor = conn.cursor()

        # 总数
        cursor.execute("SELECT COUNT(*) FROM images")
        total = cursor.fetchone()[0]

        # 已确认
        cursor.execute("SELECT COUNT(*) FROM images WHERE confirmed = 1")
        confirmed = cursor.fetchone()[0]

        # 未确认
        cursor.execute("SELECT COUNT(*) FROM images WHERE confirmed = 0")
        unconfirmed = cursor.fetchone()[0]

        # 今日新增
        today_start = int(datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        cursor.execute("SELECT COUNT(*) FROM images WHERE timestamp >= ?", (today_start,))
        today_new = cursor.fetchone()[0]

        # 每日新增趋势（单次聚合查询，支持最高 365 天 GitHub 贡献图）
        now_dt = datetime.now()
        start_date = (now_dt - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
        start_ts = int(start_date.timestamp())
        cursor.execute(
            "SELECT date(timestamp, 'unixepoch', 'localtime') AS d, COUNT(*) AS cnt "
            "FROM images WHERE timestamp >= ? GROUP BY d",
            (start_ts,),
        )
        counts_by_day = {row[0]: row[1] for row in cursor.fetchall() if row[0]}

        daily_data = []
        for i in range(days - 1, -1, -1):
            date = now_dt - timedelta(days=i)
            date_str = date.strftime("%Y-%m-%d")
            daily_data.append({
                "date": date_str,
                "label": date.strftime("%m/%d"),
                "count": counts_by_day.get(date_str, 0)
            })

        def top(kind):
            rows = conn.execute('''SELECT raw_term AS name, COUNT(DISTINCT image_id) AS count
                FROM image_terms WHERE term_type=? GROUP BY raw_term ORDER BY count DESC, name LIMIT 10''', (kind,))
            return [dict(row) for row in rows]

        return {
            "unrecognized": conn.execute('SELECT COUNT(*) FROM images WHERE '+_UNRECOGNIZED).fetchone()[0],
            "ai_count": conn.execute("SELECT COUNT(*) FROM images WHERE ai_detect='true'").fetchone()[0],
            "alias_count": self.get_alias_count(),
            "top_characters": top('character'),
            "top_works": top('work'),
            "total": total,
            "confirmed": confirmed,
            "unconfirmed": unconfirmed,
            "today_new": today_new,
            "daily": daily_data
        }

    @locked
    def add_alias(self, alias_type, original_name, alias, source='manual'):
        conn = self._get_connection()
        with conn:
            cursor = conn.execute(f'''INSERT INTO character_aliases ({_ALIAS_COLUMNS}, source)
                VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(alias_type, original_name, alias)
                DO UPDATE SET source='manual' WHERE source='bangumi' AND excluded.source='manual' ''',
                (alias_type, original_name, alias, normalize_compact_key(original_name),
                 normalize_compact_key(alias), source))
            return cursor.rowcount > 0

    @locked
    def alias_page(self, alias_type=None, source=None, search=None, limit=25, offset=0):
        conn = self._get_connection()
        conditions, params = [], []
        if alias_type in ('work', 'character'):
            conditions.append('alias_type=?')
            params.append(alias_type)
        if source in ('manual', 'bangumi'):
            conditions.append('source=?')
            params.append(source)
        if search:
            key = normalize_compact_key(search)
            conditions.append('(instr(original_norm, ?) OR instr(alias_norm, ?))')
            params.extend((key, key))
        sql = ' FROM character_aliases'
        if conditions:
            sql += ' WHERE ' + ' AND '.join(conditions)
        total = conn.execute('SELECT COUNT(*)'+sql, params).fetchone()[0]
        rows = conn.execute('SELECT *'+sql+' ORDER BY alias_type, original_name, id LIMIT ? OFFSET ?',
                            (*params, limit, offset))
        return dict(aliases=[dict(row) for row in rows], total=total,
                    bangumi_count=self.get_alias_count('bangumi'), manual_count=self.get_alias_count('manual'))

    def get_all_aliases(self):
        return self.alias_page(limit=-1)['aliases']

    def get_aliases_by_type(self, alias_type):
        return self.alias_page(alias_type=alias_type, limit=-1)['aliases']

    def search_alias(self, keyword):
        return self.alias_page(search=keyword, limit=-1)['aliases']

    def get_original_names_by_alias(self, keyword, alias_type=None):
        return [entity['original_name'] for entity in self.matched_entities(keyword, alias_type)]

    def get_work_original_names_by_alias(self, keyword):
        return self.get_original_names_by_alias(keyword, 'work')

    @locked
    def delete_alias(self, alias_id):
        conn = self._get_connection()
        with conn:
            return conn.execute('DELETE FROM character_aliases WHERE id=?', (alias_id,)).rowcount > 0

    @locked
    def get_alias_count(self, source=None):
        conn = self._get_connection()
        if source:
            return conn.execute('SELECT COUNT(*) FROM character_aliases WHERE source=?', (source,)).fetchone()[0]
        return conn.execute('SELECT COUNT(*) FROM character_aliases').fetchone()[0]

    @locked
    def import_aliases(self, aliases_data, source='bangumi'):
        items = ((row.get('alias_type', 'character'), row.get('original_name'), row.get('alias'))
                 if isinstance(row, dict) else row for row in aliases_data)
        conn = self._get_connection()
        with conn:
            cursor = conn.executemany(f'''INSERT OR IGNORE INTO character_aliases ({_ALIAS_COLUMNS}, source)
                VALUES (?, ?, ?, ?, ?, ?)''', ((*row, source) for row in _alias_rows(items)))
            return cursor.rowcount

    def import_alias_file(self, path, state):
        with open(path, encoding='utf-8-sig') as stream:
            data = json.load(stream)
        groups = [(kind, name, aliases) for kind in ('character', 'work')
                  for name, aliases in data.get(kind, {}).items() if isinstance(aliases, list)]
        state['total'] = sum(len(aliases) for _, _, aliases in groups)
        rows = ((kind, name, alias) for kind, name, aliases in groups for alias in aliases)
        state.update(imported=0, processed=0)
        while not state.get('stop_requested') and (batch := list(islice(rows, 5000))):
            state['imported'] += self.import_aliases(batch)
            state['processed'] += len(batch)
        return state['imported']

    def prepare_stage(self):
        # Keep staging off the shared connection. Its temporary table is disk-backed
        # and disappears automatically if the process stops during a download.
        with self._stage_lock:
            self.discard_stage()
            self._stage = sqlite3.connect(self.db_path, check_same_thread=False, timeout=15)
            self._stage.execute('PRAGMA synchronous=NORMAL')
            self._stage.execute('PRAGMA temp_store=FILE')
            self._stage.execute('PRAGMA cache_size=-4096')
            self._stage.execute('''CREATE TEMP TABLE bangumi_stage (
                alias_type TEXT, original_name TEXT, alias TEXT, original_norm TEXT, alias_norm TEXT,
                PRIMARY KEY(alias_type, original_name, alias)) WITHOUT ROWID''')

    def stage_aliases(self, items):
        with self._stage_lock, self._stage:
            return self._stage.executemany('INSERT OR IGNORE INTO bangumi_stage VALUES (?,?,?,?,?)',
                                           _alias_rows(items)).rowcount

    def discard_stage(self):
        with self._stage_lock:
            if self._stage is not None:
                self._stage.close()
                self._stage = None

    def publish_stage(self, metadata, stopped):
        with self._stage_lock:
            return self._publish_stage(metadata, stopped)

    def _publish_stage(self, metadata, stopped):
        conn = self._stage
        if not conn.execute('SELECT 1 FROM bangumi_stage LIMIT 1').fetchone():
            raise ValueError('归档没有可用别名')
        conn.set_progress_handler(stopped.is_set, 10000)
        try:
            with conn:
                conn.execute("DELETE FROM character_aliases WHERE source='bangumi'")
                imported = conn.execute(f'''INSERT OR IGNORE INTO character_aliases ({_ALIAS_COLUMNS}, source)
                    SELECT {_ALIAS_COLUMNS}, 'bangumi' FROM bangumi_stage''').rowcount
                conn.execute('INSERT OR REPLACE INTO system_meta VALUES (?, ?)',
                             ('bangumi_local', json.dumps(metadata)))
                if stopped.is_set():
                    raise InterruptedError('已中止同步')
                return imported
        finally:
            conn.set_progress_handler(None, 0)

    @locked
    def get_meta(self, key):
        row = self._get_connection().execute('SELECT value FROM system_meta WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else {}

    @locked
    def save_meta(self, key, value):
        conn = self._get_connection()
        with conn:
            conn.execute('INSERT OR REPLACE INTO system_meta VALUES (?, ?)', (key, json.dumps(value)))

    @locked
    def save_trace_stats(self, totals, hour=None, counts=None):
        conn = self._get_connection()
        with conn:
            conn.execute("INSERT OR REPLACE INTO system_meta VALUES ('animetrace', ?)",
                         (json.dumps(totals),))
            if hour is None:
                conn.execute('DELETE FROM animetrace_hourly_stats')
            else:
                conn.execute('''INSERT INTO animetrace_hourly_stats VALUES (?,?,?,?,?)
                    ON CONFLICT(hour_ts) DO UPDATE SET requests=requests+excluded.requests,
                    succeeded=succeeded+excluded.succeeded, rate_limited=rate_limited+excluded.rate_limited,
                    retries=retries+excluded.retries''', (hour, *counts))

    @locked
    def trace_hours(self, start):
        rows = self._get_connection().execute('SELECT * FROM animetrace_hourly_stats WHERE hour_ts>=?', (start,))
        return {row[0]: tuple(row[1:]) for row in rows}

    @locked
    def close(self):
        self.discard_stage()
        if self._conn:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None
