"""
汇丰香港（HSBC HK）网银导出账单（CSV / Excel）的识别与清洗。

样本结构：
  第 0 行  商业综合港元储蓄 192-629376-838,,,,                       账户名称 + 账号
  表头行   日期,详情,支出(HKD 港元),存入(HKD 港元),账面结余(HKD 港元)
  数据行   2026年09月01日\t,"N90126308609     VSTECS (HK) LIMITED"\t,-1855.02, \t,35045.02
  首尾行   Opening Balance / Closing Balance（不是交易，必须剔除）

输出的 DataFrame 直接使用 bank_flow 现有的标准列名，这样后续的方向识别、币种识别、
指纹去重（core/bank_fingerprint.py）都不用改，其它银行的既有逻辑完全不受影响：
  账号、交易时间、对方户名、摘要、借方发生额(支取)、贷方发生额(收入)、账户余额、currency(表头有币种时)
"""
import csv
import io
import re
from datetime import datetime, timedelta

import pandas as pd

from core.error_handling import FileUploadError

CSV_ENCODINGS = ('utf-8-sig', 'gb18030')
HEADER_SCAN_ROWS = 15
BOUNDARY_KEYWORDS = ('opening balance', 'closing balance', '期初余额', '期末余额')

_CCY_RE = re.compile(r'[(（]\s*([A-Za-z]{3})\b')
_ACCOUNT_RE = re.compile(r'(\d{2,}(?:-\d+)+)')
_CN_DATE_RE = re.compile(r'^(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日?')
_ISO_DATE_RE = re.compile(r'^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})')
_EN_DATE_FORMATS = ('%d %b %Y', '%d %B %Y', '%d-%b-%Y')

# Excel 序列日期（1900 日期系统）：dtype=str 读入时可能是 "46344" 或 "46344.0"；
# 只接受约 1954~2118 年之间的 5 位序列值，避免把普通数字误当日期
EXCEL_EPOCH = datetime(1899, 12, 30)
SERIAL_MIN, SERIAL_MAX = 20000, 80000
_SERIAL_RE = re.compile(r'^(\d{5})(?:\.\d+)?$')


def _cell(value):
    """去首尾空白（含制表符），空值统一为空字符串。"""
    if value is None:
        return ''
    try:
        if pd.isna(value):
            return ''
    except (TypeError, ValueError):
        pass
    return str(value).strip()


def _norm_header(value):
    return _cell(value).replace('（', '(').replace('）', ')')


def read_csv_rows(filepath):
    """按 utf-8-sig 读取，失败自动降级 gb18030；返回逐行的单元格列表。"""
    with open(filepath, 'rb') as fh:
        raw = fh.read()
    text = None
    for encoding in CSV_ENCODINGS:
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise FileUploadError('无法识别 CSV 文件编码（已尝试 UTF-8 与 GB18030）')
    return [list(row) for row in csv.reader(io.StringIO(text, newline=''))]


MODE_LEGACY = 'legacy'      # 旧版单账户网银导出：日期 / 详情 / 支出 / 存入 / 结余
MODE_OVERVIEW = 'overview'  # 新版《交易总览》多币种导出：日期 / 银行 / 账户 / 交易明细 / 币种 / 金额
FORMAT_LEGACY = 'hsbc_hk'
FORMAT_OVERVIEW = 'hsbc_overview'


def detect_mode(header_cells):
    """
    判断一行表头属于哪种汇丰格式，都不是返回 None（其它银行不会命中）。
      模式 A：同时有「日期」「支出」「存入」，且有「详情」或「结余」
      模式 B：同时有「日期」「交易明细」「币种」「金额」，且有「银行」或「账户」
    模式 B 的几列要求整格匹配，避免内地银行表头里的「账户明细编号」之类被误判。
    """
    cells = [_norm_header(c) for c in header_cells]
    has_date = any('日期' in c for c in cells)
    if (has_date
            and any('支出' in c for c in cells)
            and any('存入' in c for c in cells)
            and any('详情' in c or '结余' in c for c in cells)):
        return MODE_LEGACY
    if (has_date
            and '交易明细' in cells
            and '币种' in cells
            and '金额' in cells
            and ('银行' in cells or '账户' in cells)):
        return MODE_OVERVIEW
    return None


def find_header_row(rows, max_scan=HEADER_SCAN_ROWS):
    """嗅探汇丰账单的真实表头行（新旧两种格式都认），不是汇丰格式返回 None。"""
    for idx, row in enumerate(rows[:max_scan]):
        if detect_mode(row) is not None:
            return idx
    return None


def _col_index(header, *keys):
    for i, name in enumerate(header):
        if any(k in name for k in keys):
            return i
    return None


def _parse_date(text):
    text = _cell(text)
    if not text:
        return None
    for regex in (_CN_DATE_RE, _ISO_DATE_RE):
        match = regex.match(text)
        if match:
            try:
                return datetime(*(int(g) for g in match.groups())).strftime('%Y-%m-%d')
            except ValueError:
                return None
    for fmt in _EN_DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).strftime('%Y-%m-%d')
        except ValueError:
            continue
    serial = _SERIAL_RE.match(text)
    if serial:
        days = int(serial.group(1))
        if SERIAL_MIN <= days <= SERIAL_MAX:
            return (EXCEL_EPOCH + timedelta(days=days)).strftime('%Y-%m-%d')
    return None


def _parse_amount(text, line_no, label):
    """空白 -> None；1,234.50 / -1855.02 / (12.00) -> float；其它文字报错而不是悄悄丢行。"""
    text = _cell(text).replace(',', '').replace('，', '').replace(' ', '')
    if not text:
        return None
    negative = text.startswith('(') and text.endswith(')')
    if negative:
        text = '-' + text[1:-1]
    try:
        return round(float(text), 2)
    except ValueError:
        raise FileUploadError(f'第 {line_no} 行「{label}」无法解析为金额：{text}')


def _row_value(row, idx):
    return row[idx] if idx is not None and idx < len(row) else ''


def _clean_detail(value):
    """交易明细清洗：任意连续空白（含制表符 / 换行）折叠为单个空格并去首尾；新旧格式共用，保证指纹一致。"""
    return re.sub(r'\s+', ' ', _cell(value)).strip()


def parse_hsbc_rows(rows, header_idx):
    """
    rows: 文件的原始逐行单元格；header_idx: find_header_row 的返回值。
    返回 (df, meta)。meta = {'format', 'account_no', 'account_title', 'currency', 'currencies', 'skipped'}。
    新旧两种格式按表头自动分发；两者输出的标准字段口径完全一致（见 _clean_detail / 日期 / 借贷拆分）。
    """
    if detect_mode(rows[header_idx]) == MODE_OVERVIEW:
        return _parse_overview(rows, header_idx)
    header = [_norm_header(c) for c in rows[header_idx]]
    date_i = _col_index(header, '日期')
    out_i = _col_index(header, '支出')
    in_i = _col_index(header, '存入')
    detail_i = _col_index(header, '详情', '摘要')
    balance_i = _col_index(header, '结余', '余额')
    if date_i is None or out_i is None or in_i is None:
        raise FileUploadError('汇丰账单表头缺少「日期 / 支出 / 存入」列')

    codes = set()
    for i in (out_i, in_i):
        match = _CCY_RE.search(header[i])
        if match:
            codes.add(match.group(1).upper())
    if len(codes) > 1:
        raise FileUploadError(f'汇丰账单表头同时出现多个币种：{"、".join(sorted(codes))}，请按币种分开导出')
    currency = next(iter(codes), None)

    account_no, account_title = '', ''
    for row in rows[:header_idx]:
        text = ' '.join(_cell(c) for c in row if _cell(c))
        if not text:
            continue
        found = _ACCOUNT_RE.findall(text)
        account_no = found[-1] if found else ''
        account_title = re.sub(r'\s+', ' ', text.replace(account_no, '')).strip() if account_no else text
        break

    records = []
    bad_dates = []
    skipped = 0
    for offset, row in enumerate(rows[header_idx + 1:], start=header_idx + 2):
        if not any(_cell(c) for c in row):
            continue
        date_text = _cell(_row_value(row, date_i))
        detail = _clean_detail(_row_value(row, detail_i))

        lowered = f'{date_text} {detail}'.lower()
        if any(k in lowered for k in BOUNDARY_KEYWORDS):
            skipped += 1
            continue

        out_val = _parse_amount(_row_value(row, out_i), offset, '支出')
        in_val = _parse_amount(_row_value(row, in_i), offset, '存入')
        if not out_val and not in_val:
            skipped += 1
            continue

        date_iso = _parse_date(date_text)
        if date_iso is None:
            bad_dates.append((offset, date_text))
            continue

        if in_val and in_val > 0 and not out_val:
            debit, credit = None, in_val
        elif out_val and not (in_val and in_val > 0):
            debit, credit = abs(out_val), None
        else:
            raise FileUploadError(f'第 {offset} 行「支出」与「存入」同时有值，无法判定收支方向')

        records.append({
            '账号': account_no,
            '交易时间': date_iso,
            '对方户名': detail,
            '摘要': detail,
            '借方发生额(支取)': debit,
            '贷方发生额(收入)': credit,
            '账户余额': _parse_amount(_row_value(row, balance_i), offset, '账面结余'),
        })

    if bad_dates:
        line_no, text = bad_dates[0]
        raise FileUploadError(
            f'有 {len(bad_dates)} 行交易日期无法识别（如第 {line_no} 行：{text or "空"}），'
            f'已终止导入，避免漏记流水'
        )

    columns = ['账号', '交易时间', '对方户名', '摘要', '借方发生额(支取)', '贷方发生额(收入)', '账户余额']
    df = pd.DataFrame(records, columns=columns)
    if currency:
        df['currency'] = currency
    return df, {
        'format': FORMAT_LEGACY,
        'account_no': account_no,
        'account_title': account_title,
        'currency': currency,
        'currencies': [currency] if currency else [],
        'skipped': skipped,
        'skipped_other_bank': 0,
    }


def _parse_overview(rows, header_idx):
    """
    新版《交易总览》：每行自带 币种，单列带符号金额，账户列形如「商业综合美元储蓄\\n192-629376-838」。
    没有余额列，所以同日同户同币种同金额同明细的合法多笔流水用组内序号 _row_seq 区分（首笔为 0，不进指纹）。
    """
    header = [_norm_header(c) for c in rows[header_idx]]
    date_i = _col_index(header, '日期')
    bank_i = _col_index(header, '银行')
    account_i = _col_index(header, '账户')
    detail_i = _col_index(header, '交易明细')
    ccy_i = _col_index(header, '币种')
    amount_i = _col_index(header, '金额')
    tag_idx = [i for i in (_col_index(header, '标签1'), _col_index(header, '标签2')) if i is not None]

    records = []
    bad_dates = []
    currencies = []
    skipped = 0
    other_bank = 0
    first_account, first_title = '', ''
    seen_in_group = {}

    for offset, row in enumerate(rows[header_idx + 1:], start=header_idx + 2):
        if not any(_cell(c) for c in row):
            continue
        bank = _cell(_row_value(row, bank_i))
        if bank and not any(k in bank.lower() for k in ('汇丰', 'hsbc')):
            other_bank += 1
            continue

        date_text = _cell(_row_value(row, date_i))
        detail = _clean_detail(_row_value(row, detail_i))
        lowered = f'{date_text} {detail}'.lower()
        if any(k in lowered for k in BOUNDARY_KEYWORDS):
            skipped += 1
            continue

        amount = _parse_amount(_row_value(row, amount_i), offset, '金额')
        if not amount:
            skipped += 1
            continue

        date_iso = _parse_date(date_text)
        if date_iso is None:
            bad_dates.append((offset, date_text))
            continue

        currency = _cell(_row_value(row, ccy_i))
        if not currency:
            raise FileUploadError(f'第 {offset} 行「币种」为空，无法判定币种，已终止导入')
        currencies.append(currency)

        account_text = _cell(_row_value(row, account_i))
        found = _ACCOUNT_RE.findall(account_text)
        account_no = found[-1] if found else ''
        if not first_account and account_no:
            first_account = account_no
            first_title = re.sub(r'\s+', ' ', account_text.replace(account_no, '')).strip()

        debit, credit = (abs(amount), None) if amount < 0 else (None, amount)

        group_key = (account_no, date_iso, currency.upper(), debit, credit, detail)
        seq = seen_in_group.get(group_key, 0)
        seen_in_group[group_key] = seq + 1

        tags = [_cell(_row_value(row, i)) for i in tag_idx]
        records.append({
            '账号': account_no,
            '交易时间': date_iso,
            '对方户名': detail,
            '摘要': detail,
            '借方发生额(支取)': debit,
            '贷方发生额(收入)': credit,
            '账户余额': None,
            'currency': currency,
            '_row_seq': seq,
            '备注': ' / '.join(t for t in tags if t),
        })

    if bad_dates:
        line_no, text = bad_dates[0]
        raise FileUploadError(
            f'有 {len(bad_dates)} 行交易日期无法识别（如第 {line_no} 行：{text or "空"}），'
            f'已终止导入，避免漏记流水'
        )

    columns = ['账号', '交易时间', '对方户名', '摘要', '借方发生额(支取)', '贷方发生额(收入)',
               '账户余额', 'currency', '_row_seq', '备注']
    df = pd.DataFrame(records, columns=columns)
    if not (df['备注'] != '').any():
        df = df.drop(columns=['备注'])
    unique_ccy = sorted({c.upper() for c in currencies})
    return df, {
        'format': FORMAT_OVERVIEW,
        'account_no': first_account,
        'account_title': first_title,
        'currency': unique_ccy[0] if len(unique_ccy) == 1 else None,
        'currencies': currencies,
        'skipped': skipped,
        'skipped_other_bank': other_bank,
    }
