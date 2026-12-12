"""
数据库备份与恢复路由
支持一键导出完整 SQL dump，以及从 SQL dump 导入恢复
"""
import re
import sqlite3
import os
import io
import traceback
from datetime import datetime
from flask import Blueprint, request, jsonify, send_file, session
from core.auth import login_required, admin_required
from config import DB_FILE
from core.db_connection import close_db_connection


def _patch_sql_for_restore(sql: str) -> str:
    """
    将 iterdump() 生成的裸 CREATE TABLE 替换为 CREATE TABLE IF NOT EXISTS，
    防止在已初始化的数据库上恢复时因表已存在而报错，导致后续 INSERT 全部中断。
    兼容有无引号、括号前有无空格等各种格式。
    """
    # 匹配 CREATE TABLE "xxx" 或 CREATE TABLE xxx（不含 IF NOT EXISTS）
    pattern = re.compile(
        r'\bCREATE\s+TABLE\s+(?!IF\s+NOT\s+EXISTS\b)',
        re.IGNORECASE
    )
    return pattern.sub('CREATE TABLE IF NOT EXISTS ', sql)

backup_bp = Blueprint('backup', __name__)


def _require_admin():
    """检查是否为管理员，否则返回错误响应"""
    user = session.get('user') or {}
    if user.get('role') != 'admin':
        return jsonify({'success': False, 'error': '仅管理员可执行此操作'}), 403
    return None


# ────────────────────────────────────────────
# 导出：生成完整 SQL dump 并下载
# ────────────────────────────────────────────
@backup_bp.route('/api/backup/export', methods=['GET'])
@login_required
def export_database():
    err = _require_admin()
    if err:
        return err

    try:
        # 使用独立连接读取，避免影响主连接池
        conn = sqlite3.connect(DB_FILE)
        buf = io.StringIO()
        for line in conn.iterdump():
            buf.write(line + '\n')
        conn.close()

        # 统一将导出的裸 CREATE TABLE 替换为 IF NOT EXISTS 版本，
        # 使备份文件本身也具备幂等性，在任意已初始化环境下均可直接恢复
        sql_content = _patch_sql_for_restore(buf.getvalue())
        filename = f"finance_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.sql"

        return send_file(
            io.BytesIO(sql_content.encode('utf-8')),
            mimetype='text/plain; charset=utf-8',
            as_attachment=True,
            download_name=filename
        )
    except Exception as e:
        return jsonify({'success': False, 'error': f'导出失败: {str(e)}'}), 500


# ────────────────────────────────────────────
# 导入：上传 SQL dump，覆盖还原数据库
# ────────────────────────────────────────────
@backup_bp.route('/api/backup/import', methods=['POST'])
@login_required
def import_database():
    err = _require_admin()
    if err:
        return err

    if 'file' not in request.files:
        return jsonify({'success': False, 'error': '未找到上传文件'}), 400

    f = request.files['file']
    if not f.filename.endswith('.sql'):
        return jsonify({'success': False, 'error': '仅支持 .sql 格式文件'}), 400

    try:
        sql_content = f.read().decode('utf-8')
    except Exception:
        return jsonify({'success': False, 'error': '文件读取失败，请确认为 UTF-8 编码的 SQL 文件'}), 400

    # 基本安全校验：必须包含 CREATE TABLE 语句
    if 'CREATE TABLE' not in sql_content.upper():
        return jsonify({'success': False, 'error': '文件内容不合法，未检测到有效的数据库结构'}), 400

    # 将裸 CREATE TABLE 统一修正为 CREATE TABLE IF NOT EXISTS，
    # 避免在已初始化的数据库中恢复时因表冲突导致整个事务中断、数据丢失
    sql_content = _patch_sql_for_restore(sql_content)

    # ─── 恢复策略：全程使用 SQLite 原生 backup API，不做任何文件级操作 ───
    # 原因：Windows 上 os.remove / os.replace 对 SQLite 文件极易触发
    # WinError 32（文件被占用）或 WinError 5（拒绝访问），
    # 因为其他线程/进程可能持有连接或 WAL 日志文件未释放。
    # conn.backup(dest) 让 SQLite 内核自己管理锁，完全绕开文件系统操作。

    # 第一步：将 dump SQL 写入内存库，校验数据完整性
    try:
        src_conn = sqlite3.connect(':memory:')
        src_conn.executescript(sql_content)
        src_conn.commit()
    except Exception as e:
        try:
            src_conn.close()
        except Exception:
            pass
        return jsonify({
            'success': False,
            'error': f'导入失败，SQL 内容解析错误: {str(e)}'
        }), 500

    # 第二步：关闭当前线程连接，再打开目标库，用 backup API 覆写
    close_db_connection()

    try:
        dst_conn = sqlite3.connect(DB_FILE)
        # pages=-1 表示一次性全量备份，不分页
        src_conn.backup(dst_conn, pages=-1)
        dst_conn.commit()
        dst_conn.close()
        src_conn.close()

        return jsonify({
            'success': True,
            'message': '数据库恢复成功，请刷新页面使数据生效'
        })

    except Exception as e:
        try:
            src_conn.close()
        except Exception:
            pass
        try:
            dst_conn.close()
        except Exception:
            pass
        return jsonify({
            'success': False,
            'error': f'导入失败，已自动回滚: {str(e)}'
        }), 500


# ────────────────────────────────────────────
# 查询备份信息（数据库文件大小、表数量等）
# ────────────────────────────────────────────
@backup_bp.route('/api/backup/info', methods=['GET'])
@login_required
def backup_info():
    err = _require_admin()
    if err:
        return err

    try:
        info = {}

        # 文件大小
        if os.path.exists(DB_FILE):
            size_bytes = os.path.getsize(DB_FILE)
            info['db_size'] = _human_size(size_bytes)
            info['db_mtime'] = datetime.fromtimestamp(
                os.path.getmtime(DB_FILE)
            ).strftime('%Y-%m-%d %H:%M:%S')
        else:
            info['db_size'] = '—'
            info['db_mtime'] = '—'

        # 表数量与行数统计
        conn = sqlite3.connect(DB_FILE)
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        tables = [r[0] for r in cur.fetchall()]
        table_stats = []
        for t in tables:
            try:
                cur.execute(f'SELECT COUNT(*) FROM "{t}"')
                count = cur.fetchone()[0]
            except Exception:
                count = 0
            table_stats.append({'name': t, 'rows': count})
        conn.close()

        info['tables'] = table_stats
        info['table_count'] = len(tables)
        info['total_rows'] = sum(t['rows'] for t in table_stats)

        return jsonify({'success': True, 'data': info})

    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


# ────────────────────────────────────────────
# 定时 / 手动热备份快照（SQLite Online Backup API）
# ────────────────────────────────────────────
@backup_bp.route('/api/backup/snapshots', methods=['GET'])
@login_required
def list_snapshots():
    err = _require_admin()
    if err:
        return err
    try:
        from core import backup_manager
        return jsonify({
            'success': True,
            'data': {
                'status': backup_manager.get_status(),
                'items': backup_manager.list_backups(),
            }
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@backup_bp.route('/api/backup/snapshots', methods=['POST'])
@login_required
def create_snapshot():
    err = _require_admin()
    if err:
        return err
    try:
        from core import backup_manager
        result = backup_manager.create_backup('manual')
        return jsonify({'success': True, 'data': {
            'name': result['name'], 'size': result['size'], 'created_at': result['created_at']
        }})
    except Exception as e:
        return jsonify({'success': False, 'error': f'备份失败: {str(e)}'}), 500


@backup_bp.route('/api/backup/snapshots/<name>/download', methods=['GET'])
@login_required
def download_snapshot(name):
    err = _require_admin()
    if err:
        return err
    from core import backup_manager
    path = backup_manager.backup_file_path(name)
    if not path:
        return jsonify({'success': False, 'error': '备份文件不存在'}), 404
    return send_file(path, mimetype='application/octet-stream', as_attachment=True, download_name=name)


@backup_bp.route('/api/backup/snapshots/<name>/restore', methods=['POST'])
@login_required
def restore_snapshot(name):
    err = _require_admin()
    if err:
        return err
    payload = request.get_json(silent=True) or {}
    # 二次确认：请求体必须原样回传备份文件名，防止误触或脚本误调用
    if payload.get('confirm_name') != name:
        return jsonify({'success': False, 'error': '请输入备份文件名以确认恢复'}), 400
    try:
        from core import backup_manager
        safety_name = backup_manager.restore_backup(name)
        return jsonify({
            'success': True,
            'message': f'恢复完成，恢复前的数据已自动备份为 {safety_name}，请刷新页面使数据生效',
            'safety_backup': safety_name,
        })
    except FileNotFoundError as e:
        return jsonify({'success': False, 'error': str(e)}), 404
    except Exception as e:
        return jsonify({'success': False, 'error': f'恢复失败: {str(e)}'}), 500


def _human_size(b: int) -> str:
    for unit in ('B', 'KB', 'MB', 'GB'):
        if b < 1024:
            return f'{b:.1f} {unit}'
        b /= 1024
    return f'{b:.1f} TB'
