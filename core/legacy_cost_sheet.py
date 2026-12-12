"""
历史成本表（v3.0 Excel）迁移导入。

设计原则：
- 只新增数据，绝不更新/删除任何已有记录；以 (source, external_id) 为幂等键，重复导入自动跳过。
- 历史项目的利润、关键人分成、销售奖金等金额直接取自 Excel，不走系统公式重算：
  精确值存入 legacy_project_snapshot 快照表，汇总接口对 is_legacy 项目用快照覆盖公式结果。
- project_context 中同步写入"可被公式近似还原"的字段，使仪表板/报表等仍走公式的页面口径基本一致。
"""
import io
import json
import math
import re
from datetime import datetime

import pandas as pd

EXPENSE_CATEGORIES = {'salary', 'admin', 'finance_fee', 'tax_planning'}

# 关键人 1~4 在表头中的组名别名
KEYMAN_ALIASES = [
    ('客户一', '客户1'),
    ('客户二', '客户2'),
    ('客户三', '客户3'),
    ('客户四', '客户4'),
]

MAX_INVALID_SAMPLES = 30


# ── 基础清洗 ────────────────────────────────────────────────────────────────

def _is_blank(v):
    if v is None:
        return True
    if isinstance(v, float) and math.isnan(v):
        return True
    if isinstance(v, str) and v.strip().lower() in ('', 'nan', 'none', 'nat'):
        return True
    try:
        return bool(pd.isna(v))
    except (TypeError, ValueError):
        return False


def _txt(v):
    return '' if _is_blank(v) else str(v).strip()


def _num(v):
    if _is_blank(v):
        return 0.0
    if isinstance(v, bool):
        return 0.0
    if isinstance(v, (int, float)):
        f = float(v)
    else:
        s = str(v).replace(',', '').replace('¥', '').replace('￥', '').strip()
        if s in ('', '-', '—'):
            return 0.0
        try:
            f = float(s)
        except ValueError:
            return 0.0
    return 0.0 if (math.isnan(f) or math.isinf(f)) else f


def _norm_id(v):
    if _is_blank(v):
        return ''
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _to_int(v):
    if _is_blank(v):
        return None
    try:
        return int(float(str(v).strip()))
    except (TypeError, ValueError):
        return None


def _header_text(v):
    s = '' if v is None else str(v)
    s = re.sub(r'\s+', '', s)
    if s.startswith('Unnamed') or s.lower() in ('nan', 'none'):
        return ''
    return s


# ── 表头定位（两级表头） ────────────────────────────────────────────────────

def _flatten_columns(columns):
    """把两级表头展开成 [(位置, 组名, 列名)]。
    合并单元格在 pandas 里只有首列带名字，后续子列的一级表头为空，这里向后继承组名。"""
    items = []
    last_group = ''
    for idx, col in enumerate(columns):
        if isinstance(col, tuple):
            a = _header_text(col[0])
            b = _header_text(col[1]) if len(col) > 1 else ''
        else:
            a, b = _header_text(col), ''
        if a and b:
            group, name = a, b
            last_group = a
        elif a:
            group = name = a
            last_group = ''
        elif b:
            group, name = last_group, b
        else:
            group = name = ''
        items.append((idx, group, name))
    return items


class _Columns:
    def __init__(self, items):
        self.items = items

    def find(self, names, groups=None, exclude=(), partial=True):
        pool = self.items
        if groups:
            pool = [it for it in pool
                    if any(g in it[1] or g in it[2] for g in groups)]
        for n in names:
            nl = n.lower()
            exact = [it for it in pool if it[2].lower() == nl]
            if exact:
                top = [it for it in exact if it[1] == it[2]]
                return (top or exact)[0][0]
        if partial:
            for n in names:
                nl = n.lower()
                hits = [it for it in pool
                        if nl in it[2].lower() and not any(x in it[2] for x in exclude)]
                if hits:
                    return hits[0][0]
        return None

    def labels(self, limit=60):
        out = []
        for _, g, n in self.items:
            if not n:
                continue
            out.append(n if g == n or not g else f'{g}/{n}')
        return out[:limit]


def _locate_columns(cols):
    c = {
        'data_id': cols.find(['data_id', 'dataid'], partial=False),
        'customer': cols.find(['客户名称']),
        'product': cols.find(['产品名称']),
        'category': cols.find(['项目分类']),
        'year': cols.find(['年份', '年度'], partial=False),
        'month': cols.find(['月份'], partial=False),
        'cost': cols.find(['成本合计'], exclude=('率',)),
        'sales': cols.find(['销售收入合计', '销售合计'], exclude=('率',)),
        'gross': cols.find(['未去税毛利润', '毛利润'], exclude=('率',)),
        'rep_name': cols.find(['销售人员'], exclude=('奖金', '提成', '率')),
        'rep_bonus': cols.find(['销售人员奖金', '销售奖金'], exclude=('率',)),
        'keymen': [],
    }
    for aliases in KEYMAN_ALIASES:
        g = list(aliases)
        c['keymen'].append({
            'name': cols.find([aliases[0] + '名称', '名称'], groups=g),
            'amount': cols.find(['未税合计', '未去税合计', '未税金额'], groups=g, exclude=('率',)),
            'after_tax': cols.find(['去税合计'], groups=g, exclude=('未', '率')),
            'vat': cols.find(['增值税合计', '增值税'], groups=g, exclude=('率',)),
            'income_tax': cols.find(['所得税合计', '所得税', '个税'], groups=g, exclude=('率',)),
        })
    return c


# ── 解析 ────────────────────────────────────────────────────────────────────

class LegacySheetError(ValueError):
    pass


def parse_legacy_workbook(file_bytes):
    """解析第一个 Sheet，返回 {'records': [...], 'stats': {...}, 'warnings': [...]}。"""
    try:
        df = pd.read_excel(io.BytesIO(file_bytes), sheet_name=0, header=[0, 1], dtype=object)
    except Exception as exc:  # noqa: BLE001 — 任何解析异常都转成可读提示
        raise LegacySheetError(f'无法解析 Excel 文件：{exc}')

    cols = _Columns(_flatten_columns(list(df.columns)))
    c = _locate_columns(cols)

    required = {'data_id': 'data_id', 'customer': '客户名称', 'year': '年份',
                'month': '月份', 'cost': '成本合计', 'sales': '销售收入合计'}
    missing = [label for key, label in required.items() if c[key] is None]
    if missing:
        raise LegacySheetError(
            '未在表头中找到必需列：' + '、'.join(missing)
            + '。已识别的表头：' + ' | '.join(cols.labels()))

    warnings = []
    if c['gross'] is None:
        warnings.append('未找到「未去税毛利润」列，毛利润按 销售收入合计 - 成本合计 计算')
    for i, km in enumerate(c['keymen'], 1):
        if km['amount'] is None and km['after_tax'] is None and km['name'] is None:
            if i <= 3:
                warnings.append(f'未找到「客户{"一二三"[i - 1]}」相关列，该关键人金额按 0 处理')

    values = df.values.tolist()

    def cell(row, idx):
        return row[idx] if idx is not None else None

    records = []
    seen = set()
    invalid = []
    stats = {
        'total_read': 0, 'duplicate_in_file': 0, 'invalid': 0,
        'children_merged': 0, 'orphan_rows': 0, 'keyman4_nonzero': 0,
    }
    current = None  # 当前主行对应的记录；None 表示其子行应被忽略

    for i, row in enumerate(values):
        excel_row = i + 3  # 前两行为表头
        if all(_is_blank(v) for v in row):
            continue
        ext = _norm_id(cell(row, c['data_id']))

        if not ext:
            if current is not None:
                product = _txt(cell(row, c['product']))
                if product and product not in current['sub_products']:
                    current['sub_products'].append(product)
                stats['children_merged'] += 1
            else:
                stats['orphan_rows'] += 1
            continue

        stats['total_read'] += 1
        if ext in seen:
            stats['duplicate_in_file'] += 1
            current = None
            continue
        seen.add(ext)

        year = _to_int(cell(row, c['year']))
        month = _to_int(cell(row, c['month']))
        reason = None
        if year is None or not (1990 <= year <= 2100):
            reason = '年份缺失或无效'
        elif month is None or not (1 <= month <= 12):
            reason = '月份缺失或无效'
        if reason:
            stats['invalid'] += 1
            if len(invalid) < MAX_INVALID_SAMPLES:
                invalid.append({'row': excel_row, 'external_id': ext, 'reason': reason})
            current = None
            continue

        customer = _txt(cell(row, c['customer'])) or '未命名客户'
        product = _txt(cell(row, c['product']))
        cost = _num(cell(row, c['cost']))
        sales = _num(cell(row, c['sales']))
        gross = _num(cell(row, c['gross'])) if c['gross'] is not None else round(sales - cost, 2)

        keymen = []
        for km in c['keymen']:
            keymen.append({
                'name': _txt(cell(row, km['name'])),
                'amount': _num(cell(row, km['amount'])),
                'after_tax': _num(cell(row, km['after_tax'])),
                'vat': _num(cell(row, km['vat'])),
                'income_tax': _num(cell(row, km['income_tax'])),
            })
        k4 = keymen[3]
        if k4['name'] or k4['amount'] or k4['after_tax']:
            stats['keyman4_nonzero'] += 1

        rec = {
            'external_id': ext,
            'year': year,
            'month': month,
            'project_name': f'[{customer}] {product} 【{month}】 【{year}】',
            'raw_category': _txt(cell(row, c['category'])),
            'purchase_contract_amount': cost,
            'sales_contract_amount': sales,
            'gross_profit': gross,
            'keymen': keymen,
            'sales_rep_name': _txt(cell(row, c['rep_name'])),
            'sales_bonus': _num(cell(row, c['rep_bonus'])),
            'is_legacy': 1,
            'sub_products': [],
        }
        records.append(rec)
        current = rec

    if stats['keyman4_nonzero']:
        warnings.append(
            f'{stats["keyman4_nonzero"]} 个项目含「客户四」数据：系统只有 3 个关键人位，'
            '该数据仅保存在项目备注中，不参与汇总页纯利润列')
    if stats['orphan_rows']:
        warnings.append(f'{stats["orphan_rows"]} 行子产品行找不到所属主行，已忽略')

    return {'records': records, 'stats': stats, 'invalid_rows': invalid, 'warnings': warnings}


# ── 入库 ────────────────────────────────────────────────────────────────────

def ensure_legacy_schema(cursor):
    """幂等：为 project_master 补 external_id / is_legacy，并建快照表与幂等唯一索引。
    只新增列/表/索引，不触碰任何既有数据。"""
    cursor.execute("PRAGMA table_info(project_master)")
    cols = {r[1] for r in cursor.fetchall()}
    if 'external_id' not in cols:
        cursor.execute('ALTER TABLE project_master ADD COLUMN external_id TEXT')
    if 'is_legacy' not in cols:
        cursor.execute('ALTER TABLE project_master ADD COLUMN is_legacy INTEGER DEFAULT 0')
    cursor.execute(
        'CREATE UNIQUE INDEX IF NOT EXISTS ux_pm_source_external '
        'ON project_master(source, external_id) WHERE external_id IS NOT NULL')
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS legacy_project_snapshot (
            project_id  INTEGER PRIMARY KEY,
            external_id TEXT,
            source      TEXT,
            payload     TEXT NOT NULL,
            created_at  TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)


def load_legacy_snapshots(cursor, only_pid=None):
    """只读：返回 {project_id: 汇总行覆盖字段}。快照表不存在时返回空字典。"""
    cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='legacy_project_snapshot'")
    if not cursor.fetchone():
        return {}
    if only_pid is not None:
        cursor.execute('SELECT project_id, payload FROM legacy_project_snapshot WHERE project_id = ?', (only_pid,))
    else:
        cursor.execute('SELECT project_id, payload FROM legacy_project_snapshot')
    result = {}
    for pid, payload in cursor.fetchall():
        try:
            result[pid] = json.loads(payload)
        except (TypeError, ValueError):
            continue
    return result


def _resolve_category(raw, label_to_key, valid_keys):
    if raw in valid_keys:
        return raw, True
    if raw in label_to_key:
        return label_to_key[raw], True
    return 'business', not raw


def _keyman_prefix(n):
    return 'key_person' if n == 1 else f'key_person{n}'


def _build_snapshot(rec):
    snap = {
        '采购合同金额': rec['purchase_contract_amount'],
        '销售合同金额': rec['sales_contract_amount'],
        '毛利润': rec['gross_profit'],
        '销售代表名称': rec['sales_rep_name'],
        '销售代表未去税金额': rec['sales_bonus'],
        '销售代表增值税': 0.0,
        '销售代表奖金': rec['sales_bonus'],
        '过单金额': 0.0,
    }
    for n in (1, 2, 3):
        k = rec['keymen'][n - 1]
        p = '关键人' if n == 1 else f'关键人{n}'
        snap[f'{p}名称'] = k['name']
        snap[f'{p}金额'] = k['amount']
        snap[f'{p}未税金额'] = k['amount']
        snap[f'{p}增值税'] = k['vat']
        snap[f'{p}所得税'] = k['income_tax']
        snap[f'{p}去税合计'] = k['after_tax']
    snap['_is_legacy'] = 1
    return snap


def _build_context_values(rec, category):
    cost = rec['purchase_contract_amount']
    sales = rec['sales_contract_amount']
    vals = {
        'reconciliation_year': str(rec['year']),
        'reconciliation_month': str(rec['month']),
        'purchase_contract': cost,
        'sales_contract': sales,
        'cost_total': cost,
        'sales_total': sales,
        'gross_profit': rec['gross_profit'],
        'sales_rep_name': rec['sales_rep_name'],
        'sales_rep_bonus': rec['sales_bonus'],
        'sales_rep_vat_rate': 0,
    }
    gross_formula = -cost if category in EXPENSE_CATEGORIES else sales - cost
    pretax_sum = 0.0
    for n in (1, 2, 3):
        k = rec['keymen'][n - 1]
        p = _keyman_prefix(n)
        pretax_sum += k['amount']
        vals[f'{p}_name'] = k['name']
        vals[f'{p}_ratio'] = 0
        vals[f'{p}_amount'] = k['amount']
        vals[f'{p}_passthrough_rate'] = 0
        vals[f'{p}_vat_rate'] = round(k['vat'] / k['amount'] * 100, 6) if k['amount'] else 0
        vals[f'{p}_income_tax_rate'] = round(k['income_tax'] / k['amount'] * 100, 6) if k['amount'] else 0
        vals[f'{p}_vat'] = k['vat']
        vals[f'{p}_income_tax'] = k['income_tax']
        vals[f'{p}_net'] = k['after_tax']
        vals[f'key_person{n}_calc_base'] = 'fixed'
    pool = gross_formula - pretax_sum
    vals['sales_rep_bonus_rate'] = round(rec['sales_bonus'] / pool * 100, 8) if (pool > 0 and rec['sales_bonus']) else 0

    notes = [f'历史导入 data_id={rec["external_id"]}']
    if rec['raw_category']:
        notes.append(f'原项目分类：{rec["raw_category"]}')
    if rec['sub_products']:
        notes.append('子产品：' + '、'.join(rec['sub_products']))
    k4 = rec['keymen'][3]
    if k4['name'] or k4['amount'] or k4['after_tax']:
        notes.append(f'客户四：{k4["name"]} 未税{k4["amount"]} 增值税{k4["vat"]} '
                     f'所得税{k4["income_tax"]} 去税{k4["after_tax"]}')
    vals['remark'] = '；'.join(notes)
    return vals


def import_records(cursor, records, source, owner_id, dry_run=False):
    """把解析结果写入库。返回 {'imported', 'skipped_existing', 'unmapped_categories'}。"""
    from routes.api import (_ensure_project_master_table, _ensure_project_context_table,
                            _ensure_category_definitions_table)
    _ensure_project_master_table(cursor)
    _ensure_project_context_table(cursor)
    _ensure_category_definitions_table(cursor)
    ensure_legacy_schema(cursor)

    cursor.execute('SELECT key, display_name FROM category_definitions')
    cat_rows = cursor.fetchall()
    valid_keys = {r[0] for r in cat_rows}
    label_to_key = {r[1]: r[0] for r in cat_rows}

    cursor.execute('SELECT external_id FROM project_master WHERE source = ? AND external_id IS NOT NULL', (source,))
    existing = {r[0] for r in cursor.fetchall()}

    cursor.execute('PRAGMA table_info(project_master)')
    pm_cols = {r[1] for r in cursor.fetchall()}
    cursor.execute('PRAGMA table_info(project_context)')
    ctx_cols = {r[1] for r in cursor.fetchall()}

    imported = 0
    skipped_existing = 0
    unmapped = set()
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    for rec in records:
        if rec['external_id'] in existing:
            skipped_existing += 1
            continue
        category, mapped = _resolve_category(rec['raw_category'], label_to_key, valid_keys)
        if not mapped:
            unmapped.add(rec['raw_category'])
        if dry_run:
            imported += 1
            continue

        pm_vals = {
            'project_name': rec['project_name'],
            'source': source,
            'category': category,
            'project_type': 'normal',
            'owner_id': owner_id,
            'is_verified': 1,
            'is_locked': 1,
            'locked_by': '历史导入',
            'locked_at': now,
            'external_id': rec['external_id'],
            'is_legacy': 1,
        }
        pm_vals = {k: v for k, v in pm_vals.items() if k in pm_cols}
        cursor.execute(
            f'INSERT OR IGNORE INTO project_master ({", ".join(pm_vals)}) '
            f'VALUES ({", ".join("?" for _ in pm_vals)})',
            list(pm_vals.values()))
        if cursor.rowcount == 0:
            skipped_existing += 1
            continue
        pid = cursor.lastrowid

        ctx_vals = {'project_id': pid, **_build_context_values(rec, category)}
        ctx_vals = {k: v for k, v in ctx_vals.items() if k in ctx_cols}
        cursor.execute(
            f'INSERT INTO project_context ({", ".join(ctx_vals)}) '
            f'VALUES ({", ".join("?" for _ in ctx_vals)})',
            list(ctx_vals.values()))
        ctx_id = cursor.lastrowid
        if 'slot_project_context' in pm_cols:
            cursor.execute('UPDATE project_master SET slot_project_context = ? WHERE id = ?',
                           (f'project_context:{ctx_id}', pid))

        cursor.execute(
            'INSERT OR REPLACE INTO legacy_project_snapshot (project_id, external_id, source, payload) '
            'VALUES (?, ?, ?, ?)',
            (pid, rec['external_id'], source, json.dumps(_build_snapshot(rec), ensure_ascii=False)))
        existing.add(rec['external_id'])
        imported += 1

    return {'imported': imported, 'skipped_existing': skipped_existing,
            'unmapped_categories': sorted(unmapped)}
