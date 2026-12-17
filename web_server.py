import asyncio
import concurrent.futures
import hashlib
import hmac
import io
import json
import logging
import os
import secrets
import threading
import time
from collections import OrderedDict, deque
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from aiohttp import web
from PIL import Image

from astrbot.api import logger
from astrbot.api.star import StarTools


class WebUILogHandler(logging.Handler):
    def __init__(self, append_log):
        super().__init__(level=logging.INFO)
        self.append_log = append_log

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if "[CollectImage" not in record.getMessage():
                return
            created = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(record.created))
            millis = int(record.msecs)
            plugin_tag = getattr(record, "plugin_tag", "[Plug]")
            short_level = getattr(record, "short_levelname", record.levelname[:4].upper())
            version_tag = getattr(record, "astrbot_version_tag", "")
            source_file = getattr(record, "source_file", record.module)
            source_line = getattr(record, "source_line", record.lineno)
            line = (
                f"[{created}.{millis:03d}] {plugin_tag} [{short_level}]"
                f"{version_tag} [{source_file}:{source_line}]: {record.getMessage()}"
            )
            self.append_log(line)
        except Exception:
            self.handleError(record)


# 缩略图默认配置（可被配置覆盖）
DEFAULT_THUMBNAIL_SIZE = 300
DEFAULT_THUMBNAIL_CACHE_SIZE = 500
THUMBNAIL_CACHE_DIR = None


def _get_thumbnail_cache_dir() -> Path:
    """获取缩略图缓存目录"""
    global THUMBNAIL_CACHE_DIR
    if THUMBNAIL_CACHE_DIR is None:
        data_dir = Path(StarTools.get_data_dir("astrbot_plugin_collectimage"))
        THUMBNAIL_CACHE_DIR = data_dir / "cache" / "thumbs"
        THUMBNAIL_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return THUMBNAIL_CACHE_DIR


_thumbnail_lock = threading.Lock()
_thumbnail_order = OrderedDict()
_indexed_directory = None


def _thumbnail_key(image_path, size):
    stat = os.stat(image_path)
    identity = f'{image_path}_{size}_{stat.st_mtime_ns}_{stat.st_size}'
    return hashlib.sha256(identity.encode()).hexdigest()


def _track_thumbnail(cache_file, limit):
    # Reconstruct disk order once, then mirror mtime changes under the cache lock.
    global _indexed_directory
    directory = cache_file.parent
    if _indexed_directory != directory:
        files = sorted(directory.glob('*.jpg'), key=lambda path: path.stat().st_mtime_ns)
        _thumbnail_order.clear()
        _thumbnail_order.update((path, None) for path in files)
        _indexed_directory = directory
    _thumbnail_order[cache_file] = None
    _thumbnail_order.move_to_end(cache_file)
    while len(_thumbnail_order) > limit:
        oldest, _ = _thumbnail_order.popitem(last=False)
        oldest.unlink(missing_ok=True)


def _generate_thumbnail_cached(image_path: str, thumbnail_size: int = DEFAULT_THUMBNAIL_SIZE,
                               cache_size: int = DEFAULT_THUMBNAIL_CACHE_SIZE) -> bytes:
    try:
        cache_dir = _get_thumbnail_cache_dir()
        cache_file = cache_dir / f'{_thumbnail_key(image_path, thumbnail_size)}.jpg'
        with _thumbnail_lock:
            if cache_file.exists():
                cache_file.touch()
                _track_thumbnail(cache_file, cache_size)
                return cache_file.read_bytes()
        
        with Image.open(image_path) as img:
            img.thumbnail((thumbnail_size, thumbnail_size), Image.Resampling.LANCZOS)
            
            if img.mode in ('RGBA', 'P'):
                img = img.convert('RGB')
            
            buffer = io.BytesIO()
            img.save(buffer, format='JPEG', quality=85, optimize=True)
            thumbnail_data = buffer.getvalue()
        
        with _thumbnail_lock:
            cache_file.write_bytes(thumbnail_data)
            _track_thumbnail(cache_file, cache_size)
        return thumbnail_data
    except Exception as e:
        logger.error(f"[CollectImage] 生成缩略图失败: {image_path}, {e}")
        return b""


class WebServer:
    CLIENT_MAX_SIZE = 50 * 1024 * 1024
    SESSION_TIMEOUT = 30 * 24 * 3600
    SESSION_RENEW_THRESHOLD = 15 * 24 * 3600

    def __init__(self, plugin: Any, host: str = "0.0.0.0", port: int = 9192):
        self.plugin = plugin
        self.host = host
        self.port = port
        self.app = web.Application(
            client_max_size=self.CLIENT_MAX_SIZE,
            middlewares=[self._cors_middleware, self._error_middleware, self._auth_middleware],
        )
        self.runner: Optional[web.AppRunner] = None
        self.site: Optional[web.TCPSite] = None
        self._started = False

        self.static_dir = Path(__file__).parent / "web"
        self.images_dir = str(self.plugin.images_dir)
        logger.info(f"[CollectImage] WebUI 图片目录: {self.images_dir}")

        self._cookie_name = "collectimage_webui_session"
        self._server_secret = self._load_server_secret()
        self._revoked_tokens: dict[str, float] = {}
        
        # 登录限制
        self._login_attempts: dict[str, list[float]] = {}  # IP -> [timestamp1, timestamp2, ...]
        self._blocked_ips: dict[str, float] = {}  # IP -> unblock_timestamp
        self.MAX_LOGIN_ATTEMPTS = 3
        self.BLOCK_DURATION = 300  # 5分钟封禁
        self.ATTEMPT_WINDOW = 300  # 5分钟内
        
        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=4)
        self._logs: deque[dict[str, Any]] = deque(maxlen=1000)
        self._log_seq = 0
        self._log_sink_id = None
        self._log_handler: Optional[logging.Handler] = None
        self._log_lock = threading.Lock()
        
        self._import_task = None
        self._import_state = {
            "running": False,
            "total": 0,
            "imported": 0,
            "stop_requested": False
        }

        self._setup_log_capture()
        self._setup_routes()

    def _setup_log_capture(self):
        def only_collectimage(record: dict[str, Any]) -> bool:
            message = record.get("message", "")
            return "[CollectImage" in message

        try:
            if hasattr(logger, "add"):
                self._log_sink_id = logger.add(
                    self._append_log,
                    level="INFO",
                    format="{time:YYYY-MM-DD HH:mm:ss} | {level} | {file}:{line} | {message}",
                    filter=only_collectimage,
                )
                return

            self._log_handler = WebUILogHandler(self._append_log)
            logger.addHandler(self._log_handler)
        except Exception as e:
            logger.warning(f"[CollectImage WebUI] 日志捕获初始化失败: {e}")

    def _append_log(self, message: Any):
        line = str(message).rstrip()
        if not line:
            return

        with self._log_lock:
            self._log_seq += 1
            self._logs.append({"seq": self._log_seq, "line": line})

    def _teardown_log_capture(self):
        if self._log_sink_id is not None and hasattr(logger, "remove"):
            try:
                logger.remove(self._log_sink_id)
            except Exception as e:
                logger.debug(f"[CollectImage WebUI] 移除日志 sink 失败: {e}")
            self._log_sink_id = None
        if self._log_handler is not None:
            try:
                logger.removeHandler(self._log_handler)
            except Exception as e:
                logger.debug(f"[CollectImage WebUI] 移除日志 handler 失败: {e}")
            self._log_handler = None

    def _setup_routes(self):
        self.app.router.add_post("/api/auth/login", self.handle_login)
        self.app.router.add_get("/api/auth/info", self.handle_auth_info)
        self.app.router.add_post("/api/auth/logout", self.handle_logout)

        self.app.router.add_get("/api/images", self.handle_list_images)
        self.app.router.add_get("/api/images/search", self.handle_search_images)
        self.app.router.add_delete("/api/images/batch", self.handle_batch_delete_images)
        self.app.router.add_get("/api/images/{image_id}", self.handle_get_image)
        self.app.router.add_put("/api/images/{image_id}", self.handle_update_image)
        self.app.router.add_delete("/api/images/{image_id}", self.handle_delete_image)
        self.app.router.add_post("/api/images/{image_id}/reanalyze", self.handle_reanalyze)
        self.app.router.add_post("/api/images/{image_id}/recognize_character", self.handle_recognize_character)
        self.app.router.add_put("/api/images/{image_id}/confirm", self.handle_confirm_image)

        self.app.router.add_get('/api/animetrace/stats', self.handle_animetrace_stats)
        self.app.router.add_post('/api/animetrace/reset_cooldown', self.handle_reset_cooldown)
        self.app.router.add_get('/api/aliases/resolve', self.handle_resolve_alias)
        self.app.router.add_get('/api/aliases/sync/status', self.handle_sync_status)
        self.app.router.add_post('/api/aliases/sync/check', self.handle_sync_check)
        self.app.router.add_post('/api/aliases/sync/start', self.handle_sync_start)
        self.app.router.add_post('/api/aliases/sync/stop', self.handle_sync_stop)
        self.app.router.add_get("/api/aliases", self.handle_list_aliases)
        self.app.router.add_post("/api/aliases", self.handle_add_alias)
        self.app.router.add_delete("/api/aliases/{alias_id}", self.handle_delete_alias)
        self.app.router.add_post("/api/aliases/import", self.handle_import_aliases)
        self.app.router.add_get("/api/aliases/import/status", self.handle_import_status)
        self.app.router.add_post("/api/aliases/import/stop", self.handle_import_stop)

        self.app.router.add_post("/api/maintenance/cleanup", self.handle_cleanup)
        self.app.router.add_post("/api/maintenance/dedup", self.handle_dedup)
        self.app.router.add_get("/api/stats", self.handle_get_stats)
        self.app.router.add_get("/api/logs", self.handle_get_logs)
        self.app.router.add_get("/api/health", self.handle_health_check)

        # 配置管理
        self.app.router.add_get("/api/config", self.handle_get_config)
        self.app.router.add_put("/api/config", self.handle_update_config)
        self.app.router.add_get("/api/config/schema", self.handle_get_config_schema)

        # 文件上传
        self.app.router.add_post("/api/images/upload", self.handle_upload_image)

        # 批量操作
        self.app.router.add_put("/api/images/batch/confirm", self.handle_batch_confirm_images)

        self.app.router.add_get("/", self.handle_index)
        self.app.router.add_get("/index.html", self.handle_index)
        self.app.router.add_get("/favicon.ico", self.handle_favicon)
        self.app.router.add_get("/web/{path:.*}", self.handle_web_static)
        self.app.router.add_get("/images/{path:.*}", self.handle_images_static)

    @staticmethod
    def _ok(data: Optional[dict] = None, **kwargs) -> web.Response:
        body = {"success": True}
        if data:
            body.update(data)
        if kwargs:
            body.update(kwargs)
        return web.json_response(body)

    @staticmethod
    def _err(msg: str, status: int = 500) -> web.Response:
        return web.json_response({"success": False, "error": msg}, status=status)

    @staticmethod
    def _load_server_secret() -> bytes:
        """持久化签名密钥，插件重启后已签发的 Cookie 仍然有效。"""
        key_file = Path(StarTools.get_data_dir("astrbot_plugin_collectimage")) / "webui_secret.key"
        try:
            secret = key_file.read_bytes()
            if len(secret) >= 32:
                return secret
        except FileNotFoundError:
            pass
        secret = secrets.token_bytes(32)
        key_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(key_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(secret)
        return secret

    def _signing_key(self) -> bytes:
        # 绑定当前密码：修改密码后旧 Cookie 自动失效
        password = str(self.plugin.config.get("webui_password", "") or "")
        return hmac.new(self._server_secret, password.encode("utf-8"), hashlib.sha256).digest()

    def _issue_token(self) -> str:
        payload = f"{int(time.time() + self.SESSION_TIMEOUT)}.{secrets.token_hex(12)}"
        sig = hmac.new(self._signing_key(), payload.encode(), hashlib.sha256).hexdigest()
        return f"{payload}.{sig}"

    def _verify_token(self, token: Optional[str]) -> Optional[int]:
        """校验通过返回过期时间戳，否则返回 None。"""
        if not token:
            return None
        parts = token.split(".")
        if len(parts) != 3:
            return None
        expires, nonce, sig = parts
        expected = hmac.new(self._signing_key(), f"{expires}.{nonce}".encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        try:
            expires_at = int(expires)
        except ValueError:
            return None
        if expires_at < time.time() or nonce in self._revoked_tokens:
            return None
        return expires_at

    def _set_session_cookie(self, response: web.StreamResponse, token: str) -> None:
        response.set_cookie(
            self._cookie_name,
            token,
            path="/",
            httponly=True,
            max_age=self.SESSION_TIMEOUT,
            samesite="Strict",
        )

    async def _check_auth(self, request: web.Request) -> bool:
        return self._verify_token(request.cookies.get(self._cookie_name)) is not None

    def _get_client_ip(self, request: web.Request) -> str:
        # 优先使用直接连接的IP，避免信任伪造的X-Forwarded-For
        direct_ip = request.remote or "unknown"
        
        # 如果需要支持反向代理，应配置可信代理列表
        # 这里简化处理：只有当请求来自本地时才信任X-Forwarded-For
        forwarded_for = request.headers.get("X-Forwarded-For")
        if forwarded_for and direct_ip in ('127.0.0.1', '::1', 'localhost'):
            return forwarded_for.split(",")[0].strip()
        
        return direct_ip

    def _is_ip_blocked(self, ip: str) -> bool:
        if ip not in self._blocked_ips:
            return False
        if time.time() > self._blocked_ips[ip]:
            del self._blocked_ips[ip]
            if ip in self._login_attempts:
                del self._login_attempts[ip]
            return False
        return True

    def _record_failed_attempt(self, ip: str):
        now = time.time()
        if ip not in self._login_attempts:
            self._login_attempts[ip] = []
        self._login_attempts[ip].append(now)
        cutoff = now - self.ATTEMPT_WINDOW
        self._login_attempts[ip] = [t for t in self._login_attempts[ip] if t > cutoff]
        if len(self._login_attempts[ip]) >= self.MAX_LOGIN_ATTEMPTS:
            self._blocked_ips[ip] = now + self.BLOCK_DURATION
            logger.warning(f"[CollectImage] IP {ip} 已被封禁 {self.BLOCK_DURATION} 秒")

    def _get_block_remaining(self, ip: str) -> int:
        if ip not in self._blocked_ips:
            return 0
        remaining = int(self._blocked_ips[ip] - time.time())
        return max(0, remaining)

    @web.middleware
    async def _cors_middleware(self, request: web.Request, handler):
        response = await handler(request)
        origin = request.headers.get('Origin', '')
        
        # 只允许同源请求，或配置的可信来源
        allowed_origins = getattr(self.plugin.config, 'cors_origins', [])
        if origin and origin in allowed_origins:
            response.headers['Access-Control-Allow-Origin'] = origin
            response.headers['Vary'] = 'Origin'
        elif not origin:
            # 同源请求没有Origin头
            pass
        
        response.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, DELETE, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type'
        response.headers['Access-Control-Allow-Credentials'] = 'false'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['Content-Security-Policy'] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-eval' https://cdn.tailwindcss.com "
            "https://cdn.jsdelivr.net https://unpkg.com; "
            "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "font-src 'self' data:; "
            "img-src 'self' data: blob:; connect-src 'self'; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
        )
        return response

    @web.middleware
    async def _auth_middleware(self, request: web.Request, handler):
        if request.path.startswith("/api/auth/"):
            return await handler(request)
        if request.path.startswith("/web/") or request.path == "/" or request.path == "/index.html" or request.path == "/favicon.ico":
            return await handler(request)
        expires_at = self._verify_token(request.cookies.get(self._cookie_name))
        if expires_at is None:
            return web.json_response({"success": False, "error": "未登录", "code": 401}, status=401)
        response = await handler(request)
        # 滑动续期：活跃使用时剩余有效期不足一半就换发新 Cookie
        if expires_at - time.time() < self.SESSION_RENEW_THRESHOLD and isinstance(response, web.StreamResponse) and not response.prepared:
            self._set_session_cookie(response, self._issue_token())
        return response

    @web.middleware
    async def _error_middleware(self, request: web.Request, handler):
        try:
            return await handler(request)
        except web.HTTPException:
            raise
        except Exception as e:
            logger.error(f"[CollectImage WebUI] 请求错误: {e}")
            return self._err("服务器内部错误")

    async def handle_login(self, request: web.Request) -> web.Response:
        try:
            client_ip = self._get_client_ip(request)
            
            if self._is_ip_blocked(client_ip):
                remaining = self._get_block_remaining(client_ip)
                minutes = remaining // 60
                seconds = remaining % 60
                return self._err(f"登录过于频繁，请等待 {minutes}分{seconds}秒 后重试", 429)
            
            data = await request.json()
            password = data.get("password", "")
            expected_password = getattr(self.plugin.config, "webui_password", "")
            
            if not expected_password:
                return self._err("WebUI 密码未配置，请在插件配置中设置密码", 500)
            
            if secrets.compare_digest(str(password), str(expected_password)):
                if client_ip in self._login_attempts:
                    del self._login_attempts[client_ip]
                
                response = self._ok({"message": "登录成功"})
                self._set_session_cookie(response, self._issue_token())
                return response
            
            self._record_failed_attempt(client_ip)
            attempts = len(self._login_attempts.get(client_ip, []))
            return self._err(f"密码错误（{attempts}/{self.MAX_LOGIN_ATTEMPTS}）", 401)
        except Exception as e:
            return self._err(f"登录失败: {e}")

    async def handle_auth_info(self, request: web.Request) -> web.Response:
        is_logged_in = await self._check_auth(request)
        return self._ok({"logged_in": is_logged_in})

    async def handle_logout(self, request: web.Request) -> web.Response:
        token = request.cookies.get(self._cookie_name)
        expires_at = self._verify_token(token)
        if expires_at is not None:
            now = time.time()
            self._revoked_tokens = {n: e for n, e in self._revoked_tokens.items() if e > now}
            self._revoked_tokens[token.split(".")[1]] = expires_at
        response = self._ok({"message": "已退出登录"})
        response.del_cookie(self._cookie_name, path="/")
        return response

    def _safe_int(self, value, default=0):
        """安全地将值转换为整数"""
        try:
            return int(value)
        except (ValueError, TypeError):
            return default

    @staticmethod
    def _bounded_pagination(limit: int, offset: int, max_limit: int) -> tuple[int, int]:
        max_limit = max(1, int(max_limit))
        return max(1, min(int(limit), max_limit)), max(0, int(offset))

    async def handle_list_images(self, request: web.Request) -> web.Response:
        return await self._image_page(request)

    async def handle_search_images(self, request: web.Request) -> web.Response:
        keyword = request.query.get('keyword', request.query.get('q', '')).strip()
        if not keyword:
            return self._err('关键词不能为空', 400)
        return await self._image_page(request, keyword)

    async def _image_page(self, request, keyword=''):
        query = request.query
        maximum = self.plugin.config.get('max_api_images', 50)
        limit, offset = self._bounded_pagination(self._safe_int(query.get('limit'), maximum),
                                                 self._safe_int(query.get('offset')), maximum)
        images, total = await asyncio.to_thread(
            self.plugin.db.image_page, keyword=keyword, tag=query.get('tag'), work=query.get('work'),
            character=query.get('character'), description=query.get('description'), group_id=query.get('group_id'),
            confirmed=self._safe_int(query.get('confirmed'), None), limit=limit, offset=offset,
            sort=query.get('sort', 'relevance' if keyword else 'newest'), ai_detect=query.get('ai_detect'),
            unrecognized=query.get('unrecognized') in ('1', 'true'))
        for image in images:
            if image.get('tags'):
                try:
                    image['tags'] = json.loads(image['tags'])
                except ValueError:
                    pass
        result = dict(images=images, total=total)
        if keyword:
            entities = await asyncio.to_thread(self.plugin.db.matched_entities, keyword)
            result.update(keyword=keyword, matched_entities=entities)
        return self._ok(result)

    async def handle_get_image(self, request: web.Request) -> web.Response:
        image_id = int(request.match_info["image_id"])
        image = self.plugin.db.get_image_by_id(image_id)
        if not image:
            return self._err("图片不存在", 404)
        if image.get("tags"):
            try:
                image["tags"] = json.loads(image["tags"])
            except:
                pass
        return self._ok({"image": image})

    async def handle_update_image(self, request: web.Request) -> web.Response:
        try:
            image_id = int(request.match_info["image_id"])
            data = await request.json()
            if not isinstance(data, dict):
                return self._err("请求数据必须是对象", 400)

            tags = data.get("tags")
            if tags is not None:
                tags = self.plugin._sanitize_tags(tags)

            character = data.get("character")
            if character is not None:
                parsed = json.loads(character) if isinstance(character, str) else character
                if not isinstance(parsed, list) or len(parsed) > 20:
                    raise ValueError("角色数据格式错误")
                clean_characters = []
                for item in parsed:
                    if not isinstance(item, dict):
                        raise ValueError("角色数据格式错误")
                    name = str(item.get("name", "")).replace("\x00", "").strip()[:100]
                    work = str(item.get("work", "")).replace("\x00", "").strip()[:100]
                    if name:
                        clean_characters.append({"name": name, "work": work})
                character = json.dumps(clean_characters, ensure_ascii=False)

            description = data.get("description")
            if description is not None:
                description = str(description).replace("\x00", "").strip()[:1000]

            success = self.plugin.db.update_image(
                image_id=image_id,
                tags=tags,
                character=character,
                description=description,
            )
            if success:
                return self._ok({"message": "更新成功"})
            return self._err("更新失败")
        except (ValueError, TypeError, json.JSONDecodeError) as e:
            return self._err(str(e), 400)

    async def handle_delete_image(self, request: web.Request) -> web.Response:
        image_id = int(request.match_info["image_id"])
        image = self.plugin.db.get_image_by_id(image_id)
        if not image:
            return self._err("图片不存在", 404)
        
        try:
            if os.path.exists(image["file_path"]):
                os.remove(image["file_path"])
        except Exception as e:
            logger.warning(f"[CollectImage] 删除图片文件失败: {e}")
        
        self.plugin.db.delete_image(image_id)
        return self._ok({"message": "删除成功"})

    async def handle_batch_delete_images(self, request: web.Request) -> web.Response:
        """批量删除图片"""
        try:
            data = await request.json()
            image_ids = data.get("image_ids", [])
            
            if not image_ids:
                return self._err("请选择要删除的图片")
            
            if len(image_ids) > 100:
                return self._err("单次最多删除100张图片")
            
            deleted_count = 0
            for image_id in image_ids:
                image = self.plugin.db.get_image_by_id(image_id)
                if image:
                    try:
                        if os.path.exists(image["file_path"]):
                            os.remove(image["file_path"])
                    except Exception as e:
                        logger.warning(f"[CollectImage] 删除图片文件失败: {e}")
                    self.plugin.db.delete_image(image_id)
                    deleted_count += 1
            
            return self._ok({"message": f"成功删除 {deleted_count} 张图片", "deleted": deleted_count})
        except Exception as e:
            logger.error(f"[CollectImage] 批量删除失败: {e}")
            return self._err(str(e))

    async def handle_batch_confirm_images(self, request: web.Request) -> web.Response:
        """批量确认/取消确认图片"""
        try:
            data = await request.json()
            image_ids = data.get("image_ids", [])
            confirmed = data.get("confirmed", True)
            
            if not image_ids:
                return self._err("请选择要操作的图片")
            
            if len(image_ids) > 100:
                return self._err("单次最多操作100张图片")
            
            confirmed_val = 1 if confirmed else 0
            updated_count = 0
            for image_id in image_ids:
                image = self.plugin.db.get_image_by_id(image_id)
                if image:
                    self.plugin.db.update_confirmed(image_id, confirmed_val)
                    updated_count += 1
            
            action = "确认" if confirmed else "取消确认"
            return self._ok({"message": f"成功{action} {updated_count} 张图片", "updated": updated_count})
        except Exception as e:
            logger.error(f"[CollectImage] 批量操作失败: {e}")
            return self._err(str(e))

    async def handle_reanalyze(self, request: web.Request) -> web.Response:
        image_id = int(request.match_info["image_id"])
        image = self.plugin.db.get_image_by_id(image_id)
        if not image:
            return self._err("图片不存在", 404)
        
        image_url = self.plugin._resolve_image_file(image.get("file_path") or "")
        if not image_url:
            return self._err("图片文件不存在", 404)
        
        try:
            result = await self.plugin.reanalyze_image(image_url)
            if result.get("filter_result") == "错误":
                return self._err(f"重新分析失败: {result.get('reason', '')}")
            if not self.plugin.db.update_image(
                image_id=image_id,
                tags=result.get("tags"),
                character=None,
                description=result.get('description') or None,
            ):
                return self._err('分析结果写入失败')
            return self._ok({"result": result})
        except Exception as e:
            return self._err(f"重新分析失败: {e}")

    async def handle_recognize_character(self, request: web.Request) -> web.Response:
        image_id = int(request.match_info["image_id"])
        image = self.plugin.db.get_image_by_id(image_id)
        if not image:
            return self._err("图片不存在", 404)
        
        image_path = self.plugin._resolve_image_file(image.get("file_path") or "")
        if not image_path:
            return self._err("图片文件不存在", 404)

        try:
            result = await self.plugin.identify_characters(image_path)
            if result['character'] == '[]' or result['source'] in ('rate_limited', 'cooldown', 'none'):
                reason = {'rate_limited': 'AnimeTrace 已限流', 'cooldown': 'AnimeTrace 冷却中'}
                message = reason.get(result['source'], '未识别到角色') + '，保留原有数据'
                return self._ok(result, message=message)
            if not self.plugin.db.update_image(image_id, character=result['character'],
                                               confirmed=result['confirmed'], ai_detect=result['ai_detect']):
                return self._err('角色写入数据库失败')
            return self._ok(result, message='角色识别完成')
        except Exception as e:
            logger.error(f"[CollectImage WebUI] 角色识别失败: {e}")
            return self._err(f"角色识别失败: {e}")

    async def handle_confirm_image(self, request: web.Request) -> web.Response:
        """更新图片确认状态"""
        if not await self._check_auth(request):
            return self._err("Unauthorized", 401)
        
        image_id = int(request.match_info["image_id"])
        image = self.plugin.db.get_image_by_id(image_id)
        if not image:
            return self._err("图片不存在", 404)
        
        try:
            data = await request.json()
            confirmed = 1 if data.get("confirmed", True) else 0
            self.plugin.db.update_confirmed(image_id, confirmed)
            return self._ok({"confirmed": confirmed})
        except Exception as e:
            logger.error(f"[CollectImage WebUI] 更新确认状态失败: {e}")
            return self._err(f"更新确认状态失败: {e}")

    async def handle_cleanup(self, request: web.Request) -> web.Response:
        """清理：1)数据库中有记录但文件不存在 2)文件存在但无数据库记录"""
        if not await self._check_auth(request):
            return self._err("Unauthorized", 401)
        
        try:
            data = await request.json() if request.can_read_body else {}
            cleanup_type = data.get("type", "all")
            
            results = {}
            
            # 1. 清理数据库中有记录但文件不存在
            if cleanup_type in ("db", "all"):
                db_cleaned = self.plugin.db.cleanup_missing_files()
                results["db_cleaned"] = db_cleaned
            
            # 2. 清理文件存在但无数据库记录
            if cleanup_type in ("files", "all"):
                files_cleaned = self.plugin.db.cleanup_orphaned_files(self.plugin.images_dir)
                results["files_cleaned"] = files_cleaned
            
            total = results.get("db_cleaned", 0) + results.get("files_cleaned", 0)
            return self._ok({
                "cleaned": total,
                "details": results,
                "message": f"已清理 {total} 条记录 (数据库:{results.get('db_cleaned', 0)}, 文件:{results.get('files_cleaned', 0)})"
            })
        except Exception as e:
            logger.error(f"[CollectImage] 清理失败: {e}")
            return self._err(str(e))

    async def handle_dedup(self, request: web.Request) -> web.Response:
        """感知哈希近重复清理。

        请求体：{"dry_run": true, "threshold": 24}
        - dry_run=True（默认）：仅统计分组，不删除。
        - dry_run=False：每组保留一张（优先已确认、文件存在、最早收录），删除其余。
        """
        if not await self._check_auth(request):
            return self._err("Unauthorized", 401)

        try:
            data = await request.json() if request.can_read_body else {}
        except Exception:
            data = {}
        dry_run = data.get("dry_run", True)
        if isinstance(dry_run, str):
            dry_run = dry_run.strip().lower() not in ("0", "false", "no", "off")
        else:
            dry_run = bool(dry_run)
        threshold = self._safe_int(data.get("threshold"), self.plugin._get_phash_threshold())
        threshold = max(0, min(128, threshold))

        try:
            groups = self.plugin.db.find_duplicate_groups(threshold=threshold)
            total_groups = len(groups)
            removable = sum(len(g) - 1 for g in groups)

            if dry_run:
                sample = [
                    {
                        "size": len(g),
                        "ids": [img["id"] for img in g[:8]],
                    }
                    for g in groups[:20]
                ]
                return self._ok({
                    "dry_run": True,
                    "threshold": threshold,
                    "groups": total_groups,
                    "removable": removable,
                    "sample": sample,
                    "message": f"检测到 {total_groups} 组近重复，可清理 {removable} 张（预览，未删除）",
                })

            def keeper_key(img):
                file_ok = 1 if self.plugin._resolve_image_file(img.get("file_path")) else 0
                return (int(img.get("confirmed") or 0), file_ok, -int(img.get("timestamp") or 0))

            deleted = 0
            file_errors = 0
            for g in groups:
                keeper = max(g, key=keeper_key)
                for img in g:
                    if img["id"] == keeper["id"]:
                        continue
                    try:
                        resolved = self.plugin._resolve_image_file(img.get("file_path"))
                        if resolved:
                            os.remove(resolved)
                    except OSError as e:
                        file_errors += 1
                        logger.warning(f"[CollectImage] 删除重复文件失败: {e}")
                    self.plugin.db.delete_image(img["id"])
                    deleted += 1
            self.plugin.db.invalidate_phash_cache()
            return self._ok({
                "dry_run": False,
                "threshold": threshold,
                "groups": total_groups,
                "deleted": deleted,
                "file_errors": file_errors,
                "message": f"已清理 {deleted} 张近重复图片（{total_groups} 组）",
            })
        except Exception as e:
            logger.error(f"[CollectImage] 近重复清理失败: {e}")
            return self._err(str(e))

    async def handle_get_stats(self, request: web.Request) -> web.Response:
        try:
            days = self._safe_int(request.query.get("days"), 365)
            if days not in [7, 15, 30, 90, 180, 365]:
                days = max(7, min(days, 365))
            stats = await asyncio.to_thread(self.plugin.db.get_stats, days)
            stats['animetrace'] = self.plugin.get_animetrace_stats()
            return self._ok(stats)
        except Exception as e:
            return self._err(str(e))

    async def handle_animetrace_stats(self, request):
        return self._ok(self.plugin.get_animetrace_stats())

    @staticmethod
    async def _optional_flag(request, key):
        try:
            body = await request.json() if getattr(request, 'can_read_body', True) else {}
        except ValueError:
            raise web.HTTPBadRequest(text='JSON 格式错误')
        if not isinstance(body, dict) or not isinstance(body.get(key, False), bool):
            raise web.HTTPBadRequest(text=f'{key} 必须为布尔值')
        return body.get(key, False)

    async def handle_reset_cooldown(self, request):
        reset = await self._optional_flag(request, 'reset_counters')
        stats = self.plugin.reset_animetrace_cooldown(reset)
        return self._ok(stats, message='已解除冷却并清零统计' if reset else '已解除冷却')

    async def handle_resolve_alias(self, request):
        name = request.query.get('q', '').strip()
        if not name:
            return self._err('名称不能为空', 400)
        return self._ok(await asyncio.to_thread(self.plugin.db.resolve_alias, name))

    async def handle_sync_status(self, request):
        return self._ok(await self.plugin.bangumi_sync.status())

    async def handle_sync_check(self, request):
        sync = self.plugin.bangumi_sync
        if not sync.running:
            await asyncio.gather(asyncio.shield(sync.start(check_only=True)), return_exceptions=True)
        return await self.handle_sync_status(request)

    async def handle_sync_start(self, request):
        self.plugin.bangumi_sync.start(force=await self._optional_flag(request, 'force'))
        return await self.handle_sync_status(request)

    async def handle_sync_stop(self, request):
        await self.plugin.bangumi_sync.stop()
        return await self.handle_sync_status(request)

    async def handle_health_check(self, request: web.Request) -> web.Response:
        return self._ok({"status": "ok"})

    async def handle_get_logs(self, request: web.Request) -> web.Response:
        try:
            since = self._safe_int(request.query.get("since"), 0)
            limit = self._safe_int(request.query.get("limit"), 200)
            limit = max(1, min(limit, 1000))

            with self._log_lock:
                snapshot = list(self._logs)
                current_seq = self._log_seq

            if since > 0:
                entries = [item for item in snapshot if item["seq"] > since]
            else:
                entries = snapshot[-limit:]

            if len(entries) > limit:
                entries = entries[-limit:]

            next_seq = entries[-1]["seq"] if entries else current_seq
            return self._ok({"logs": entries, "next": next_seq})
        except Exception as e:
            logger.error(f"[CollectImage WebUI] 获取日志失败: {e}")
            return self._err(str(e))

    async def handle_upload_image(self, request: web.Request) -> web.Response:
        image_path = None
        try:
            # Step 1: 接收 - 读取 multipart 数据
            reader = await request.multipart()
            field = await reader.next()
            if field is None or field.name != 'file' or not field.filename:
                return self._err("无效的文件字段")
            
            # Step 2: 校验 - 文件格式（用白名单确定扩展名，避免文件名注入）
            filename = field.filename or ""
            filename_lower = filename.lower()
            ext = ".jpg"
            for allowed_ext in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"):
                if filename_lower.endswith(allowed_ext):
                    ext = allowed_ext
                    break
            else:
                return self._err("不支持的文件格式，请上传 JPG/PNG/GIF/WebP/BMP 图片")
            
            # Step 3: 流式写入 + hash 计算
            timestamp = int(time.time())
            temp_filename = f".upload_{secrets.token_hex(16)}.tmp"
            image_path = os.path.join(self.plugin.images_dir, temp_filename)
            
            hasher = hashlib.md5()
            file_size = 0
            
            max_file_size = int(getattr(self.plugin.config, 'max_download_size_mb', 10)) * 1024 * 1024
            max_image_pixels = int(getattr(self.plugin.config, 'max_image_pixels', 40_000_000))

            with open(image_path, 'xb') as f:
                while True:
                    chunk = await field.read_chunk()
                    if not chunk:
                        break
                    f.write(chunk)
                    hasher.update(chunk)
                    file_size += len(chunk)
                    
                    if file_size > max_file_size:
                        raise ValueError("文件大小超过限制")
            
            file_hash = hasher.hexdigest()
            
            # Step 4: 去重 - 先按 MD5 精确比对，再做感知哈希近重复比对
            if self.plugin.db.is_hash_exists(file_hash):
                os.remove(image_path)
                image_path = None
                return self._err("图片已存在（重复上传）")

            phash = await asyncio.to_thread(self.plugin._calculate_phash, image_path)
            if phash and self.plugin._phash_dedup_enabled():
                similar = self.plugin.db.find_similar_phash(
                    phash, threshold=self.plugin._get_phash_threshold()
                )
                if similar:
                    os.remove(image_path)
                    image_path = None
                    return self._err(f"图片与已有图片相似（重复，id={similar['id']}）")

            with Image.open(image_path) as image:
                width, height = image.size
                if width <= 0 or height <= 0 or width * height > max_image_pixels:
                    raise ValueError("图片像素数量超过限制")
                image.verify()

            ext = self.plugin._detect_image_extension(image_path)
            image_filename = self.plugin._make_image_filename(ext)
            final_image_path = os.path.join(self.plugin.images_dir, image_filename)
            temp_image_path = image_path
            self.plugin._copy_image_exclusive(temp_image_path, final_image_path)
            image_path = final_image_path
            try:
                os.remove(temp_image_path)
            except OSError as e:
                logger.warning(f"[CollectImage] 清理上传临时文件失败: {e}")
            
            analysis = {}
            if self.plugin.config.get('enable_llm_content', True):
                try:
                    if await self.plugin._get_provider_id():
                        analysis = await self.plugin.analyze_image(image_path, None)
                except Exception as exc:
                    logger.warning(f'[CollectImage] 上传图片内容分析失败 {exc}')
            identified = await self.plugin.identify_characters(image_path)
            character = identified['character']
            ai_detect = identified['ai_detect']
            confirmed = identified['confirmed']
            
            # Step 6: 入库 - 保存到数据库
            image_data = {
                'file_hash': file_hash,
                'file_path': image_path,
                'file_name': image_filename,
                'group_id': 'webui',
                'sender_id': 'manual',
                'timestamp': timestamp,
                'tags': json.dumps(analysis.get('tags', {}), ensure_ascii=False),
                'character': character,
                'description': analysis.get('description', ''),
                'ai_detect': ai_detect,
                'confirmed': confirmed,
                'created_at': timestamp,
                'phash': phash,
            }
            
            if not self.plugin.db.add_image(image_data):
                os.remove(image_path)
                return self._err("保存到数据库失败")
            
            image_path = None  # 文件已归数据库记录所有
            image_id = self.plugin.db.get_image_by_hash(file_hash).get('id')
            return self._ok({
                "message": "图片导入成功",
                "image_id": image_id,
                "file_name": image_filename
            })
                
        except asyncio.CancelledError:
            if image_path:
                Path(image_path).unlink(missing_ok=True)
            raise
        except ValueError as e:
            if image_path and os.path.exists(image_path):
                os.remove(image_path)
            return self._err(str(e), 400)
        except Exception as e:
            logger.error(f"[CollectImage] 文件上传失败: {e}")
            if image_path and os.path.exists(image_path):
                os.remove(image_path)
            return self._err("上传失败")

    @staticmethod
    def _load_config_schema() -> dict:
        schema_path = Path(__file__).with_name("_conf_schema.json")
        with schema_path.open("r", encoding="utf-8") as file:
            return json.load(file)

    @staticmethod
    def _validate_config_value(key: str, value: Any, definition: dict) -> Any:
        value_type = definition.get("type", "string")
        if value_type == "bool":
            if type(value) is not bool:
                raise ValueError(f"{key} 必须是布尔值")
        elif value_type == "int":
            if type(value) is not int:
                raise ValueError(f"{key} 必须是整数")
            bounds = {
                "webui_port": (1, 65535),
                "jpeg_quality": (1, 100),
                "duplicate_reply_probability": (0, 100),
                "anime_trace_delay": (1, 600),
                'anime_trace_max_retries': (0, 8),
                'phash_threshold': (0, 128),
                'bangumi_sync_interval_hours': (1, 87600),
                "anime_trace_cooldown": (0, 86400),
                "anime_trace_timeout": (5, 300),
            }
            minimum, maximum = bounds.get(key, (1, 1_000_000_000))
            if not minimum <= value <= maximum:
                raise ValueError(f"{key} 超出允许范围")
        elif value_type == "list":
            if not isinstance(value, list):
                raise ValueError(f"{key} 必须是列表")
            value = [str(item).strip() for item in value if str(item).strip()]
            if len(value) > 1000:
                raise ValueError(f"{key} 列表过长")
        elif value_type == "string":
            if not isinstance(value, str):
                raise ValueError(f"{key} 必须是字符串")
            if len(value) > 20_000:
                raise ValueError(f"{key} 内容过长")
        else:
            raise ValueError(f"不支持的配置类型: {value_type}")

        if key == 'bangumi_archive_meta_url':
            parsed = urlparse(value)
            if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username:
                raise ValueError('归档元数据地址必须为 HTTP 或 HTTPS URL')
        if key == "webui_password" and (len(value) < 8 or value == "admin123"):
            raise ValueError("WebUI 密码至少需要8位且不能使用默认密码")
        return value

    async def handle_get_config(self, request: web.Request) -> web.Response:
        """获取当前配置"""
        try:
            config_dict = {}
            for key in self.plugin.config:
                if key != "webui_password":
                    config_dict[key] = self.plugin.config.get(key)
            config_dict["webui_password_set"] = bool(
                self.plugin.config.get("webui_password")
                and self.plugin.config.get("webui_password") != "admin123"
            )
            return self._ok(config_dict)
        except Exception as e:
            logger.error(f"[CollectImage] 读取配置失败: {e}")
            return self._err("读取配置失败")

    async def handle_update_config(self, request: web.Request) -> web.Response:
        """更新配置"""
        try:
            data = await request.json()
            if not isinstance(data, dict):
                return self._err("配置数据必须是对象", 400)

            schema = self._load_config_schema()
            unknown_keys = set(data) - set(schema)
            if unknown_keys:
                return self._err(f"未知配置项: {', '.join(sorted(unknown_keys))}", 400)

            updates = {}
            for key, value in data.items():
                if key == "webui_password" and value == "":
                    continue
                updates[key] = self._validate_config_value(key, value, schema[key])

            candidate = dict(self.plugin.config)
            candidate.update(updates)
            if candidate.get("webui_enabled"):
                password = str(candidate.get("webui_password", "") or "")
                if len(password) < 8 or password == "admin123":
                    return self._err("启用WebUI前必须设置非默认密码", 400)

            old_config = dict(self.plugin.config)
            try:
                self.plugin.config.update(updates)
                self.plugin.config.save_config()
            except Exception:
                self.plugin.config.clear()
                self.plugin.config.update(old_config)
                raise

            # 签名密钥绑定密码，修改密码会使所有旧 Cookie 失效
            password_changed = "webui_password" in updates

            return self._ok({
                "message": "配置已保存，部分设置需重启插件生效",
                "reauth_required": password_changed,
            })
        except ValueError as e:
            return self._err(str(e), 400)
        except Exception as e:
            logger.error(f"[CollectImage] 保存配置失败: {e}")
            return self._err("保存配置失败")

    async def handle_get_config_schema(self, request: web.Request) -> web.Response:
        """获取配置定义"""
        try:
            return self._ok(self._load_config_schema())
        except Exception as e:
            logger.error(f"[CollectImage] 读取配置定义失败: {e}")
            return self._err("读取配置定义失败")

    async def handle_index(self, request: web.Request) -> web.Response:
        index_file = self.static_dir / "index.html"
        if index_file.exists():
            return web.FileResponse(index_file)
        return web.Response(text="index.html not found", status=404)

    async def handle_favicon(self, request: web.Request) -> web.Response:
        return web.Response(text="", status=204)

    async def handle_web_static(self, request: web.Request) -> web.Response:
        path = request.match_info["path"]
        file_path = (self.static_dir / path).resolve()
        static_dir_resolved = self.static_dir.resolve()
        
        try:
            file_path.relative_to(static_dir_resolved)
        except ValueError:
            return web.Response(text="Forbidden", status=403)
        
        if file_path.exists() and file_path.is_file():
            return web.FileResponse(file_path)
        return web.Response(text="Not found", status=404)

    async def handle_images_static(self, request: web.Request) -> web.Response:
        try:
            path = request.match_info["path"]
            images_dir = Path(self.images_dir).resolve()
            file_path = (images_dir / path).resolve()
            
            try:
                file_path.relative_to(images_dir)
            except ValueError:
                return web.Response(text="Forbidden", status=403)
            
            if not file_path.exists() or not file_path.is_file():
                logger.warning(f"[CollectImage] 图片不存在: {file_path}")
                return web.Response(text="Not found", status=404)
            
            size = request.query.get("size", "original")
            
            if size == "thumb":
                thumbnail_size = self.plugin.config.get('thumbnail_size', DEFAULT_THUMBNAIL_SIZE)
                cache_size = self.plugin.config.get('thumbnail_cache_size', DEFAULT_THUMBNAIL_CACHE_SIZE)
                etag = '"' + _thumbnail_key(str(file_path), thumbnail_size) + '"'
                headers = {'Cache-Control': 'private, max-age=86400', 'ETag': etag}
                matches = request.headers.get('If-None-Match', '').split(',')
                if any(item.strip().removeprefix('W/') in ('*', etag) for item in matches):
                    return web.Response(status=304, headers=headers)
                thumbnail_data = await asyncio.get_running_loop().run_in_executor(
                    self._executor, _generate_thumbnail_cached, str(file_path), thumbnail_size, cache_size)
                
                if thumbnail_data:
                    return web.Response(
                        body=thumbnail_data,
                        content_type="image/jpeg",
                        headers=headers
                    )
                else:
                    return web.Response(text="Failed to generate thumbnail", status=500)
            
            logger.info(f"[CollectImage] 请求图片: {file_path}")
            return web.FileResponse(file_path)
        except Exception as e:
            logger.error(f"[CollectImage] 加载图片失败: {e}")
            return web.Response(text=str(e), status=500)

    async def handle_list_aliases(self, request: web.Request) -> web.Response:
        """获取别名列表"""
        if not await self._check_auth(request):
            return self._err("Unauthorized", 401)
        
        alias_type = request.query.get("type")
        search = request.query.get("search")
        page = self._safe_int(request.query.get("page"), 1)
        page_size = self._safe_int(request.query.get("page_size"), 25)
        
        if page < 1:
            page = 1
        if page_size not in [25, 50, 100]:
            page_size = 25
        
        offset = (page - 1) * page_size
        
        try:
            result = await asyncio.to_thread(self.plugin.db.alias_page, alias_type=alias_type,
                                             source=request.query.get('source'), search=search,
                                             limit=page_size, offset=offset)
            return self._ok(result, page=page, page_size=page_size,
                            total_pages=(result['total'] + page_size - 1) // page_size)
        except Exception as e:
            logger.error(f"[CollectImage] 获取别名列表失败: {e}")
            return self._err(str(e))

    async def handle_add_alias(self, request: web.Request) -> web.Response:
        """添加别名"""
        if not await self._check_auth(request):
            return self._err("Unauthorized", 401)
        
        try:
            data = await request.json()
            alias_type = str(data.get("alias_type", "character")).strip()
            original_name = str(data.get("original_name", "")).replace("\x00", "").strip()
            alias = str(data.get("alias", "")).replace("\x00", "").strip()

            if alias_type not in ("character", "work"):
                return self._err("无效的别名类型", 400)
            if len(original_name) > 100 or len(alias) > 100:
                return self._err("别名内容过长", 400)
            
            if not original_name or not alias:
                return self._err("缺少必要参数")
            
            success = self.plugin.db.add_alias(alias_type, original_name, alias)
            if success:
                return self._ok({"message": "添加成功"})
            else:
                return self._err("添加失败，可能已存在")
        except Exception as e:
            logger.error(f"[CollectImage] 添加别名失败: {e}")
            return self._err(str(e))

    async def handle_delete_alias(self, request: web.Request) -> web.Response:
        """删除别名"""
        if not await self._check_auth(request):
            return self._err("Unauthorized", 401)
        
        try:
            alias_id = int(request.match_info["alias_id"])
            success = self.plugin.db.delete_alias(alias_id)
            if success:
                return self._ok({"message": "删除成功"})
            else:
                return self._err("删除失败")
        except Exception as e:
            logger.error(f"[CollectImage] 删除别名失败: {e}")
            return self._err(str(e))

    async def handle_import_aliases(self, request: web.Request) -> web.Response:
        """批量导入别名"""
        if not await self._check_auth(request):
            return self._err("Unauthorized", 401)
        
        if self._import_state["running"]:
            return self._err("导入正在进行中")
        
        try:
            aliases_path = os.path.join(self.plugin.plugin_dir, "aliases.json")
            
            if not os.path.exists(aliases_path):
                return self._err("aliases.json 文件不存在")
            
            self._import_state = dict(running=True, total=0, imported=0, processed=0, stop_requested=False)
            self._import_task = asyncio.create_task(self._run_import(aliases_path))
            return self._ok(message='已开始导入别名')
        except Exception as exc:
            return self._err(str(exc))

    async def _run_import(self, path):
        try:
            await asyncio.to_thread(self.plugin.db.import_alias_file, path, self._import_state)
        except Exception as exc:
            self._import_state['error'] = str(exc)
            logger.error(f'[CollectImage] 别名导入失败 {exc}')
        finally:
            self._import_state['running'] = False

    async def handle_import_status(self, request: web.Request) -> web.Response:
        """获取导入状态"""
        if not await self._check_auth(request):
            return self._err("Unauthorized", 401)
        
        return self._ok({
            "running": self._import_state["running"],
            "total": self._import_state["total"],
            "imported": self._import_state["imported"],
            'error': self._import_state.get('error', ''),
            'progress': round(100 * self._import_state.get('processed', 0) / max(1, self._import_state['total']), 1),
        })

    async def handle_import_stop(self, request: web.Request) -> web.Response:
        """停止导入"""
        if not await self._check_auth(request):
            return self._err("Unauthorized", 401)
        
        if not self._import_state["running"]:
            return self._err("没有正在进行的导入")
        
        self._import_state["stop_requested"] = True
        return self._ok({"message": "已请求停止导入"})

    async def start(self):
        if self._started:
            return
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, self.host, self.port)
        await self.site.start()
        self._started = True
        logger.info(f"[CollectImage] WebUI 已启动: http://{self.host}:{self.port}, 图片目录: {self.images_dir}")

    async def stop(self):
        if self.site:
            await self.site.stop()
            self.site = None
        if self.runner:
            await self.runner.cleanup()
            self.runner = None
        if self._import_task:
            self._import_state['stop_requested'] = True
            await self._import_task
        was_started = self._started
        self._started = False
        # 关闭线程池执行器
        if hasattr(self, '_executor') and self._executor:
            self._executor.shutdown(wait=False)
        self._teardown_log_capture()
        if was_started:
            logger.info("[CollectImage] WebUI 已停止")
