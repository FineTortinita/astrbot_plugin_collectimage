"""Read only the two Bangumi Archive members needed for gallery search."""

import asyncio
import hashlib
import html
import io
import json
import os
import re
import struct
import tempfile
import threading
import time
import zipfile
import zlib
from contextlib import asynccontextmanager

import aiohttp
from astrbot.api import logger

DEFAULT_METADATA = 'https://raw.githubusercontent.com/bangumi/Archive/master/aux/latest.json'
RELEASES = 'https://api.github.com/repos/bangumi/Archive/releases/latest'
CHUNK = 256 * 1024
MEMBERS = ('character.jsonlines', 'subject.jsonlines')
_FIELDS = {'简体中文名', '中文名', '别名', '昵称', '罗马字', '日文名', '纯假名', '英文名', '第二中文名', '其他名义'}
_ZERO_WIDTH = re.compile(r'[\u200b-\u200d\ufeff]')
_FIELD = re.compile(r'^\s*\|\s*([^=\n]+?)\s*=\s*(.*)$')
_BRACKETS = re.compile(r'\[([^\[\]\n]+)\]')


def parse_infobox(text, kind='character'):
    fields = _FIELDS if kind == 'character' else {'中文名', '别名'}
    values = []
    block = None
    for line in (text or '').splitlines():
        match = _FIELD.match(line)
        if match:
            field, value = match.groups()
            block = None
            if value.startswith('{'):
                block = field
            elif field in fields:
                values.append(value)
        if block == '别名':
            for content in _BRACKETS.findall(line):
                values.append(content.partition('|')[2] if '|' in content else content)
        if '}' in line:
            block = None
    return values


def parse_aliases(obj, kind):
    if kind == 'work' and obj.get('type') not in (1, 2, 3, 4):
        return []
    original = (obj.get('name') or '').strip()
    if not original:
        return []
    aliases = parse_infobox(obj.get('infobox'), kind)
    if kind == 'work':
        aliases.insert(0, obj.get('name_cn'))
    cleaned = {}
    for value in aliases:
        if isinstance(value, str):
            alias = _ZERO_WIDTH.sub('', html.unescape(value)).strip()
            if alias and len(alias) <= 120 and alias != original:
                cleaned[alias] = None
    return [(kind, original, alias) for alias in cleaned]


def _parse_batch(lines, kind):
    items = []
    for line in lines:
        items.extend(parse_aliases(json.loads(line), kind))
    return items


class RangeUnsupported(Exception):
    pass


class Archive:
    def __init__(self, session, metadata, plugin_dir):
        self.session = session
        self.size = metadata['size']
        self.url = metadata['browser_download_url']
        self.digest = metadata.get('digest') or ''
        self.temp_dir = os.path.join(plugin_dir, 'temp')
        self.timeout = aiohttp.ClientTimeout(total=None, connect=30, sock_read=90)

    @asynccontextmanager
    async def _range(self, start, length):
        end = start + length - 1
        if start < 0 or length <= 0 or end >= self.size:
            raise zipfile.BadZipFile('ZIP 偏移超出归档范围')
        headers = {'Range': f'bytes={start}-{end}', 'Accept-Encoding': 'identity'}
        async with self.session.get(self.url, headers=headers, timeout=self.timeout) as response:
            if response.status != 206:
                raise RangeUnsupported()
            content_range = response.headers.get('Content-Range')
            if content_range and content_range != f'bytes {start}-{end}/{self.size}':
                raise zipfile.BadZipFile('下载范围与归档元数据不一致')
            yield response.content

    async def _read(self, start, length):
        async with self._range(start, length) as stream:
            return await stream.readexactly(length)

    async def directory(self):
        length = min(self.size, 65536)
        tail = await self._read(self.size - length, length)
        pos = tail.rfind(b'PK\x05\x06')
        if pos < 0 or pos + 22 > len(tail):
            raise zipfile.BadZipFile('缺少 ZIP 文件尾')
        count, size, offset = struct.unpack_from('<HII', tail, pos + 10)
        if pos >= 20 and tail[pos-20:pos-16] == b'PK\x06\x07':
            location = struct.unpack_from('<Q', tail, pos - 12)[0]
            record = await self._read(location, 56)
            if not record.startswith(b'PK\x06\x06'):
                raise zipfile.BadZipFile('ZIP64 文件尾无效')
            count, size, offset = struct.unpack_from('<QQQ', record, 32)
        if count > 4096 or size > 2 * 1024 * 1024:
            raise zipfile.BadZipFile('归档目录过大')
        directory = await self._read(offset, size)
        # Rebase only the directory. zipfile decodes entry flags, names and ZIP64 extra fields.
        footer = struct.pack('<4s4H2IH', b'PK\x05\x06', 0, 0, count, count, size, 0, 0)
        with zipfile.ZipFile(io.BytesIO(directory + footer)) as archive:
            return self._members(archive)

    @staticmethod
    def _members(archive):
        members = {info.filename.rsplit('/', 1)[-1]: info for info in archive.infolist()}
        return [members[name] for name in MEMBERS]

    async def chunks(self, entry):
        header = await self._read(entry.header_offset, 30)
        if not header.startswith(b'PK\x03\x04') or entry.flag_bits & 1:
            raise zipfile.BadZipFile('无效或加密的归档条目')
        name_size, extra_size = struct.unpack_from('<HH', header, 26)
        start = entry.header_offset + 30 + name_size + extra_size
        if entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise RangeUnsupported()
        inflater = zlib.decompressobj(-zlib.MAX_WBITS) if entry.compress_type else None
        crc = size = compressed = 0
        async with self._range(start, entry.compress_size) as stream:
            async for chunk in stream.iter_chunked(CHUNK):
                compressed += len(chunk)
                while chunk:
                    data = inflater.decompress(chunk, CHUNK) if inflater else chunk
                    chunk = inflater.unconsumed_tail if inflater else b''
                    size += len(data)
                    crc = zlib.crc32(data, crc)
                    if data:
                        yield data
        if (inflater and not inflater.eof) or compressed != entry.compress_size:
            raise zipfile.BadZipFile('归档条目下载中断')
        if size != entry.file_size or crc != entry.CRC:
            raise zipfile.BadZipFile('归档条目校验失败')

    @asynccontextmanager
    async def download(self):
        os.makedirs(self.temp_dir, exist_ok=True)
        digest = hashlib.sha256()
        # TemporaryFile closes and unlinks even on cancellations and CRC failures.
        with tempfile.TemporaryFile(dir=self.temp_dir) as temp:
            async with self.session.get(self.url, timeout=self.timeout) as response:
                response.raise_for_status()
                async for chunk in response.content.iter_chunked(CHUNK):
                    digest.update(chunk)
                    temp.write(chunk)
                    if temp.tell() > self.size:
                        raise ValueError('归档超出预期大小')
            if temp.tell() != self.size:
                raise ValueError('归档大小不符')
            if self.digest.startswith('sha256:') and self.digest != 'sha256:' + digest.hexdigest():
                raise ValueError('归档摘要校验失败')
            with zipfile.ZipFile(temp) as archive:
                yield archive, self._members(archive)


async def file_chunks(archive, entry):
    with archive.open(entry) as stream:
        while data := stream.read(CHUNK):
            yield data


_LABELS = {'idle': '空闲', 'checking': '检查归档', 'syncing_characters': '同步角色',
           'syncing_works': '同步作品', 'rebuilding_index': '更新索引',
           'completed': '已完成', 'error': '同步失败'}


class BangumiSync:
    def __init__(self, plugin):
        self.plugin = plugin
        self.db = plugin.db
        self.task = None
        self.stopped = threading.Event()
        self.local = self.db.get_meta('bangumi_local')
        self.remote = self.db.get_meta('bangumi_remote')
        self.state = dict(phase='idle', progress=0.0, processed_characters=0,
                          processed_subjects=0, imported_aliases=0, last_error='')

    @property
    def running(self):
        return self.task is not None and not self.task.done()

    def _updated(self, count):
        return bool(self.remote and (not count or self.local.get('name') != self.remote['name'] or
                                     self.local.get('digest') != self.remote.get('digest')))

    @property
    def enabled(self):
        return bool(self.plugin.config.get('bangumi_sync_enabled', True))

    @property
    def interval(self):
        return max(1, int(self.plugin.config.get('bangumi_sync_interval_hours', 168)))

    async def status(self):
        bangumi = await asyncio.to_thread(self.db.get_alias_count, 'bangumi')
        manual = await asyncio.to_thread(self.db.get_alias_count, 'manual')
        return dict(**self.state, running=self.running, phase_label=_LABELS[self.state['phase']],
                    local_version=self.local.get('name', ''), local_digest=self.local.get('digest', ''),
                    local_updated_at=self.local.get('updated_at', ''), last_sync_at=self.local.get('synced', 0),
                    last_check_at=self.remote.get('checked', 0), remote_version=self.remote.get('name', ''),
                    remote_updated_at=self.remote.get('updated_at', ''), remote_size=self.remote.get('size', 0),
                    update_available=self._updated(bangumi), bangumi_alias_count=bangumi,
                    manual_alias_count=manual, auto_sync_enabled=self.enabled, sync_interval_hours=self.interval)

    async def _metadata(self):
        url = self.plugin.config.get('bangumi_archive_meta_url') or DEFAULT_METADATA
        for endpoint in dict.fromkeys((url, RELEASES)):
            try:
                async with self.plugin.api_session().get(endpoint, timeout=aiohttp.ClientTimeout(total=30)) as resp:
                    resp.raise_for_status()
                    data = await resp.json(content_type=None)
                if 'assets' in data:
                    data = next(item for item in data['assets']
                                if re.fullmatch(r'dump-.*[.]zip', item['name']))
                if not data['browser_download_url'].startswith(('https://', 'http://')) or int(data['size']) <= 0:
                    raise ValueError('无效的归档地址或大小')
                return dict(name=data['name'], size=int(data['size']), digest=data.get('digest') or '',
                            updated_at=data.get('updated_at', ''), browser_download_url=data['browser_download_url'],
                            checked=int(time.time()))
            except Exception:
                if endpoint == RELEASES:
                    raise
        raise ValueError('获取归档信息失败')

    def start(self, force=False, *, check_only=False):
        if self.running:
            return self.task
        self.stopped.clear()
        self.state.update(phase='checking', last_error='', progress=0.0, processed_characters=0,
                          processed_subjects=0, imported_aliases=0)
        self.task = asyncio.create_task(self._run(force, check_only))
        return self.task

    async def stop(self):
        if self.running:
            self.stopped.set()
            if self.state['phase'] != 'rebuilding_index':
                self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            if self.state['phase'] != 'completed':
                self.state.update(phase='idle', progress=0.0)

    async def schedule(self):
        await asyncio.sleep(30)
        while True:
            if self.enabled and not self.running:
                elapsed = time.time() - self.remote.get('checked', 0)
                if elapsed >= self.interval * 3600:
                    self.start()
            await asyncio.sleep(3600)

    async def _run(self, force, check_only):
        try:
            self.remote = await self._metadata()
            await asyncio.to_thread(self.db.save_meta, 'bangumi_remote', self.remote)
            count = await asyncio.to_thread(self.db.get_alias_count, 'bangumi')
            if not check_only and (force or self._updated(count)):
                archive = Archive(self.plugin.api_session(), self.remote, self.plugin.plugin_dir)
                try:
                    await self._download_entries(archive)
                    self.state.update(phase='rebuilding_index', progress=95.0)
                    local = dict(self.remote, synced=int(time.time()))
                    self.state['imported_aliases'] = await asyncio.to_thread(
                        self.db.publish_stage, local, self.stopped)
                    self.local = local
                finally:
                    await asyncio.to_thread(self.db.discard_stage)
            self.state.update(phase='completed', progress=100.0)
        except asyncio.CancelledError:
            self.state.update(phase='idle', progress=0.0)
            raise
        except Exception as exc:
            if self.stopped.is_set():
                self.state.update(phase='idle', progress=0.0)
            else:
                logger.error(f'[CollectImage] Bangumi 同步失败 {exc}')
                self.state.update(phase='error', last_error=str(exc) or type(exc).__name__)

    async def _download_entries(self, archive):
        await asyncio.to_thread(self.db.prepare_stage)
        try:
            for index, entry in enumerate(await archive.directory()):
                await self._consume(index, entry, archive.chunks(entry))
        except RangeUnsupported:
            await asyncio.to_thread(self.db.prepare_stage)
            self.state.update(processed_characters=0, processed_subjects=0, imported_aliases=0,
                              phase='syncing_characters', progress=0.0)
            async with archive.download() as (local, entries):
                for index, entry in enumerate(entries):
                    await self._consume(index, entry, file_chunks(local, entry))

    async def _consume(self, index, entry, chunks):
        kind = 'work' if index else 'character'
        field = 'processed_subjects' if index else 'processed_characters'
        self.state['phase'] = 'syncing_works' if index else 'syncing_characters'
        pending = b''
        rows = []
        read = 0
        async for chunk in chunks:
            read += len(chunk)
            lines = (pending + chunk).split(b'\n')
            pending = lines.pop()
            if len(pending) > 4 * 1024 * 1024:
                raise ValueError('归档单行数据过大')
            if read == entry.file_size and pending:
                lines.append(pending)
                pending = b''
            lines = [line for line in lines if line.strip()]
            if not lines:
                continue
            rows.extend(await asyncio.to_thread(_parse_batch, lines, kind))
            self.state[field] += len(lines)
            self.state['progress'] = round(2 + 46 * (index + read / entry.file_size), 2)
            if len(rows) >= 5000:
                self.state['imported_aliases'] += await asyncio.to_thread(self.db.stage_aliases, rows)
                rows = []
        if not self.state[field] or read != entry.file_size or pending:
            raise ValueError(f'{entry.filename} 为空或读取不完整')
        if rows:
            self.state['imported_aliases'] += await asyncio.to_thread(self.db.stage_aliases, rows)
