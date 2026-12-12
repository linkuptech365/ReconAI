"""
银行流水导入：剔除文件尾部的汇总/统计行（农行等网银导出单常见）。

规则 A（关键字）：前 3 列文本含汇总关键字的行直接丢弃。
  只看前 3 列而不是整行，避免"摘要/备注"里恰好出现"合计"等字样时误删真实交易。
规则 B（日期有效性）：「交易时间/交易日期」列不是有效日期（8 位数字或 2025-01-12 这类格式）的行丢弃。
  安全阀：若规则 B 会删掉超过一半的行，说明识别到的日期列很可能不对，此时跳过规则 B，只应用规则 A。
"""
import re

import pandas as pd

SUMMARY_KEYWORDS = ['总收入笔数', '总支出笔数', '总笔数', '合计', '总计', '小计', '借方笔数', '贷方笔数']
_KEYWORD_RE = re.compile('|'.join(re.escape(k) for k in SUMMARY_KEYWORDS))

# 2025-01-12 / 2025/01/12 / 2025.01.12 / 2025年1月12日 / 20250112 / 20250112103000
_VALID_DATE_RE = re.compile(
    r'(?<!\d)(?:19|20)\d{2}(?:[-/.年]\d{1,2}[-/.月]\d{1,2}|\d{4}(?:\d{2,6})?)(?!\d)'
)

_DATE_COLUMN_HINTS = ('交易时间', '交易日期', '记账日期', '日期', '时间')
_KEYWORD_SCAN_COLUMNS = 3
_MAX_DATE_DROP_RATIO = 0.5


def _find_date_column(columns):
    for hint in _DATE_COLUMN_HINTS:
        for col in columns:
            if hint in str(col):
                return col
    return None


def _cell_text(value):
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ''
    return str(value).strip()


def _is_valid_date_text(text):
    return bool(text) and bool(_VALID_DATE_RE.search(text))


def drop_bank_summary_rows(df):
    """返回 (清洗后的 df, 被剔除的汇总行数)。df 应已清理过列名。"""
    if df is None or df.empty:
        return df, 0

    head_cols = list(df.columns[:_KEYWORD_SCAN_COLUMNS])
    mask_summary = df[head_cols].apply(
        lambda col: col.map(lambda v: bool(_KEYWORD_RE.search(_cell_text(v))))
    ).any(axis=1)

    date_col = _find_date_column(df.columns)
    mask_bad_date = pd.Series(False, index=df.index)
    if date_col is not None:
        candidate = ~df[date_col].map(lambda v: _is_valid_date_text(_cell_text(v)))
        remaining = ~mask_summary
        if remaining.sum() > 0 and (candidate & remaining).sum() / remaining.sum() <= _MAX_DATE_DROP_RATIO:
            mask_bad_date = candidate

    drop_mask = mask_summary | mask_bad_date
    dropped = int(drop_mask.sum())
    if dropped == 0:
        return df, 0
    return df[~drop_mask].reset_index(drop=True), dropped
