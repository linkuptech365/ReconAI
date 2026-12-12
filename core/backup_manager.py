"""
SQLite 安全热备份与自动轮转

- 备份使用 SQLite 官方 Online Backup API（src.backup(dst)），源库以只读方式打开，
  全程不会对生产库做任何写入，也不会长时间锁表。
- 备份先写入 .tmp 临时文件，校验通过后再改名，避免留下写了一半的备份文件。
- 后台守护线程每天在配置的时间点自动备份，并按保留天数清理旧备份。
- 在线恢复必须由调用方二次确认；恢复前会强制先备份当前库。
"""
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta

from config import DB_FILE, get_backup_settings

BACKUP_PREFIX = 'finance_backup_'
BACKUP_SUFFIX = '.db'
_NAME_PATTERN = re.compile(r'^finance_backup_\d{8}_\d{6}(?:_[a-z]+)?\.db$')

_backup_lock = threading.Lock()
_scheduler_started = False
_scheduler_lock = threading.Lock()
_last_result = {'time': None, 'ok': None, 'file': None, 'error': None, 'reason': None}


def _backup_dir():
    path = get_backup_settings()['dir']
    os.makedirs(path, exist_ok=True)
    return path


def _open_source_readonly():
    """以只读方式打开生产库；只读连接失败时退回普通连接（backup API 本身只读取源库）。"""
    uri = 'file:' + DB_FILE.replace('\\', '/').replace('?', '%3f').replace('#', '%23') + '?mode=ro'
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=30)
        conn.execute('SELECT 1 FROM sqlite_master LIMIT 1')
        return conn
    except sqlite3.Error:
        return sqlite3.connect(DB_FILE, timeout=30)


def is_valid_backup_name(name):
    return bool(name) and os.path.basename(name) == name and bool(_NAME_PATTERN.match(name))


def _verify_db_file(path):
    """校验备份文件可打开、完整性通过且包含业务表。"""
    conn = sqlite3.connect('file:' + path.replace('\\', '/') + '?mode=ro', uri=True)
    try:
        row = conn.execute('PRAGMA integrity_check').fetchone()
        if not row or str(row[0]).lower() != 'ok':
            raise RuntimeError('备份文件完整性校验未通过')
        has_tables = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchone()[0]
        if not has_tables:
            raise RuntimeError('备份文件中没有任何数据表')
    finally:
        conn.close()


def create_backup(reason='manual'):
    """
    热备份当前数据库，返回 {'name', 'path', 'size', 'created_at'}。
    reason: manual / auto / prerestore，仅用于文件名标记（auto 不加后缀）。
    """
    if not os.path.isfile(DB_FILE):
        raise FileNotFoundError('数据库文件不存在，无法备份')

    suffix = '' if reason == 'auto' else '_' + re.sub(r'[^a-z]', '', reason.lower())
    with _backup_lock:
        directory = _backup_dir()
        stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        name = f'{BACKUP_PREFIX}{stamp}{suffix}{BACKUP_SUFFIX}'
        final_path = os.path.join(directory, name)
        if os.path.exists(final_path):
            raise FileExistsError('同一秒内已有备份，请稍后重试')
        tmp_path = final_path + '.tmp'

        src = dst = None
        try:
            src = _open_source_readonly()
            dst = sqlite3.connect(tmp_path)
            src.backup(dst, pages=256, sleep=0.01)
            dst.commit()
            dst.close()
            dst = None
            src.close()
            src = None
            _verify_db_file(tmp_path)
            os.replace(tmp_path, final_path)
        except Exception:
            for conn in (dst, src):
                try:
                    if conn is not None:
                        conn.close()
                except Exception:
                    pass
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            raise

    return {
        'name': name,
        'path': final_path,
        'size': os.path.getsize(final_path),
        'created_at': datetime.fromtimestamp(os.path.getmtime(final_path)).strftime('%Y-%m-%d %H:%M:%S'),
    }


def list_backups():
    """按时间倒序列出备份文件。"""
    directory = _backup_dir()
    items = []
    for name in os.listdir(directory):
        if not is_valid_backup_name(name):
            continue
        full = os.path.join(directory, name)
        if not os.path.isfile(full):
            continue
        stat = os.stat(full)
        kind = 'auto'
        if name.endswith('_manual.db'):
            kind = 'manual'
        elif name.endswith('_prerestore.db'):
            kind = 'prerestore'
        items.append({
            'name': name,
            'size': stat.st_size,
            'created_at': datetime.fromtimestamp(stat.st_mtime).strftime('%Y-%m-%d %H:%M:%S'),
            'kind': kind,
            '_mtime': stat.st_mtime,
        })
    items.sort(key=lambda x: x['_mtime'], reverse=True)
    for item in items:
        item.pop('_mtime', None)
    return items


def backup_file_path(name):
    """返回备份文件的绝对路径；文件名不合法或不存在时返回 None（防路径穿越）。"""
    if not is_valid_backup_name(name):
        return None
    full = os.path.join(_backup_dir(), name)
    return full if os.path.isfile(full) else None


def cleanup_old_backups():
    """删除超过保留天数的备份，返回删除的文件名列表。至少保留最新的一份。"""
    keep_days = get_backup_settings()['keep_days']
    cutoff = time.time() - keep_days * 86400
    directory = _backup_dir()
    entries = list_backups()
    removed = []
    for item in entries[1:]:
        full = os.path.join(directory, item['name'])
        try:
            if os.path.getmtime(full) < cutoff:
                os.remove(full)
                removed.append(item['name'])
        except OSError:
            continue
    return removed


def restore_backup(name):
    """
    从备份文件恢复。恢复前强制先备份当前库（失败则中止恢复）。
    使用 backup API 覆写，不做文件级替换，避免 Windows 下文件占用问题。
    返回恢复前自动备份的文件名。
    """
    source_path = backup_file_path(name)
    if not source_path:
        raise FileNotFoundError('备份文件不存在或文件名不合法')
    _verify_db_file(source_path)

    safety = create_backup('prerestore')

    from core.db_connection import close_db_connection
    close_db_connection()

    src = sqlite3.connect('file:' + source_path.replace('\\', '/') + '?mode=ro', uri=True)
    dst = sqlite3.connect(DB_FILE, timeout=60)
    try:
        src.backup(dst, pages=-1)
        dst.commit()
    finally:
        dst.close()
        src.close()
    return safety['name']


def get_status():
    settings = get_backup_settings()
    return {
        'enabled': settings['enabled'],
        'time': settings['time'],
        'keep_days': settings['keep_days'],
        'dir': settings['dir'],
        'last': dict(_last_result),
        'next_run': _next_run_time(settings['time']).strftime('%Y-%m-%d %H:%M:%S') if settings['enabled'] else None,
    }


def _parse_time(text):
    try:
        hour, minute = str(text).strip().split(':')[:2]
        hour, minute = int(hour), int(minute)
        if 0 <= hour < 24 and 0 <= minute < 60:
            return hour, minute
    except (ValueError, AttributeError):
        pass
    return 2, 0


def _next_run_time(time_text, now=None):
    now = now or datetime.now()
    hour, minute = _parse_time(time_text)
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


def _scheduler_loop():
    while True:
        settings = get_backup_settings()
        if not settings['enabled']:
            time.sleep(300)
            continue
        target = _next_run_time(settings['time'])
        while datetime.now() < target:
            time.sleep(min(30, max(1, (target - datetime.now()).total_seconds())))
            if get_backup_settings()['time'] != settings['time'] or not get_backup_settings()['enabled']:
                break
        else:
            _run_scheduled_backup()
            time.sleep(61)


def _run_scheduled_backup():
    try:
        result = create_backup('auto')
        removed = cleanup_old_backups()
        _last_result.update({'time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'ok': True,
                             'file': result['name'], 'error': None, 'reason': 'auto'})
        print(f"[自动备份] 已生成 {result['name']}，清理旧备份 {len(removed)} 个")
    except Exception as e:
        _last_result.update({'time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'ok': False,
                             'file': None, 'error': str(e), 'reason': 'auto'})
        print(f"[自动备份] 失败: {e}")


def start_backup_scheduler():
    """启动后台备份守护线程（幂等）。备份被禁用时线程仍会运行，便于在配置里随时启用。"""
    global _scheduler_started
    with _scheduler_lock:
        if _scheduler_started:
            return False
        _scheduler_started = True
    threading.Thread(target=_scheduler_loop, name='sqlite-auto-backup', daemon=True).start()
    settings = get_backup_settings()
    state = f"每天 {settings['time']}，保留 {settings['keep_days']} 天" if settings['enabled'] else '已禁用'
    print(f"[自动备份] 守护线程已启动（{state}），目录: {settings['dir']}")
    return True
