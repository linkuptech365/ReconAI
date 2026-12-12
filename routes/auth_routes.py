"""
认证相关路由
登录、登出、用户管理 API
"""
from flask import Blueprint, render_template, request, session, redirect, url_for, jsonify
from core.auth import (
    verify_user, create_user, change_password,
    admin_reset_password, delete_user, get_all_users,
    login_required, admin_required,
    get_theme_pref, set_theme_pref
)

auth_bp = Blueprint('auth', __name__)


# ── 页面路由 ──────────────────────────────────────────────────────────────────

@auth_bp.route('/login', methods=['GET'])
def login_page():
    if 'user' in session:
        return redirect(url_for('index'))
    next_url = request.args.get('next', '/')
    return render_template('login.html', next_url=next_url)


@auth_bp.route('/users')
@login_required
@admin_required
def users_page():
    return render_template('users.html')


@auth_bp.route('/settings')
@login_required
def settings_page():
    user = session['user']
    return render_template(
        'settings.html',
        username=user.get('username'),
        role=user.get('role'),
        theme_pref=get_theme_pref(user.get('id')),
    )


# ── API 路由 ──────────────────────────────────────────────────────────────────

@auth_bp.route('/api/auth/login', methods=['POST'])
def api_login():
    data = request.get_json() or {}
    username = data.get('username', '').strip()
    password = data.get('password', '')
    user = verify_user(username, password)
    if user is None:
        return jsonify({'success': False, 'error': {'message': '用户名或密码错误'}}), 401
    session.permanent = True
    session['user'] = user
    return jsonify({'success': True, 'user': {'username': user['username'], 'role': user['role']}})


@auth_bp.route('/api/auth/logout', methods=['POST'])
def api_logout():
    session.pop('user', None)
    return jsonify({'success': True})


@auth_bp.route('/api/auth/me', methods=['GET'])
def api_me():
    if 'user' not in session:
        return jsonify({'success': False, 'logged_in': False}), 401
    return jsonify({'success': True, 'logged_in': True, 'user': session['user']})


@auth_bp.route('/api/auth/theme', methods=['GET'])
def api_get_theme():
    if 'user' not in session:
        return jsonify({'success': False, 'error': {'message': '请先登录'}}), 401
    return jsonify({'success': True, 'theme': get_theme_pref(session['user'].get('id'))})


@auth_bp.route('/api/auth/theme', methods=['POST'])
def api_set_theme():
    if 'user' not in session:
        return jsonify({'success': False, 'error': {'message': '请先登录'}}), 401
    pref = (request.get_json() or {}).get('theme', '')
    ok, err = set_theme_pref(session['user'].get('id'), pref)
    if not ok:
        return jsonify({'success': False, 'error': {'message': err}}), 400
    return jsonify({'success': True, 'theme': pref})


@auth_bp.route('/api/auth/change_password', methods=['POST'])
def api_change_password():
    if 'user' not in session:
        return jsonify({'success': False, 'error': {'message': '请先登录'}}), 401
    data = request.get_json() or {}
    username = session['user']['username']
    old_pw = data.get('old_password', '')
    new_pw = data.get('new_password', '')
    ok, err = change_password(username, old_pw, new_pw)
    if not ok:
        return jsonify({'success': False, 'error': {'message': err}}), 400
    return jsonify({'success': True, 'message': '密码修改成功'})


@auth_bp.route('/api/auth/users', methods=['GET'])
@admin_required
def api_get_users():
    return jsonify({'success': True, 'data': get_all_users()})


@auth_bp.route('/api/auth/users', methods=['POST'])
@admin_required
def api_create_user():
    data = request.get_json() or {}
    username = data.get('username', '').strip()
    password = data.get('password', '')
    role = data.get('role', 'user')
    if role not in ('admin', 'user', 'sales', 'finance'):
        role = 'user'
    ok, err = create_user(username, password, role)
    if not ok:
        return jsonify({'success': False, 'error': {'message': err}}), 400
    return jsonify({'success': True, 'message': f'用户 {username} 创建成功'})


@auth_bp.route('/api/auth/users/<username>/reset_password', methods=['POST'])
@admin_required
def api_reset_password(username):
    data = request.get_json() or {}
    new_pw = data.get('new_password', '')
    ok, err = admin_reset_password(username, new_pw)
    if not ok:
        return jsonify({'success': False, 'error': {'message': err}}), 400
    return jsonify({'success': True, 'message': f'用户 {username} 密码已重置'})


@auth_bp.route('/api/auth/users/<username>', methods=['DELETE'])
@admin_required
def api_delete_user(username):
    ok, err = delete_user(username)
    if not ok:
        return jsonify({'success': False, 'error': {'message': err}}), 400
    return jsonify({'success': True, 'message': f'用户 {username} 已删除'})
