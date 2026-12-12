"""
银行流水智能表头识别。

只让 AI 做一件事：看文件前 15 行，告诉我们「表头在第几行、各业务字段对应哪一列、收支方向怎么判定」。
AI 不接触、不生成任何金额数据；金额与方向仍由本地代码按映射计算。

流程（plan_bank_import）：
  1. 老规则能直接认出方向的文件（表头在第 1 行、有借/贷方金额列）一律走原逻辑，保证存量数据指纹不变；
  2. 否则按「表头结构指纹」查本地映射缓存，命中则零 Token 直接复用；
  3. 未命中则调用 OpenAI 兼容接口，拿到 JSON 映射后用文件前几行数据做试算校验，通过才入缓存；
  4. AI 不可用或校验不通过，回退到内置规则的表头行探测；仍失败则按原方式读取并给出明确提示。
"""
import hashlib
import json
import re
import urllib.error
import urllib.request

import pandas as pd

from core.ai_settings import get_ai_settings, is_ai_available
from core.bank_columns import (
    CANONICAL_CREDIT, CANONICAL_DEBIT, _ordered, canonical_header, parse_amount, resolve_bank_amount,
)
from core.bank_row_filter import _DATE_COLUMN_HINTS, _is_valid_date_text
from core.db_connection import db_cursor

HEAD_ROWS_FOR_AI = 15
SAMPLE_ROWS_FOR_VALIDATION = 5
MIN_PASS_RATIO = 0.6

MODE_SEPARATE = 'separate_cols'
MODE_SIGNED = 'signed_amount'
MODE_FLAG = 'direction_flag'
VALID_MODES = (MODE_SEPARATE, MODE_SIGNED, MODE_FLAG)

_MONEY_NOISE_RE = re.compile(r'[¥￥$,，\s]')
_NUMERIC_RE = re.compile(r'^\(?[-+]?\d+(\.\d+)?\)?$')
_LONG_DIGITS_RE = re.compile(r'^\d{10,}$')
_NULL_TEXT = {'', 'nan', 'none', 'nat', 'null'}

_INCOME_WORDS = {'贷', 'c', 'cr', 'credit', '收入', '收', '进账', '存入', '转入', '来账'}
_EXPENSE_WORDS = {'借', 'd', 'dr', 'debit', '支出', '支', '付', '支取', '转出', '往账'}


class AiParseError(Exception):
    """AI 调用或结果不可用；消息可直接展示给用户。"""


# ── 单元格工具 ────────────────────────────────────────────────────────────────

def clean_header_text(value):
    """与 routes/upload.py 导入时的列名清洗保持一致。"""
    if value is None:
        return ''
    text = str(value).strip().replace('\n', '').replace('（', '(').replace('）', ')')
    return '' if text.lower() in _NULL_TEXT else text


def _cell(value):
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ''
    text = str(value).strip()
    return '' if text.lower() in _NULL_TEXT else text


def strict_amount(value):
    """严格解析金额：空返回 None；无法解析抛 ValueError（parse_amount 对垃圾文本会静默返回 0，不适合校验）。"""
    text = _cell(value)
    if not text:
        return None
    negative = False
    if text.startswith('(') and text.endswith(')'):
        negative, text = True, text[1:-1]
    text = _MONEY_NOISE_RE.sub('', text)
    if text.endswith('-'):
        negative, text = True, text[:-1]
    number = float(text)
    return -number if negative else number


def _looks_like_date(text):
    if not text or len(text) > 30:
        return False
    if text.isdigit() and len(text) not in (8, 14):
        return False
    return _is_valid_date_text(text)


def _cell_kind(text):
    if not text:
        return '-'
    if _looks_like_date(text):
        return 'D'
    if _NUMERIC_RE.match(_MONEY_NOISE_RE.sub('', text)):
        return 'N'
    return 'T'


def normalize_rows(rows, limit=None):
    """二维表 -> 字符串二维列表（空值统一为空串）。"""
    out = []
    for row in rows[: limit or len(rows)]:
        out.append([_cell(v) for v in row])
    return out


# ── 表头结构指纹 ──────────────────────────────────────────────────────────────

def _find_header_candidate(kind_rows):
    """表头行：≥3 个非空单元格且全是文字，紧随其后的非空行含日期。"""
    for i, kinds in enumerate(kind_rows):
        filled = [k for k in kinds if k != '-']
        if len(filled) < 3 or any(k != 'T' for k in filled):
            continue
        for nxt in kind_rows[i + 1:]:
            if any(k != '-' for k in nxt):
                if 'D' in nxt:
                    return i
                break
    return None


def header_fingerprint(rows):
    """
    只取与「银行导出模板」有关的结构：表头前的行数与每行非空数、表头文字、首条数据行的类型模式。
    不含任何账号、金额、户名等具体取值，所以同一家银行不同账户、不同月份的文件指纹一致。
    """
    head = normalize_rows(rows, HEAD_ROWS_FOR_AI)
    kind_rows = [[_cell_kind(c) for c in row] for row in head]
    cand = _find_header_candidate(kind_rows)
    if cand is None:
        parts = ['nocand'] + [f'{sum(k != "-" for k in ks)}:{"".join(ks)}' for ks in kind_rows]
    else:
        parts = ['hdr', str(cand)]
        parts += [str(sum(k != '-' for k in ks)) for ks in kind_rows[:cand]]
        parts += [f'{i}={canonical_header(clean_header_text(c))}' for i, c in enumerate(head[cand]) if c]
        for nxt in kind_rows[cand + 1:]:
            if any(k != '-' for k in nxt):
                parts.append(''.join(nxt))
                break
    return hashlib.md5('|'.join(parts).encode('utf-8')).hexdigest()


# ── 映射缓存 ──────────────────────────────────────────────────────────────────

_cache_ready = False


def _ensure_cache_table():
    global _cache_ready
    if _cache_ready:
        return
    with db_cursor() as cursor:
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS bank_header_mappings (
                fingerprint  TEXT PRIMARY KEY,
                mapping_json TEXT NOT NULL,
                header_preview TEXT,
                hit_count    INTEGER NOT NULL DEFAULT 0,
                created_at   TEXT DEFAULT CURRENT_TIMESTAMP,
                last_used_at TEXT
            )
        ''')
    _cache_ready = True


def _cache_get(fingerprint):
    try:
        _ensure_cache_table()
        with db_cursor() as cursor:
            cursor.execute('SELECT mapping_json FROM bank_header_mappings WHERE fingerprint = ?', (fingerprint,))
            row = cursor.fetchone()
        return json.loads(row[0]) if row else None
    except Exception as e:
        print(f'[v0] 读取表头映射缓存失败: {e}')
        return None


def _cache_touch(fingerprint):
    try:
        with db_cursor() as cursor:
            cursor.execute(
                'UPDATE bank_header_mappings SET hit_count = hit_count + 1, last_used_at = CURRENT_TIMESTAMP '
                'WHERE fingerprint = ?', (fingerprint,))
    except Exception:
        pass


def _cache_put(fingerprint, mapping, header_preview):
    try:
        _ensure_cache_table()
        with db_cursor() as cursor:
            cursor.execute(
                'INSERT INTO bank_header_mappings (fingerprint, mapping_json, header_preview, last_used_at) '
                'VALUES (?, ?, ?, CURRENT_TIMESTAMP) '
                'ON CONFLICT(fingerprint) DO UPDATE SET mapping_json = excluded.mapping_json, '
                'header_preview = excluded.header_preview, last_used_at = CURRENT_TIMESTAMP',
                (fingerprint, json.dumps(mapping, ensure_ascii=False), header_preview[:300]))
    except Exception as e:
        print(f'[v0] 写入表头映射缓存失败: {e}')


def _cache_delete(fingerprint):
    try:
        with db_cursor() as cursor:
            cursor.execute('DELETE FROM bank_header_mappings WHERE fingerprint = ?', (fingerprint,))
    except Exception:
        pass


# ── 列名匹配 ──────────────────────────────────────────────────────────────────

def _match_column(name, header):
    """把映射里的列名对到真实表头列名：精确 > 标准化后相等 > 唯一包含。找不到返回 None。"""
    name = clean_header_text(name)
    if not name:
        return None
    if name in header:
        return name
    target = canonical_header(name)
    same = [h for h in header if h and canonical_header(h) == target]
    if same:
        return same[0]
    contains = [h for h in header if h and (name in h or h in name)]
    return contains[0] if len(contains) == 1 else None


def _header_of(rows, header_row):
    return [clean_header_text(c) for c in rows[header_row]]


def _first_by_pattern(header, exact=(), contains=()):
    for key in exact:
        if key in header:
            return key
    for key in contains:
        for h in header:
            if h and key in h:
                return h
    return None


# ── 映射规范化与校验 ──────────────────────────────────────────────────────────

def _normalize_mapping(raw, rows):
    """把 AI 返回的原始 JSON 规范化成内部映射，列名统一解析为真实表头名。失败抛 AiParseError。"""
    if not isinstance(raw, dict):
        raise AiParseError('AI 返回内容不是有效的 JSON 对象')
    try:
        header_row = int(raw.get('header_row'))
    except (TypeError, ValueError):
        raise AiParseError('AI 未给出有效的表头行号')
    if not 0 <= header_row < len(rows) - 1:
        raise AiParseError(f'AI 给出的表头行号 {header_row} 超出文件范围')

    mode = str(raw.get('direction_mode') or '').strip()
    if mode not in VALID_MODES:
        raise AiParseError(f'AI 给出了无法识别的收支方向模式: {mode or "空"}')

    header = _header_of(rows, header_row)

    def col(key, required=False):
        value = raw.get(key)
        if value in (None, '', 'null'):
            if required:
                raise AiParseError(f'AI 未给出必需字段 {key}')
            return None
        matched = _match_column(value, header)
        if matched is None:
            raise AiParseError(f'AI 给出的列「{value}」不在表头第 {header_row + 1} 行中')
        return matched

    memo_raw = raw.get('memo_cols') or []
    if isinstance(memo_raw, str):
        memo_raw = [memo_raw]
    memo_cols = []
    for item in memo_raw:
        matched = _match_column(item, header)
        if matched and matched not in memo_cols:
            memo_cols.append(matched)

    mapping = {
        'header_row': header_row,
        'direction_mode': mode,
        'date_col': col('date_col', required=True),
        'counterparty_col': col('counterparty_col'),
        'income_col': None, 'expense_col': None, 'amount_col': None, 'flag_col': None,
        'flag_values': {'income': [], 'expense': []},
        'positive_is': 'income',
        'memo_cols': memo_cols,
        'txn_id_col': col('txn_id_col'),
        'currency_col': col('currency_col'),
    }

    if mode == MODE_SEPARATE:
        mapping['income_col'] = col('income_col')
        mapping['expense_col'] = col('expense_col')
        if not (mapping['income_col'] or mapping['expense_col']):
            raise AiParseError('AI 未给出收入/支出金额列')
    elif mode == MODE_SIGNED:
        mapping['amount_col'] = col('amount_col', required=True)
        mapping['positive_is'] = 'expense' if str(raw.get('positive_is')).strip() == 'expense' else 'income'
    else:
        mapping['amount_col'] = col('amount_col', required=True)
        mapping['flag_col'] = col('direction_flag_col', required=True)
        values = raw.get('direction_flag_values') or {}
        if isinstance(values, dict):
            for side, keys in (('income', ('income', '收入')), ('expense', ('expense', '支出'))):
                for key in keys:
                    items = values.get(key)
                    if items:
                        items = items if isinstance(items, list) else [items]
                        mapping['flag_values'][side] = [str(x).strip() for x in items if str(x).strip()]
                        break
    return mapping


def _flag_direction(text, flag_values):
    text = _cell(text)
    if not text:
        return None
    lowered = text.lower()
    for side in ('income', 'expense'):
        if any(lowered == v.lower() for v in flag_values.get(side, [])):
            return side
    if lowered in _INCOME_WORDS:
        return 'income'
    if lowered in _EXPENSE_WORDS:
        return 'expense'
    return None


def _row_direction(mapping, header_idx, row):
    """按映射计算一行的 (方向, 金额)；无法判定返回 (None, 0)，数据非法抛 ValueError。"""
    def get(name):
        idx = header_idx.get(name)
        return row[idx] if idx is not None and idx < len(row) else ''

    mode = mapping['direction_mode']
    if mode == MODE_SEPARATE:
        income = strict_amount(get(mapping['income_col'])) if mapping['income_col'] else None
        expense = strict_amount(get(mapping['expense_col'])) if mapping['expense_col'] else None
        if expense and expense > 0:
            return 'expense', expense
        if income and income > 0:
            return 'income', income
        return None, 0.0
    amount = strict_amount(get(mapping['amount_col']))
    if not amount:
        return None, 0.0
    if mode == MODE_SIGNED:
        positive_side = mapping['positive_is']
        negative_side = 'expense' if positive_side == 'income' else 'income'
        return (positive_side if amount > 0 else negative_side), abs(amount)
    side = _flag_direction(get(mapping['flag_col']), mapping['flag_values'])
    return (side, abs(amount)) if side else (None, 0.0)


def validate_mapping(mapping, rows):
    """用表头后的前几行数据试算；通过返回 (True, None)，否则 (False, 原因)。"""
    header = _header_of(rows, mapping['header_row'])
    if sum(1 for h in header if h) < 3:
        return False, '表头行有效列不足 3 列'
    header_idx = {}
    for i, h in enumerate(header):
        if h and h not in header_idx:
            header_idx[h] = i

    samples = []
    for row in rows[mapping['header_row'] + 1:]:
        if any(_cell(c) for c in row):
            samples.append(row)
        if len(samples) >= SAMPLE_ROWS_FOR_VALIDATION:
            break
    if not samples:
        return False, '表头之后没有数据行，无法校验'

    date_idx = header_idx.get(mapping['date_col'])
    passed = 0
    first_error = None
    for row in samples:
        date_text = _cell(row[date_idx]) if date_idx is not None and date_idx < len(row) else ''
        try:
            side, amount = _row_direction(mapping, header_idx, row)
        except ValueError:
            first_error = first_error or '金额列存在无法转换为数字的内容'
            continue
        if not _is_valid_date_text(date_text):
            first_error = first_error or f'日期列出现无法识别的值「{date_text or "空"}」'
            continue
        if side is None or amount <= 0:
            first_error = first_error or '无法判定收支方向或金额为空'
            continue
        passed += 1

    if passed / len(samples) < MIN_PASS_RATIO:
        return False, f'试算校验未通过（{passed}/{len(samples)} 行）：{first_error or "未知原因"}'
    return True, None


# ── 规则引擎（AI 不可用时的兜底；也用于判断老逻辑是否已够用） ────────────────────

def legacy_ready(rows):
    """老逻辑能否直接处理：第 1 行是表头，且前几条数据能算出收支方向。"""
    if len(rows) < 2:
        return False
    header = _header_of(rows, 0)
    if not (_ordered([h for h in header if h], 'debit') or _ordered([h for h in header if h], 'credit')):
        return False
    checked = 0
    for row in rows[1:]:
        if not any(_cell(c) for c in row):
            continue
        row_map = {h: row[i] for i, h in enumerate(header) if h and i < len(row)}
        if resolve_bank_amount(row_map)[0] is not None:
            return True
        checked += 1
        if checked >= SAMPLE_ROWS_FOR_VALIDATION:
            break
    return False


def rules_mapping(rows):
    """按关键字在前 15 行里找表头行，生成与 AI 同结构的映射；找不到返回 None。"""
    for i in range(min(HEAD_ROWS_FOR_AI, len(rows) - 1)):
        header = _header_of(rows, i)
        names = [h for h in header if h]
        if len(names) < 3:
            continue
        credit = _ordered(names, 'credit')
        debit = _ordered(names, 'debit')
        if not (credit or debit):
            continue
        date_col = None
        for hint in _DATE_COLUMN_HINTS:
            date_col = next((h for h in names if hint in h), None)
            if date_col:
                break
        if not date_col:
            continue
        mapping = {
            'header_row': i,
            'direction_mode': MODE_SEPARATE,
            'date_col': date_col,
            'counterparty_col': _first_by_pattern(
                names, exact=('对方户名',), contains=('对方户名', '对方名称', '对方单位', '户名', '收款人', '付款人', '交易对手')),
            'income_col': credit[0] if credit else None,
            'expense_col': debit[0] if debit else None,
            'amount_col': None, 'flag_col': None,
            'flag_values': {'income': [], 'expense': []},
            'positive_is': 'income',
            'memo_cols': [h for h in names if any(k in h for k in ('摘要', '备注', '用途', '附言', '交易说明'))][:3],
            'txn_id_col': _first_by_pattern(names, contains=('流水号',)),
            'currency_col': _first_by_pattern(names, exact=('币种',)),
        }
        ok, _ = validate_mapping(mapping, rows)
        if ok:
            return mapping
    return None


# ── AI 调用 ───────────────────────────────────────────────────────────────────

_SYSTEM_PROMPT = (
    '你是银行流水 Excel 表头分析器。用户会给出文件前若干行（二维数组，行号从 0 开始，'
    '账号等长数字已做脱敏）。你只需要判断表头结构，不要计算或改写任何金额。\n'
    '只输出一个 JSON 对象，不要任何解释文字，字段如下：\n'
    '{\n'
    '  "header_row": 表头所在行号(整数，从0开始),\n'
    '  "direction_mode": "separate_cols" | "signed_amount" | "direction_flag",\n'
    '  "date_col": 交易日期/时间列名,\n'
    '  "counterparty_col": 对方户名列名或null,\n'
    '  "income_col": 收入(贷方)金额列名，仅 separate_cols 使用，否则null,\n'
    '  "expense_col": 支出(借方)金额列名，仅 separate_cols 使用，否则null,\n'
    '  "amount_col": 单一金额列名，signed_amount 与 direction_flag 使用，否则null,\n'
    '  "positive_is": "income" | "expense"，signed_amount 时正数代表的方向,\n'
    '  "direction_flag_col": 方向标识列名，仅 direction_flag 使用，否则null,\n'
    '  "direction_flag_values": {"income": [标识值...], "expense": [标识值...]}，仅 direction_flag 使用,\n'
    '  "memo_cols": 摘要/备注/用途类列名数组,\n'
    '  "txn_id_col": 交易流水号列名或null,\n'
    '  "currency_col": 币种列名或null\n'
    '}\n'
    '规则：列名必须与表头单元格文字完全一致；收入与支出分两列用 separate_cols；'
    '单列带正负号用 signed_amount；金额恒为正、另有借/贷或收/支标识列用 direction_flag。'
)


def _mask_for_ai(text):
    text = text[:60]
    if _LONG_DIGITS_RE.match(text):
        return f'{text[:2]}{"*" * (len(text) - 4)}{text[-2:]}'
    return text


def _build_messages(rows):
    head = [[_mask_for_ai(c) for c in row] for row in normalize_rows(rows, HEAD_ROWS_FOR_AI)]
    payload = json.dumps(head, ensure_ascii=False)
    return [
        {'role': 'system', 'content': _SYSTEM_PROMPT},
        {'role': 'user', 'content': f'文件前 {len(head)} 行：\n{payload}'},
    ]


def _chat_url(base_url):
    base = base_url.rstrip('/')
    return base if base.endswith('/chat/completions') else f'{base}/chat/completions'


def call_chat_completion(settings, messages, json_mode=True):
    """调用 OpenAI 兼容的 chat/completions，返回文本内容。失败抛 AiParseError（不含密钥）。"""
    payload = {'model': settings['model'], 'messages': messages, 'temperature': 0}
    if json_mode:
        payload['response_format'] = {'type': 'json_object'}
    request = urllib.request.Request(
        _chat_url(settings['base_url']),
        data=json.dumps(payload).encode('utf-8'),
        headers={'Content-Type': 'application/json', 'Authorization': f'Bearer {settings["api_key"]}'},
        method='POST',
    )
    try:
        with urllib.request.urlopen(request, timeout=settings['timeout']) as resp:
            body = json.loads(resp.read().decode('utf-8'))
        return body['choices'][0]['message']['content']
    except urllib.error.HTTPError as e:
        if json_mode and e.code in (400, 422):
            return call_chat_completion(settings, messages, json_mode=False)
        detail = ''
        try:
            detail = e.read().decode('utf-8', 'ignore')[:120]
        except Exception:
            pass
        raise AiParseError(f'AI 接口返回 HTTP {e.code}{("：" + detail) if detail else ""}')
    except urllib.error.URLError as e:
        raise AiParseError(f'无法连接 AI 接口（{getattr(e, "reason", e)}）')
    except TimeoutError:
        raise AiParseError(f'AI 接口超过 {settings["timeout"]} 秒未响应')
    except (KeyError, IndexError, ValueError):
        raise AiParseError('AI 接口返回格式异常')


def _extract_json(text):
    text = (text or '').strip()
    fenced = re.search(r'```(?:json)?\s*(.*?)```', text, re.S)
    if fenced:
        text = fenced.group(1).strip()
    start, end = text.find('{'), text.rfind('}')
    if start < 0 or end <= start:
        raise AiParseError('AI 返回内容中没有 JSON')
    try:
        return json.loads(text[start:end + 1])
    except ValueError:
        raise AiParseError('AI 返回的 JSON 无法解析')


def ask_ai_for_mapping(rows, settings):
    raw = _extract_json(call_chat_completion(settings, _build_messages(rows)))
    return _normalize_mapping(raw, rows)


def test_ai_connection(settings):
    """设置页「测试连接」：发一条极短请求，返回 (成功?, 说明)。"""
    if not settings['api_key']:
        return False, '尚未填写 API Key'
    try:
        text = call_chat_completion(
            settings, [{'role': 'user', 'content': '只回复 OK'}], json_mode=False)
        return True, f'连接成功（模型返回：{text.strip()[:30]}）'
    except AiParseError as e:
        return False, str(e)


# ── 总入口 ────────────────────────────────────────────────────────────────────

def describe_mapping(mapping, origin):
    labels = {'cache': '缓存命中', 'ai': 'AI 识别', 'rules': '规则识别'}
    mode = mapping['direction_mode']
    if mode == MODE_SEPARATE:
        parts = []
        if mapping['income_col']:
            parts.append(f'收入=[{mapping["income_col"]}]')
        if mapping['expense_col']:
            parts.append(f'支出=[{mapping["expense_col"]}]')
    elif mode == MODE_SIGNED:
        negative = '支出' if mapping['positive_is'] == 'income' else '收入'
        positive = '收入' if mapping['positive_is'] == 'income' else '支出'
        parts = [f'金额=[{mapping["amount_col"]}]（正数为{positive}，负数为{negative}）']
    else:
        parts = [f'金额=[{mapping["amount_col"]}]', f'方向=[{mapping["flag_col"]}]']
    if mapping.get('counterparty_col'):
        parts.append(f'对方=[{mapping["counterparty_col"]}]')
    return f'{labels.get(origin, origin)}，表头在第 {mapping["header_row"] + 1} 行：{"，".join(parts)}'


def plan_bank_import(rows):
    """
    决定一份银行流水怎么读。rows 为文件前若干行（二维列表，建议至少 25 行）。
    返回 {strategy: 'legacy'|'mapped', mapping, origin, summary, notice}。
    strategy='legacy' 表示沿用原导入逻辑；'mapped' 表示按 mapping 的表头行与列映射处理。
    """
    rows = normalize_rows(rows)
    result = {'strategy': 'legacy', 'mapping': None, 'origin': None, 'summary': None, 'notice': None}
    if len(rows) < 2:
        return result

    if legacy_ready(rows):
        guess = rules_mapping(rows)
        if guess and guess['header_row'] == 0:
            result.update(origin='rules', mapping=None, summary=describe_mapping(guess, 'rules'))
        return result

    notice = None
    settings = get_ai_settings()
    if is_ai_available(settings):
        fingerprint = header_fingerprint(rows)
        cached = _cache_get(fingerprint)
        if cached:
            try:
                ok, reason = validate_mapping(cached, rows)
            except Exception:
                ok, reason = False, '缓存映射已失效'
            if ok:
                _cache_touch(fingerprint)
                return dict(result, strategy='mapped', mapping=cached, origin='cache',
                            summary=describe_mapping(cached, 'cache'))
            print(f'[v0] 缓存的表头映射试算失败，将重新识别: {reason}')
            _cache_delete(fingerprint)
        try:
            mapping = ask_ai_for_mapping(rows, settings)
            ok, reason = validate_mapping(mapping, rows)
            if not ok:
                raise AiParseError(f'AI 识别结果未通过校验：{reason}')
            preview = ' | '.join(h for h in _header_of(rows, mapping['header_row']) if h)
            _cache_put(fingerprint, mapping, preview)
            return dict(result, strategy='mapped', mapping=mapping, origin='ai',
                        summary=describe_mapping(mapping, 'ai'))
        except AiParseError as e:
            notice = f'AI 表头识别未成功（{e}），已回退到规则识别。'
        except Exception as e:
            notice = f'AI 表头识别出现异常（{e}），已回退到规则识别。'
    else:
        settings_note = '' if settings['enabled'] else '（AI 识别已关闭）'
        if settings['enabled'] and not settings['api_key']:
            settings_note = '（未配置 AI 密钥）'
        notice = f'当前使用规则识别{settings_note}。' if settings_note else None

    fallback = rules_mapping(rows)
    if fallback:
        return dict(result, strategy='mapped', mapping=fallback, origin='rules',
                    summary=describe_mapping(fallback, 'rules'), notice=notice)

    result['notice'] = (notice or '') + '未能识别该文件的表头结构，已按默认方式读取，收支方向可能无法判定，请核对文件或在系统设置中配置 AI 识别。'
    return result


# ── 应用映射 ──────────────────────────────────────────────────────────────────

def _numeric_series(series):
    def convert(v):
        try:
            number = strict_amount(v)
        except ValueError:
            return float('nan')
        return float('nan') if number is None else number
    return series.map(convert)


def apply_mapping(df, mapping):
    """
    把映射落实到 df（列名已按导入规则清洗过）：改名为系统标准列，
    单列金额拆成「借方发生额(支取)/贷方发生额(收入)」，让后续方向判定、指纹、卡片逻辑无需任何改动。
    原始列一律保留。
    """
    df = df.copy()
    existing = set(df.columns)

    def resolve(name):
        return _match_column(name, [str(c) for c in df.columns]) if name else None

    rename = {}

    def want(source_name, target):
        source = resolve(source_name)
        if source and source != target and target not in existing and target not in rename.values():
            rename[source] = target

    want(mapping.get('date_col'), '交易时间')
    want(mapping.get('counterparty_col'), '对方户名')
    want(mapping.get('txn_id_col'), '交易流水号')
    want(mapping.get('currency_col'), '币种')

    mode = mapping['direction_mode']
    if mode == MODE_SEPARATE:
        want(mapping.get('expense_col'), CANONICAL_DEBIT)
        want(mapping.get('income_col'), CANONICAL_CREDIT)

    if rename:
        df = df.rename(columns=rename)

    memo_sources = [resolve(c) for c in mapping.get('memo_cols') or []]
    memo_sources = [rename.get(c, c) for c in memo_sources if c]
    if memo_sources and ('摘要' not in df.columns or '摘要' in memo_sources):
        def join_memo(row):
            seen = []
            for c in memo_sources:
                text = _cell(row[c])
                if text and text not in seen:
                    seen.append(text)
            return ' / '.join(seen)
        df['摘要'] = df.apply(join_memo, axis=1)

    if mode in (MODE_SIGNED, MODE_FLAG):
        amount_col = resolve(mapping['amount_col'])
        amounts = _numeric_series(df[amount_col]) if amount_col else pd.Series(float('nan'), index=df.index)
        if mode == MODE_SIGNED:
            income_sign = 1 if mapping['positive_is'] == 'income' else -1
            is_income = amounts * income_sign > 0
            is_expense = amounts * income_sign < 0
        else:
            flag_col = resolve(mapping['flag_col'])
            sides = df[flag_col].map(lambda v: _flag_direction(v, mapping['flag_values']))
            is_income = (sides == 'income') & (amounts > 0)
            is_expense = (sides == 'expense') & (amounts > 0)
        df[CANONICAL_DEBIT] = amounts.abs().where(is_expense)
        df[CANONICAL_CREDIT] = amounts.abs().where(is_income)
    else:
        for col in (CANONICAL_DEBIT, CANONICAL_CREDIT):
            if col in df.columns:
                df[col] = _numeric_series(df[col])
    return df
