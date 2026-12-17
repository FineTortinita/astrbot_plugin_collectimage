import asyncio
import base64
import hashlib
import ipaddress
import math
import json
import os
import random
import re
import shutil
import tempfile
import time
import uuid
from io import BytesIO
from typing import Optional
from urllib.parse import urljoin, urlparse

import aiohttp
from aiohttp.abc import AbstractResolver
from aiohttp.resolver import DefaultResolver
from PIL import Image as PILImage
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import filter, AstrMessageEvent, MessageEventResult
from astrbot.api.event.filter import EventMessageType
from astrbot.api.star import Context, Star, register, StarTools
from astrbot.core.message.components import Image, Forward, Plain, Reply
from astrbot.core.star.filter.command import GreedyStr

from .animetrace_stats import TraceStats, parse_retry_after
from .bangumi_sync import BangumiSync
from .database import Database


def _is_public_ip(address: str) -> bool:
    """Only allow globally routable addresses for remote image downloads."""
    try:
        return ipaddress.ip_address(address).is_global
    except ValueError:
        return False


def _normalize_allowed_groups(values: object) -> set[str]:
    if not isinstance(values, (list, tuple, set)):
        return set()
    return {str(item).strip() for item in values if str(item).strip()}


def _parse_moe_args(args: str) -> tuple[str, int]:
    """Parse `/moe <keyword> [count]`, preserving spaces in the keyword."""
    text = " ".join(str(args or "").split())
    if text.startswith("/moe"):
        text = text[4:].strip()
    elif text.startswith("moe"):
        text = text[3:].strip()
    keyword, separator, last_part = text.rpartition(" ")
    if separator:
        try:
            return keyword, max(1, min(10, int(last_part)))
        except ValueError:
            pass
    return text, 1


MOE_DELETE_MAX_IDS = 10
# 引用图片匹配图库时的感知哈希阈值：比收图去重更严格，避免误删相似但不同的图片
QUOTED_IMAGE_PHASH_THRESHOLD = 10
_MOE_ID_PATTERN = re.compile(r"#(\d+)")


def _parse_moe_delete_args(args: str) -> Optional[str]:
    """若为 `/moe delete ...` 返回 delete 之后的参数文本，否则返回 None。"""
    text = " ".join(str(args or "").split())
    if text.startswith("/moe"):
        text = text[4:].strip()
    elif text.startswith("moe"):
        text = text[3:].strip()
    command, _, rest = text.partition(" ")
    if command.lower() != "delete":
        return None
    return rest.strip()


def _parse_image_ids(text: str) -> tuple[list[int], list[str]]:
    """解析 `12 34,#56` 形式的编号列表，返回 (去重后的编号, 无法识别的片段)。"""
    ids: list[int] = []
    invalid: list[str] = []
    for part in re.split(r"[\s,，、]+", text or ""):
        token = part.strip().lstrip("#")
        if not token:
            continue
        if token.isdigit() and int(token) > 0:
            if int(token) not in ids:
                ids.append(int(token))
        else:
            invalid.append(part)
    return ids, invalid


class PublicOnlyResolver(AbstractResolver):
    """Resolve hosts once and reject DNS answers containing non-public IPs."""

    def __init__(self, resolver=None):
        self._resolver = resolver or DefaultResolver()

    async def resolve(self, host: str, port: int = 0, family: int = 0):
        records = await self._resolver.resolve(host, port, family)
        if not records:
            raise OSError(f"无法解析远程主机: {host}")
        if any(not _is_public_ip(record["host"]) for record in records):
            raise OSError(f"远程主机解析到非公网地址: {host}")
        return records

    async def close(self):
        await self._resolver.close()


@register("astrbot_plugin_collectimage", "FineTortinita", "群聊图片收集插件", "v1.11.0")
class CollectImagePlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.plugin_dir = str(StarTools.get_data_dir("astrbot_plugin_collectimage"))
        os.makedirs(self.plugin_dir, exist_ok=True)
        
        # 迁移旧数据
        self._migrate_old_data()
        
        self.images_dir = os.path.join(self.plugin_dir, "images")
        os.makedirs(self.images_dir, exist_ok=True)
        
        self.db = Database(self.plugin_dir, defer_backfill=True)
        self.bangumi_sync = BangumiSync(self)
        self._sync_scheduler = None
        self._api_session = None
        self._download_session = None
        self._download_resolver = None
        self.tags_library = self._load_tags_library()
        
        # 图片处理队列 - 串行处理所有图片
        self._image_queue = asyncio.Queue()
        self._worker_task = None
        self._init_task = None
        self._queued_image_ids: set = set()
        self._replied_message_ids: set = set()
        
        self.web_server = None
        self._init_web_server()
        
        # 异步初始化
        self._init_task = asyncio.create_task(self._init_async())
        
        logger.info(f"[CollectImage] 插件已加载，数据目录: {self.plugin_dir}")
    
    def _migrate_old_data(self):
        """迁移旧数据到新目录"""
        import shutil
        old_data_dir = os.path.dirname(__file__)
        
        # 检查旧目录是否存在数据库或图片目录
        old_db_path = os.path.join(old_data_dir, "collectimage.db")
        old_images_dir = os.path.join(old_data_dir, "images")
        old_aliases_path = os.path.join(old_data_dir, "aliases.json")
        
        new_db_path = os.path.join(self.plugin_dir, "collectimage.db")
        new_images_dir = os.path.join(self.plugin_dir, "images")
        new_aliases_path = os.path.join(self.plugin_dir, "aliases.json")
        
        migrated = False
        
        # 迁移数据库：旧文件存在且新文件不存在或新文件为空
        if os.path.exists(old_db_path):
            new_db_exists = os.path.exists(new_db_path)
            new_db_empty = new_db_exists and os.path.getsize(new_db_path) == 0
            if not new_db_exists or new_db_empty:
                try:
                    shutil.copy2(old_db_path, new_db_path)
                    logger.info(f"[CollectImage] 已迁移数据库: {old_db_path} -> {new_db_path}")
                    migrated = True
                except Exception as e:
                    logger.error(f"[CollectImage] 迁移数据库失败: {e}")
        
        # 迁移图片目录
        if os.path.exists(old_images_dir) and not os.path.exists(new_images_dir):
            try:
                shutil.copytree(old_images_dir, new_images_dir)
                logger.info(f"[CollectImage] 已迁移图片目录: {old_images_dir} -> {new_images_dir}")
                migrated = True
            except Exception as e:
                logger.error(f"[CollectImage] 迁移图片目录失败: {e}")
        
        # 迁移别名文件
        if os.path.exists(old_aliases_path):
            new_aliases_exists = os.path.exists(new_aliases_path)
            new_aliases_empty = new_aliases_exists and os.path.getsize(new_aliases_path) == 0
            if not new_aliases_exists or new_aliases_empty:
                try:
                    shutil.copy2(old_aliases_path, new_aliases_path)
                    logger.info(f"[CollectImage] 已迁移别名文件: {old_aliases_path} -> {new_aliases_path}")
                    migrated = True
                except Exception as e:
                    logger.error(f"[CollectImage] 迁移别名文件失败: {e}")
        
        if migrated:
            logger.info("[CollectImage] 数据迁移完成")

    async def _init_async(self):
        """异步初始化 - 启动队列处理器"""
        self._worker_task = asyncio.create_task(self._image_worker())
        await asyncio.to_thread(self.db.backfill_indexes)
        await self._init_aliases_async()
        if self.bangumi_sync.enabled:
            self._sync_scheduler = asyncio.create_task(self.bangumi_sync.schedule())

        # 为存量图片补算/重算感知哈希（旧版 16 位 hex 会被识别并重算）
        await self._backfill_phashes()

    async def _backfill_phashes(self):
        """为缺失或格式过期的 phash 逐批补算，避免阻塞启动。"""
        try:
            pending = self.db.count_images_without_valid_phash()
            if pending <= 0:
                return
            logger.info(f"[CollectImage] 开始补算感知哈希，待处理 {pending} 张")
            updated = 0
            attempted = set()
            while True:
                batch = self.db.get_images_without_phash(limit=200)
                batch = [item for item in batch if item["id"] not in attempted]
                if not batch:
                    break
                for item in batch:
                    attempted.add(item["id"])
                    resolved = self._resolve_image_file(item.get("file_path"))
                    if not resolved:
                        continue
                    # 图片解码是 CPU 密集操作，放到线程中执行，避免阻塞 AstrBot 事件循环
                    phash = await asyncio.to_thread(self._calculate_phash, resolved)
                    if phash:
                        self.db.update_phash(item["id"], phash)
                        updated += 1
                    await asyncio.sleep(0.02)
            logger.info(f"[CollectImage] 感知哈希补算完成，更新 {updated} 张")
        except Exception as e:
            logger.error(f"[CollectImage] 补算感知哈希失败: {e}")
    
    async def _image_worker(self):
        """图片处理 worker - 串行处理队列中的图片"""
        logger.info("[CollectImage] 图片处理队列已启动")
        while True:
            task = await self._image_queue.get()
            
            if task is None:  # 退出信号
                logger.info("[CollectImage] 图片处理队列已停止")
                break
            
            try:
                await self._process_image_task(task)
            except Exception as e:
                logger.error(f"[CollectImage] 处理图片失败: {e}")
            finally:
                self._image_queue.task_done()
    
    async def _process_image_task(self, task):
        """处理队列中的图片"""
        task_type = task.get('type')
        
        try:
            if task_type == 'single':
                await self._do_process_single_image(task)
            elif task_type == 'forward':
                await self._do_process_forward_image(task)
            else:
                logger.warning(f"[CollectImage] 未知任务类型: {task_type}")
        finally:
            image_id = task.get('image_id', '')
            if image_id:
                self._queued_image_ids.discard(image_id)
    
    async def _do_process_single_image(self, task):
        """处理普通图片"""
        event = task['event']
        group_id = task['group_id']
        sender_id = task['sender_id']
        local_path = task.get('local_path')
        cleanup_path = task.get('cleanup_path')
        image_url = local_path
        saved_image_path = None
        db_inserted = False
        
        try:
            if not local_path:
                logger.warning("[CollectImage] 无法获取图片本地文件，跳过")
                return
            
            size_check = self._check_image_size(local_path)
            if size_check is None:
                return
            if not size_check:
                logger.info("[CollectImage] 图片尺寸过小，跳过")
                return
            
            file_hash = await asyncio.to_thread(self._calculate_hash, local_path)
            
            if self.db.is_hash_exists(file_hash):
                logger.info("[CollectImage] 图片已存在 (MD5)，跳过")
                await self._reply_duplicate(event, group_id)
                return

            phash = await asyncio.to_thread(self._calculate_phash, local_path)
            if phash and self._phash_dedup_enabled():
                similar = self.db.find_similar_phash(phash, threshold=self._get_phash_threshold())
                if similar:
                    logger.info(f"[CollectImage] 发现相似图片 (phash)，已有 id={similar['id']}，跳过")
                    await self._reply_duplicate(event, group_id)
                    return
            
            if image_url:
                result = await self.analyze_image(image_url, event)
                
                if result.get("filter_result") != "有效":
                    logger.info(f"[CollectImage] 图片无效，跳过: {result.get('reason')}")
                    return
                
                # VLM 有效后再保存图片
                timestamp = int(time.time())
                ext = self._detect_image_extension(local_path)
                image_filename = self._make_image_filename(ext)
                image_path = os.path.join(self.images_dir, image_filename)
                self._copy_image_exclusive(local_path, image_path)
                saved_image_path = image_path
                logger.info(f"[CollectImage] 图片已保存: {image_path}")
                
                ident = await self.identify_characters(local_path)
                character = ident["character"]
                confirmed = ident["confirmed"]
                ai_detect = ident["ai_detect"]
                person_count = ident["person_count"]
                confirmed_count = ident["confirmed_count"]
                not_confident_count = person_count - confirmed_count

                inserted = self.db.insert_image(
                    file_hash=file_hash,
                    file_path=image_path,
                    file_name=image_filename,
                    group_id=str(group_id),
                    sender_id=str(sender_id),
                    timestamp=timestamp,
                    tags=result.get("tags"),
                    character=character,
                    description=result.get("description"),
                    ai_detect=ai_detect,
                    confirmed=confirmed,
                    phash=phash,
                )
                db_inserted = inserted
                if not inserted:
                    try:
                        os.remove(image_path)
                    except FileNotFoundError:
                        pass
                    raise RuntimeError("图片数据库记录写入失败")
                logger.info(f"[CollectImage] 分析完成: 人数={person_count}, 已确认={confirmed_count}, 未确认={not_confident_count}, 角色={character}, AI检测={ai_detect}")

        except Exception as e:
            if saved_image_path and not db_inserted and os.path.exists(saved_image_path):
                try:
                    os.remove(saved_image_path)
                except OSError:
                    pass
            logger.error(f"[CollectImage] 处理单图失败: {e}")
        finally:
            if cleanup_path and os.path.exists(cleanup_path):
                try:
                    os.remove(cleanup_path)
                except OSError as e:
                    logger.debug(f"[CollectImage] 清理临时图片失败: {cleanup_path}, {e}")

    async def _get_single_image_file_path(self, msg: Image) -> tuple[Optional[str], Optional[str]]:
        """获取插件自有临时图片路径，避免 AstrBot 事件临时文件被清理。"""
        try:
            local_path = await msg.convert_to_file_path()
            if local_path and os.path.exists(local_path):
                return self._copy_to_owned_temp(local_path)
            if local_path:
                logger.warning(f"[CollectImage] 图片临时文件不存在，尝试重新下载: {local_path}")
        except Exception as e:
            logger.warning(f"[CollectImage] 获取图片本地路径失败，尝试重新下载: {e}")

        image_url = msg.url or msg.file or ""
        if not image_url.startswith(("http://", "https://")):
            return None, None

        try:
            tmp_path = await self._download_image_safely(image_url)
            return tmp_path, tmp_path
        except Exception as e:
            logger.error(f"[CollectImage] 重新下载图片异常: {e}")
            return None, None

    def _copy_to_owned_temp(self, source_path: str) -> tuple[str, str]:
        suffix = os.path.splitext(source_path)[1] or ".jpg"
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp_path = tmp.name
        shutil.copy(source_path, tmp_path)
        return tmp_path, tmp_path

    def _is_safe_url(self, url: str) -> bool:
        """Perform the non-DNS part of remote URL validation."""
        try:
            parsed = urlparse(url)
            if parsed.scheme.lower() not in ("http", "https"):
                return False
            if parsed.username or parsed.password or not parsed.hostname:
                return False

            hostname = parsed.hostname.rstrip(".").lower()
            if hostname in ("localhost", "localhost.localdomain"):
                return False
            if hostname.endswith((".local", ".internal")):
                return False

            try:
                return ipaddress.ip_address(hostname).is_global
            except ValueError:
                return True
        except (TypeError, ValueError):
            return False

    def api_session(self):
        session = getattr(self, '_api_session', None)
        if session is None or session.closed:
            self._api_session = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())
        return self._api_session

    def download_session(self):
        session = getattr(self, '_download_session', None)
        if session is None or session.closed:
            self._download_resolver = PublicOnlyResolver()
            connector = aiohttp.TCPConnector(resolver=self._download_resolver, ttl_dns_cache=0)
            self._download_session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30, connect=10, sock_read=15),
                connector=connector, cookie_jar=aiohttp.DummyCookieJar())
        return self._download_session

    async def _download_image_safely(self, url: str) -> str:
        """Download an image with DNS, redirect, byte and pixel limits."""
        if not self._is_safe_url(url):
            raise ValueError("不安全的图片URL")

        max_bytes = self._get_positive_int_config("max_download_size_mb", 10) * 1024 * 1024
        max_pixels = self._get_positive_int_config("max_image_pixels", 40_000_000)
        current_url = url
        session = self.download_session()
        for _ in range(4):
            if not self._is_safe_url(current_url):
                raise ValueError("重定向目标不安全")

            async with session.get(current_url, allow_redirects=False) as response:
                if response.status in (301, 302, 303, 307, 308):
                    location = response.headers.get("Location")
                    if not location:
                        raise ValueError("重定向缺少Location")
                    current_url = urljoin(current_url, location)
                    continue

                if response.status != 200:
                    raise ValueError(f"图片下载失败 HTTP {response.status}")

                if response.content_length is not None and response.content_length > max_bytes:
                    raise ValueError("图片超过下载大小限制")

                content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
                if content_type and not (
                    content_type.startswith("image/")
                    or content_type == "application/octet-stream"
                ):
                    raise ValueError(f"远程内容不是图片: {content_type}")

                suffix = os.path.splitext(urlparse(current_url).path)[1].lower()
                if suffix not in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"):
                    suffix = ".img"

                tmp_path = None
                try:
                    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                        tmp_path = tmp.name
                        total = 0
                        async for chunk in response.content.iter_chunked(64 * 1024):
                            total += len(chunk)
                            if total > max_bytes:
                                raise ValueError("图片超过下载大小限制")
                            tmp.write(chunk)

                    with PILImage.open(tmp_path) as image:
                        width, height = image.size
                        if width <= 0 or height <= 0 or width * height > max_pixels:
                            raise ValueError("图片像素数量超过限制")
                        image.verify()

                    return tmp_path
                except Exception:
                    if tmp_path and os.path.exists(tmp_path):
                        os.remove(tmp_path)
                    raise

        raise ValueError("图片重定向次数过多")

    async def _do_process_forward_image(self, task):
        """处理转发消息中的图片"""
        image_url = task['image_url']
        event = task['event']
        group_id = task['group_id']
        sender_id = task['sender_id']

        logger.info(f"[CollectImage] 处理转发图片: {image_url}")
        tmp_path = None
        saved_image_path = None
        db_inserted = False

        try:
            tmp_path = await self._download_image_safely(image_url)
            file_hash = await asyncio.to_thread(self._calculate_hash, tmp_path)

            if self.db.is_hash_exists(file_hash):
                logger.info("[CollectImage] 转发图片已存在 (MD5)，跳过")
                await self._reply_duplicate(event, group_id)
                return

            size_check = self._check_image_size(tmp_path)
            if size_check is None:
                return
            if not size_check:
                logger.info("[CollectImage] 转发图片尺寸过小，跳过")
                return

            phash = await asyncio.to_thread(self._calculate_phash, tmp_path)
            if phash and self._phash_dedup_enabled():
                similar = self.db.find_similar_phash(phash, threshold=self._get_phash_threshold())
                if similar:
                    logger.info(f"[CollectImage] 转发图片发现相似图片 (phash)，已有 id={similar['id']}，跳过")
                    await self._reply_duplicate(event, group_id)
                    return

            result = await self.analyze_image(tmp_path, event)
            if result.get("filter_result") != "有效":
                logger.info(f"[CollectImage] 转发图片无效，跳过: {result.get('reason')}")
                return

            timestamp = int(time.time())
            file_ext = self._detect_image_extension(tmp_path)
            image_filename = self._make_image_filename(file_ext)
            image_path = os.path.join(self.images_dir, image_filename)
            self._copy_image_exclusive(tmp_path, image_path)
            saved_image_path = image_path
            logger.info(f"[CollectImage] 转发图片已保存: {image_path}")

            ident = await self.identify_characters(tmp_path)
            character = ident["character"]
            confirmed = ident["confirmed"]
            ai_detect = ident["ai_detect"]
            person_count = ident["person_count"]
            confirmed_count = ident["confirmed_count"]
            not_confident_count = person_count - confirmed_count

            inserted = self.db.insert_image(
                file_hash=file_hash,
                file_path=image_path,
                file_name=image_filename,
                group_id=str(group_id),
                sender_id=str(sender_id),
                timestamp=timestamp,
                tags=result.get("tags"),
                character=character,
                description=result.get("description"),
                ai_detect=ai_detect,
                confirmed=confirmed,
                phash=phash,
            )
            db_inserted = inserted
            if not inserted:
                try:
                    os.remove(image_path)
                except FileNotFoundError:
                    pass
                raise RuntimeError("图片数据库记录写入失败")

            logger.info(f"[CollectImage] 转发图片分析完成: 人数={person_count}, 已确认={confirmed_count}, 未确认={not_confident_count}, 角色={character}, AI检测={ai_detect}")
        except Exception as e:
            if saved_image_path and not db_inserted and os.path.exists(saved_image_path):
                try:
                    os.remove(saved_image_path)
                except OSError:
                    pass
            logger.error(f"[CollectImage] 处理转发图片失败: {e}")
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    async def _init_aliases_async(self):
        """异步初始化别名库"""
        # 先检查数据目录，再检查插件代码目录
        aliases_path = os.path.join(self.plugin_dir, "aliases.json")
        if not os.path.exists(aliases_path):
            plugin_code_dir = os.path.dirname(__file__)
            aliases_path = os.path.join(plugin_code_dir, "aliases.json")
        
        if not os.path.exists(aliases_path):
            logger.info("[CollectImage] 别名库文件不存在，跳过导入")
            return
        
        try:
            if self.bangumi_sync.local:
                return
            stat = os.stat(aliases_path)
            signature = [stat.st_size, stat.st_mtime_ns]
            if self.db.get_meta('aliases_file') == signature and self.db.get_alias_count('bangumi'):
                return
            state = {}
            task = asyncio.create_task(asyncio.to_thread(self.db.import_alias_file, aliases_path, state))
            try:
                imported = await asyncio.shield(task)
            except asyncio.CancelledError:
                state['stop_requested'] = True
                await task
                raise
            self.db.save_meta('aliases_file', signature)
            logger.info(f"[CollectImage] 异步导入完成，新增 {imported} 个别名")
        except Exception as e:
            logger.error(f"[CollectImage] 导入别名失败: {e}")

    def _init_web_server(self):
        webui_enabled = getattr(self.config, 'webui_enabled', False)
        if webui_enabled:
            try:
                from .web_server import WebServer
                password = str(getattr(self.config, 'webui_password', '') or '')
                if not password or password == "admin123":
                    logger.error("[CollectImage] WebUI 未启动：请先设置非默认访问密码")
                    return
                port = getattr(self.config, 'webui_port', 9192)
                host = getattr(self.config, 'webui_host', '127.0.0.1')
                self.web_server = WebServer(self, host=host, port=port)
                asyncio.create_task(self.web_server.start())
            except Exception as e:
                logger.error(f"[CollectImage] 启动 WebUI 失败: {e}")

    async def _get_provider_id(self, event=None) -> str:
        configured_id = (getattr(self.config, 'llm_provider_id', '') or '').strip()
        if configured_id:
            try:
                provider = self.context.get_provider_by_id(provider_id=configured_id)
                if provider:
                    return configured_id
            except Exception:
                logger.warning(f"[CollectImage] 配置的 Provider '{configured_id}' 不可用，尝试回退")

        if event:
            try:
                return await self.context.get_current_chat_provider_id(umo=event.unified_msg_origin)
            except Exception:
                pass

        try:
            return await self.context.get_current_chat_provider_id(umo="default")
        except Exception:
            logger.debug("[CollectImage] 读取原始消息判断表情包失败", exc_info=True)

        try:
            all_providers = self.context.get_all_providers()
            if all_providers:
                return all_providers[0].meta().id
        except Exception:
            pass

        return None

    async def _reply_duplicate(self, event, group_id):
        probability = getattr(self.config, 'duplicate_reply_probability', 0)
        if probability <= 0:
            return

        message_id = getattr(event.message_obj, 'message_id', None)
        if not message_id:
            return

        if message_id in self._replied_message_ids:
            return

        if random.randint(1, 100) > probability:
            return

        reply_messages = getattr(self.config, 'duplicate_reply_messages', [])
        if not reply_messages:
            return

        reply_text = random.choice(reply_messages)

        try:
            bot = getattr(event, 'bot', None)
            if not bot or not hasattr(bot, 'api'):
                return

            await bot.api.call_action(
                'send_group_msg',
                group_id=int(group_id),
                message=[
                    {"type": "reply", "data": {"id": str(message_id)}},
                    {"type": "text", "data": {"text": reply_text}}
                ]
            )
            self._replied_message_ids.add(message_id)
            if len(self._replied_message_ids) > 1000:
                self._replied_message_ids.clear()
            logger.info(f"[CollectImage] 已回复重复图片: {reply_text}")
        except Exception as e:
            logger.error(f"[CollectImage] 回复重复图片失败: {e}")

    def _load_tags_library(self) -> dict:
        plugin_code_dir = os.path.dirname(__file__)
        tags_path = os.path.join(plugin_code_dir, "tags_library.json")
        try:
            with open(tags_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            logger.error(f"[CollectImage] 加载 tag 库失败: {e}")
            return {}

    def _build_tags_prompt(self) -> str:
        prompt_parts = ["以下是可选的标签分类：\n"]
        for category, tags in self.tags_library.items():
            tag_list = [f"{t['name']}({t['cn']})" for t in tags]
            prompt_parts.append(f"\n{category}: {', '.join(tag_list)}")
        return "".join(prompt_parts)

    def _sanitize_tags(self, tags: object) -> dict:
        if not isinstance(tags, dict):
            return {}
        sanitized = {}
        for category, values in tags.items():
            definitions = self.tags_library.get(category)
            if not isinstance(definitions, list) or not isinstance(values, list):
                continue
            allowed = {
                str(value)
                for definition in definitions
                if isinstance(definition, dict)
                for value in (definition.get("name"), definition.get("cn"))
                if value
            }
            selected = []
            for value in values[:3]:
                value = str(value).strip()
                if value in allowed and value not in selected:
                    selected.append(value)
            sanitized[category] = selected
        return sanitized

    @staticmethod
    def _sanitize_generated_text(value: object, max_length: int) -> str:
        text = str(value or "").replace("\x00", "").strip()
        return text[:max_length]

    def _calculate_hash(self, file_path: str) -> str:
        hash_md5 = hashlib.md5()
        with open(file_path, "rb") as f:
            for chunk in iter(lambda: f.read(4096), b""):
                hash_md5.update(chunk)
        return hash_md5.hexdigest()

    def _resolve_image_file(self, file_path: str) -> Optional[str]:
        """解析图片实际路径：优先用记录路径，其次在 images 目录内按文件名回退。

        便于数据库在多机/容器间迁移后仍能定位图片（绝对路径前缀可能已失效）。
        """
        if file_path and os.path.exists(file_path):
            return file_path
        if file_path:
            candidate = os.path.join(self.images_dir, os.path.basename(file_path))
            if os.path.exists(candidate):
                return candidate
        return None

    def _phash_dedup_enabled(self) -> bool:
        value = getattr(self.config, "enable_phash_dedup", True)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)

    def _get_phash_threshold(self) -> int:
        try:
            value = int(getattr(self.config, "phash_threshold", 24))
        except (TypeError, ValueError):
            value = 24
        return max(0, min(128, value))

    @staticmethod
    def _dhash_from_image(gray_image: "PILImage.Image", size: int) -> int:
        """对灰度图计算 size x size 的 dHash，返回 size*size 位整数。"""
        small = gray_image.resize((size + 1, size), PILImage.Resampling.LANCZOS)
        pixels = small.get_flattened_data() if hasattr(small, 'get_flattened_data') else list(small.getdata())
        bits = 0
        for row in range(size):
            offset = row * (size + 1)
            for col in range(size):
                bits = (bits << 1) | (1 if pixels[offset + col] > pixels[offset + col + 1] else 0)
        return bits

    def _calculate_phash(self, file_path: str) -> str:
        """计算感知哈希签名（对压缩/缩放/重编码鲁棒）。

        返回 80 位 hex 字符串：前 16 位为 8x8 dHash(64bit)，后 64 位为 16x16
        dHash(256bit)。8x8 粗筛版式结构，16x16 提供足够分辨率以区分「版式相同、
        内容不同」的图片（如角色介绍卡片），二者组合可在命中近重复图片的同时
        抑制误判。失败返回空串。
        """
        try:
            with PILImage.open(file_path) as img:
                gray = img.convert("L")
                d64 = self._dhash_from_image(gray, 8)
                d256 = self._dhash_from_image(gray, 16)
            return f"{d64:016x}{d256:064x}"
        except Exception as e:
            logger.warning(f"[CollectImage] 计算感知哈希失败: {file_path}, {e}")
            return ""

    @staticmethod
    def _make_image_filename(extension: str) -> str:
        extension = (extension or ".jpg").lower()
        if extension not in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"):
            extension = ".jpg"
        return f"{int(time.time())}_{uuid.uuid4().hex}{extension}"

    @staticmethod
    def _copy_image_exclusive(source_path: str, destination_path: str) -> None:
        with open(source_path, "rb") as source, open(destination_path, "xb") as destination:
            shutil.copyfileobj(source, destination, length=64 * 1024)

    @staticmethod
    def _detect_image_extension(file_path: str) -> str:
        format_extensions = {
            "JPEG": ".jpg",
            "PNG": ".png",
            "GIF": ".gif",
            "WEBP": ".webp",
            "BMP": ".bmp",
        }
        with PILImage.open(file_path) as image:
            return format_extensions.get((image.format or "").upper(), ".jpg")

    def _get_positive_int_config(self, key: str, default: int) -> int:
        try:
            value = getattr(self.config, key, None)
            if value is None and hasattr(self.config, 'get'):
                value = self.config.get(key, default)
            if isinstance(value, int):
                parsed = value
            elif isinstance(value, str):
                parsed = int(value.strip())
            else:
                parsed = default
            if not isinstance(parsed, int):
                parsed = default
            return max(1, parsed)
        except Exception:
            return default

    def _jev_filter_enabled(self) -> bool:
        """jev 判定开关：需同时提供 API key（未启用时走原 LLM 筛选）"""
        return bool(getattr(self.config, "jev_filter_api_key", ""))

    async def _jev_decide_valid_art(self, image_summary: str) -> Optional[bool]:
        """调用 Experiential Labs jev (System One) 判定图片是否为有效动漫绘画素材。
        返回 True/False，接口异常时返回 None（由调用方降级）。"""
        api_key = str(getattr(self.config, "jev_filter_api_key", ""))
        if not api_key:
            return None
        api_base = str(getattr(self.config, "jev_filter_api_base", "https://api.experientiallabs.ai/v1")).rstrip("/")
        threshold = self._get_positive_int_config("jev_filter_threshold", 50) / 100.0
        try:
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            }
            payload = {
                "model": str(getattr(self.config, "jev_filter_model", "jev-latest")),
                "state": {
                    "task": "判定一张图片是否为值得收录的有效动漫绘画素材",
                    "image_summary": image_summary,
                },
                "questions": {
                    "valid_art": {
                        "type": "noul",
                        "instructions": "这张图片是人工绘制的动漫风格绘画：插画、CG、漫画或游戏角色立绘；而不是照片、表情包、截图、二维码、UI界面、广告图或纯文字图片。",
                        "criteria": {
                            "true": "人工绘制的动漫风格插画、CG、漫画或游戏角色立绘。",
                            "false": "照片、表情包、截图、二维码、UI界面、广告图、纯文字图片等无效内容。",
                        },
                    }
                },
            }
            timeout = aiohttp.ClientTimeout(total=30)
            session = self.api_session()
            async with session.post(f"{api_base}/systemone", headers=headers, json=payload, timeout=timeout) as resp:
                if resp.status != 200:
                    logger.warning(f"[CollectImage] jev 判定接口返回 HTTP {resp.status}，降级使用原LLM筛选")
                    return None
                data = await resp.json()
            noul = data.get("answers", {}).get("valid_art", {}).get("noul")
            if noul is None:
                logger.warning(f"[CollectImage] jev 判定返回缺少 noul 字段: {data}")
                return None
            is_valid = float(noul) >= threshold
            logger.info(f"[CollectImage] jev 判定结果: noul={noul:.2f} (阈值 {threshold:.2f}) -> {'有效' if is_valid else '无效'}")
            return is_valid
        except Exception as e:
            logger.warning(f"[CollectImage] jev 判定异常: {e}，降级使用原LLM筛选")
            return None

    def _check_image_size(self, file_path: str) -> Optional[bool]:
        """检查图片尺寸，宽高阈值来自插件配置。"""
        min_width = self._get_positive_int_config('min_image_width', 600)
        min_height = self._get_positive_int_config('min_image_height', 600)
        max_download_bytes = self._get_positive_int_config('max_download_size_mb', 10) * 1024 * 1024
        max_pixels = self._get_positive_int_config('max_image_pixels', 40_000_000)
        try:
            if os.path.getsize(file_path) > max_download_bytes:
                logger.warning(f"[CollectImage] 图片文件超过大小限制，跳过: {file_path}")
                return None
            with PILImage.open(file_path) as img:
                width, height = img.size
                if width <= 0 or height <= 0 or width * height > max_pixels:
                    logger.warning(f"[CollectImage] 图片像素数量超过限制，跳过: {width}x{height}")
                    return None
                if width < min_width or height < min_height:
                    return False
                return True
        except FileNotFoundError:
            logger.warning(f"[CollectImage] 图片文件不存在，跳过: {file_path}")
            return None
        except Exception as e:
            logger.warning(f"[CollectImage] 图片尺寸检查失败: {file_path}, {e}")
            return None

    def _is_sticker(self, img: Image, event: AstrMessageEvent | None = None, img_index: int = 0) -> bool:
        def is_emoji_summary(summary: object) -> bool:
            if not summary:
                return False
            s = str(summary).lower()
            return '表情' in s or 'emoji' in s or 'sticker' in s

        def is_sub_type_emoji(sub_type: object) -> bool:
            if sub_type is None:
                return False
            if sub_type == 1 or sub_type == "1":
                return True
            try:
                return int(sub_type) == 1
            except (ValueError, TypeError):
                return False

        image_segments = None
        if event and hasattr(event, 'message_obj') and hasattr(event.message_obj, 'raw_message'):
            raw_event = event.message_obj.raw_message
            if hasattr(raw_event, 'message') and isinstance(raw_event.message, list):
                image_segments = [
                    seg for seg in raw_event.message
                    if isinstance(seg, dict) and seg.get('type') == 'image'
                ]

        if image_segments and img_index < len(image_segments):
            matched_data = image_segments[img_index].get('data', {}) or {}
            
            sub_type = matched_data.get('sub_type')
            if is_sub_type_emoji(sub_type):
                return True

            summary = matched_data.get('summary', '')
            if is_emoji_summary(summary):
                return True

            if matched_data.get('emoji_id') or matched_data.get('emoji_package_id'):
                return True

            url = matched_data.get('url', '')
            if url:
                url_str = str(url).lower()
                if 'vip.qq.com/club/item/parcel' in url_str or 'gxh.vip.qq.com' in url_str:
                    return True

        if hasattr(img, 'subType') and is_sub_type_emoji(img.subType):
            return True

        if hasattr(img, '__dict__'):
            sub_type_underscore = img.__dict__.get('sub_type')
            if is_sub_type_emoji(sub_type_underscore):
                return True

        try:
            raw_data = img.toDict()
            if isinstance(raw_data, dict) and 'data' in raw_data:
                data = raw_data['data']
                
                sub_type = data.get('sub_type') or data.get('subType')
                if is_sub_type_emoji(sub_type):
                    return True

                summary = data.get('summary', '')
                if is_emoji_summary(summary):
                    return True

                if data.get('emoji_id') or data.get('emoji_package_id'):
                    return True

                img_type = data.get('type') or data.get('imageType') or data.get('image_type')
                if img_type in ['emoji', 'sticker', 'face', 'meme']:
                    return True
        except Exception:
            pass

        if is_sub_type_emoji(getattr(img, 'subType', None)):
            return True
        if is_emoji_summary(getattr(img, 'summary', None)):
            return True
        if getattr(img, 'emoji_id', None) or getattr(img, 'emoji_package_id', None):
            return True

        return False

    @staticmethod
    def _debug_source(group_id: str, sender_id: str, **extra: object) -> str:
        parts = [f"group={group_id}", f"sender={sender_id}"]
        for key, value in extra.items():
            if value is not None:
                parts.append(f"{key}={value}")
        return ", ".join(parts)

    @staticmethod
    def _processed_message_type(segment: object) -> Optional[str]:
        if isinstance(segment, Image):
            return "Image"
        if isinstance(segment, Forward):
            return "Forward"
        if isinstance(segment, dict) and segment.get('type') == 'image':
            return "dict.image"
        return None

    @filter.event_message_type(EventMessageType.GROUP_MESSAGE)
    async def on_group_message(self, event: AstrMessageEvent, **kwargs):
        group_id = str(event.get_group_id()).strip()
        allowed_groups = _normalize_allowed_groups(
            self.config.get("allowed_groups", [])
        )

        if not allowed_groups or group_id not in allowed_groups:
            return

        sender_id = event.get_sender_id()

        messages = event.get_messages()
        processed_types = [
            f"{i}:{processed_type}"
            for i, msg in enumerate(messages)
            if (processed_type := self._processed_message_type(msg))
        ]
        if processed_types:
            source = self._debug_source(group_id, sender_id)
            logger.info(f"[CollectImage] 消息链: 来源=({source}), 共{len(messages)}条, 已处理类型={processed_types}")
        
        for i, msg in enumerate(messages):
            # 处理普通图片
            if isinstance(msg, Image):
                source = self._debug_source(group_id, sender_id, index=i)
                logger.info(f"[CollectImage] 处理消息类型: Image, 来源=({source}), 内容={msg}")
                await self._process_single_image(msg, event, group_id, sender_id, i)
            
            # 处理合并转发消息 (Forward 类型)
            elif isinstance(msg, Forward):
                source = self._debug_source(group_id, sender_id, index=i)
                logger.info(f"[CollectImage] 处理消息类型: Forward, 来源=({source}), id={msg.id}, 内容={msg}")
                await self._process_forward_message(msg.id, event, group_id, sender_id)

    async def _process_forward_message(self, forward_id, event: AstrMessageEvent, group_id: str, sender_id: str) -> None:
        """处理合并转发消息，通过API获取内容"""
        if not forward_id:
            logger.warning("[CollectImage] 转发消息无ID")
            return
        
        bot = getattr(event, 'bot', None)
        if not bot or not hasattr(bot, 'api'):
            logger.warning("[CollectImage] 无法获取 bot 对象")
            return
        
        try:
            source = self._debug_source(group_id, sender_id, forward_id=forward_id)
            logger.info(f"[CollectImage] 调用 get_forward_msg API, 来源=({source})")
            result = await bot.api.call_action('get_forward_msg', id=str(forward_id))
            logger.info(f"[CollectImage] get_forward_msg 返回: 来源=({source}), 内容={result}")
            
            if not isinstance(result, dict):
                logger.warning(f"[CollectImage] API返回格式错误: {type(result)}")
                return
            
            messages = result.get('messages', [])
            if not messages:
                logger.warning("[CollectImage] 转发消息为空")
                return
            
            logger.info(f"[CollectImage] 转发消息包含 {len(messages)} 个节点, 来源=({source})")
            
            # 解析每个节点的消息
            for node_index, msg_item in enumerate(messages):
                message_content = msg_item.get('message', [])
                if not isinstance(message_content, list):
                    continue
                
                node_sender = msg_item.get('sender') or msg_item.get('user_id') or msg_item.get('nickname')
                node_source = self._debug_source(group_id, sender_id, forward_id=forward_id, node=node_index, node_sender=node_sender)
                processed_segments = [
                    f"{seg_index}:{processed_type}"
                    for seg_index, segment in enumerate(message_content)
                    if (processed_type := self._processed_message_type(segment)) in ("Image", "dict.image")
                ]
                if processed_segments:
                    processed_content = [
                        segment
                        for segment in message_content
                        if self._processed_message_type(segment) in ("Image", "dict.image")
                    ]
                    logger.info(f"[CollectImage] 节点消息内容: 来源=({node_source}), 已处理类型={processed_segments}, 内容={processed_content}")
                
                for seg_index, segment in enumerate(message_content):
                    if isinstance(segment, Image):
                        segment_source = self._debug_source(group_id, sender_id, forward_id=forward_id, node=node_index, segment=seg_index, node_sender=node_sender)
                        logger.info(f"[CollectImage] 处理消息类型: Forward.Image, 来源=({segment_source}), 内容={segment}")
                        await self._process_single_image(segment, event, group_id, sender_id, 0)
                    elif isinstance(segment, dict) and segment.get('type') == 'image':
                        # 字典格式的图片消息段
                        file_data = segment.get('data', {})
                        file_url = file_data.get('url') or file_data.get('file', '')
                        if file_url:
                            segment_source = self._debug_source(group_id, sender_id, forward_id=forward_id, node=node_index, segment=seg_index, node_sender=node_sender)
                            logger.info(f"[CollectImage] 处理消息类型: Forward.dict.image, 来源=({segment_source}), 内容={segment}")
                            await self._process_image_by_url(file_url, event, group_id, sender_id)
        
        except Exception as e:
            logger.error(f"[CollectImage] 处理转发消息失败: {e}")

    async def _process_image_by_url(self, image_url: str, event: AstrMessageEvent, group_id: str, sender_id: str) -> None:
        if image_url and image_url in self._queued_image_ids:
            logger.info("[CollectImage] 转发图片已在队列中，跳过")
            return
        if image_url:
            self._queued_image_ids.add(image_url)
        await self._image_queue.put({
            'type': 'forward',
            'image_url': image_url,
            'event': event,
            'group_id': group_id,
            'sender_id': sender_id,
            'image_id': image_url,
        })

    async def _process_single_image(self, msg: Image, event: AstrMessageEvent, group_id: str, sender_id: str, img_index: int = 0) -> None:
        image_id = msg.url or msg.file or ""
        if image_id and image_id in self._queued_image_ids:
            logger.info("[CollectImage] 图片已在队列中，跳过")
            return
        if self._is_sticker(msg, event, img_index):
            logger.info("[CollectImage] 跳过表情包")
            return

        if image_id:
            self._queued_image_ids.add(image_id)
        local_path = None
        cleanup_path = None
        queued = False
        try:
            local_path, cleanup_path = await self._get_single_image_file_path(msg)
            if not local_path:
                logger.warning("[CollectImage] 无法获取图片本地文件，跳过")
                return
            original_image_ref = msg.url or msg.file or ""
            image_url = original_image_ref if original_image_ref.startswith(("http://", "https://")) else local_path
            await self._image_queue.put({
                'type': 'single',
                'local_path': local_path,
                'cleanup_path': cleanup_path,
                'image_url': image_url,
                'event': event,
                'group_id': group_id,
                'sender_id': sender_id,
                'image_id': image_id,
            })
            queued = True
        finally:
            if image_id and not queued:
                self._queued_image_ids.discard(image_id)
            if cleanup_path and not queued and os.path.exists(cleanup_path):
                try:
                    os.remove(cleanup_path)
                except OSError as e:
                    logger.debug(f"[CollectImage] 清理未入队临时图片失败: {cleanup_path}, {e}")

    async def _llm_generate_with_retry(self, provider_id: str, prompt: str, image_urls: list, max_retries: int = 2) -> str:
        """带重试逻辑的 LLM 调用"""
        for attempt in range(max_retries + 1):
            try:
                llm_resp = await self.context.llm_generate(
                    chat_provider_id=provider_id,
                    prompt=prompt,
                    image_urls=image_urls,
                )
                return llm_resp.completion_text.strip()
            except Exception as e:
                if attempt < max_retries:
                    logger.warning(f"[CollectImage] LLM 调用失败 (尝试 {attempt + 1}/{max_retries + 1}): {e}")
                    await asyncio.sleep(1)
                else:
                    raise

    async def _analyze_image_content(self, provider_id: str, image_url: str) -> dict:
        """提取标签与描述，兼容仅支持分步回答的模型。"""
        tags_prompt = self._build_tags_prompt() + (
            '每类最多选择三个匹配的中文标签，返回以分类名为键、标签数组为值的 JSON 对象。')
        desc_prompt = '用不超过30字的一句话描述画面，省略人物姓名。'
        prompt = tags_prompt + desc_prompt + '仅返回 {"tags": {...}, "description": "..."}。'
        text = await self._llm_generate_with_retry(provider_id, prompt, [image_url])

        def parse_object(value):
            try:
                return json.JSONDecoder().raw_decode(value[value.index('{'):])[0]
            except ValueError:
                return {}

        data = parse_object(text)
        tags = data.get('tags')
        if not isinstance(tags, dict):
            tags = self._sanitize_tags(data)
            if not tags:
                tags = parse_object(await self._llm_generate_with_retry(provider_id, tags_prompt, [image_url]))
        description = data.get('description')
        if not isinstance(description, str) or not description.strip():
            description = await self._llm_generate_with_retry(provider_id, desc_prompt, [image_url])
        return {'tags': self._sanitize_tags(tags), 'description': self._sanitize_generated_text(description, 500)}

    async def identify_characters(self, file_path: str, vlm_character_text=None, event=None) -> dict:
        """仅解析 AnimeTrace 的有效候选。保留旧调用参数以兼容外部调用。"""
        result = await self.recognize_character_from_file(file_path)
        boxes = [box for box in result.get('all_results') or []
                 if isinstance(box, dict) and self._extract_characters([box]) != '[]']
        source = result.get('source')
        if source not in ('rate_limited', 'cooldown'):
            source = 'animetrace' if boxes else 'none'
        else:
            boxes = []
        confident = sum(not box.get('not_confident') for box in boxes)
        return {
            'character': self._extract_characters(boxes),
            'confirmed': int(bool(boxes) and confident == len(boxes)),
            'ai_detect': 'true' if str(result.get('ai_detect')).lower() in ('true', '1', 'yes') else 'false',
            'person_count': len(boxes), 'confirmed_count': confident, 'source': source,
            'rate_limited': source in ('rate_limited', 'cooldown'),
            'cooldown_remaining_s': result.get('cooldown_remaining_s', 0),
        }

    async def analyze_image(self, image_url: str, event: AstrMessageEvent) -> dict:
        try:
            provider_id = await self._get_provider_id(event)
            if not provider_id:
                return {'filter_result': '错误', 'reason': '没有可用的视觉模型', 'tags': {}, 'description': ''}

            async def content_result():
                content = {'tags': {}, 'description': ''}
                if self.config.get('enable_llm_content', True):
                    content = await self._analyze_image_content(provider_id, image_url)
                return {'filter_result': '有效', 'reason': '', **content}

            filter_prompt = getattr(self.config, "filter_prompt", "") or """请判断这张图片是否是有效的绘画素材。
有效：有人物、角色、场景、物品等具体内容的动漫风格绘画、插画 CG、漫画、游戏立绘等人工绘制的图片。
无效：照片、漫画，写实图片、截图、表情包、大段文字、二维码、UI界面、广告图、纯文字图片、模板图等无意义内容。
请直接回答"有效"或"无效"，，无需其他解释。"""

            # 先生成图片内容描述（jev 是文本判定模型，需要 VLM 先读图）
            jev_summary = ""
            if self._jev_filter_enabled():
                try:
                    jev_summary = self._sanitize_generated_text(
                        await self._llm_generate_with_retry(
                            provider_id,
                            "Describe what this image is in English: the art medium (photo/hand-drawn illustration/CG/comic/screenshot/sticker/text), the subject, and the style. One short paragraph.",
                            [image_url],
                        ),
                        500,
                    )
                except Exception as e:
                    logger.warning(f"[CollectImage] 生成jev判定用图片描述失败: {e}")

            if jev_summary:
                jev_valid = await self._jev_decide_valid_art(jev_summary)
                if jev_valid is True:
                    logger.info("[CollectImage] 筛选结果: 有效 (jev)")
                    return await content_result()
                if jev_valid is False:
                    logger.info("[CollectImage] 筛选结果: 无效 (jev)")
                    return {
                        "filter_result": "无效",
                        "reason": f"jev判定: {jev_summary}",
                        "tags": [],
                        "character": "",
                        "description": ""
                    }
                # jev_valid is None: 接口异常，继续走原 LLM 筛选

            filter_result = await self._llm_generate_with_retry(provider_id, filter_prompt, [image_url])
            logger.info(f"[CollectImage] 筛选结果: {filter_result}")

            if "无效" in filter_result:
                return {
                    "filter_result": "无效",
                    "reason": filter_result,
                    "tags": [],
                    "character": "",
                    "description": ""
                }

            return await content_result()

        except Exception as e:
            logger.error(f"[CollectImage] 分析失败: {e}")
            return {
                "filter_result": "错误",
                "reason": str(e),
                "tags": [],
                "character": "",
                "description": ""
            }

    # ---------------- AnimeTrace 调用：全局节流 + 重试 + 熔断冷却 ----------------
    _ANIME_TRACE_URL = 'https://api.animetrace.com/v1/search'
    _ANIME_TRACE_BUSY_KEYWORDS = ("频繁", "繁忙", "限流", "稍后", "busy", "limit", "too many", "rate")

    def _get_nonneg_int_config(self, key: str, default: int) -> int:
        try:
            value = getattr(self.config, key, None)
            if value is None and hasattr(self.config, 'get'):
                value = self.config.get(key, default)
            if isinstance(value, bool) or value is None:
                return default
            return max(0, int(str(value).strip()))
        except Exception:
            return default

    def _anime_trace_state(self) -> dict:
        state = getattr(self, "_anime_trace_rt", None)
        if state is None:
            state = dict(lock=asyncio.Lock(), last_request=0.0, cooldown_until=0.0,
                         retrying=False, current_backoff_s=0, active_retry_attempt=0, queue_depth=0,
                         stats=TraceStats(getattr(self, 'db', None)))
            self._anime_trace_rt = state
        return state

    def _trace_config(self):
        return dict(delay=self._get_positive_int_config('anime_trace_delay', 3),
                    max_retries=min(self._get_nonneg_int_config('anime_trace_max_retries', 3), 8),
                    cooldown=self._get_nonneg_int_config('anime_trace_cooldown', 120),
                    timeout=self._get_positive_int_config('anime_trace_timeout', 30))

    def get_animetrace_stats(self):
        state = self._anime_trace_state()
        return state['stats'].snapshot(state, self._trace_config())

    def reset_animetrace_cooldown(self, reset_counters=False):
        state = self._anime_trace_state()
        state['cooldown_until'] = 0
        if reset_counters:
            state['stats'].reset()
        return self.get_animetrace_stats()

    async def _anime_trace_post_once(self, form_fields: dict) -> tuple:
        """发送一次请求。返回 (kind, payload, retry_after)。

        kind: ok / rate_limited / retryable / fatal
        """
        form = aiohttp.FormData()
        for k, v in form_fields.items():
            form.add_field(k, v)
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Origin': 'https://ai.animedb.cn',
            'Referer': 'https://ai.animedb.cn/',
            'Accept': 'application/json, text/plain, */*',
        }
        timeout_s = self._get_positive_int_config('anime_trace_timeout', 30)
        try:
            session = self.api_session()
            async with session.post(self._ANIME_TRACE_URL, data=form, headers=headers,
                                    timeout=aiohttp.ClientTimeout(total=timeout_s)) as resp:
                if resp.status == 429:
                    return 'rate_limited', 'HTTP 429', parse_retry_after(resp.headers.get('Retry-After'))
                if resp.status >= 500 or resp.status in (408, 425):
                    return 'retryable', f'HTTP {resp.status}', 0.0
                if resp.status != 200:
                    return 'fatal', f'HTTP {resp.status}', 0.0
                try:
                    result = await resp.json(content_type=None)
                except ValueError:
                    return 'retryable', '非 JSON 响应', 0.0
        except asyncio.TimeoutError:
            return "retryable", f"请求超时 ({timeout_s}s)", 0.0
        except aiohttp.ClientError as e:
            return "retryable", f"网络错误: {e}", 0.0

        if not isinstance(result, dict):
            return "retryable", f"响应格式异常: {str(result)[:200]}", 0.0

        code = result.get("code")
        if code != 0:
            msg = ' '.join(str(result.get(k) or '') for k in ('detail', 'zh_message', 'msg', 'message'))
            if str(code) == '429' or any(kw in msg.lower() for kw in self._ANIME_TRACE_BUSY_KEYWORDS):
                return "rate_limited", f"code={code}, msg={msg}", 0.0
            return "fatal", f"code={code}, msg={msg}", 0.0

        data = result.get("data", []) or []
        if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
            return 'retryable', '响应框格式异常', 0.0
        valid_data = [item for item in data if item.get('box_id') != 'error']
        if data and not valid_data:
            return 'rate_limited', f'box_id=error ({len(data)})', 0.0
        return "ok", {"ai": str(result.get("ai", "")), "data": valid_data}, 0.0

    async def recognize_character(self, image_url: Optional[str] = None, image_base64: Optional[str] = None) -> dict:
        """调用 AnimeTrace API 识别角色，返回完整结果。

        - 全局串行 + 最小请求间隔（anime_trace_delay），无论成败都计入间隔；
        - 429 / 错误框 / 繁忙 / 超时 / 5xx 指数退避重试（anime_trace_max_retries）；
        - 重试耗尽仍被限流时进入熔断冷却。
        """
        if image_base64:
            fields = {'base64': image_base64}
        elif image_url:
            fields = {'url': image_url}
        else:
            logger.error("[CollectImage] 角色识别缺少图片输入")
            return {"character": "未知", "ai_detect": "识别失败", "all_results": []}
        fields.update({'model': 'animetrace-yuri-4.2', 'is_multi': '1', 'ai_detect': '1'})

        state = self._anime_trace_state()
        state['queue_depth'] += 1
        try:
            await state['lock'].acquire()
        finally:
            state['queue_depth'] -= 1
        try:
            return await self._trace_request(fields, state)
        finally:
            state.update(retrying=False, current_backoff_s=0, active_retry_attempt=0)
            state['lock'].release()

    async def _trace_request(self, fields, state):
        config = self._trace_config()
        stats = state['stats']
        remaining = math.ceil(state['cooldown_until'] - time.monotonic())
        if remaining > 0:
            stats.record(cooldown_skipped_count=1)
            return dict(character='未知', all_results=[], ai_detect='冷却中', source='cooldown',
                        cooldown_remaining_s=remaining, rate_limited=True)

        interval = config['delay']
        for attempt in range(config['max_retries'] + 1):
            wait = state['last_request'] + interval - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            started = time.monotonic()
            try:
                kind, payload, retry_after = await self._anime_trace_post_once(fields)
            except Exception as exc:
                kind, payload, retry_after = 'fatal', str(exc), 0.0
            finally:
                state['last_request'] = time.monotonic()
            metrics = dict(latency=(state['last_request'] - started) * 1000,
                           retry_count=int(attempt > 0))
            if kind == 'ok':
                boxes = payload['data']
                found = self._extract_characters(boxes) != '[]'
                stats.record(**metrics, success_count=int(found), empty_count=int(not found),
                             retry_recovered_count=int(attempt > 0))
                return dict(character='未知', ai_detect=payload['ai'], all_results=boxes,
                            source='animetrace' if found else 'none', rate_limited=False,
                            cooldown_remaining_s=0)

            limited = kind == 'rate_limited'
            if limited:
                metrics.update(limit_reason=payload, http_429_count=int(payload == 'HTTP 429'),
                               rate_limit_box_count=int('box_id=error' in payload or payload == 'error box'))
            else:
                metrics['error'] = payload
            if kind == 'fatal' or attempt == config['max_retries']:
                cooldown = config['cooldown'] if limited else 0
                state['cooldown_until'] = time.monotonic() + cooldown if cooldown else 0
                stats.record(**metrics, exhausted_count=int(kind != 'fatal'),
                             cooldown_trigger_count=int(cooldown > 0))
                logger.warning(f'[CollectImage] AnimeTrace 请求失败，{payload}')
                return dict(character='未知', all_results=[], ai_detect='限流' if limited else '识别失败',
                            source='rate_limited' if limited else 'none', rate_limited=limited,
                            cooldown_remaining_s=cooldown)
            stats.record(**metrics)
            backoff = min(max(interval * (2 ** (attempt + 1)), retry_after), 90.0) + random.uniform(0.2, 1.2)
            state.update(retrying=True, current_backoff_s=backoff, active_retry_attempt=attempt + 1)
            logger.warning(f'[CollectImage] AnimeTrace {payload}，{backoff:.1f}s 后重试')
            await asyncio.sleep(backoff)
            state['current_backoff_s'] = 0

    async def recognize_character_from_file(self, file_path: str) -> dict:
        """从本地文件识别角色（使用 base64 上传），图片过大时自动压缩"""
        try:
            # 从配置获取参数
            max_file_size_mb = getattr(self.config, 'max_file_size_mb', 2)
            max_dimension = getattr(self.config, 'max_image_dimension', 2000)
            jpeg_quality = getattr(self.config, 'jpeg_quality', 85)
            
            # 检查文件大小
            file_size = os.path.getsize(file_path)
            image_base64 = None
            
            if file_size > max_file_size_mb * 1024 * 1024:
                logger.info(f"[CollectImage] 图片文件过大 ({file_size/1024/1024:.2f}MB > {max_file_size_mb}MB)，进行压缩")
                with PILImage.open(file_path) as img:
                    # 获取原始尺寸
                    width, height = img.size
                    
                    # 计算缩放比例（等比例缩放）
                    if max(width, height) > max_dimension:
                        scale = max_dimension / max(width, height)
                        new_width = int(width * scale)
                        new_height = int(height * scale)
                        img = img.resize((new_width, new_height), PILImage.Resampling.LANCZOS)
                        logger.info(f"[CollectImage] 缩放图片: {width}x{height} -> {new_width}x{new_height}")
                    
                    # 转换为RGB（如果是RGBA）
                    if img.mode in ('RGBA', 'P'):
                        img = img.convert('RGB')
                    
                    # 压缩保存
                    buffer = BytesIO()
                    img.save(buffer, format='JPEG', quality=jpeg_quality, optimize=True)
                    image_base64 = base64.b64encode(buffer.getvalue()).decode('utf-8')
                    logger.info(f"[CollectImage] 压缩后大小: {len(buffer.getvalue())/1024:.2f}KB")
            else:
                # 文件大小正常，直接读取
                with open(file_path, 'rb') as f:
                    image_base64 = base64.b64encode(f.read()).decode('utf-8')
            
            return await self.recognize_character(image_url=None, image_base64=image_base64)
        except Exception as e:
            logger.error(f"[CollectImage] 读取图片文件失败: {e}")
            return {"character": "未知", "ai_detect": "识别失败", "all_results": []}

    def _extract_characters(self, all_results: list) -> str:
        """从 AnimeTrace 结果中提取角色名和作品，返回 JSON 数组
        - not_confident=true: 取前2个
        - not_confident=false: 取第1个
        """
        if not all_results:
            return "[]"
        
        characters = []
        error_keywords = ("contact@animetrace.com", "animetrace.com", "当前无法识别", "无法识别", "请联系管理员")
        
        for item in all_results:
            if item.get("box_id") == "error":
                continue
            char_list = item.get("character", [])
            if not isinstance(char_list, list) or not char_list:
                continue
            
            # 根据 not_confident 决定取几个
            is_not_confident = item.get("not_confident", False)
            max_take = 2 if is_not_confident else 1
            
            for char_info in char_list[:max_take]:
                if not isinstance(char_info, dict):
                    continue
                char_name = str(char_info.get('character') or '').strip()
                char_work = str(char_info.get('work') or '').strip()
                if not char_name:
                    continue
                # 过滤包含错误文案的伪结果
                if any(kw in char_name.lower() or kw in char_work.lower() for kw in error_keywords):
                    continue
                characters.append({
                    "name": char_name,
                    "work": char_work or ""
                })
        
        if not characters:
            return "[]"
        return json.dumps(characters, ensure_ascii=False)

    def _delete_collected_image(self, image_id: int) -> Optional[dict]:
        """删除图库中的图片记录及文件，返回被删除的记录；不存在返回 None。"""
        image = self.db.get_image_by_id(image_id)
        if not image:
            return None
        resolved = self._resolve_image_file(image.get("file_path"))
        if resolved:
            try:
                os.remove(resolved)
            except OSError as e:
                logger.warning(f"[CollectImage] 删除图片文件失败: {resolved}, {e}")
        if not self.db.delete_image(image_id):
            return None
        logger.info(f"[CollectImage] 已通过聊天指令删除图片 id={image_id}")
        return image

    async def _match_quoted_image_file(self, file_path: str) -> Optional[int]:
        """按 MD5 精确匹配，失败后按严格阈值的感知哈希匹配图库图片。"""
        file_hash = await asyncio.to_thread(self._calculate_hash, file_path)
        image = self.db.get_image_by_hash(file_hash)
        if image:
            return image["id"]
        phash = await asyncio.to_thread(self._calculate_phash, file_path)
        if phash:
            similar = self.db.find_similar_phash(phash, threshold=QUOTED_IMAGE_PHASH_THRESHOLD)
            if similar:
                return similar["id"]
        return None

    async def _match_quoted_image_segment(self, segment: object) -> Optional[int]:
        local_path = cleanup_path = None
        try:
            if isinstance(segment, Image):
                local_path, cleanup_path = await self._get_single_image_file_path(segment)
            elif isinstance(segment, dict) and segment.get("type") == "image":
                data = segment.get("data") or {}
                url = data.get("url") or data.get("file") or ""
                if url.startswith(("http://", "https://")):
                    local_path = cleanup_path = await self._download_image_safely(url)
            if not local_path:
                return None
            return await self._match_quoted_image_file(local_path)
        except Exception as e:
            logger.warning(f"[CollectImage] 匹配引用图片失败: {e}")
            return None
        finally:
            if cleanup_path and os.path.exists(cleanup_path):
                try:
                    os.remove(cleanup_path)
                except OSError as e:
                    logger.debug(f"[CollectImage] 清理引用图片临时文件失败: {cleanup_path}, {e}")

    async def _get_quoted_segments(self, event: AstrMessageEvent, reply: Reply) -> list:
        """取被引用消息的消息段；适配器未带 chain 时通过 get_msg 补取。"""
        if reply.chain:
            return list(reply.chain)
        bot = getattr(event, "bot", None)
        if not reply.id or not bot or not hasattr(bot, "api"):
            return []
        try:
            result = await bot.api.call_action("get_msg", message_id=int(reply.id))
        except Exception as e:
            logger.warning(f"[CollectImage] 获取被引用消息失败: id={reply.id}, {e}")
            return []
        message = result.get("message") if isinstance(result, dict) else None
        return message if isinstance(message, list) else []

    async def _find_quoted_image_ids(self, event: AstrMessageEvent) -> tuple[bool, list[int]]:
        """返回 (是否引用了图片/编号消息, 匹配到的图库编号列表)。"""
        found_any = False
        ids: list[int] = []
        for reply in (m for m in event.get_messages() if isinstance(m, Reply)):
            segments = await self._get_quoted_segments(event, reply)
            texts = [reply.message_str or ""]
            for segment in segments:
                if isinstance(segment, Plain):
                    texts.append(segment.text or "")
                elif isinstance(segment, dict) and segment.get("type") == "text":
                    texts.append(str((segment.get("data") or {}).get("text") or ""))
                elif self._processed_message_type(segment) in ("Image", "dict.image"):
                    found_any = True
                    image_id = await self._match_quoted_image_segment(segment)
                    if image_id and image_id not in ids:
                        ids.append(image_id)
            # 机器人 /moe 发出的消息带有 #编号，可作为兜底
            for match in set(_MOE_ID_PATTERN.findall(" ".join(texts))):
                found_any = True
                if int(match) not in ids:
                    ids.append(int(match))
        return found_any, ids

    async def _handle_moe_delete(self, event: AstrMessageEvent, rest: str):
        if not event.is_admin():
            yield event.plain_result("仅管理员可删除图片").stop_event()
            return

        usage = "用法：引用图片消息发送 /moe delete，或 /moe delete <编号> [编号...]"
        if rest:
            image_ids, invalid = _parse_image_ids(rest)
            if invalid or not image_ids:
                yield event.plain_result(f"无法识别的编号：{' '.join(invalid) or rest}\n{usage}").stop_event()
                return
        else:
            quoted, image_ids = await self._find_quoted_image_ids(event)
            if not quoted:
                yield event.plain_result(usage).stop_event()
                return
            if not image_ids:
                yield event.plain_result("被引用的图片不在图库中").stop_event()
                return

        if len(image_ids) > MOE_DELETE_MAX_IDS:
            yield event.plain_result(f"单次最多删除 {MOE_DELETE_MAX_IDS} 张图片").stop_event()
            return

        deleted, missing = [], []
        for image_id in image_ids:
            (deleted if self._delete_collected_image(image_id) else missing).append(image_id)

        parts = []
        if deleted:
            parts.append("已删除 " + "、".join(f"#{i}" for i in deleted))
        if missing:
            parts.append("未找到 " + "、".join(f"#{i}" for i in missing))
        yield event.plain_result("；".join(parts)).stop_event()

    @filter.llm_tool(name="search_moe_images")
    async def search_moe_images(self, event: AstrMessageEvent, query: str = "", character: str = "",
                                work: str = "", tag: str = "", count: int = 1,
                                send_image: bool = True) -> str:
        """检索图库，支持中文、日文和罗马音别名。多个条件须同时满足。

        Args:
            query (str): 角色、作品、标签或画面描述关键词。
            character (str): 限定角色名称或别名。
            work (str): 限定作品名称或别名。
            tag (str): 限定画面标签。
            count (int): 返回图片数量，范围 1 到 5。
            send_image (bool): 是否向当前会话发送图片及编号。

        Returns:
            str: 图片编号、角色与作品、标签、描述和发送状态的 JSON 摘要。
        """
        if not self.config.get('enable_llm_tools', True):
            return '图库工具未启用'
        images = await asyncio.to_thread(self.db.search_images, keyword=query, character=character,
                                         work=work, tag=tag, limit=max(1, min(int(count), 5)), random=True)
        summary = []
        for image in images:
            sent = False
            path = self._resolve_image_file(image['file_path']) if send_image else None
            if path:
                await event.send(event.chain_result([Image.fromFileSystem(path), Plain(f"#{image['id']}")]))
                sent = True
            summary.append(dict(id=image['id'], sent=sent, description=image['description'],
                                **self.db.image_summary(image)))
        return json.dumps({'images': summary}, ensure_ascii=False)

    @filter.llm_tool(name="resolve_character_alias")
    async def resolve_character_alias(self, event: AstrMessageEvent, name: str) -> str:
        """查询角色或作品的标准名称、别名和图库收录数量。

        Args:
            name (str): 需要解析的角色名、作品名或别名。

        Returns:
            str: Bangumi 名称、别名、图库实际名称及匹配张数的 JSON 摘要。
        """
        if not self.config.get('enable_llm_tools', True):
            return '图库工具未启用'
        result = await asyncio.to_thread(self.db.resolve_alias, name)
        return json.dumps(result, ensure_ascii=False)

    def _moe_image_result(self, event: AstrMessageEvent, img: dict):
        return event.chain_result([
            Image.fromFileSystem(img["file_path"]),
            Plain(f"#{img['id']}"),
        ]).stop_event()

    @filter.command("moe", alias={"/moe"})
    async def moe(self, event: AstrMessageEvent, args: GreedyStr):
        """搜索角色或标签的图片（模糊匹配+随机）；/moe delete 删除图片"""
        event.stop_event()

        delete_args = _parse_moe_delete_args(args)
        if delete_args is not None:
            async for result in self._handle_moe_delete(event, delete_args):
                yield result
            return

        kw, count = _parse_moe_args(args)

        if not kw:
            results = await asyncio.to_thread(self.db.search_all_random_with_alias, keyword="", limit=1)
            if not results:
                yield event.plain_result("暂无图片").stop_event()
                return
            for img in results:
                yield self._moe_image_result(event, img)
            return

        if kw == "stats":
            total = self.db.count_images()
            yield event.plain_result(f"📊 图片收集统计\n\n共收集 {total} 张图片").stop_event()
            return

        if self.db.count_images() == 0:
            yield event.plain_result(
                "图库为空，请先在插件配置的 allowed_groups 中添加群号，再发送图片进行收集。"
            ).stop_event()
            return
        
        # 优先搜索角色（含别名匹配）
        results = await asyncio.to_thread(self.db.search_character_random_with_alias, keyword=kw, limit=count)
        
        # 角色没找到再搜索标签和描述（含别名匹配）
        if not results:
            results = await asyncio.to_thread(self.db.search_all_random_with_alias, keyword=kw, limit=count)
        
        if not results:
            yield event.plain_result(f"未找到包含「{kw}」的图片").stop_event()
            return

        for img in results:
            yield self._moe_image_result(event, img)

    async def terminate(self):
        if self._init_task and not self._init_task.done():
            self._init_task.cancel()
            try:
                await self._init_task
            except asyncio.CancelledError:
                pass
        if self._worker_task and not self._worker_task.done():
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
        if self.web_server:
            await self.web_server.stop()
        if self._sync_scheduler:
            self._sync_scheduler.cancel()
            await asyncio.gather(self._sync_scheduler, return_exceptions=True)
        await self.bangumi_sync.stop()
        for session in (self._api_session, self._download_session):
            if session:
                await session.close()
        if self._download_resolver:
            await self._download_resolver.close()
        self.db.close()
        logger.info("[CollectImage] 插件已卸载")

    async def reanalyze_image(self, image_path: str) -> dict:
        try:
            provider_id = await self._get_provider_id()
            if not provider_id:
                raise ValueError('没有可用的视觉模型')
            image_url = f"file://{image_path}"

            content = await self._analyze_image_content(provider_id, image_url)
            return {
                "filter_result": "有效",
                **content
            }

        except Exception as e:
            logger.error(f"[CollectImage] 重新分析失败: {e}")
            return {
                "filter_result": "错误",
                "reason": str(e),
                "tags": {},
                "character": "",
                "description": ""
            }
