"""
运行配置入口。

数据库路径解析顺序：
  1. config.yaml 存在且指定了 database.path  -> 使用该路径
  2. 否则                                     -> 默认 data/finance.db（不存在时自动新建）

已有其他文件名的数据库时，请在 config.yaml 的 database.path 中显式指定。
config.yaml 是可选文件，不存在时所有配置项取内置默认值。
"""
import os
import secrets

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.environ.get('FINANCE_CONFIG') or os.path.join(BASE_DIR, 'config.yaml')

DEFAULT_DB_FILE = os.path.join(BASE_DIR, 'data', 'finance.db')


def _load_yaml_config():
    """读取 config.yaml。文件不存在返回空字典；文件存在但无法解析时直接报错，
    绝不静默忽略——否则 database.path 失效会让系统悄悄连到另一个库。"""
    if not os.path.isfile(CONFIG_FILE):
        return {}
    try:
        import yaml
    except ImportError as e:
        raise RuntimeError(
            f'检测到配置文件 {CONFIG_FILE}，但未安装 PyYAML。请执行: pip install -r requirements.txt'
        ) from e
    try:
        with open(CONFIG_FILE, 'r', encoding='utf-8-sig') as f:
            data = yaml.safe_load(f) or {}
    except Exception as e:
        raise RuntimeError(f'配置文件 {CONFIG_FILE} 解析失败: {e}') from e
    if not isinstance(data, dict):
        raise RuntimeError(f'配置文件 {CONFIG_FILE} 顶层必须是键值映射')
    return data


APP_CONFIG = _load_yaml_config()


def get_config(*keys, default=None):
    """按层级读取 config.yaml 配置，如 get_config('backup', 'keep_days', default=30)。"""
    node = APP_CONFIG
    for key in keys:
        if not isinstance(node, dict) or key not in node:
            return default
        node = node[key]
    return default if node is None else node


def _abs_path(path):
    path = os.path.expanduser(str(path))
    return path if os.path.isabs(path) else os.path.join(BASE_DIR, path)


def resolve_db_file():
    explicit = get_config('database', 'path')
    if explicit:
        return _abs_path(explicit)
    return DEFAULT_DB_FILE


DB_FILE = resolve_db_file()

UPLOAD_FOLDER = 'uploads'


def get_backup_settings():
    """备份配置：{enabled, time('HH:MM'), keep_days, dir}。"""
    keep_days = get_config('backup', 'keep_days', default=30)
    try:
        keep_days = max(1, int(keep_days))
    except (TypeError, ValueError):
        keep_days = 30
    return {
        'enabled': bool(get_config('backup', 'enabled', default=True)),
        'time': str(get_config('backup', 'time', default='02:00')),
        'keep_days': keep_days,
        'dir': _abs_path(get_config('backup', 'dir', default='backups')),
    }


def get_secret_key():
    """Flask 会话密钥：环境变量 > config.yaml > 随机生成并落盘到数据目录（.secret_key）。"""
    env_key = os.environ.get('SECRET_KEY')
    if env_key:
        return env_key
    cfg_key = get_config('security', 'secret_key')
    if cfg_key:
        return str(cfg_key)
    key_file = os.path.join(os.path.dirname(DB_FILE), '.secret_key')
    try:
        if os.path.isfile(key_file):
            with open(key_file, 'r', encoding='utf-8') as f:
                saved = f.read().strip()
            if saved:
                return saved
        os.makedirs(os.path.dirname(key_file), exist_ok=True)
        generated = secrets.token_hex(32)
        with open(key_file, 'w', encoding='utf-8') as f:
            f.write(generated)
        return generated
    except OSError:
        return secrets.token_hex(32)


def ensure_folders():
    os.makedirs(UPLOAD_FOLDER, exist_ok=True)
    os.makedirs(os.path.dirname(DB_FILE), exist_ok=True)
