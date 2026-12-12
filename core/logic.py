import pandas as pd

from core.bank_columns import resolve_bank_amount

def dehydrate(target_df):
    """深度脱水查重逻辑"""
    return target_df.astype(str).apply(lambda x: x.str.strip()).replace(['nan', 'None', 'NaT'], '')

def identify_bank_direction(row):
    """识别银行流水收支方向（兼容带 "/元"、全半角括号等各种借/贷方发生额表头）"""
    direction, _ = resolve_bank_amount(row.to_dict())
    return direction or '未定义'

def normalize_amount(row):
    """标准化金额字段：支出侧优先，其次收入侧，都没有则为 0"""
    _, amount = resolve_bank_amount(row.to_dict())
    return amount
