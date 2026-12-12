"""
AI 智能表头识别的配置。

优先级（逐字段）：系统设置页保存的值（app_settings 表） > 环境变量 AI_API_KEY（仅密钥） > config.yaml 的 ai 段 > 内置默认值。
API Key 只在服务端使用，任何读取接口都只返回掩码。
"""
import os
from urllib.parse import urlparse

from config import get_config
from core.app_config import _ensure_ready, _get_setting, _put_setting
from core.db_connection import db_cursor

DEFAULT_BASE_URL = 'https://api.deepseek.com/v1'
DEFAULT_MODEL = 'deepseek-chat'
DEFAULT_TIMEOUT = 30

_KEY_ENABLED = 'ai_enabled'
_KEY_BASE_URL = 'ai_base_url'
_KEY_API_KEY = 'ai_api_key'
_KEY_MODEL = 'ai_model'


def _to_bool(value, default=True):
    if value is None:
        return default
    return str(value).strip().lower() in ('1', 'true', 'yes', 'on')


def _read_db_overrides():
    try:
        _ensure_ready()
        with db_cursor() as cursor:
            return {
                'enabled': _get_setting(cursor, _KEY_ENABLED),
                'base_url': _get_setting(cursor, _KEY_BASE_URL),
                'api_key': _get_setting(cursor, _KEY_API_KEY),
                'model': _get_setting(cursor, _KEY_MODEL),
            }
    except Exception:
        return {}


def get_ai_settings():
    """返回生效配置（含明文密钥，仅供服务端内部调用）。"""
    db = _read_db_overrides()

    enabled = db.get('enabled')
    enabled = _to_bool(enabled) if enabled is not None else _to_bool(get_config('ai', 'enabled'), True)

    base_url = (db.get('base_url') or get_config('ai', 'base_url') or DEFAULT_BASE_URL)
    model = (db.get('model') or get_config('ai', 'model') or DEFAULT_MODEL)
    api_key = (db.get('api_key') or os.environ.get('AI_API_KEY') or get_config('ai', 'api_key') or '')

    try:
        timeout = max(5, min(120, int(get_config('ai', 'timeout', default=DEFAULT_TIMEOUT))))
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT

    return {
        'enabled': bool(enabled),
        'base_url': str(base_url).strip(),
        'model': str(model).strip(),
        'api_key': str(api_key).strip(),
        'timeout': timeout,
    }


def is_ai_available(settings=None):
    """开关开启且已配置密钥才会真正调用 AI；否则自动走规则引擎。"""
    settings = settings or get_ai_settings()
    return bool(settings['enabled'] and settings['api_key'] and settings['base_url'])


def mask_key(key):
    if not key:
        return ''
    if len(key) <= 8:
        return '****'
    return f'{key[:3]}****{key[-4:]}'


def get_ai_settings_public():
    s = get_ai_settings()
    return {
        'enabled': s['enabled'],
        'base_url': s['base_url'],
        'model': s['model'],
        'api_key_masked': mask_key(s['api_key']),
        'has_api_key': bool(s['api_key']),
        'active': is_ai_available(s),
    }


def _validate_base_url(url):
    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https') or not parsed.netloc:
        return False
    return True


def save_ai_settings(enabled, base_url, model, api_key=None, clear_api_key=False):
    """保存设置页提交的配置。api_key 为空表示保持原值；clear_api_key=True 才会清除。"""
    base_url = (base_url or '').strip()
    model = (model or '').strip()
    if not base_url or not _validate_base_url(base_url):
        return False, 'API 地址需以 http:// 或 https:// 开头'
    if len(base_url) > 300:
        return False, 'API 地址过长'
    if not model or len(model) > 100:
        return False, '请填写模型名称（不超过 100 个字符）'

    api_key = (api_key or '').strip()
    if api_key and ('*' in api_key or len(api_key) > 300 or any(c.isspace() for c in api_key)):
        return False, 'API Key 格式不正确'

    _ensure_ready()
    with db_cursor() as cursor:
        _put_setting(cursor, _KEY_ENABLED, '1' if enabled else '0')
        _put_setting(cursor, _KEY_BASE_URL, base_url)
        _put_setting(cursor, _KEY_MODEL, model)
        if clear_api_key:
            _put_setting(cursor, _KEY_API_KEY, '')
        elif api_key:
            _put_setting(cursor, _KEY_API_KEY, api_key)
    return True, None
