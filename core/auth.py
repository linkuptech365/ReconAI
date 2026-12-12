"""
用户认证模块
提供用户管理、密码校验、会话管理功能
"""
import hashlib
import os
import sqlite3
from functools import wraps
from flask import session, redirect, url_for, request, jsonify
from core.db_connection import db_cursor


def _hash_password(password: str, salt: str = None):
    """SHA-256 加盐哈希密码"""
    if salt is None:
        salt = os.urandom(16).hex()
    hashed = hashlib.sha256((salt + password).encode('utf-8')).hexdigest()
    return hashed, salt


def init_auth_table():
    """初始化用户表，并创建默认 admin 账号"""
    with db_cursor() as cursor:
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS users (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                username  TEXT    NOT NULL UNIQUE,
                password  TEXT    NOT NULL,
                salt      TEXT    NOT NULL,
                role      TEXT    NOT NULL DEFAULT 'user',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        # 主题偏好列：旧库幂等补列，默认跟随系统，不影响已有数据
        cursor.execute('PRAGMA table_info(users)')
        if 'theme_pref' not in [c[1] for c in cursor.fetchall()]:
            cursor.execute("ALTER TABLE users ADD COLUMN theme_pref TEXT NOT NULL DEFAULT 'system'")
        # 检查是否已有 admin 账号，没有则创建
        cursor.execute('SELECT id FROM users WHERE username = ?', ('admin',))
        if cursor.fetchone() is None:
            hashed, salt = _hash_password('admin')
            cursor.execute(
                'INSERT INTO users (username, password, salt, role) VALUES (?, ?, ?, ?)',
                ('admin', hashed, salt, 'admin')
            )


def verify_user(username: str, password: str):
    """
    验证用户名和密码
    返回用户信息字典，或 None（验证失败）
    """
    with db_cursor() as cursor:
        cursor.execute(
            'SELECT id, username, password, salt, role FROM users WHERE username = ?',
            (username,)
        )
        row = cursor.fetchone()
    if row is None:
        return None
    user_id, uname, stored_hash, salt, role = row
    hashed, _ = _hash_password(password, salt)
    if hashed == stored_hash:
        return {'id': user_id, 'username': uname, 'role': role}
    return None


def get_all_users():
    """获取所有用户列表（不含密码）"""
    with db_cursor() as cursor:
        cursor.execute('SELECT id, username, role, created_at FROM users ORDER BY id')
        rows = cursor.fetchall()
    return [{'id': r[0], 'username': r[1], 'role': r[2], 'created_at': r[3]} for r in rows]


def create_user(username: str, password: str, role: str = 'user'):
    """
    创建新用户
    返回 (True, None) 或 (False, 错误原因)
    """
    if not username or not password:
        return False, '用户名和密码不能为空'
    if len(username) < 2 or len(username) > 32:
        return False, '用户名长度需在 2-32 字符之间'
    if len(password) < 4:
        return False, '密码长度不能少于 4 位'
    hashed, salt = _hash_password(password)
    try:
        with db_cursor() as cursor:
            cursor.execute(
                'INSERT INTO users (username, password, salt, role) VALUES (?, ?, ?, ?)',
                (username, hashed, salt, role)
            )
        return True, None
    except sqlite3.IntegrityError:
        return False, '用户名已存在'


def change_password(username: str, old_password: str, new_password: str):
    """
    修改密码（验证旧密码）
    返回 (True, None) 或 (False, 错误原因)
    """
    if len(new_password) < 4:
        return False, '新密码长度不能少于 4 位'
    user = verify_user(username, old_password)
    if user is None:
        return False, '原密码错误'
    hashed, salt = _hash_password(new_password)
    with db_cursor() as cursor:
        cursor.execute(
            'UPDATE users SET password = ?, salt = ? WHERE username = ?',
            (hashed, salt, username)
        )
    return True, None


def admin_reset_password(target_username: str, new_password: str):
    """管理员直接重置任意用户密码（无需旧密码）"""
    if len(new_password) < 4:
        return False, '新密码长度不能少于 4 位'
    hashed, salt = _hash_password(new_password)
    with db_cursor() as cursor:
        cursor.execute(
            'UPDATE users SET password = ?, salt = ? WHERE username = ?',
            (hashed, salt, target_username)
        )
        affected = cursor.rowcount if hasattr(cursor, 'rowcount') else 1
    return True, None


def delete_user(username: str):
    """删除用户（不允许删除 admin）"""
    if username == 'admin':
        return False, '不允许删除管理员账号'
    with db_cursor() as cursor:
        cursor.execute('DELETE FROM users WHERE username = ?', (username,))
    return True, None


THEME_PREFS = ('system', 'light', 'dark')


def get_theme_pref(user_id):
    """读取用户主题偏好；异常或缺失时回退为 system"""
    try:
        with db_cursor() as cursor:
            cursor.execute('SELECT theme_pref FROM users WHERE id = ?', (user_id,))
            row = cursor.fetchone()
        pref = row[0] if row else None
        return pref if pref in THEME_PREFS else 'system'
    except Exception:
        return 'system'


def set_theme_pref(user_id, pref):
    """保存用户主题偏好，只写 theme_pref 一列"""
    if pref not in THEME_PREFS:
        return False, '无效的主题选项'
    with db_cursor() as cursor:
        cursor.execute('UPDATE users SET theme_pref = ? WHERE id = ?', (pref, user_id))
    return True, None


# ── 路由保护装饰器 ────────────────────────────────────────────────────────────

def login_required(f):
    """页面路由保护：未登录跳转到登录页"""
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user' not in session:
            return redirect(url_for('auth.login_page', next=request.path))
        return f(*args, **kwargs)
    return decorated


def api_login_required(f):
    """API 路由保护：未登录返回 401 JSON"""
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user' not in session:
            return jsonify({'success': False, 'error': {'message': '请先登录', 'status': 401}}), 401
        return f(*args, **kwargs)
    return decorated


def admin_required(f):
    """管理员权限保护"""
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user' not in session:
            return redirect(url_for('auth.login_page'))
        if session['user'].get('role') != 'admin':
            return jsonify({'success': False, 'error': {'message': '需要管理员权限', 'status': 403}}), 403
        return f(*args, **kwargs)
    return decorated


# ── 三角色权限体系（销售 / 财务 / 管理员）── ─────────────────────────────────

def get_current_user_id():
    """获取当前登录用户 id；未登录返回 None"""
    user = session.get('user')
    return user.get('id') if user else None


def get_current_role():
    """获取当前登录用户角色；未登录返回 None"""
    user = session.get('user')
    return user.get('role') if user else None


def get_current_username():
    """获取当前登录用户名；未登录返回 None"""
    user = session.get('user')
    return user.get('username') if user else None


def require_roles(*roles):
    """限定角色访问的 API 装饰器，未登录返回 401，角色不符返回 403"""
    def decorator(f):
        @wraps(f)
        def decorated(*args, **kwargs):
            if 'user' not in session:
                return jsonify({'success': False, 'error': {'message': '请先登录', 'status': 401}}), 401
            if session['user'].get('role') not in roles:
                return jsonify({'success': False, 'error': {'message': '权限不足', 'status': 403}}), 403
            return f(*args, **kwargs)
        return decorated
    return decorator
