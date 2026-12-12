from .sql_utils import is_safe_table_name, safe_table_name
from .db_connection import db_cursor

def auto_sync_schema(df, table_name):
    """自动同步表结构，添加新列"""
    # 安全检查表名
    if not is_safe_table_name(table_name):
        raise ValueError(f"非法表名: {table_name}")
    
    with db_cursor() as cursor:
        # 使用参数化查询检查表是否存在
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table_name,))
        if cursor.fetchone():
            # 使用安全表名
            safe_table = safe_table_name(table_name)
            
            cursor.execute(f"PRAGMA table_info({safe_table})")
            existing_cols = {row[1] for row in cursor.fetchall()}
            new_cols = set(df.columns) - existing_cols
            
            for col in new_cols:
                # 清理列名，防止SQL注入
                safe_col = str(col).replace('"', '').replace("'", "").replace(';', '').strip()
                if safe_col:  # 确保列名不为空
                    try:
                        cursor.execute(f'ALTER TABLE {safe_table} ADD COLUMN "{safe_col}" TEXT')
                    except Exception:
                        # 忽略列已存在的错误
                        pass