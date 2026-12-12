"""
数据库连接管理模块
提供统一的数据库连接获取和上下文管理
"""
import sqlite3
import threading
from contextlib import contextmanager
from config import DB_FILE

# 线程本地存储，确保每个线程有自己的连接
_thread_local = threading.local()

def get_db_connection():
    """
    获取数据库连接（线程安全）
    每个线程会缓存自己的连接
    """
    if not hasattr(_thread_local, 'connection') or _thread_local.connection is None:
        # 创建新连接，启用行工厂和检测类型
        _thread_local.connection = sqlite3.connect(
            DB_FILE, 
            check_same_thread=False,
            detect_types=sqlite3.PARSE_DECLTYPES
        )
        # 设置行工厂，返回字典格式的结果
        _thread_local.connection.row_factory = sqlite3.Row
    return _thread_local.connection

def close_db_connection():
    """关闭当前线程的数据库连接"""
    if hasattr(_thread_local, 'connection') and _thread_local.connection is not None:
        _thread_local.connection.close()
        _thread_local.connection = None

@contextmanager
def db_connection():
    """
    数据库连接上下文管理器
    自动管理连接的获取和关闭
    
    用法:
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(...)
    """
    conn = get_db_connection()
    try:
        yield conn
    except Exception:
        conn.rollback()
        raise
    finally:
        # 注意：这里不关闭连接，保持连接在请求期间可用
        # 连接会在线程结束时或显式调用close_db_connection时关闭
        pass

@contextmanager
def db_cursor():
    """
    数据库游标上下文管理器
    自动管理游标的创建和关闭
    
    用法:
    with db_cursor() as cursor:
        cursor.execute(...)
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        yield cursor
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()

def execute_query(query, params=()):
    """
    执行查询并返回结果（用于简单查询）
    
    参数:
        query: SQL查询语句
        params: 查询参数
        
    返回:
        查询结果列表（每行作为字典）
    """
    with db_cursor() as cursor:
        cursor.execute(query, params)
        columns = [description[0] for description in cursor.description] if cursor.description else []
        rows = cursor.fetchall()
        return [dict(zip(columns, row)) for row in rows] if columns else []

def execute_update(query, params=()):
    """
    执行更新操作（INSERT, UPDATE, DELETE）
    
    返回:
        受影响的行数
    """
    with db_cursor() as cursor:
        cursor.execute(query, params)
        return cursor.rowcount

def _schema_default_entity():
    """建表/迁移语句里 project_master.source 的默认值：取默认主体代号（延迟导入避免循环依赖）。"""
    try:
        from core.app_config import get_default_entity_code
        code = get_default_entity_code()
        if code and all(ch.isalnum() or ch in '_-' for ch in code):
            return code
    except Exception:
        pass
    return 'main'


def init_database():
    """初始化数据库（创建必要表）"""
    with db_cursor() as cursor:
        cursor.execute('''CREATE TABLE IF NOT EXISTS matched_links 
                          (bank_rowid TEXT, invoice_rowid TEXT, match_type TEXT)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS merged_cards (
                          merge_id TEXT PRIMARY KEY,
                          side TEXT NOT NULL,
                          card_ids TEXT NOT NULL,
                          source_table TEXT NOT NULL,
                          total_amount REAL,
                          company_names TEXT,
                          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS view_column_config (
                          table_name TEXT PRIMARY KEY,
                          hidden_columns TEXT NOT NULL DEFAULT '["id"]',
                          updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS invoice_matched_links (
                          id INTEGER PRIMARY KEY AUTOINCREMENT,
                          in_invoice_rowid INTEGER NOT NULL,
                          out_invoice_rowid INTEGER NOT NULL,
                          match_type TEXT DEFAULT 'magnetic',
                          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                          UNIQUE(in_invoice_rowid, out_invoice_rowid))''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_inv_match_in ON invoice_matched_links(in_invoice_rowid)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_inv_match_out ON invoice_matched_links(out_invoice_rowid)')
        cursor.execute('''CREATE TABLE IF NOT EXISTS project_master (
                          id INTEGER PRIMARY KEY AUTOINCREMENT,
                          project_name TEXT NOT NULL,
                          slot_bank_pay TEXT,
                          slot_in_invoice TEXT,
                          slot_out_invoice TEXT,
                          slot_bank_receive TEXT,
                          slot_project_context TEXT,
                          completion_rate INTEGER DEFAULT 0,
                          is_verified INTEGER DEFAULT 0,
                          slot_config TEXT,
                          slot_custom_1 TEXT,
                          slot_custom_2 TEXT,
                          slot_custom_3 TEXT,
                          slot_custom_4 TEXT,
                          source TEXT DEFAULT '__DEFAULT_ENTITY__',
                          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                          updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)'''.replace('__DEFAULT_ENTITY__', _schema_default_entity()))

        # 对存量数据库执行字段补全（ALTER TABLE 幂等兼容）
        cursor.execute("PRAGMA table_info(project_master)")
        _pm_cols = [r[1] for r in cursor.fetchall()]
        _pm_migrations = [
            ('slot_project_context', 'ALTER TABLE project_master ADD COLUMN slot_project_context TEXT'),
            ('is_verified',          'ALTER TABLE project_master ADD COLUMN is_verified INTEGER DEFAULT 0'),
            ('slot_config',          'ALTER TABLE project_master ADD COLUMN slot_config TEXT'),
            ('slot_custom_1',        'ALTER TABLE project_master ADD COLUMN slot_custom_1 TEXT'),
            ('slot_custom_2',        'ALTER TABLE project_master ADD COLUMN slot_custom_2 TEXT'),
            ('slot_custom_3',        'ALTER TABLE project_master ADD COLUMN slot_custom_3 TEXT'),
            ('slot_custom_4',        'ALTER TABLE project_master ADD COLUMN slot_custom_4 TEXT'),
            ('source',               "ALTER TABLE project_master ADD COLUMN source TEXT DEFAULT '" + _schema_default_entity() + "'"),
            ('category',             "ALTER TABLE project_master ADD COLUMN category TEXT DEFAULT 'business'"),
        ]
        for col, stmt in _pm_migrations:
            if col not in _pm_cols:
                cursor.execute(stmt)

        # 回填旧数据：确保存量行的 category 不为 NULL
        cursor.execute("UPDATE project_master SET category = 'business' WHERE category IS NULL")

        # 现金记录表：手工录入的现金收支，与 bank_flow 共用 slot_bank_pay/
        # slot_bank_receive 槽位（归属关系同样只靠 project_master.slot_* 里
        # "cash_flow:<id>" 字符串承载，本表不含 project_id 外键列，与
        # bank_flow/in_invoice 等现有表保持同一模式）。
        # 用 id INTEGER PRIMARY KEY AUTOINCREMENT（SQLite 下等价于 rowid），
        # 与 _sum_slot_core 里统一的 "WHERE rowid=?" 查询方式保持一致。
        cursor.execute('''CREATE TABLE IF NOT EXISTS cash_flow (
                          id INTEGER PRIMARY KEY AUTOINCREMENT,
                          entry_date TEXT NOT NULL,
                          direction TEXT NOT NULL CHECK(direction IN ('支出','收入')),
                          amount REAL NOT NULL,
                          counterparty TEXT,
                          remark TEXT,
                          entered_by TEXT,
                          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
        # 多币种：存量记录 currency 保持 NULL，读取时按 CNY 兜底，不改动任何历史数据。
        cursor.execute("PRAGMA table_info(cash_flow)")
        cash_cols = [r[1] for r in cursor.fetchall()]
        if 'currency' not in cash_cols:
            cursor.execute('ALTER TABLE cash_flow ADD COLUMN currency TEXT')
        # 主体归属：存量记录 _source 保持 NULL（未归属，各主体视图都可见），不改动历史数据。
        if '_source' not in cash_cols:
            cursor.execute('ALTER TABLE cash_flow ADD COLUMN _source TEXT')
