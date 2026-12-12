"""
SQL工具函数 - 提供安全的SQL操作
"""
import sqlite3
from config import DB_FILE

# 允许的表名白名单
ALLOWED_TABLES = {'bank_flow', 'in_invoice', 'out_invoice', 'matched_links', 'cash_flow'}

def is_safe_table_name(table_name):
    """检查表名是否安全（在白名单中）"""
    return table_name in ALLOWED_TABLES

def safe_table_name(table_name):
    """安全地处理表名，如果不是白名单中的表则抛出异常"""
    if not is_safe_table_name(table_name):
        raise ValueError(f"非法表名: {table_name}")
    return f'"{table_name}"'

def safe_execute(cursor, query, params=()):
    """安全执行SQL查询（使用参数化查询）"""
    cursor.execute(query, params)

def safe_read_sql(conn, table_name, columns="*", where=None, params=()):
    """安全读取表数据"""
    if not is_safe_table_name(table_name):
        raise ValueError(f"非法表名: {table_name}")
    
    query = f'SELECT {columns} FROM "{table_name}"'
    if where:
        query += f' WHERE {where}'
    
    import pandas as pd
    return pd.read_sql(query, conn, params=params)

def safe_table_exists(cursor, table_name):
    """安全检查表是否存在"""
    if not is_safe_table_name(table_name):
        return False
    
    safe_execute(cursor, 
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?", 
                (table_name,))
    return cursor.fetchone() is not None

def safe_get_table_info(cursor, table_name):
    """安全获取表结构信息"""
    if not is_safe_table_name(table_name):
        return []
    
    safe_execute(cursor, f'PRAGMA table_info("{table_name}")')
    return cursor.fetchall()
