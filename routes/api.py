from flask import Blueprint, jsonify, request, session
import json
import math
import pandas as pd
from core.logic import dehydrate
from core.sql_utils import is_safe_table_name, safe_table_name
from core.db_connection import db_connection
from core.card_pool import build_all_cards, build_pending_cards
from core.error_handling import api_error_handler, ValidationError, DatabaseError, NotFoundError, ForbiddenError
from core.auth import get_current_user_id, get_current_role, get_current_username, require_roles
from core.app_config import source_clause, normalize_source, get_all_entity_codes, list_entities
from core import project_links as plk

api_bp = Blueprint('api', __name__)


@api_bp.before_request
def _api_require_login():
    """全局登录校验：此前全部 /api/* 接口都没有任何登录检查，
    仅页面路由被 @login_required 保护，导致拿到 URL 即可绕过登录直接调用。
    这里只做"是否登录"的校验，不含任何角色判断，不影响现有业务逻辑。"""
    if 'user' not in session:
        return jsonify({'success': False, 'error': {'message': '请先登录', 'status': 401}}), 401


def _check_project_editable(cursor, project_id):
    """校验当前登录用户是否可以对该项目执行写操作。
    锁定语义：仅对 sales 角色生效——项目锁定后 sales 不能再拖拽卡槽、
    编辑项目属性表单、管理卡槽配置或删除项目；admin/finance 作为锁定的
    设置者，始终可以继续编辑（用于纠错/处理）。
    项目不存在时交由调用方后续逻辑处理 NotFoundError，这里只在存在且
    锁定时才拦截，避免重复判断"项目是否存在"。
    """
    role = get_current_role()
    if role != 'sales':
        return
    cursor.execute('SELECT is_locked FROM project_master WHERE id = ?', (project_id,))
    row = cursor.fetchone()
    if row and row[0]:
        raise ForbiddenError('该项目已被锁定，无法编辑，请联系财务/管理员解锁')


def _merge_project_master_fields(cursor, data):
    """把 project_master 里的项目基础属性（名称/分类/所属主体/锁定/核实状态）
    合并进 project_context 的返回体，供项目属性配置大弹窗一次性读全所有字段。
    输出 key 统一加 project_ 前缀，避免和 project_context 自身列名冲突；
    data 原地修改，调用方无需接收返回值。project_id 缺失或对应项目已不存在
    时静默跳过，不影响 project_context 数据本身的正常返回。

    注意：SELECT 的列名不能直接拼前缀——project_master 里第一列本身就叫
    project_name，直接拼接会变成 project_project_name，导致前端读
    d.project_name 永远是 undefined（曾经在这里踩过一次坑）。所以显式维护一份
    "数据库列名 -> 输出 key" 的映射表，而不是用列名自动生成。
    """
    project_id = data.get('project_id')
    if project_id is None:
        return
    col_to_key = {
        'project_name': 'project_name',
        'category':     'project_category',
        'source':       'project_source',
        'is_locked':    'project_is_locked',
        'locked_by':    'project_locked_by',
        'locked_at':    'project_locked_at',
        'is_verified':  'project_is_verified',
    }
    cursor.execute(
        f'''SELECT {", ".join(col_to_key.keys())}
           FROM project_master WHERE id = ?''',
        (project_id,)
    )
    row = cursor.fetchone()
    if not row:
        return
    for db_col, val in zip(col_to_key.keys(), row):
        data[col_to_key[db_col]] = val
    # 跨主体协作关联：弹窗据此展示联动区块、合并毛利与 Δ_I 对账提示
    try:
        data['cross_link'] = plk.get_link_detail(cursor, project_id)
    except Exception:
        data['cross_link'] = None


def sanitize_float(val):
    """将 NaN / Inf / None / 非数字值强制转为 0.0，确保 JSON 序列化安全。"""
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return 0.0
        return f
    except Exception:
        return 0.0


def ctx_float(ctx: dict, key: str, default: float = 0.0) -> float:
    """从 ctx dict 安全读取数值，统一处理 NaN/Inf/None/空字符串。
    替代 ctx.get(key, 0) or 0 模式——后者无法拦截 nan（nan 是 truthy 值）。
    """
    val = ctx.get(key, default)
    if val is None:
        return default
    try:
        f = float(val)
        return default if (math.isnan(f) or math.isinf(f)) else f
    except Exception:
        return default


def sanitize_row(row: dict) -> dict:
    """对 row dict 中所有数值字段执行 NaN/Inf 清洗：
    - float 类型直接清洗
    - int/bool/str/None 原样保留（str 不做数值转换，避免意外改变格式）
    - 捕获 numpy float64 / decimal 等 float 子类（Pandas 导入残留）
    """
    result = {}
    for k, v in row.items():
        if v is None or isinstance(v, (bool, str)):
            result[k] = v
        elif isinstance(v, int):
            result[k] = v
        elif isinstance(v, float):
            result[k] = sanitize_float(v)
        else:
            # numpy.float64 / decimal.Decimal 等：尝试转换，失败则原样保留
            try:
                result[k] = sanitize_float(float(v))
            except Exception:
                result[k] = v
    return result

def _ccy_to_cny(cursor, table, rowid, amount):
    """按卡片所在行的 currency 列把金额折算成人民币；无 currency 列或为空按人民币处理。"""
    from core.app_config import convert_to_cny
    try:
        cursor.execute('SELECT currency FROM "{}" WHERE rowid=? LIMIT 1'.format(table), (rowid,))
        r = cursor.fetchone()
        return convert_to_cny(amount, r[0] if r else None)
    except Exception:
        return amount


def _sum_slot_core(cursor, slot_value, table, amount_col, _debug_project_name=''):
    """[FINAL_VERSION_ACTIVE] 卡槽金额聚合的唯一权威实现。
    sum_slot / sum_slot_rep 均委托至此，全文只此一份。
    SQL 严格使用 WHERE rowid=? LIMIT 1，禁止任何 OR id= 写法。
    """
    import json as _json_core
    import re  as _re_core

    if not slot_value:
        return 0.0

    table      = str(table).strip()
    amount_col = str(amount_col).strip()

    _is_debug = bool(_debug_project_name) and (
        '赛诺' in _debug_project_name or '正版化' in _debug_project_name
    )
    if _is_debug:
        print('[v0][FINAL_VERSION_ACTIVE] 项目={} table={} col={} slot={}'.format(
            _debug_project_name, table, amount_col, slot_value))

    def _parse(raw):
        if raw is None:
            return 0.0
        try:
            s = str(raw)
            for fw, hw in zip('０１２３４５６７８９．－，', '0123456789.-,'):
                s = s.replace(fw, hw)
            s = s.replace('¥', '').replace('￥', '').replace(',', '')
            s = _re_core.sub(r'[^\d.\-]', '', s)
            if not s or s.lower() in ('nan', 'inf', '-inf', '.'):
                return 0.0
            return float(s)
        except Exception:
            return 0.0

    # 预构建 fallback 列名列表（含 PRAGMA 动态补全）
    # 【重要】税额类查询（税额/合计税额）与金额类查询（价税合计/金额）语义完全不同，
    # 绝不能互相兜底——in_invoice/out_invoice 表本身同时存在"税额"（税款）和
    # "价税合计"/"金额"（本金或含税总额）三个独立字段，一旦混用会把整张发票的
    # 本金/含税总额误判为税额，导致增值税汇总（销项税额-进项税额）算出严重失真
    # 甚至方向错误的负数。因此按查询语义分两条互不重叠的 fallback 通道。
    _is_tax_query = amount_col in ('税额', '合计税额', '税金')
    base_cols = [amount_col]
    if amount_col == '价税合计':
        base_cols.extend(['金额', '含税金额', '价税合计(元)', '总计'])
    try:
        all_cols = [c[1] for c in cursor.execute(
            'PRAGMA table_info("{}")'.format(table)).fetchall()]
        if _is_tax_query:
            # 税额兜底：只匹配列名中含"税额"这一完整语义子串的列（如"合计税额"），
            # 或恰好等于"税金"。注意"价税合计"虽含单字"税"，但不含"税额"这个
            # 连续子串（价-税-合-计，中间无"额"），因此不会被误匹配；
            # "税率"是比率而非金额，同样不会被匹配到，从而绝不触及金额/合计等列
            fuzzy = [c for c in all_cols if c not in base_cols
                     and ('税额' in c or c == '税金')]
        else:
            fuzzy = [c for c in all_cols if c not in base_cols
                     and (('价' in c and '计' in c) or '合计' in c or '金额' in c)]
        base_cols = base_cols + fuzzy
        if _is_debug:
            print('[v0][FINAL_VERSION_ACTIVE] 真实列名={} fallback链={}'.format(all_cols, base_cols))
    except Exception:
        pass

    # 现金记录（cash_flow）与银行流水共用同一个槽位（slot_bank_pay/slot_bank_receive），
    # 槽值形如 "bank_flow:12,cash_flow:5"。此前本函数完全忽略每条 entry 自带的表名
    # （parts[0]），只用调用方传入的固定 table 参数查库——一旦槽位里混入
    # cash_flow 卡片，就会拿 cash_flow 的 rowid 去 bank_flow 表查询，查到错误的
    # 记录（甚至可能是 bank_flow 里同 rowid 的另一条毫不相关的流水），导致 view2
    # 财务报表 / 项目盈利汇总 / Dashboard 金额算错。这里按 amount_col 的语义
    # （"借方"=支出，"贷方"=收入）推断本次查询要统计的资金方向，用于 cash_flow
    # 分支的 direction 过滤；语义不明确时保守地不计入，绝不静默算错方向。
    if '借方' in amount_col:
        _cash_direction = '支出'
    elif '贷方' in amount_col:
        _cash_direction = '收入'
    else:
        _cash_direction = None

    total = 0.0
    for entry in slot_value.split(','):
        parts = entry.strip().split(':')
        if len(parts) < 2:
            continue
        own_table = parts[0].strip()
        card_id = parts[1].strip()

        # cash_flow 卡片：无视外层传入的 table，永远按自己的表结构
        # （amount + direction 两列）查询，方向须与本次查询语义一致才计入。
        if own_table == 'cash_flow':
            try:
                target_cash_id = int(card_id)
                cursor.execute(
                    'SELECT amount, direction FROM cash_flow WHERE rowid=? LIMIT 1',
                    (target_cash_id,)
                )
                res = cursor.fetchone()
                if res and _cash_direction is not None and res[1] == _cash_direction:
                    v = abs(_parse(res[0]))
                    if v != 0:
                        total += _ccy_to_cny(cursor, 'cash_flow', target_cash_id, v)
            except (ValueError, TypeError):
                pass
            continue

        # 拆分卡片（ID 含 _split_）：从 card_splits 取金额
        if '_split_' in str(card_id):
            try:
                seg = str(card_id).rsplit('_split_', 1)
                original_id = seg[0]
                split_index = int(seg[1])
                cursor.execute(
                    'SELECT splits_data FROM card_splits'
                    ' WHERE original_card_id=? ORDER BY created_at DESC LIMIT 1',
                    (original_id,)
                )
                sr = cursor.fetchone()
                if sr:
                    splits_list = _json_core.loads(sr[0])
                    matched = next(
                        (s for s in splits_list if int(s.get('index', 0)) == split_index), None)
                    if matched:
                        total += _ccy_to_cny(cursor, table, original_id, abs(float(matched.get('amount', 0))))
            except Exception:
                pass
            continue

        # 普通卡片：整型 rowid 匹配
        clean_id = card_id.split('_split_')[0] if '_split_' in card_id else card_id
        try:
            target_id = int(clean_id)
        except (ValueError, TypeError):
            # 非整型（UUID 等）且是合并卡片时，走 merged_cards 分支
            if table == 'merged_cards':
                try:
                    cursor.execute(
                        'SELECT total_amount FROM merged_cards WHERE id=? LIMIT 1', (card_id,))
                    res = cursor.fetchone()
                    if res and res[0] is not None and str(res[0]).strip() != '':
                        v = _parse(res[0])
                        if v != 0:
                            total += v
                except Exception:
                    pass
            continue

        if table == 'merged_cards':
            try:
                cursor.execute(
                    'SELECT total_amount FROM merged_cards WHERE id=? LIMIT 1', (card_id,))
                res = cursor.fetchone()
                if res and res[0] is not None and str(res[0]).strip() != '':
                    v = _parse(res[0])
                    if v != 0:
                        total += v
            except Exception:
                pass
            continue

        # 赛诺专项：整行 dump，暴露金额藏在某个列
        if _is_debug:
            try:
                cursor.execute(
                    'SELECT * FROM "{}" WHERE rowid=? LIMIT 1'.format(table), (target_id,))
                full = cursor.fetchone()
                cols = [d[0] for d in cursor.description] if cursor.description else []
                print('[v0][FINAL_VERSION_ACTIVE] 整行 rowid={}: {}'.format(
                    target_id, dict(zip(cols, full)) if full else None))
            except Exception as _e:
                print('[v0][FINAL_VERSION_ACTIVE] 整行查询失败: {}'.format(_e))

        found_val = 0.0
        for col in base_cols:
            try:
                sql = 'SELECT "{}" FROM "{}" WHERE rowid=? LIMIT 1'.format(col, table)
                cursor.execute(sql, (target_id,))
                res = cursor.fetchone()
                if _is_debug:
                    print('[v0][FINAL_VERSION_ACTIVE] col={} res={}'.format(col, res))
                if res and res[0] is not None and str(res[0]).strip() != '':
                    v = _parse(res[0])
                    if v != 0:
                        found_val = v
                        break
            except Exception:
                continue
        total += _ccy_to_cny(cursor, table, target_id, found_val)

    return round(total, 2)


def calc_project_slot_vat(conn, project_row):
    """按卡槽内的发票卡片实时计算项目增值税：销项税额 - 进项税额。

    汇总表（view2_summary）、项目属性弹窗接口（project_context 的 GET）和大盘
    fallback 共用这一份实现，保证三处口径一致。

    槽位口径与汇总表保持一致（互斥）：只要 slot_custom_1~4 任一有卡片，就视为已
    切换到自定义卡槽，只按 slot_config 里类型为 in_invoice/out_invoice 的自定义槽位
    累加，不再读固定列；否则读固定列 slot_in_invoice / slot_out_invoice。
    税额列取不到时回退到「合计税额」，与此前汇总表完全一致。

    conn 可以是连接也可以是游标；project_row 是 project_master 的一行（dict）。
    返回 dict：vat（销项-进项）、in_tax、out_tax、invoice_count 和 has_invoices
    （槽位内是否至少有一张实际存在的进/销项发票卡片）。
    """
    import json as _json_vat

    cursor = conn.cursor() if hasattr(conn, 'cursor') else conn
    p = project_row or {}

    def _tax(slot_value, table):
        v = _sum_slot_core(cursor, slot_value, table, '税额')
        if v == 0:
            v = _sum_slot_core(cursor, slot_value, table, '合计税额')
        return v

    def _count_cards(slot_value, table):
        n = 0
        for part in str(slot_value or '').split(','):
            parsed = _parse_slot_entry(part)
            if not parsed:
                continue
            _tbl, base_id, _full = parsed
            if _tbl in ('in_invoice', 'out_invoice'):
                try:
                    cursor.execute(
                        'SELECT 1 FROM "{}" WHERE rowid=? LIMIT 1'.format(_tbl),
                        (int(base_id),)
                    )
                    if not cursor.fetchone():
                        continue
                except Exception:
                    continue
            n += 1
        return n

    uses_custom = any(p.get('slot_custom_{}'.format(i)) for i in range(1, 5))
    if uses_custom:
        slot_config = {}
        raw_cfg = p.get('slot_config')
        if raw_cfg:
            try:
                slot_config = _json_vat.loads(raw_cfg)
            except Exception:
                slot_config = {}
        in_slots, out_slots = [], []
        for idx in range(1, 5):
            slot_value = p.get('slot_custom_{}'.format(idx))
            if not slot_value:
                continue
            slot_type = slot_config.get('slot{}'.format(idx), '')
            if slot_type == 'in_invoice':
                in_slots.append(slot_value)
            elif slot_type == 'out_invoice':
                out_slots.append(slot_value)
    else:
        in_slots  = [p.get('slot_in_invoice')]  if p.get('slot_in_invoice')  else []
        out_slots = [p.get('slot_out_invoice')] if p.get('slot_out_invoice') else []

    in_tax = round(sum(_tax(s, 'in_invoice') for s in in_slots), 2)
    out_tax = round(sum(_tax(s, 'out_invoice') for s in out_slots), 2)
    invoice_count = (sum(_count_cards(s, 'in_invoice') for s in in_slots)
                     + sum(_count_cards(s, 'out_invoice') for s in out_slots))

    return {
        'vat': round(out_tax - in_tax, 2),
        'in_tax': in_tax,
        'out_tax': out_tax,
        'invoice_count': invoice_count,
        'has_invoices': invoice_count > 0,
    }


def resolve_project_vat_total(cursor, project_id, stored_vat):
    """项目属性接口返回的增值税汇总：卡槽实时计算优先，历史导入非零值兜底。

    - 卡槽内有发票卡片，或实时计算结果非 0：以实时计算值为准（与汇总表一致）；
    - 卡槽内一张发票都没有，但 project_context.vat_total 存有非零历史值（历史成本表
      导入写入）：保留该存储值，不覆盖成 0；
    - 既无发票入槽、存储列也为 0：返回 0。
    任何异常都退回存储值，不影响弹窗/大盘的正常返回。
    """
    stored = sanitize_float(stored_vat)
    if project_id is None:
        return stored
    try:
        cursor.execute('SELECT * FROM project_master WHERE id = ?', (project_id,))
        row = cursor.fetchone()
        if not row:
            return stored
        pm_cols = [d[0] for d in cursor.description]
        result = calc_project_slot_vat(cursor, dict(zip(pm_cols, row)))
    except Exception:
        return stored
    if result['has_invoices'] or result['vat'] != 0:
        return result['vat']
    return stored


def parse_amount_str(raw):
    """[FINAL_VERSION_ACTIVE] 金额字符串安全解析的唯一权威实现。
    兼容 ¥/￥ 货币符号、千分位逗号、全角数字/符号、None/空串/NaN 文本。
    与 _sum_slot_core 内部的 _parse 逻辑保持一致——之所以需要单独抽出这个
    公共版本，是因为 bank_flow 等表的借/贷方发生额列在实际业务数据中经常
    以"¥283,788.00"这类格式化字符串存储，而不是纯数字。历史代码在多处
    直接对这类原始值调用 Python 内置 float()，格式化字符串会直接抛出
    ValueError，又被外层 try/except 静默吞掉，导致该笔流水被当作 0 处理——
    这正是"销售未回款"弹窗里已收银行流水显示为 ¥0.00 的根因。
    任何读取 bank_flow / in_invoice / out_invoice 等表原始金额列的代码都应
    通过本函数转换，禁止再直接调用 float(row[...])。
    """
    if raw is None:
        return 0.0
    try:
        s = str(raw)
        for fw, hw in zip('０１２３４５６７８９．－，', '0123456789.-,'):
            s = s.replace(fw, hw)
        s = s.replace('¥', '').replace('￥', '').replace(',', '').strip()
        if not s or s.lower() in ('nan', 'inf', '-inf', '.', '-', 'none'):
            return 0.0
        return float(s)
    except Exception:
        return 0.0


def merge_custom_pay_slots(fixed_bp, fixed_in, fixed_out, fixed_br, custom_slots, slot_config_raw):
    """[FINAL_VERSION_ACTIVE] 特殊项目自定义卡槽（slot_custom_1~4）与固定四槽
    （slot_bank_pay/slot_in_invoice/slot_out_invoice/slot_bank_receive）合并的
    唯一权威实现。

    根因：普通项目的卡片固定挂在 slot_bank_pay 等 4 个固定列上；但"特殊项目"
    （在项目属性弹窗里配置了 slot_config，比如把一个工资项目拆成"个税社保/
    公积金/社保/员工A薪资/员工B薪资"4 个采购付款卡槽）会把卡片挂在 slot_custom_1~4
    上，此时 4 个固定列反而是空的。此前仪表板的 /api/dashboard/summary 与
    /api/dashboard/detail 在读取"工资/办公/财务费用/税收筹划"等专项费用时，
    SQL 只 SELECT 了 slot_bank_pay 这一个固定列，完全没有读取 slot_custom_1~4，
    导致这类多卡槽特殊项目的实付/实收金额恒为 0——专项卡片显示 ¥0.00、明细
    弹窗显示"暂无数据 / 共 0 项"，即便项目画布里能看到几万元的实际支出记录。

    修复方式：按 slot_config（形如 {"slot1": "bank_pay", "slot2": "bank_pay", ...}）
    声明的类型，把同类型的自定义卡槽字符串拼接进对应固定列——两者是同一种
    "table:rowid[,table:rowid...]" 逗号分隔格式，可以直接拼接，下游全部按
    该格式解析金额的函数（_parse_bank_amount / _parse_settlement_amount /
    sum_slot 等）不需要任何改动。未配置 slot_config，或某个自定义槽的类型
    无法识别时，沿用旧的"穷举兜底"惯例，归入采购付款（bank_pay）方向，与
    /api/reports/summary 里 sum_slot 的兜底规则保持一致，不新造一种默认行为。

    返回 (merged_bank_pay, merged_in_invoice, merged_out_invoice, merged_bank_receive)，
    均为可直接传给现有金额解析函数的合并后卡槽字符串。
    """
    merged = {
        'bank_pay':     [fixed_bp],
        'in_invoice':   [fixed_in],
        'out_invoice':  [fixed_out],
        'bank_receive': [fixed_br],
    }
    if slot_config_raw:
        try:
            import json as _json_merge
            _cfg = _json_merge.loads(slot_config_raw)
        except Exception:
            _cfg = {}
        for _ci, _cval in enumerate(custom_slots, 1):
            if not _cval:
                continue
            _ctype = _cfg.get(f'slot{_ci}', '')
            if _ctype not in merged:
                _ctype = 'bank_pay'
            merged[_ctype].append(_cval)
    return (
        ','.join(v for v in merged['bank_pay'] if v),
        ','.join(v for v in merged['in_invoice'] if v),
        ','.join(v for v in merged['out_invoice'] if v),
        ','.join(v for v in merged['bank_receive'] if v),
    )


# 辅助函数：安全执行 SQL，防止表不存在时崩溃
def safe_read_sql(query, conn):
    try:
        return pd.read_sql(query, conn)
    except Exception:
        return pd.DataFrame()

def _build_link_map(cursor, table):
    """扫描 project_master 全部卡槽列（slot_bank_pay/slot_in_invoice/slot_out_invoice/
    slot_bank_receive/slot_custom_1~4 等），返回 {原始记录id(str): [{'id', 'project_name'}, ...]}。
    拆分卡片（12_split_2）归并到原始记录 12；同一项目只列一次，不同项目各列一次。"""
    result = {}
    cols = _list_slot_columns(cursor)
    if not cols:
        return result
    select_cols = ', '.join('"{}"'.format(c) for c in cols)
    cursor.execute('SELECT id, project_name, {} FROM project_master'.format(select_cols))
    for row in cursor.fetchall():
        pid, pname = row[0], row[1]
        for val in row[2:]:
            if not val:
                continue
            for part in str(val).split(','):
                parsed = _parse_slot_entry(part)
                if not parsed or parsed[0] != table:
                    continue
                lst = result.setdefault(parsed[1], [])
                if not any(x['id'] == pid for x in lst):
                    lst.append({'id': pid, 'project_name': pname})
    return result


def _get_table_data_page(table_name):
    # 分页读取：page/page_size 做 LIMIT/OFFSET，filters 为 JSON {列名: 关键词} 的模糊筛选
    try:
        page = max(int(request.args.get('page', 1)), 1)
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = min(max(int(request.args.get('page_size', 30)), 1), 500)
    except (TypeError, ValueError):
        page_size = 30
    try:
        filters = json.loads(request.args.get('filters') or '{}')
    except ValueError:
        filters = {}
    if not isinstance(filters, dict):
        filters = {}

    record_types = {'bank_flow': 'bank', 'in_invoice': 'invoice', 'out_invoice': 'invoice'}

    def quote(name):
        return '"' + str(name).replace('"', '""') + '"'

    def where_sql(parts):
        return (' WHERE ' + ' AND '.join(parts)) if parts else ''

    with db_connection() as conn:
        try:
            cur = conn.cursor()
            table_cols = [r[1] for r in cur.execute(f'PRAGMA table_info({quote(table_name)})').fetchall()]
            if not table_cols:
                raise ValueError('表不存在')
            data_cols = [c for c in table_cols if c != 'id']

            base_where, base_params = [], []
            if table_name in record_types:
                base_where.append(
                    'NOT EXISTS (SELECT 1 FROM no_reconciliation_list n '
                    'WHERE n.record_type = ? AND n.record_id = t.rowid AND n.source_table = ?)'
                )
                base_params += [record_types[table_name], table_name]

            link_map = _build_link_map(cur, table_name)
            linked_filter = (request.args.get('linked_status') or '').strip()
            if linked_filter in ('linked', 'unlinked'):
                linked_ids = sorted({int(i) for i in link_map if str(i).isdigit()})
                if linked_ids:
                    id_list = ','.join(str(i) for i in linked_ids)
                    base_where.append(
                        't.rowid {} ({})'.format('IN' if linked_filter == 'linked' else 'NOT IN', id_list)
                    )
                elif linked_filter == 'linked':
                    base_where.append('0')

            filter_where, filter_params = [], []
            for col, kw in filters.items():
                kw = str(kw).strip()
                if not kw:
                    continue
                if col == 'id':
                    expr = 'CAST(t.rowid AS TEXT)'
                elif col in table_cols:
                    expr = f'CAST(t.{quote(col)} AS TEXT)'
                else:
                    continue
                escaped = kw.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
                filter_where.append(f"{expr} LIKE ? ESCAPE '\\'")
                filter_params.append(f'%{escaped}%')

            from_sql = f'FROM {quote(table_name)} t'
            total_all = cur.execute(f'SELECT COUNT(*) {from_sql}' + where_sql(base_where), base_params).fetchone()[0]
            if filter_where:
                total = cur.execute(
                    f'SELECT COUNT(*) {from_sql}' + where_sql(base_where + filter_where),
                    base_params + filter_params
                ).fetchone()[0]
            else:
                total = total_all

            offset = (page - 1) * page_size
            select_cols = 't.rowid AS id' + ''.join(f', t.{quote(c)}' for c in data_cols)
            # 按业务时间倒序（最新在前）；去掉分隔符以统一不同银行/发票的日期写法，同时间再按 rowid 倒序保证翻页稳定
            date_cols = {'bank_flow': '交易时间', 'in_invoice': '开票日期', 'out_invoice': '开票日期'}
            order_sql = ' ORDER BY t.rowid DESC'
            date_col = date_cols.get(table_name)
            if date_col and date_col in table_cols:
                norm = "COALESCE(t." + quote(date_col) + ", '')"
                for ch in ('-', '/', ':', ' ', 'T'):
                    norm = "REPLACE(" + norm + ", '" + ch + "', '')"
                order_sql = ' ORDER BY ' + norm + ' DESC, t.rowid DESC'
            rows = cur.execute(
                f'SELECT {select_cols} {from_sql}' + where_sql(base_where + filter_where)
                + order_sql + ' LIMIT ? OFFSET ?',
                base_params + filter_params + [page_size, offset]
            ).fetchall()

            columns = ['id'] + data_cols
            items = [dict(zip(columns, tuple(r))) for r in rows]
            for it in items:
                projs = link_map.get(str(it['id']), [])
                it['linked_status'] = 'linked' if projs else 'unlinked'
                it['linked_projects'] = projs
            return jsonify({
                'success': True,
                'columns': columns,
                'items': items,
                'total': total,
                'total_all': total_all,
                'page': page,
                'page_size': page_size,
                'has_more': offset + len(items) < total,
            })
        except Exception as e:
            raise NotFoundError(f"表 '{table_name}' 不存在或无法访问: {str(e)}")


@api_bp.route('/api/get_data/<table_name>')
@api_error_handler
def get_table_data(table_name):
    """获取表数据，排除不对账记录"""
    # 安全检查表名
    if not is_safe_table_name(table_name):
        raise ValidationError(f"非法表名: {table_name}")

    if request.args.get('page') is not None:
        return _get_table_data_page(table_name)
    
    with db_connection() as conn:
        try:
            # 确定记录类型和源表
            record_type = ''
            if table_name == 'bank_flow':
                record_type = 'bank'
                source_table = 'bank_flow'
            elif table_name == 'in_invoice':
                record_type = 'invoice'
                source_table = 'in_invoice'
            elif table_name == 'out_invoice':
                record_type = 'invoice'
                source_table = 'out_invoice'
            else:
                # 对于其他表，不进行不对账过滤
                query = f'SELECT rowid as id, * FROM "{table_name}"'
                df = pd.read_sql(query, conn)
                return jsonify({'success': True, 'columns': list(df.columns), 'data': df.to_dict(orient='records')})
            
            # 构建查询，排除不对账记录
            query = f'''
                SELECT t.rowid as id, t.*
                FROM "{table_name}" t
                WHERE NOT EXISTS (
                    SELECT 1 FROM no_reconciliation_list n
                    WHERE n.record_type = ?
                    AND n.record_id = t.rowid
                    AND n.source_table = ?
                )
            '''
            df = pd.read_sql(query, conn, params=(record_type, source_table))
            return jsonify({'success': True, 'columns': list(df.columns), 'data': df.to_dict(orient='records')})
        except Exception as e:
            # 如果表不存在，返回空数据而不是报错
            raise NotFoundError(f"表 '{table_name}' 不存在或无法访问: {str(e)}")

@api_bp.route('/api/get_matches')
@api_error_handler
def get_matches():
    """获取所有已持久化绑定的关系 (确保数据刷新不消失)"""
    # 获取可选的模式参数
    mode = request.args.get('mode', '').lower()  # 'in', 'out', 或空字符串表示全部
    
    with db_connection() as conn:
        # 🟢 核心修改：使用 LEFT JOIN 确保即使 bank_flow 的 rowid 变动，关联记录也会显示在清单中
        # 🟢 增加 COALESCE 容错：即使原始记录被删除，清单也会显示“数据已位移”提示而非空白
        # 🟢 新增：从发票表获取产品名称和数量信息
        # 🟢 新增：支持按发票类型过滤
        base_query = '''
            SELECT
                m.bank_rowid,
                m.invoice_rowid,
                COALESCE(b.对方户名, b._company_name, '数据位移(请解绑重连)') as bank_company,
                COALESCE(b._amount, 0) as bank_amount,
                COALESCE(b.交易时间, '-') as bank_date,
                CASE
                    WHEN m.invoice_type = 'in'
                        THEN COALESCE(i.销方名称, '未知单位')
                    WHEN m.invoice_type = 'out'
                        THEN COALESCE(o.购买方名称, '未知单位')
                    ELSE '未知单位'
                END as inv_company,
                CASE
                    WHEN m.invoice_type = 'in'
                        THEN COALESCE(i.金额, 0)
                    WHEN m.invoice_type = 'out'
                        THEN COALESCE(o.金额, 0)
                    ELSE 0
                END as inv_amount,
                CASE
                    WHEN m.invoice_type = 'in'
                        THEN COALESCE(i.开票日期, '-')
                    WHEN m.invoice_type = 'out'
                        THEN COALESCE(o.开票日期, '-')
                    ELSE '-'
                END as inv_date,
                CASE
                    WHEN m.invoice_type = 'in'
                        THEN COALESCE(i.货物或应税劳务名称, '-')
                    WHEN m.invoice_type = 'out'
                        THEN COALESCE(o.货物或应税劳务名称, '-')
                    ELSE '-'
                END as product_name,
                CASE
                    WHEN m.invoice_type = 'in'
                        THEN COALESCE(i.数量, '-')
                    WHEN m.invoice_type = 'out'
                        THEN COALESCE(o.数量, '-')
                    ELSE '-'
                END as quantity,
                m.invoice_type as invoice_type
            FROM matched_links m
            LEFT JOIN bank_flow b ON m.bank_rowid = b.rowid
            LEFT JOIN in_invoice i ON m.invoice_rowid = i.rowid
                AND m.invoice_type = 'in'
            LEFT JOIN out_invoice o ON m.invoice_rowid = o.rowid
                AND m.invoice_type = 'out'
        '''
        
        # 根据模式添加过滤条件
        if mode == 'in':
            # 进项模式：只显示 invoice_type='in' 的记录
            query = base_query + " WHERE m.invoice_type = 'in'"
        elif mode == 'out':
            # 销项模式：只显示 invoice_type='out' 的记录
            query = base_query + " WHERE m.invoice_type = 'out'"
        else:
            query = base_query  # 不添加过滤，返回所有记录
        
        df = pd.read_sql(query, conn)
        return jsonify({'success': True, 'data': df.to_dict(orient='records'), 'mode': mode})

@api_bp.route('/api/save_match', methods=['POST'])
@api_error_handler
def save_match():
    """持久化保存对账关系（支持单张卡片和合并卡片）"""
    data = request.json
    
    # 支持两种格式：单张卡片 (bank_id, inv_id) 或合并卡片 (bank_ids[], inv_ids[])
    bank_ids = data.get('bank_ids', [data.get('bank_id')] if 'bank_id' in data else [])
    inv_ids = data.get('inv_ids', [data.get('inv_id')] if 'inv_id' in data else [])
    
    if not bank_ids or not inv_ids:
        raise ValidationError("缺少必要参数: bank_id(s) 和 inv_id(s)")
    
    from core.db_connection import db_cursor
    
    saved_count = 0
    with db_cursor() as cursor:
        # 为每对 bank_id 和 inv_id 创建关联
        for bank_id in bank_ids:
            for inv_id in inv_ids:
                bank_id = str(bank_id)
                inv_id = str(inv_id)
                
                # 使用前端传入的 invoice_type，如果没有则检测
                invoice_type = data.get('invoice_type')
                if not invoice_type:
                    # 检测发票类型（备用逻辑）
                    cursor.execute("SELECT COUNT(*) FROM in_invoice WHERE rowid = ?", (inv_id,))
                    in_count = cursor.fetchone()[0]
                    cursor.execute("SELECT COUNT(*) FROM out_invoice WHERE rowid = ?", (inv_id,))
                    out_count = cursor.fetchone()[0]
                    invoice_type = 'in' if in_count > 0 else ('out' if out_count > 0 else 'unknown')
                
                # 校验记录存在性
                cursor.execute("SELECT COUNT(*) FROM bank_flow WHERE rowid = ?", (bank_id,))
                if cursor.fetchone()[0] == 0:
                    raise ValidationError(f"银行流水记录不存在: {bank_id}")
                
                # 检查是否已存在关联（避免重复）
                cursor.execute("SELECT COUNT(*) FROM matched_links WHERE bank_rowid = ? AND invoice_rowid = ?", 
                             (bank_id, inv_id))
                if cursor.fetchone()[0] > 0:
                    continue  # 跳过已存在的关联
                
                # 插入关联关系
                cursor.execute("INSERT INTO matched_links (bank_rowid, invoice_rowid, match_type, invoice_type) VALUES (?, ?, ?, ?)",
                             (bank_id, inv_id, 'magnetic_merged', invoice_type))
                saved_count += 1
        
        return jsonify({
            'success': True, 
            'message': f'成功保存 {saved_count} 条匹配关系',
            'saved_count': saved_count
        })

@api_bp.route('/api/unbind_match', methods=['POST'])
@api_error_handler
def unbind_match():
    """手动解除永久绑定"""
    data = request.json
    if not data or 'bank_id' not in data or 'inv_id' not in data:
        raise ValidationError("缺少必要参数: bank_id 和 inv_id")
    
    from core.db_connection import db_cursor
    
    with db_cursor() as cursor:
        # 根据 bank_id 和 inv_id 进行精准解绑
        cursor.execute("DELETE FROM matched_links WHERE bank_rowid = ? AND invoice_rowid = ?",
                       (str(data['bank_id']), str(data['inv_id'])))
        if cursor.rowcount == 0:
            raise NotFoundError("未找到匹配的绑定关系")
        return jsonify({'success': True, 'message': '已成功解除绑定'})

# ---------------------------------------------------------------------------
# 卡槽引用保护：银行流水 / 进项发票 / 销项发票一旦被项目卡槽引用，就不允许物理删除，
# 否则项目画布会出现指向已不存在记录的"悬挂引用"（显示"数据错误"、完成度虚高）。
# ---------------------------------------------------------------------------
_SLOT_CARD_TABLES = ('bank_flow', 'in_invoice', 'out_invoice')

_SLOT_LABEL_MAP = {
    'slot_bank_pay': '银行付款',
    'slot_in_invoice': '进项发票',
    'slot_out_invoice': '销项发票',
    'slot_bank_receive': '银行收款',
    'slot_project_context': '项目背景',
}


def _slot_label(slot_name):
    if slot_name in _SLOT_LABEL_MAP:
        return _SLOT_LABEL_MAP[slot_name]
    if slot_name.startswith('slot_custom_'):
        return '自定义卡槽' + slot_name.rsplit('_', 1)[-1]
    return slot_name


def _norm_record_id(value):
    """把 12 / '12' / '12.0' 统一成 '12'，保证与卡槽字符串里的 id 可比较。"""
    s = str(value).strip()
    try:
        return str(int(float(s)))
    except (ValueError, TypeError):
        return s


def _list_slot_columns(cursor):
    """project_master 里所有存放卡片引用的槽位列（排除 slot_config 这类配置列）。"""
    cursor.execute('PRAGMA table_info(project_master)')
    return [r[1] for r in cursor.fetchall()
            if str(r[1]).startswith('slot_') and r[1] != 'slot_config']


def _parse_slot_entry(part):
    """'bank_flow:12_split_2' -> ('bank_flow', '12', '12_split_2')；格式不对返回 None。"""
    part = (part or '').strip()
    if ':' not in part:
        return None
    tbl, cid = part.split(':', 1)
    tbl, cid = tbl.strip(), cid.strip()
    if not tbl or not cid:
        return None
    return tbl, cid.split('_split_', 1)[0], cid


def _find_slot_references(cursor, table, ids):
    """一次扫描 project_master，返回 {原始记录id(str): [引用明细, ...]}。
    拆分卡片（id 形如 12_split_2）会归并到原始记录 12 上，并标记 is_split=True。"""
    wanted = {_norm_record_id(i) for i in ids}
    result = {}
    cols = _list_slot_columns(cursor)
    if not cols or not wanted:
        return result
    select_cols = ', '.join('"{}"'.format(c) for c in cols)
    cursor.execute('SELECT id, project_name, {} FROM project_master'.format(select_cols))
    for row in cursor.fetchall():
        pid, pname = row[0], row[1]
        for col, val in zip(cols, row[2:]):
            if not val:
                continue
            for part in str(val).split(','):
                parsed = _parse_slot_entry(part)
                if not parsed:
                    continue
                tbl, base, full = parsed
                if tbl != table or base not in wanted:
                    continue
                result.setdefault(base, []).append({
                    'project_id': pid,
                    'project_name': pname,
                    'slot_name': col,
                    'slot_label': _slot_label(col),
                    'entry': part.strip(),
                    'is_split': '_split_' in full,
                })
    return result


def _describe_slot_refs(refs):
    """['项目【A】的【销项发票】卡槽', ...]，去重保序。"""
    seen = []
    for r in refs:
        text = '项目【{}】的【{}】卡槽'.format(r['project_name'], r['slot_label'])
        if text not in seen:
            seen.append(text)
    return seen


def _blocked_message(refs):
    where = '、'.join(_describe_slot_refs(refs))
    if any(r['is_split'] for r in refs):
        return '该记录的拆分卡片已入槽（{}），请先解绑拆分卡片后再删除'.format(where)
    return '该记录已入槽（{}），请先在项目中解绑后再删除'.format(where)


def _sqlite_table_exists(cursor, name):
    cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,))
    return cursor.fetchone() is not None


def _sqlite_table_columns(cursor, name):
    cursor.execute('PRAGMA table_info("{}")'.format(name))
    return [r[1] for r in cursor.fetchall()]


# ---------------------------------------------------------------------------
# 失效（悬挂）引用识别：卡槽字符串里指向已不存在记录的条目。
# 只判定能确认"不存在"的条目（银行流水/进项/销项/现金/拆分卡片）；
# 其他无法核实的表（如 project_context、合并卡）一律视为存在，宁漏勿误删。
# ---------------------------------------------------------------------------
_STANDARD_SLOT_COLS = ('slot_bank_pay', 'slot_in_invoice', 'slot_out_invoice', 'slot_bank_receive')
_CUSTOM_SLOT_COLS = ('slot_custom_1', 'slot_custom_2', 'slot_custom_3', 'slot_custom_4')


def _project_slot_cols(row):
    """该项目实际生效的槽位列：特殊项目看 slot_custom_1~4，普通项目看标准四槽。"""
    return _CUSTOM_SLOT_COLS if row.get('slot_config') else _STANDARD_SLOT_COLS


def _find_missing_entries(cursor, entries):
    """entries: 'tbl:id' 字符串集合；返回其中确认指向不存在记录的条目集合（strip 后）。"""
    parsed = {}
    for e in set(entries):
        p = _parse_slot_entry(e)
        if p:
            parsed[e.strip()] = p

    missing = set()
    plain = {}        # tbl -> [(entry, int_id)]
    splits = []       # [(entry, tbl, base, split_idx)]
    for entry, (tbl, base, full) in parsed.items():
        if '_split_' in full:
            try:
                idx = int(full.rsplit('_split_', 1)[1])
            except (ValueError, TypeError):
                continue
            splits.append((entry, tbl, base, idx))
        else:
            try:
                plain.setdefault(tbl, []).append((entry, int(base)))
            except (ValueError, TypeError):
                continue

    def _existing_ids(tbl, id_list, key):
        found = set()
        for i in range(0, len(id_list), 500):
            chunk = id_list[i:i + 500]
            marks = ','.join('?' * len(chunk))
            cursor.execute('SELECT {} FROM "{}" WHERE {} IN ({})'.format(key, tbl, key, marks), chunk)
            found.update(int(r[0]) for r in cursor.fetchall())
        return found

    checkable = {'bank_flow': 'rowid', 'in_invoice': 'rowid', 'out_invoice': 'rowid', 'cash_flow': 'id'}
    for tbl, items in plain.items():
        key = checkable.get(tbl)
        if not key or not _sqlite_table_exists(cursor, tbl):
            continue
        found = _existing_ids(tbl, sorted({i for _, i in items}), key)
        for entry, i in items:
            if i not in found:
                missing.add(entry)

    if splits and _sqlite_table_exists(cursor, 'card_splits'):
        bases = {}
        for entry, tbl, base, idx in splits:
            if tbl in ('bank_flow', 'in_invoice', 'out_invoice') and _sqlite_table_exists(cursor, tbl):
                try:
                    bases.setdefault(tbl, set()).add(int(base))
                except (ValueError, TypeError):
                    pass
        parent_found = {tbl: _existing_ids(tbl, sorted(ids), 'rowid') for tbl, ids in bases.items()}
        split_cache = {}
        for entry, tbl, base, idx in splits:
            if tbl not in parent_found:
                continue
            try:
                base_int = int(base)
            except (ValueError, TypeError):
                continue
            if base_int not in parent_found[tbl]:
                missing.add(entry)
                continue
            if base not in split_cache:
                cursor.execute(
                    'SELECT splits_data FROM card_splits WHERE original_card_id=? ORDER BY created_at DESC LIMIT 1',
                    (base,))
                sr = cursor.fetchone()
                indexes = None
                if sr and sr[0]:
                    try:
                        indexes = {int(s.get('index', 0)) for s in json.loads(sr[0])}
                    except Exception:
                        indexes = None
                split_cache[base] = indexes
            indexes = split_cache[base]
            if indexes is not None and idx not in indexes:
                missing.add(entry)
            elif indexes is None and split_cache.get(base) is None:
                # 找不到拆分记录：拆分已被还原，引用悬空
                cursor.execute('SELECT 1 FROM card_splits WHERE original_card_id=? LIMIT 1', (base,))
                if cursor.fetchone() is None:
                    missing.add(entry)
    return missing


def _split_slot_entries(value):
    return [p.strip() for p in str(value).split(',') if p and p.strip()] if value else []


def _count_effective_completion(row, missing):
    """按"至少有一条有效引用的槽位数 / 4"计算完成度；失效引用不计入。"""
    cols = _project_slot_cols(row)
    filled = 0
    for col in cols:
        entries = _split_slot_entries(row.get(col))
        if any(e not in missing for e in entries):
            filled += 1
    return int((filled / 4) * 100)


def _annotate_projects_with_orphans(cursor, rows):
    """给项目 dict 列表补 orphan_refs（失效条目列表），并用有效完成度覆盖 completion_rate。
    只改内存里的返回值，不写库。"""
    all_entries = set()
    for row in rows:
        for col in _project_slot_cols(row):
            all_entries.update(_split_slot_entries(row.get(col)))
    missing = _find_missing_entries(cursor, all_entries) if all_entries else set()
    for row in rows:
        refs = []
        for col in _project_slot_cols(row):
            refs.extend(e for e in _split_slot_entries(row.get(col)) if e in missing)
        row['orphan_refs'] = refs
        row['completion_rate'] = _count_effective_completion(row, missing)
    return missing


def _recalc_project_completion(cursor, project_id):
    """按有效引用重算并写回 completion_rate，返回新值。"""
    cursor.execute('SELECT * FROM project_master WHERE id = ?', (project_id,))
    r = cursor.fetchone()
    if not r:
        return 0
    row = dict(r)
    entries = set()
    for col in _project_slot_cols(row):
        entries.update(_split_slot_entries(row.get(col)))
    missing = _find_missing_entries(cursor, entries) if entries else set()
    completion = _count_effective_completion(row, missing)
    cursor.execute('UPDATE project_master SET completion_rate = ? WHERE id = ?', (completion, project_id))
    return completion


def _ensure_orphan_log_table(cursor):
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS slot_orphan_cleanup_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER,
            project_name TEXT,
            slot_name TEXT,
            entry TEXT,
            old_value TEXT,
            new_value TEXT,
            source TEXT,
            operator TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')


def _remove_orphan_entries(cursor, project_id, removals, source):
    """从项目槽位中移除失效引用。removals: [(slot_name, entry)]。
    服务端会再次确认条目确实已失效，仍有效的条目一律跳过，防止误删。
    返回 (removed, skipped)，元素均为 {'slot_name','entry'}。"""
    cursor.execute('SELECT * FROM project_master WHERE id = ?', (project_id,))
    r = cursor.fetchone()
    if not r:
        raise NotFoundError('项目不存在: {}'.format(project_id))
    row = dict(r)
    valid_cols = set(_STANDARD_SLOT_COLS) | set(_CUSTOM_SLOT_COLS)

    wanted = {}
    for slot_name, entry in removals:
        if slot_name not in valid_cols:
            raise ValidationError('非法槽位名: {}'.format(slot_name))
        wanted.setdefault(slot_name, set()).add((entry or '').strip())

    all_entries = {e for es in wanted.values() for e in es}
    missing = _find_missing_entries(cursor, all_entries) if all_entries else set()

    _ensure_orphan_log_table(cursor)
    operator = get_current_username() or str(get_current_user_id() or '')
    removed, skipped = [], []
    for slot_name, entries in wanted.items():
        old_value = row.get(slot_name)
        current = _split_slot_entries(old_value)
        to_drop = {e for e in entries if e in current and e in missing}
        for e in entries:
            (removed if e in to_drop else skipped).append({'slot_name': slot_name, 'entry': e})
        if not to_drop:
            continue
        kept = [e for e in current if e not in to_drop]
        new_value = ','.join(kept) if kept else None
        cursor.execute(
            'UPDATE project_master SET "{}" = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?'.format(slot_name),
            (new_value, project_id))
        for e in sorted(to_drop):
            cursor.execute(
                'INSERT INTO slot_orphan_cleanup_log (project_id, project_name, slot_name, entry, old_value, new_value, source, operator)'
                ' VALUES (?,?,?,?,?,?,?,?)',
                (project_id, row.get('project_name'), slot_name, e, old_value, new_value, source, operator))
    if removed:
        _recalc_project_completion(cursor, project_id)
    return removed, skipped


def _cascade_cleanup_related(cursor, table, rowids):
    """主记录删除后，同步清理 card_splits / matched_links / invoice_matched_links /
    no_reconciliation_list 里指向它的关联行，避免留下孤儿数据。返回各表清理行数。"""
    cleaned = {}
    if table not in _SLOT_CARD_TABLES or not rowids:
        return cleaned

    def _bump(label, count):
        if count and count > 0:
            cleaned[label] = cleaned.get(label, 0) + count

    has_links = _sqlite_table_exists(cursor, 'matched_links')
    link_cols = _sqlite_table_columns(cursor, 'matched_links') if has_links else []
    has_inv_links = _sqlite_table_exists(cursor, 'invoice_matched_links')
    inv_link_cols = _sqlite_table_columns(cursor, 'invoice_matched_links') if has_inv_links else []
    has_splits = _sqlite_table_exists(cursor, 'card_splits')
    has_norecon = _sqlite_table_exists(cursor, 'no_reconciliation_list')
    norecon_cols = _sqlite_table_columns(cursor, 'no_reconciliation_list') if has_norecon else []

    for raw in rowids:
        rid = _norm_record_id(raw)
        rid_num = int(rid) if rid.isdigit() else rid

        if table == 'bank_flow':
            if has_links and 'bank_rowid' in link_cols:
                cursor.execute('DELETE FROM matched_links WHERE bank_rowid = ?', (rid,))
                _bump('matched_links', cursor.rowcount)
            if has_splits:
                cursor.execute('DELETE FROM card_splits WHERE original_card_id = ?', (rid_num,))
                _bump('card_splits', cursor.rowcount)
            record_type = 'bank'
        else:
            inv_type = 'in' if table == 'in_invoice' else 'out'
            if has_links and 'invoice_rowid' in link_cols and 'invoice_type' in link_cols:
                cursor.execute(
                    'DELETE FROM matched_links WHERE invoice_rowid = ? AND invoice_type = ?',
                    (rid, inv_type))
                _bump('matched_links', cursor.rowcount)
            inv_col = '{}_invoice_rowid'.format(inv_type)
            if has_inv_links and inv_col in inv_link_cols:
                cursor.execute(
                    'DELETE FROM invoice_matched_links WHERE "{}" = ?'.format(inv_col), (rid,))
                _bump('invoice_matched_links', cursor.rowcount)
            record_type = 'invoice'

        if has_norecon and {'record_type', 'source_table', 'record_id'} <= set(norecon_cols):
            cursor.execute(
                'DELETE FROM no_reconciliation_list '
                'WHERE record_type = ? AND source_table = ? AND record_id = ?',
                (record_type, table, rid))
            _bump('no_reconciliation_list', cursor.rowcount)
    return cleaned


@api_bp.route('/api/delete_record', methods=['POST'])
@require_roles('admin', 'finance')
@api_error_handler
def delete_record():
    """单条记录物理删除（仅 admin/finance）。已入项目卡槽的记录拒绝删除。"""
    data = request.json
    table = data.get('table_name')
    rowid = data.get('id')
    
    if not table or not rowid:
        raise ValidationError("缺少必要参数: table_name 和 id")
    
    # 安全检查表名
    if not is_safe_table_name(table):
        raise ValidationError(f"非法表名: {table}")
    
    from core.db_connection import db_cursor
    
    with db_cursor() as cursor:
        if table in _SLOT_CARD_TABLES:
            refs = _find_slot_references(cursor, table, [rowid]).get(_norm_record_id(rowid))
            if refs:
                raise ValidationError(_blocked_message(refs))

        # 使用参数化查询
        cursor.execute(f"DELETE FROM \"{table}\" WHERE rowid = ?", (rowid,))
        if cursor.rowcount == 0:
            raise NotFoundError(f"未找到表 '{table}' 中ID为 {rowid} 的记录")
        cleaned = _cascade_cleanup_related(cursor, table, [rowid])
        return jsonify({'success': True, 'message': '记录已永久删除', 'cascade_cleaned': cleaned})


# ---------------------------------------------------------------------------
# 卡片池「疑似重复」发票的安全删除：三道硬校验（未入槽 / 同组已入槽正本存在 / 审计快照留痕）。
# 审计表与 scripts/cleanup_invoice_dups.py 共用，行快照格式一致，可用该脚本的回滚命令恢复。
# ---------------------------------------------------------------------------
_DUP_DELETE_TABLES = ('in_invoice', 'out_invoice')
_DUP_DELETE_SOURCE = 'ui_suspected_dup_delete'
_DUP_AUDIT_TABLE = 'invoice_cleanup_audit'


def _ensure_invoice_cleanup_audit(cursor):
    cursor.execute(f'''
        CREATE TABLE IF NOT EXISTS {_DUP_AUDIT_TABLE} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id TEXT NOT NULL,
            executed_at TEXT NOT NULL,
            action TEXT NOT NULL,
            source_table TEXT NOT NULL,
            record_id TEXT NOT NULL,
            category TEXT,
            group_key TEXT,
            kept_record_ids TEXT,
            slot_check TEXT,
            row_json TEXT,
            backup_file TEXT
        )''')


@api_bp.route('/api/invoice/delete_suspected_dup', methods=['POST'])
@require_roles('admin', 'finance')
@api_error_handler
def delete_suspected_dup_invoice():
    """删除卡片池里带「疑似重复」标记的未入槽发票（仅 admin/finance）。
    任一硬校验不通过都返回 400 和中文原因，不会改动任何数据。"""
    from datetime import datetime
    from core.db_connection import db_cursor
    from core.invoice_fingerprint import duplicate_signature
    from core.card_pool import _DUP_COLUMNS

    data = request.get_json(silent=True) or {}
    table = data.get('table')
    record_id = data.get('record_id')
    if table not in _DUP_DELETE_TABLES:
        raise ValidationError('仅允许删除进项发票或销项发票')
    if record_id is None or str(record_id).strip() == '':
        raise ValidationError('缺少必要参数: record_id')
    target = _norm_record_id(record_id)

    with db_cursor() as cursor:
        try:
            cursor.execute('BEGIN IMMEDIATE')
        except Exception:
            pass  # 已处于事务中时沿用当前事务

        all_cols = _sqlite_table_columns(cursor, table)
        if not all_cols:
            raise NotFoundError(f"未找到表 '{table}'")
        pk = 'id' if 'id' in all_cols else 'rowid'
        dup_cols = [c for c in _DUP_COLUMNS if c in all_cols and c != 'id']
        select_sql = ', '.join([f'{pk} AS "_rid"'] + [f'"{c}"' for c in dup_cols])
        cursor.execute(f'SELECT {select_sql} FROM "{table}"')
        names = [d[0] for d in cursor.description]
        rows = [dict(zip(names, raw)) for raw in cursor.fetchall()]

        target_row = next((r for r in rows if _norm_record_id(r['_rid']) == target), None)
        if target_row is None:
            raise NotFoundError(f'未找到表 {table} 中 ID 为 {record_id} 的记录')

        # 校验 1：目标本身必须未入槽
        refs = _find_slot_references(cursor, table, [target]).get(target)
        if refs:
            raise ValidationError(_blocked_message(refs))

        # 校验 2：与卡片池「疑似重复」徽标同一套规则，必须存在同组已入槽正本
        sig = duplicate_signature(target_row)
        if not sig[0] or not sig[5]:
            raise ValidationError('该发票缺少开票日期或价税合计，无法判定是否重复，不能删除')
        group_ids = [_norm_record_id(r['_rid']) for r in rows if duplicate_signature(r) == sig]
        group_refs = _find_slot_references(cursor, table, group_ids)
        attached_ids = [i for i in group_ids if i in group_refs]
        pending_ids = [i for i in group_ids if i not in group_refs]
        if not attached_ids:
            raise ValidationError(
                '库中不存在与该发票同日、同销方/购方、同商品、同数量、同金额的已入槽正本，'
                '不能删除（避免误删唯一孤本）')
        if len(pending_ids) > len(attached_ids):
            raise ValidationError(
                '同组未入槽发票共 {} 张，多于已入槽正本 {} 张，多出的可能是尚未分配的同票多行明细，'
                '不能按重复删除'.format(len(pending_ids), len(attached_ids)))

        matched_projects = []
        for rid in attached_ids:
            for text in _describe_slot_refs(group_refs[rid]):
                if text not in matched_projects:
                    matched_projects.append(text)

        # 校验 3：完整原始行写入审计表后才允许删除，写入失败则整体回滚
        cursor.execute(f'SELECT * FROM "{table}" WHERE {pk} = ?', (target_row['_rid'],))
        full_names = [d[0] for d in cursor.description]
        full_raw = cursor.fetchone()
        if full_raw is None:
            raise NotFoundError(f'未找到表 {table} 中 ID 为 {record_id} 的记录')
        snapshot = {'pk': pk, 'row': dict(zip(full_names, tuple(full_raw)))}

        _ensure_invoice_cleanup_audit(cursor)
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        operator = (get_current_username() or '').strip() or '未知'
        cursor.execute(
            f'INSERT INTO {_DUP_AUDIT_TABLE}(batch_id, executed_at, action, source_table, record_id, '
            f'category, group_key, kept_record_ids, slot_check, row_json, backup_file) '
            f'VALUES (?,?,?,?,?,?,?,?,?,?,?)',
            ('ui_' + datetime.now().strftime('%Y%m%d_%H%M%S_%f'), now, 'DELETED', table, str(target),
             _DUP_DELETE_SOURCE, json.dumps(list(sig), ensure_ascii=False),
             ','.join(attached_ids),
             json.dumps({'operator': operator, 'target_unslotted': True,
                         'matched_projects': matched_projects}, ensure_ascii=False),
             json.dumps(snapshot, ensure_ascii=False, default=str), None))
        audit_id = cursor.lastrowid

        cursor.execute(f'DELETE FROM "{table}" WHERE {pk} = ?', (target_row['_rid'],))
        if cursor.rowcount != 1:
            raise DatabaseError('删除影响行数异常，已回滚')
        cleaned = _cascade_cleanup_related(cursor, table, [target])

        return jsonify({
            'success': True,
            'message': '已删除疑似重复发票，原始记录已写入审计表',
            'audit_id': audit_id,
            'matched_projects': matched_projects,
            'cascade_cleaned': cleaned,
        })


def _ensure_period_locks_table(cursor):
    """确保 period_locks 表存在"""
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS period_locks (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            year       TEXT    NOT NULL,
            month      TEXT    NOT NULL,
            status     TEXT    NOT NULL DEFAULT 'locked',
            locked_by  TEXT    DEFAULT '系统',
            locked_at  TEXT    DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(year, month)
        )
    """)


def _is_period_locked(cursor, year, month):
    """检查指定年月是否处于锁定状态，year/month 为 None 时返回 False"""
    if not year or not month:
        return False
    _ensure_period_locks_table(cursor)
    row = cursor.execute(
        "SELECT status FROM period_locks WHERE year = ? AND month = ? LIMIT 1",
        (str(year), str(month))
    ).fetchone()
    return row is not None and row[0] == 'locked'


@api_bp.route('/api/period_status', methods=['GET'])
@api_error_handler
def get_period_status():
    """获取所有已锁定月份的列表，或查询特定年月的状态"""
    year  = request.args.get('year')
    month = request.args.get('month')
    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_period_locks_table(cursor)
        if year and month:
            row = cursor.execute(
                "SELECT status, locked_by, locked_at FROM period_locks WHERE year = ? AND month = ?",
                (str(year), str(month))
            ).fetchone()
            if row:
                return jsonify({'success': True, 'locked': row[0] == 'locked',
                                'locked_by': row[1], 'locked_at': row[2]})
            return jsonify({'success': True, 'locked': False})
        else:
            rows = cursor.execute(
                "SELECT year, month, status, locked_by, locked_at FROM period_locks ORDER BY year DESC, CAST(month AS INTEGER) DESC"
            ).fetchall()
            return jsonify({'success': True, 'locks': [dict(r) for r in rows]})


@api_bp.route('/api/lock_period', methods=['POST'])
@api_error_handler
def lock_period():
    """切换指定年月的锁定状态，仅管理员/财务可操作；locked_by 取当前登录用户名"""
    # 与项目锁定一致：只有 admin/finance 能锁定或解锁月份，防止业务员自行解锁。
    if get_current_role() not in ('admin', 'finance'):
        raise ForbiddenError('仅管理员/财务可锁定或解锁月份')

    data  = request.json or {}
    year  = str(data.get('year',  '') or '').strip()
    month = str(data.get('month', '') or '').strip()
    # 操作人一律以服务端会话为准，不信任前端传入的 locked_by，避免伪造。
    operator = (get_current_username() or '').strip() or '系统'

    if not year or not month:
        raise ValidationError("year 和 month 不能为空")

    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_period_locks_table(cursor)
        existing = cursor.execute(
            "SELECT id, status FROM period_locks WHERE year = ? AND month = ?",
            (year, month)
        ).fetchone()

        if existing:
            # 切换状态
            new_status = 'unlocked' if existing[1] == 'locked' else 'locked'
            cursor.execute(
                "UPDATE period_locks SET status = ?, locked_by = ?, locked_at = CURRENT_TIMESTAMP WHERE id = ?",
                (new_status, operator, existing[0])
            )
        else:
            # 首次锁定
            new_status = 'locked'
            cursor.execute(
                "INSERT INTO period_locks (year, month, status, locked_by) VALUES (?, ?, 'locked', ?)",
                (year, month, operator)
            )

    return jsonify({'success': True, 'year': year, 'month': month, 'status': new_status})


def _ensure_category_definitions_table(cursor):
    """确保 category_definitions 表存在并包含初始内置分类"""
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS category_definitions (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            key          TEXT    NOT NULL UNIQUE,
            display_name TEXT    NOT NULL,
            is_builtin   INTEGER NOT NULL DEFAULT 0,
            created_at   TEXT    DEFAULT CURRENT_TIMESTAMP
        )
    """)
    # 自动补充所有内置分类（已存在则跳过）
    # 注意：'税务筹划' 和 '服务项目' 此前未被列入内置种子，导致全新/被清空的
    # category_definitions 表中永远不会有这两个分类——这正是"编辑项目"弹窗里
    # 分类下拉框缺少预置选项、以及依赖 display_name='服务项目' 动态查找 key 的
    # 服务项目汇总卡片始终为 0 的根因之一。这里补齐为完整的 8 个系统预置分类。
    builtin = [
        ('business',       '业务项目'),
        ('guodan',         '过单'),
        ('yahuo',          '压货'),
        ('salary',         '工资发放'),
        ('finance_fee',    '财务手续费'),
        ('admin',          '行政办公'),
        ('tax_planning',   '税务筹划'),
        ('service_project', '服务项目'),
    ]
    cursor.executemany(
        "INSERT OR IGNORE INTO category_definitions (key, display_name, is_builtin) VALUES (?, ?, 1)",
        builtin
    )

    # ── 同名分类自动合并（迁移期遗留重复）───────────────────────
    # 上面的 INSERT OR IGNORE 只按 key 唯一约束去重：如果某个环境在
    # 'tax_planning'/'service_project' 被列入内置种子之前，已经通过
    # "新增自定义分类"功能手动创建了同名（'税务筹划'/'服务项目'）但 key
    # 不同（如 custom_xxxxxxxx）的自定义分类，那么内置种子写入后，
    # category_definitions 里就会同时存在新旧两条 display_name 完全相同、
    # key 不同的记录——这正是筛选下拉框里出现"税务筹划"或"服务项目"
    # 重复两次的根因。这里按 display_name 分组检测重复：保留 is_builtin=1
    # （或 id 最小）的一条作为幸存记录，把所有引用了被合并 key 的
    # project_master.category 迁移到幸存 key 上，再删除重复行，确保
    # 下拉框、"服务项目汇总卡片"等按 display_name 动态查 key 的逻辑
    # 都只会命中唯一一条记录。
    dup_groups = cursor.execute("""
        SELECT display_name FROM category_definitions
        GROUP BY display_name HAVING COUNT(*) > 1
    """).fetchall()
    for (dup_name,) in dup_groups:
        rows = cursor.execute(
            "SELECT id, key, is_builtin FROM category_definitions WHERE display_name = ? ORDER BY is_builtin DESC, id ASC",
            (dup_name,)
        ).fetchall()
        survivor_key = rows[0][1]
        for _id, _key, _ in rows[1:]:
            cursor.execute(
                "UPDATE project_master SET category = ? WHERE category = ?",
                (survivor_key, _key)
            )
            cursor.execute("DELETE FROM category_definitions WHERE id = ?", (_id,))

    # 显式提交：这里的 CREATE TABLE / INSERT OR IGNORE 是幂等写操作，但本函数会在
    # 几乎每一次 dashboard 相关 GET 请求（summary/detail/categories）里被调用。
    # db_connection() 上下文管理器为了在请求期间保持连接可用，故意不做自动提交/关闭
    # （见 core/db_connection.py 注释），如果这里的写操作一直不提交，事务会在同一
    # 线程本地连接上无限期悬挂，一旦被另一个持有写锁的连接（如后台脚本、其他线程）
    # 撞上，就会抛出 "database is locked"，进而被上层 except 吞掉、静默降级为空列表/空
    # 下拉框——这正是"编辑项目分类下拉为空"和"服务项目汇总卡片间歇性为 0"两个问题
    # 背后真正的根因之一。此处主动提交，确保这个只读接口触发的幂等写操作不会遗留
    # 悬挂事务。
    try:
        cursor.connection.commit()
    except Exception:
        pass


def _get_valid_category_keys(cursor):
    """从数据库动态读取所有合法分类 key"""
    rows = cursor.execute("SELECT key FROM category_definitions").fetchall()
    return {r[0] for r in rows}


@api_bp.route('/api/categories', methods=['GET'])
@api_error_handler
def get_categories():
    """返回所有分类列表（内置 + 自定义），用于前端动态渲染下拉框"""
    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_category_definitions_table(cursor)
        rows = cursor.execute(
            "SELECT key, display_name, is_builtin FROM category_definitions ORDER BY is_builtin DESC, id ASC"
        ).fetchall()
    return jsonify({'success': True, 'categories': [dict(r) for r in rows]})


@api_bp.route('/api/categories', methods=['POST'])
@api_error_handler
def create_category():
    """新增自定义分类。接收 name（展示名），自动生成合法 key（小写字母+数字+下划线）"""
    import re
    data         = request.json or {}
    display_name = data.get('name', '').strip()
    if not display_name:
        raise ValidationError("分类名称不能为空")
    if len(display_name) > 20:
        raise ValidationError("分类名称不能超过 20 个字符")

    # 若前端传了自定义 key 则优先使用，否则生成随机安全 key
    raw_key = data.get('key', '').strip().lower()
    if raw_key:
        if not re.match(r'^[a-z][a-z0-9_]{1,29}$', raw_key):
            raise ValidationError("key 只能包含小写字母、数字和下划线，且以字母开头，长度 2-30")
        safe_key = raw_key
    else:
        import uuid
        safe_key = 'custom_' + uuid.uuid4().hex[:8]

    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_category_definitions_table(cursor)
        existing = cursor.execute(
            "SELECT id FROM category_definitions WHERE key = ?", (safe_key,)
        ).fetchone()
        if existing:
            raise ValidationError(f"分类 key 已存在: {safe_key}")

        # 检查展示名是否重复
        dup = cursor.execute(
            "SELECT id FROM category_definitions WHERE display_name = ?", (display_name,)
        ).fetchone()
        if dup:
            raise ValidationError(f"分类名称已存在: {display_name}")

        cursor.execute(
            "INSERT INTO category_definitions (key, display_name, is_builtin) VALUES (?, ?, 0)",
            (safe_key, display_name)
        )
        new_id = cursor.lastrowid

    return jsonify({'success': True, 'key': safe_key, 'display_name': display_name, 'id': new_id})


@api_bp.route('/api/update_record', methods=['POST'])
@api_error_handler
def update_record():
    """更新单条记录的指定字段（仅限白名单字段，基于 rowid 精准定位）"""
    data = request.json
    table  = data.get('table')
    rowid  = data.get('rowid')
    fields = data.get('fields', {})

    if not table or not rowid:
        raise ValidationError("缺少必要参数: table 和 rowid")
    if not is_safe_table_name(table):
        raise ValidationError(f"非法表名: {table}")
    if not fields:
        raise ValidationError("fields 不能为空")

    # 字段白名单，防止越权更新（动态列最终以 PRAGMA table_info 过滤为准）
    ALLOWED_FIELDS = {
        # 系统内部字段
        '_amount', '_direction', '_source',
        # 银行流水通用字段
        '交易时间', '对方户名', '对方账号', '对方开户机构',
        '账号', '账户名称', '余额', '币种', '摘要', '备注',
        # 发票通用字段（允许但受 PRAGMA 二次过滤）
        '开票日期', '税额', '价税合计', '货物或应税劳务名称', '购买方名称', '销售方名称',
    }

    # 数字类型字段：后端强制转为 float 字符串，防止注入非数字字符串
    NUMERIC_FIELDS = {'_amount', '余额', '税额', '价税合计'}

    safe_fields = {}
    for k, v in fields.items():
        if k not in ALLOWED_FIELDS:
            continue
        if k in NUMERIC_FIELDS:
            try:
                safe_fields[k] = str(float(str(v).replace(',', '')))
            except (ValueError, TypeError):
                continue   # 非法数字直接跳过，不报错
        else:
            safe_fields[k] = str(v).strip()

    if not safe_fields:
        raise ValidationError(f"没有合法的可更新字段，允许字段: {sorted(ALLOWED_FIELDS)}")

    from core.db_connection import db_cursor

    with db_cursor() as cursor:
        # ── 月度锁定检查 ──────────────────────────────────────────
        # 对于 bank_flow / in_invoice / out_invoice，通过 match_id 反查关联项目的对账期间
        _ensure_period_locks_table(cursor)
        # 通过 record_links 表查找关联的 project_context 来获取对账期间
        # 若找到且期间已锁定，则拒绝写入
        try:
            link = cursor.execute(
                """SELECT pc.reconciliation_year, pc.reconciliation_month
                   FROM project_master pm
                   JOIN project_context pc ON pc.project_id = pm.id
                   WHERE pm.id IN (
                       SELECT project_id FROM project_context pc2
                       WHERE pc2.id IN (
                           SELECT project_context_id FROM match_record_link
                           WHERE source_table = ? AND record_id = ?
                       )
                   ) LIMIT 1""",
                (table, str(rowid))
            ).fetchone()
            if link and _is_period_locked(cursor, link[0], link[1]):
                from flask import abort
                return jsonify({'success': False, 'error': f"该月数据已锁定（{link[0]} 年 {link[1]} 月），无法修改"}), 403
        except Exception:
            pass  # match_record_link 表不存在时忽略检查，不阻断更新

        # PRAGMA 获取目标表实际存在的列名 —— 是防止跨表字段污染的最终防线
        cols_info     = cursor.execute(f'PRAGMA table_info("{table}")').fetchall()
        existing_cols = {r[1] for r in cols_info}

        # 仅保留目标表中实际存在的字段（防止在进项发票表上更新银行账号等）
        safe_fields = {k: v for k, v in safe_fields.items() if k in existing_cols}
        if not safe_fields:
            raise ValidationError("指定字段在目标表中均不存在，请检查字段名称")

        # 金额同步：若更新了 _amount 或 _direction，同步写入对应中文借贷列（仅 bank_flow）
        if table == 'bank_flow' and ('_amount' in safe_fields or '_direction' in safe_fields):
            direction = safe_fields.get('_direction')
            if not direction:
                row_db = cursor.execute(
                    f'SELECT _direction FROM "{table}" WHERE rowid = ?', (rowid,)
                ).fetchone()
                direction = row_db[0] if row_db else None

            amount_val = safe_fields.get('_amount')
            if not amount_val:
                row_db = cursor.execute(
                    f'SELECT _amount FROM "{table}" WHERE rowid = ?', (rowid,)
                ).fetchone()
                amount_val = str(row_db[0]) if row_db and row_db[0] else None

            in_col  = '贷方发生额(收入)'
            out_col = '借方发生额(支取)'
            if direction and amount_val:
                if '收入' in direction or '收款' in direction:
                    if in_col  in existing_cols: safe_fields[in_col]  = amount_val
                    if out_col in existing_cols: safe_fields[out_col] = ''
                elif '支出' in direction or '付款' in direction:
                    if out_col in existing_cols: safe_fields[out_col] = amount_val
                    if in_col  in existing_cols: safe_fields[in_col]  = ''

        set_clause = ', '.join([f'"{k}" = ?' for k in safe_fields])
        values     = list(safe_fields.values()) + [rowid]
        cursor.execute(
            f'UPDATE "{table}" SET {set_clause} WHERE rowid = ?',
            values
        )
        if cursor.rowcount == 0:
            raise NotFoundError(f"未找到 {table} 中 rowid={rowid} 的记录")

    return jsonify({'success': True, 'message': '记录已更新', 'updated_fields': list(safe_fields.keys())})


@api_bp.route('/api/batch_delete_records', methods=['POST'])
@require_roles('admin', 'finance')
@api_error_handler
def batch_delete_records():
    """批量删除记录（仅 admin/finance）。已入槽的记录跳过并在 blocked 中返回。"""
    data = request.json
    table = data.get('table_name')
    ids = data.get('ids', [])
    
    if not table or not ids:
        raise ValidationError("缺少必要参数: table_name 和 ids")
    
    if not is_safe_table_name(table):
        raise ValidationError(f"非法表名: {table}")
    
    if not isinstance(ids, list) or len(ids) == 0:
        raise ValidationError("ids 必须是非空数组")
    
    from core.db_connection import db_cursor
    
    deleted_count = 0
    blocked = []
    deleted_ids = []
    cascade_total = {}
    with db_cursor() as cursor:
        refs_map = {}
        if table in _SLOT_CARD_TABLES:
            refs_map = _find_slot_references(cursor, table, ids)

        # 使用参数化查询逐条删除，确保安全；已入槽的记录跳过并保留
        for rowid in ids:
            refs = refs_map.get(_norm_record_id(rowid))
            if refs:
                blocked.append({
                    'id': rowid,
                    'message': _blocked_message(refs),
                    'slots': _describe_slot_refs(refs),
                })
                continue
            cursor.execute(f'DELETE FROM "{table}" WHERE rowid = ?', (str(rowid),))
            if cursor.rowcount > 0:
                deleted_count += cursor.rowcount
                deleted_ids.append(rowid)

        for label, n in _cascade_cleanup_related(cursor, table, deleted_ids).items():
            cascade_total[label] = cascade_total.get(label, 0) + n

    skipped_count = len(blocked)
    message = f'成功删除 {deleted_count} 条记录'
    if skipped_count:
        message += f'，跳过 {skipped_count} 条已入槽记录'
    return jsonify({
        'success': True,
        'deleted_count': deleted_count,
        'skipped_count': skipped_count,
        'blocked': blocked,
        'cascade_cleaned': cascade_total,
        'message': message
    })

def _ensure_merged_cards_table(cursor):
    """确保 merged_cards 表存在"""
    cursor.execute('''CREATE TABLE IF NOT EXISTS merged_cards (
                      merge_id TEXT PRIMARY KEY,
                      side TEXT NOT NULL,
                      card_ids TEXT NOT NULL,
                      source_table TEXT NOT NULL,
                      total_amount REAL,
                      company_names TEXT,
                      created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')

@api_bp.route('/api/save_card_merge', methods=['POST'])
@api_error_handler
def save_card_merge():
    """保存卡片合并记录到数据库"""
    data = request.json
    merge_id = data.get('merge_id')
    side = data.get('side')
    card_ids = data.get('card_ids')
    source_table = data.get('source_table')
    total_amount = data.get('total_amount', 0)
    company_names = data.get('company_names', '')

    if not merge_id or not side or not card_ids or not source_table:
        raise ValidationError("缺少必要参数")

    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_merged_cards_table(cursor)
        cursor.execute(
            'INSERT OR REPLACE INTO merged_cards (merge_id, side, card_ids, source_table, total_amount, company_names) VALUES (?, ?, ?, ?, ?, ?)',
            (merge_id, side, card_ids, source_table, total_amount, company_names)
        )
    return jsonify({'success': True, 'message': '合并记录已保存'})

@api_bp.route('/api/delete_card_merge/<merge_id>', methods=['DELETE'])
@api_error_handler
def delete_card_merge(merge_id):
    """删除卡片合并记录"""
    if not merge_id:
        raise ValidationError("缺少 merge_id")

    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_merged_cards_table(cursor)
        cursor.execute('DELETE FROM merged_cards WHERE merge_id = ?', (merge_id,))
    return jsonify({'success': True, 'message': '合并记录已删除'})

@api_bp.route('/api/get_card_merges')
@api_error_handler
def get_card_merges():
    """获取指定模式下的所有卡片合并记录"""
    mode = request.args.get('mode', 'in_invoice')

    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_merged_cards_table(cursor)
        cursor.execute(
            'SELECT * FROM merged_cards WHERE source_table IN (?, ?)',
            ('bank_flow', mode)
        )
        rows = cursor.fetchall()
        merges = []
        for row in rows:
            merges.append({
                'merge_id': row[0],
                'side': row[1],
                'card_ids': row[2],
                'source_table': row[3],
                'total_amount': row[4],
                'company_names': row[5]
            })
    return jsonify({'success': True, 'merges': merges})

@api_bp.route('/api/get_match_suggestions')
@api_error_handler
def get_match_suggestions():
    """根据公司名和金额推荐关联配对"""
    mode = request.args.get('mode', 'in_invoice')
    if mode not in ('in_invoice', 'out_invoice'):
        raise ValidationError("mode 必须是 'in_invoice' 或 'out_invoice'")

    with db_connection() as conn:
        # 读取银行流水
        bank_df = safe_read_sql('SELECT rowid as id, * FROM bank_flow', conn)
        # 读取发票
        inv_df = safe_read_sql(f'SELECT rowid as id, * FROM "{mode}"', conn)

        if bank_df.empty or inv_df.empty:
            return jsonify({'success': True, 'suggestions': []})

        # 已绑定 / 不对账的 ID 集合
        matched_df = safe_read_sql('SELECT bank_rowid, invoice_rowid FROM matched_links', conn)
        norec_df = safe_read_sql('SELECT record_type, record_id, source_table FROM no_reconciliation_list', conn)

        bound_bank = set()
        bound_inv = set()
        if not matched_df.empty:
            bound_bank = set(matched_df['bank_rowid'].astype(str))
            bound_inv = set(matched_df['invoice_rowid'].astype(str))

        norec_bank = set()
        norec_inv = set()
        if not norec_df.empty:
            norec_bank = set(norec_df.loc[norec_df['record_type'] == 'bank', 'record_id'].astype(str))
            norec_inv = set(norec_df.loc[norec_df['record_type'] == 'invoice', 'record_id'].astype(str))

        # 提取公司名和金额的辅助函数
        def get_bank_info(row):
            name = None
            for col in ['_company_name', '对方户名', '户名', '单位名称']:
                if col in row.index:
                    v = row[col]
                    if pd.notna(v) and str(v).strip() and str(v) not in ('nan', 'None', 'null'):
                        name = str(v).strip()
                        break
            amt = 0.0
            for col in ['_amount', '金额', '借方', '贷方']:
                if col in row.index:
                    try:
                        amt = float(str(row[col]).replace(',', ''))
                        if amt != 0:
                            break
                    except (ValueError, TypeError):
                        pass
            return name or '未知单位', abs(amt)

        def get_inv_info(row):
            name = None
            if mode == 'in_invoice':
                keywords = ['销方名称', '销售方名称', '销方', '_company_name']
            else:
                keywords = ['购买方名称', '购方名称', '购方', '_company_name']
            for col in keywords:
                matching_cols = [c for c in row.index if col in c]
                for mc in matching_cols:
                    v = row[mc]
                    if pd.notna(v) and str(v).strip() and str(v) not in ('nan', 'None', 'null'):
                        name = str(v).strip()
                        break
                if name:
                    break
            amt = 0.0
            for col in ['_amount', '金额', '价税合计', '合计']:
                if col in row.index:
                    try:
                        amt = float(str(row[col]).replace(',', ''))
                        if amt != 0:
                            break
                    except (ValueError, TypeError):
                        pass
            return name or '未知单位', abs(amt)

        # 方向过滤 (进项=支出/借方, 销项=收入/贷方)
        is_out = mode == 'out_invoice'
        def check_direction(d):
            d = str(d) if pd.notna(d) else ''
            if not d or d == '未定义':
                return True
            if is_out:
                return '入' in d or '贷' in d
            else:
                return '出' in d or '支' in d or '借' in d

        # 过滤可用记录
        filtered_bank = []
        for _, row in bank_df.iterrows():
            rid = str(row['id'])
            if rid in bound_bank or rid in norec_bank:
                continue
            direction = row.get('_direction', '')
            if not check_direction(direction):
                continue
            bname, bamt = get_bank_info(row)
            filtered_bank.append({'id': rid, 'name': bname, 'amount': bamt})

        filtered_inv = []
        for _, row in inv_df.iterrows():
            rid = str(row['id'])
            if rid in bound_inv or rid in norec_inv:
                continue
            iname, iamt = get_inv_info(row)
            filtered_inv.append({'id': rid, 'name': iname, 'amount': iamt})

        # 常见税率表（不含税金额 * (1 + 税率) = 含税金额）
        TAX_RATES = [0.13, 0.09, 0.06, 0.03, 0.01]

        suggestions = []
        used_bank = set()
        used_inv = set()

        # 第1轮: 公司名完全相同 + 金额完全相同 (high)
        for b in filtered_bank:
            if b['id'] in used_bank:
                continue
            for inv in filtered_inv:
                if inv['id'] in used_inv:
                    continue
                if b['name'] == inv['name'] and b['name'] != '未知单位' and abs(b['amount'] - inv['amount']) < 0.01 and b['amount'] > 0:
                    suggestions.append({
                        'bank_id': b['id'], 'inv_id': inv['id'],
                        'confidence': 'high',
                        'reason': f"公司名+金额完全匹配 (¥{b['amount']:.2f})"
                    })
                    used_bank.add(b['id'])
                    used_inv.add(inv['id'])
                    break

        # 第2轮: 公司名完全相同 + 金额符合税率换算 (medium)
        for b in filtered_bank:
            if b['id'] in used_bank:
                continue
            for inv in filtered_inv:
                if inv['id'] in used_inv:
                    continue
                if b['name'] == inv['name'] and b['name'] != '未知单位' and b['amount'] > 0 and inv['amount'] > 0:
                    matched_rate = None
                    for rate in TAX_RATES:
                        if abs(b['amount'] - inv['amount'] * (1 + rate)) < 0.01:
                            matched_rate = rate
                            break
                        if abs(inv['amount'] - b['amount'] * (1 + rate)) < 0.01:
                            matched_rate = rate
                            break
                    if matched_rate is not None:
                        suggestions.append({
                            'bank_id': b['id'], 'inv_id': inv['id'],
                            'confidence': 'medium',
                            'reason': f"公司名匹配+税率{int(matched_rate*100)}%换算"
                        })
                        used_bank.add(b['id'])
                        used_inv.add(inv['id'])
                        break

        # 第3轮: 公司名包含关系 + 金额完全相同 (low)
        for b in filtered_bank:
            if b['id'] in used_bank:
                continue
            for inv in filtered_inv:
                if inv['id'] in used_inv:
                    continue
                name_match = (b['name'] != '未知单位' and inv['name'] != '未知单位' and
                              (b['name'] in inv['name'] or inv['name'] in b['name']))
                if name_match and abs(b['amount'] - inv['amount']) < 0.01 and b['amount'] > 0:
                    suggestions.append({
                        'bank_id': b['id'], 'inv_id': inv['id'],
                        'confidence': 'low',
                        'reason': f"公司名包含+金额匹配 (¥{b['amount']:.2f})"
                    })
                    used_bank.add(b['id'])
                    used_inv.add(inv['id'])
                    break

        return jsonify({'success': True, 'suggestions': suggestions})

@api_bp.route('/api/deduplicate', methods=['POST'])
@api_error_handler
@require_roles('admin', 'finance')
def deduplicate_database():
    """银行流水去重（只读探测 / Dry-Run）：优先按 _fingerprint 分组识别潜在重复，
    历史上尚无指纹的记录退回多字段比对。全程只执行 SELECT，不修改任何数据。"""
    from core.db_connection import db_cursor

    def _first_existing(all_cols, candidates):
        for c in candidates:
            if c in all_cols:
                return c
        return None

    def _to_float(value):
        try:
            return float(str(value).replace(',', '').strip())
        except (TypeError, ValueError):
            return 0.0

    duplicate_candidates = []
    with db_cursor() as cursor:
        # 只处理银行流水表（发票在导入时已去重）
        tables_to_clean = ['bank_flow']

        for table in tables_to_clean:
            if not is_safe_table_name(table):
                continue

            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,))
            if not cursor.fetchone():
                continue

            safe_table = safe_table_name(table)

            cursor.execute(f"PRAGMA table_info({safe_table})")
            all_cols = [row[1] for row in cursor.fetchall()]
            has_fp = '_fingerprint' in all_cols
            has_source = '_source' in all_cols

            # 旧版规则的比对字段：流水号 + 交易时间 + 对方账号 + 余额
            required_fields = ['账户明细编号-交易流水号', '交易时间', '对方账号', '余额']
            compare_cols = [c for c in all_cols if c in required_fields]
            if not compare_cols:
                exclude_cols = {'rowid', 'id', 'created_at', 'updated_at', '_fingerprint'}
                compare_cols = [c for c in all_cols if c not in exclude_cols]

            # [SECURITY SAFETY LOCK] 禁用物理硬删除，防止破坏已在卡槽对账关联的数据；导入端已全面启用业务指纹幂等去重。
            # 原有的物理删除逻辑已被禁用，如下所示：
            # dedup_sql = f'''
            # DELETE FROM {safe_table}
            # WHERE rowid NOT IN (
            #     SELECT MIN(rowid)
            #     FROM {safe_table}
            #     WHERE {not_null_conditions}
            #     GROUP BY {col_list}
            # )
            # AND {not_null_conditions}
            # '''
            # cursor.execute(dedup_sql)

            # 第一层：按 _fingerprint 分组（与导入去重规则完全一致，覆盖建行/农行）
            if has_fp:
                cursor.execute(f'''
                    SELECT "_fingerprint", COUNT(*) AS cnt, GROUP_CONCAT(rowid) AS row_ids, MIN(rowid) AS first_id
                    FROM {safe_table}
                    WHERE "_fingerprint" IS NOT NULL AND "_fingerprint" != ''
                    GROUP BY "_fingerprint"
                    HAVING cnt > 1
                ''')
                for fp, cnt, row_ids, first_id in cursor.fetchall():
                    duplicate_candidates.append({
                        'table': table,
                        'method': 'fingerprint',
                        'key': {'_fingerprint': fp},
                        'duplicate_count': cnt,
                        'count': cnt,
                        'extra_rows': cnt - 1,
                        'row_ids': str(row_ids or '').split(',')[:20],
                        'first_id': first_id,
                    })

            # 第二层：仅对 _fingerprint 为空的存量记录，退回多字段兜底比对
            if compare_cols:
                group_cols = list(compare_cols)
                group_exprs = [f'"{c}"' for c in group_cols]
                if has_source:
                    group_exprs.append("COALESCE(NULLIF(\"_source\", ''), '" + _dflt_src() + "')")
                not_null_conditions = " AND ".join(
                    [f'"{c}" IS NOT NULL AND "{c}" != \'\'' for c in group_cols]
                )
                where_sql = not_null_conditions
                if has_fp:
                    where_sql += ' AND ("_fingerprint" IS NULL OR "_fingerprint" = \'\')'
                expr_list = ", ".join(group_exprs)
                cursor.execute(f'''
                    SELECT {expr_list}, COUNT(*) AS cnt, GROUP_CONCAT(rowid) AS row_ids, MIN(rowid) AS first_id
                    FROM {safe_table}
                    WHERE {where_sql}
                    GROUP BY {expr_list}
                    HAVING cnt > 1
                ''')
                n = len(group_cols)
                for row in cursor.fetchall():
                    values = dict(zip(group_cols, row[:n]))
                    if has_source:
                        values['_source'] = row[n]
                    offset = n + (1 if has_source else 0)
                    cnt, row_ids, first_id = row[offset], row[offset + 1], row[offset + 2]
                    duplicate_candidates.append({
                        'table': table,
                        'method': 'legacy_fields',
                        'key': values,
                        'duplicate_count': cnt,
                        'count': cnt,
                        'extra_rows': cnt - 1,
                        'row_ids': str(row_ids or '').split(',')[:20],
                        'first_id': first_id,
                    })

            # 给前 50 组补充可读的特征（交易时间、金额、对方户名），方便财务核实
            duplicate_candidates.sort(key=lambda item: item['extra_rows'], reverse=True)
            time_col = _first_existing(all_cols, ['交易时间', '交易日期', '记账日期'])
            debit_col = _first_existing(all_cols, ['借方发生额(支取)', '借方发生额', '支出金额'])
            credit_col = _first_existing(all_cols, ['贷方发生额(收入)', '贷方发生额', '收入金额'])
            cp_col = _first_existing(all_cols, ['对方户名', '对方企业名称', '对方客户名称'])
            for item in duplicate_candidates[:50]:
                picks = [c for c in (time_col, debit_col, credit_col, cp_col) if c]
                sample = {}
                if picks and item.get('first_id') is not None:
                    select_list = ", ".join([f'"{c}"' for c in picks])
                    cursor.execute(
                        f"SELECT {select_list} FROM {safe_table} WHERE rowid = ?",
                        (item['first_id'],)
                    )
                    found = cursor.fetchone()
                    if found:
                        raw = dict(zip(picks, found))
                        debit = _to_float(raw.get(debit_col)) if debit_col else 0.0
                        credit = _to_float(raw.get(credit_col)) if credit_col else 0.0
                        if debit:
                            amount_text = f"支出 {debit:,.2f}"
                        elif credit:
                            amount_text = f"收入 {credit:,.2f}"
                        else:
                            amount_text = "-"
                        sample = {
                            'time': str(raw.get(time_col) or '') if time_col else '',
                            'amount': amount_text,
                            'counterpart': str(raw.get(cp_col) or '') if cp_col else '',
                        }
                item['sample'] = sample

    # 计算多余行数：每组重复行数减去 1（因为每组保留 1 条正常数据，多余的才算冗余）
    total_extra_rows = sum(item.get('extra_rows', item.get('count', 1) - 1) for item in duplicate_candidates)
    duplicate_summary_list = duplicate_candidates[:50]
    print(f"[v0] 去重扫描完成（只读模式）：{len(duplicate_candidates)} 组潜在重复，{total_extra_rows} 条多余记录")

    return jsonify({
        'success': True,
        'message': '去重扫描完成（安全只读模式，未执行物理删除）',
        'scanned_groups_count': len(duplicate_candidates),
        'scanned_duplicates_count': len(duplicate_candidates),
        'total_extra_rows': total_extra_rows,
        'details': duplicate_summary_list
    })

@api_bp.route('/api/get_no_reconciliation_list')
@api_error_handler
def get_no_reconciliation_list():
    """获取不对账清单"""
    mode = request.args.get('mode', '').lower()  # 'in', 'out', 或空字符串表示全部
    
    with db_connection() as conn:
        # 查询不对账记录
        query = '''
            SELECT
                n.id,
                n.record_type,
                n.record_id,
                n.source_table,
                n.mode,
                n.created_at,
                CASE
                    WHEN n.record_type = 'bank' THEN b.交易时间
                    WHEN n.record_type = 'invoice' AND n.source_table = 'in_invoice' THEN i.开票日期
                    WHEN n.record_type = 'invoice' AND n.source_table = 'out_invoice' THEN o.开票日期
                    ELSE ''
                END as date,
                CASE
                    WHEN n.record_type = 'bank' THEN COALESCE(b._company_name, b.对方户名, '⚠️ 数据位移(请解绑重连)')
                    WHEN n.record_type = 'invoice' AND n.source_table = 'in_invoice' THEN COALESCE(i.货物或应税劳务名称, '')
                    WHEN n.record_type = 'invoice' AND n.source_table = 'out_invoice' THEN COALESCE(o.货物或应税劳务名称, '')
                    ELSE ''
                END as name,
                CASE
                    WHEN n.record_type = 'bank' THEN COALESCE(b.摘要, '')
                    WHEN n.record_type = 'invoice' AND n.source_table = 'in_invoice' THEN COALESCE(i.规格型号, '')
                    WHEN n.record_type = 'invoice' AND n.source_table = 'out_invoice' THEN COALESCE(o.规格型号, '')
                    ELSE ''
                END as detail,
                CASE
                    WHEN n.record_type = 'bank' THEN COALESCE(b._amount, '')
                    WHEN n.record_type = 'invoice' AND n.source_table = 'in_invoice' THEN COALESCE(i.金额, '')
                    WHEN n.record_type = 'invoice' AND n.source_table = 'out_invoice' THEN COALESCE(o.金额, '')
                    ELSE ''
                END as amount
            FROM no_reconciliation_list n
            LEFT JOIN bank_flow b ON n.record_type = 'bank' AND n.record_id = b.rowid
            LEFT JOIN in_invoice i ON n.record_type = 'invoice' AND n.source_table = 'in_invoice' AND n.record_id = i.rowid
            LEFT JOIN out_invoice o ON n.record_type = 'invoice' AND n.source_table = 'out_invoice' AND n.record_id = o.rowid
            WHERE 1=1
        '''
        
        params = []
        if mode == 'in':
            query += " AND (n.mode = 'in' OR n.record_type = 'bank')"
        elif mode == 'out':
            query += " AND (n.mode = 'out' OR n.record_type = 'bank')"
        
        query += " ORDER BY n.created_at DESC"
        
        df = pd.read_sql(query, conn, params=params)
        return jsonify({'success': True, 'data': df.to_dict(orient='records')})

@api_bp.route('/api/add_no_reconciliation', methods=['POST'])
@api_error_handler
def add_no_reconciliation():
    """添加记录到不对账清单"""
    data = request.json
    record_type = data.get('record_type')  # 'bank' 或 'invoice'
    record_id = data.get('record_id')
    source_table = data.get('source_table')  # 'bank_flow', 'in_invoice', 'out_invoice'
    mode = data.get('mode', '')  # 'in' 或 'out'，对于发票记录
    
    if not record_type or not record_id or not source_table:
        raise ValidationError("缺少必要参数: record_type, record_id, source_table")
    
    if record_type not in ['bank', 'invoice']:
        raise ValidationError("record_type 必须是 'bank' 或 'invoice'")
    
    if source_table not in ['bank_flow', 'in_invoice', 'out_invoice']:
        raise ValidationError("source_table 必须是 'bank_flow', 'in_invoice' 或 'out_invoice'")
    
    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        # 检查记录是否已存在
        cursor.execute(
            "SELECT id FROM no_reconciliation_list WHERE record_type = ? AND record_id = ? AND source_table = ?",
            (record_type, record_id, source_table)
        )
        if cursor.fetchone():
            return jsonify({'success': True, 'message': '记录已存在于不对账单中'})
        
        # 插入新记录
        cursor.execute(
            "INSERT INTO no_reconciliation_list (record_type, record_id, source_table, mode) VALUES (?, ?, ?, ?)",
            (record_type, record_id, source_table, mode)
        )
    
    return jsonify({'success': True, 'message': '已添加到不对账清单'})

@api_bp.route('/api/remove_no_reconciliation', methods=['POST'])
@api_error_handler
def remove_no_reconciliation():
    """从不对账清单中移除记录"""
    data = request.json
    record_type = data.get('record_type')
    record_id = data.get('record_id')
    source_table = data.get('source_table')
    
    if not record_type or not record_id or not source_table:
        raise ValidationError("缺少必要参数: record_type, record_id, source_table")
    
    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        cursor.execute(
            "DELETE FROM no_reconciliation_list WHERE record_type = ? AND record_id = ? AND source_table = ?",
            (record_type, record_id, source_table)
        )
        affected = cursor.rowcount
    
    if affected == 0:
        raise NotFoundError("未找到对应的不对账记录")
    
    return jsonify({'success': True, 'message': '已从不对账清单中移除'})

# ─── View 页面列可见性配置 ────────────────────────────────────

def _ensure_view_column_config_table(cursor):
    """确保 view_column_config 表存在"""
    cursor.execute('''CREATE TABLE IF NOT EXISTS view_column_config (
                      table_name TEXT PRIMARY KEY,
                      hidden_columns TEXT NOT NULL DEFAULT '["id"]',
                      updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')

@api_bp.route('/api/view_column_config/<table_name>')
@api_error_handler
def get_view_column_config(table_name):
    """获取某张表的列可见性配置"""
    if not is_safe_table_name(table_name):
        raise ValidationError(f"非法表名: {table_name}")
    
    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_view_column_config_table(cursor)
        cursor.execute('SELECT hidden_columns FROM view_column_config WHERE table_name = ?', (table_name,))
        row = cursor.fetchone()
        if row:
            hidden = json.loads(row[0])
        else:
            hidden = ['id']  # 默认只隐藏 id 列
    return jsonify({'success': True, 'hidden_columns': hidden})

@api_bp.route('/api/save_view_column_config', methods=['POST'])
@api_error_handler
def save_view_column_config():
    """保存某张表的列可见性配置"""
    data = request.json
    table_name = data.get('table_name')
    hidden_columns = data.get('hidden_columns')
    
    if not table_name:
        raise ValidationError("缺少必要参数: table_name")
    if not is_safe_table_name(table_name):
        raise ValidationError(f"非法表名: {table_name}")
    if not isinstance(hidden_columns, list):
        raise ValidationError("hidden_columns 必须是数组")
    
    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_view_column_config_table(cursor)
        cursor.execute(
            'INSERT OR REPLACE INTO view_column_config (table_name, hidden_columns, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)',
            (table_name, json.dumps(hidden_columns, ensure_ascii=False))
        )
    return jsonify({'success': True, 'message': '列可见性配置已保存'})

# ──── 进销项对账台 API ────────────────────────────────────────

def _ensure_invoice_matched_links_table(cursor):
    """确保 invoice_matched_links 表存在"""
    cursor.execute('''CREATE TABLE IF NOT EXISTS invoice_matched_links (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      in_invoice_rowid INTEGER NOT NULL,
                      out_invoice_rowid INTEGER NOT NULL,
                      match_type TEXT DEFAULT 'magnetic',
                      created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                      UNIQUE(in_invoice_rowid, out_invoice_rowid))''')

@api_bp.route('/api/get_invoice_norec_data/<side>')
@api_error_handler
def get_invoice_norec_data(side):
    """获取持久化清单中的进项或销项发票数据（已与银行流水对账，排除已在 invoice_matched_links 中绑定的）"""
    if side not in ('in', 'out'):
        raise ValidationError("side 必须是 'in' 或 'out'")

    source_table = 'in_invoice' if side == 'in' else 'out_invoice'
    invoice_type = side

    with db_connection() as conn:
        # 查询已在 matched_links 持久化清单中的发票（已与银行流水对账），排除已在进销项对账中绑定的
        match_col = 'in_invoice_rowid' if side == 'in' else 'out_invoice_rowid'
        query = f'''
            SELECT DISTINCT 
                t.rowid as id, 
                t.*,
                mc.merge_id,
                mc.card_ids,
                CASE WHEN mc.merge_id IS NOT NULL THEN 1 ELSE 0 END as is_merged
            FROM "{source_table}" t
            INNER JOIN matched_links ml
                ON ml.invoice_rowid = t.rowid
                AND ml.invoice_type = '{invoice_type}'
            LEFT JOIN merged_cards mc
                ON ',' || mc.card_ids || ',' LIKE '%,' || CAST(t.rowid AS TEXT) || ',%'
                AND mc.source_table = '{source_table}'
            WHERE NOT EXISTS (
                SELECT 1 FROM invoice_matched_links iml
                WHERE iml.{match_col} = t.rowid
            )
        '''
        df = safe_read_sql(query, conn)
        return jsonify({
            'success': True,
            'columns': list(df.columns),
            'data': df.to_dict(orient='records')
        })

@api_bp.route('/api/save_invoice_match', methods=['POST'])
@api_error_handler
def save_invoice_match():
    """保存进销项对账关系"""
    data = request.json
    in_id = data.get('in_id')
    out_id = data.get('out_id')

    if not in_id or not out_id:
        raise ValidationError("缺少必要参数: in_id 和 out_id")

    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_invoice_matched_links_table(cursor)
        # 校验进项发票存在
        cursor.execute("SELECT COUNT(*) FROM in_invoice WHERE rowid = ?", (str(in_id),))
        if cursor.fetchone()[0] == 0:
            raise ValidationError(f"进项发票记录不存在: {in_id}")
        # 校验销项发票存在
        cursor.execute("SELECT COUNT(*) FROM out_invoice WHERE rowid = ?", (str(out_id),))
        if cursor.fetchone()[0] == 0:
            raise ValidationError(f"销项发票记录不存在: {out_id}")
        # 检查重复
        cursor.execute(
            "SELECT COUNT(*) FROM invoice_matched_links WHERE in_invoice_rowid = ? AND out_invoice_rowid = ?",
            (str(in_id), str(out_id))
        )
        if cursor.fetchone()[0] > 0:
            return jsonify({'success': True, 'message': '关联已存在'})
        # 插入
        cursor.execute(
            "INSERT INTO invoice_matched_links (in_invoice_rowid, out_invoice_rowid, match_type) VALUES (?, ?, 'magnetic')",
            (str(in_id), str(out_id))
        )
    return jsonify({'success': True, 'message': '进销项关联已保存'})

@api_bp.route('/api/unbind_invoice_match', methods=['POST'])
@api_error_handler
def unbind_invoice_match():
    """解除进销项对账关联"""
    data = request.json
    in_id = data.get('in_id')
    out_id = data.get('out_id')

    if not in_id or not out_id:
        raise ValidationError("缺少必要参数: in_id 和 out_id")

    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_invoice_matched_links_table(cursor)
        cursor.execute(
            "DELETE FROM invoice_matched_links WHERE in_invoice_rowid = ? AND out_invoice_rowid = ?",
            (str(in_id), str(out_id))
        )
        if cursor.rowcount == 0:
            raise NotFoundError("未找到匹配的绑定关系")
    return jsonify({'success': True, 'message': '进销项关联已解除'})

@api_bp.route('/api/get_invoice_matches')
@api_error_handler
def get_invoice_matches():
    """获取进销项对账清单"""
    with db_connection() as conn:
        query = '''
            SELECT
                iml.id as match_id,
                iml.in_invoice_rowid,
                iml.out_invoice_rowid,
                COALESCE(i.销方名称, '未知单位') as in_company,
                COALESCE(i.金额, 0) as in_amount,
                COALESCE(i.开票日期, '-') as in_date,
                COALESCE(i.货物或应税劳务名称, '-') as in_product,
                COALESCE(o.购买方名称, '未知单位') as out_company,
                COALESCE(o.金额, 0) as out_amount,
                COALESCE(o.开票日期, '-') as out_date,
                COALESCE(o.货物或应税劳务名称, '-') as out_product,
                iml.created_at
            FROM invoice_matched_links iml
            LEFT JOIN in_invoice i ON iml.in_invoice_rowid = i.rowid
            LEFT JOIN out_invoice o ON iml.out_invoice_rowid = o.rowid
            ORDER BY iml.created_at DESC
        '''
        df = safe_read_sql(query, conn)
        return jsonify({'success': True, 'data': df.to_dict(orient='records')})

@api_bp.route('/api/get_invoice_match_suggestions')
@api_error_handler
def get_invoice_match_suggestions():
    """推荐进销项关联配对（基于产品名、公司名、金额多轮匹配）"""
    with db_connection() as conn:
        # 读取持久化清单（matched_links）中的进项和销项发票
        in_query = '''
            SELECT DISTINCT t.rowid as id, t.*
            FROM in_invoice t
            INNER JOIN matched_links ml
                ON ml.invoice_rowid = t.rowid AND ml.invoice_type = 'in'
            WHERE NOT EXISTS (
                SELECT 1 FROM invoice_matched_links iml WHERE iml.in_invoice_rowid = t.rowid
            )
        '''
        out_query = '''
            SELECT DISTINCT t.rowid as id, t.*
            FROM out_invoice t
            INNER JOIN matched_links ml
                ON ml.invoice_rowid = t.rowid AND ml.invoice_type = 'out'
            WHERE NOT EXISTS (
                SELECT 1 FROM invoice_matched_links iml WHERE iml.out_invoice_rowid = t.rowid
            )
        '''
        in_df = safe_read_sql(in_query, conn)
        out_df = safe_read_sql(out_query, conn)

        if in_df.empty or out_df.empty:
            return jsonify({'success': True, 'suggestions': []})

        def get_in_info(row):
            name = ''
            for col in ['销方名称', '销售方名称', '_company_name']:
                if col in row.index:
                    v = row[col]
                    if pd.notna(v) and str(v).strip() and str(v) not in ('nan', 'None'):
                        name = str(v).strip()
                        break
            product = ''
            for col in ['货物或应税劳务名称', '产品名称']:
                if col in row.index:
                    v = row[col]
                    if pd.notna(v) and str(v).strip() and str(v) not in ('nan', 'None'):
                        product = str(v).strip()
                        break
            amt = 0.0
            for col in ['金额', '_amount', '价税合计']:
                if col in row.index:
                    try:
                        amt = abs(float(str(row[col]).replace(',', '')))
                        if amt > 0:
                            break
                    except (ValueError, TypeError):
                        pass
            return name, product, amt

        def get_out_info(row):
            name = ''
            for col in ['购买方名称', '销方名称', '_company_name']:
                if col in row.index:
                    v = row[col]
                    if pd.notna(v) and str(v).strip() and str(v) not in ('nan', 'None'):
                        name = str(v).strip()
                        break
            product = ''
            for col in ['货物或应税劳务名称', '产品名称']:
                if col in row.index:
                    v = row[col]
                    if pd.notna(v) and str(v).strip() and str(v) not in ('nan', 'None'):
                        product = str(v).strip()
                        break
            amt = 0.0
            for col in ['金额', '_amount', '价税合计']:
                if col in row.index:
                    try:
                        amt = abs(float(str(row[col]).replace(',', '')))
                        if amt > 0:
                            break
                    except (ValueError, TypeError):
                        pass
            return name, product, amt

        # 预处理
        in_items = []
        for _, row in in_df.iterrows():
            name, product, amt = get_in_info(row)
            in_items.append({'id': str(row['id']), 'name': name, 'product': product, 'amount': amt})

        out_items = []
        for _, row in out_df.iterrows():
            name, product, amt = get_out_info(row)
            out_items.append({'id': str(row['id']), 'name': name, 'product': product, 'amount': amt})

        TAX_RATES = [0.13, 0.09, 0.06, 0.03, 0.01]
        suggestions = []
        used_in = set()
        used_out = set()

        # 第1轮: 产品名+金额完全匹配 (high)
        for a in in_items:
            if a['id'] in used_in:
                continue
            for b in out_items:
                if b['id'] in used_out:
                    continue
                if (a['product'] and b['product'] and a['product'] == b['product']
                        and abs(a['amount'] - b['amount']) < 0.01 and a['amount'] > 0):
                    suggestions.append({
                        'in_id': a['id'], 'out_id': b['id'],
                        'confidence': 'high',
                        'reason': f"产品名+金额完全匹配 ({a['product'][:20]} / ¥{a['amount']:.2f})"
                    })
                    used_in.add(a['id'])
                    used_out.add(b['id'])
                    break

        # 第2轮: 金额完全匹配+公司名包含 (medium)
        for a in in_items:
            if a['id'] in used_in:
                continue
            for b in out_items:
                if b['id'] in used_out:
                    continue
                name_match = (a['name'] and b['name']
                              and a['name'] != '未知单位' and b['name'] != '未知单位'
                              and (a['name'] in b['name'] or b['name'] in a['name']))
                if name_match and abs(a['amount'] - b['amount']) < 0.01 and a['amount'] > 0:
                    suggestions.append({
                        'in_id': a['id'], 'out_id': b['id'],
                        'confidence': 'medium',
                        'reason': f"公司名包含+金额匹配 (¥{a['amount']:.2f})"
                    })
                    used_in.add(a['id'])
                    used_out.add(b['id'])
                    break

        # 第3轮: 产品名包含+金额含税换算 (low)
        for a in in_items:
            if a['id'] in used_in:
                continue
            for b in out_items:
                if b['id'] in used_out:
                    continue
                product_match = (a['product'] and b['product']
                                 and (a['product'] in b['product'] or b['product'] in a['product']))
                if product_match and a['amount'] > 0 and b['amount'] > 0:
                    matched = abs(a['amount'] - b['amount']) < 0.01
                    if not matched:
                        for rate in TAX_RATES:
                            if abs(a['amount'] - b['amount'] * (1 + rate)) < 0.01:
                                matched = True
                                break
                            if abs(b['amount'] - a['amount'] * (1 + rate)) < 0.01:
                                matched = True
                                break
                    if matched:
                        suggestions.append({
                            'in_id': a['id'], 'out_id': b['id'],
                            'confidence': 'low',
                            'reason': f"产品名近似+金额匹配"
                        })
                        used_in.add(a['id'])
                        used_out.add(b['id'])
                        break

        return jsonify({'success': True, 'suggestions': suggestions})

# ─── 财务数据仪表板 API ────────────────────────────────────────

def _load_kp_param_map(cursor):
    """{project_id: 分成参数}，供大盘/大盘明细传给 plk.calc_profit_split。

    字段名与 project_context 一致；新增列在旧库可能不存在，逐级降级到旧列集合，
    保证至少关键人比例/金额与销售代表比例可用，查询彻底失败时返回空字典。
    """
    full_cols = ['key_person_ratio', 'key_person_amount', 'key_person_passthrough_rate',
                 'key_person2_ratio', 'key_person2_amount', 'key_person2_passthrough_rate',
                 'key_person3_ratio', 'key_person3_amount', 'key_person3_passthrough_rate',
                 'sales_rep_bonus_rate', 'sales_rep_vat_rate',
                 'is_passthrough', 'passthrough_rate', 'passthrough_amount',
                 'key_person1_calc_base', 'key_person2_calc_base', 'key_person3_calc_base']
    text_cols = {'key_person1_calc_base', 'key_person2_calc_base', 'key_person3_calc_base'}
    try:
        cursor.execute('PRAGMA table_info(project_context)')
        existing = {r[1] for r in cursor.fetchall()}
        cols = [c for c in full_cols if c in existing]
        if not cols:
            return {}
        cursor.execute('SELECT project_id, ' + ', '.join(cols) + ' FROM project_context')
        result = {}
        for row in cursor.fetchall():
            item = {}
            for c, v in zip(cols, row[1:]):
                if c in text_cols:
                    item[c] = v or 'net_profit'
                else:
                    try:
                        item[c] = float(v or 0)
                    except (TypeError, ValueError):
                        item[c] = 0.0
            result[row[0]] = item
        return result
    except Exception:
        return {}


@api_bp.route('/api/dashboard/summary', methods=['GET'])
@api_error_handler
def get_dashboard_summary():
    """
    仪表板汇总数据。
    支持 ?start_date=YYYY-MM-DD&end_date=YYYY-MM-DD 时间范围过滤。
    过滤逻辑：发票日期（开票日期 / 发票日期列）落在 [start_date, end_date] 内的卡片才计入金额。
    日期参数缺省时统计全部数据（与原逻辑一致）。

    服务项目汇总卡片额外支持 ?year=YYYY&months=1,2,3 —— 该卡片数据源
    project_context 用的是 reconciliation_year / reconciliation_month（对账期间文本列），
    不是发票日期，因此单独用 year/months 精确匹配，而不是复用 start_date/end_date
    的日期范围近似（多选不连续月份时日期范围会误包含中间月份）。
    """
    from flask import request as _req
    start_date = _req.args.get('start_date', '').strip()   # YYYY-MM-DD
    end_date   = _req.args.get('end_date',   '').strip()   # YYYY-MM-DD
    company    = _req.args.get('company',    'all').strip() # all | <主体代号>
    filter_year   = _req.args.get('year',   '').strip()     # YYYY，仅用于"服务项目汇总"卡片
    filter_months = _req.args.get('months', '').strip()     # 逗号分隔月份，如 "1,2,3"，同上
    # 集团合并抵消（剔除跨主体内部往来）：显式传 consolidate=1/0 优先；
    # 未传时「全部主体」默认开启，单主体视图默认关闭（保持各自法定单边口径）。
    _consolidate_arg = _req.args.get('consolidate', '').strip().lower()
    if _consolidate_arg in ('1', 'true', 'on', 'yes'):
        consolidate = True
    elif _consolidate_arg in ('0', 'false', 'off', 'no'):
        consolidate = False
    else:
        consolidate = (company == 'all')

    # ── 公司过滤 SQL 片段（基于 _source 字段）──────────────────
    # 默认主体：_source 为空或等于其代号；其它主体：_source 精确等于代号（见 source_clause）
    # all：   无过滤
    def _company_filter_sql(has_source_col, alias=''):
        """返回 WHERE 子句片段（不含 WHERE/AND 关键字），alias 为表别名前缀。"""
        prefix = f'"{alias}".' if alias else ''
        if not has_source_col or company == 'all':
            return '1=1'
        return source_clause(company, f'{prefix}"_source"')

    with db_connection() as conn:
        cursor = conn.cursor()

        # ── 表存在检查 ──────────────────────────────────────────
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='project_master'")
        if not cursor.fetchone():
            return jsonify({'success': True, 'data': {
                'pending_payment':  {'amount': 0, 'count': 0, 'filter_link': '/project_canvas?filter=unpaid'},
                'uncollected':      {'amount': 0, 'count': 0, 'filter_link': '/project_canvas?filter=uncollected'},
                'owe_invoice':      {'amount': 0, 'count': 0, 'filter_link': '/project_canvas?filter=owe_invoice'},
                'pending_issue':    {'amount': 0, 'count': 0, 'filter_link': '/project_canvas?filter=pending_issue'},
                'service_project_summary': {'amount': 0, 'count': 0, 'filter_link': '/project_canvas?filter=service_project'},
                'recent_slots': [], 'total_projects': 0, 'completed_projects': 0,
                # 兼容旧字段名（前端渐进迁移期）
                'amount_to_pay': 0, 'uncollected_revenue': 0,
                'missing_in_invoices': 0, 'missing_in_invoice_amount': 0,
                'pending_out_invoices': 0, 'pending_out_invoice_amount': 0,
                'overview_metrics': {
                    'sales_contract_total': 0, 'sales_received_total': 0,
                'sales_uncollected_total': 0, 'gross_profit_total': 0, 'net_profit_total': 0,
                'purchase_contract_total': 0, 'purchase_paid_total': 0,
                'purchase_payable_total': 0, 'vat_grand_total': 0,
                'passthrough_total': 0, 'key_person_profit_total': 0,
                'salary_purchase_total': 0, 'admin_purchase_total': 0,
                'finance_fee_purchase_total': 0, 'tax_planning_purchase_total': 0,
                },
            }})

        # ── 动态获取发票表的价税合计列名 ───────────────────────────────────
        def _get_amount_col(table_name):
            """按优先级返回存在的金额列名，兼容不同导入格式"""
            try:
                cursor.execute(f'PRAGMA table_info("{table_name}")')
                cols = {row[1] for row in cursor.fetchall()}
                for candidate in ('价税合计', '税价合计', '合计金额', 'amount'):
                    if candidate in cols:
                        return candidate
            except Exception:
                pass
            return '价税合计'  # fallback

        in_amt_col  = _get_amount_col('in_invoice')
        out_amt_col = _get_amount_col('out_invoice')

        # ── 发票表日期列缓存（避免重复 PRAGMA）──────────────────
        _date_col_cache = {}
        def _get_date_col(table_name):
            if table_name in _date_col_cache:
                return _date_col_cache[table_name]
            try:
                cursor.execute(f'PRAGMA table_info("{table_name}")')
                cols = {row[1] for row in cursor.fetchall()}
                col = next((c for c in ('开票日期', '发票日期', 'invoice_date', '交易时间', '记账日期') if c in cols), None)
            except Exception:
                col = None
            _date_col_cache[table_name] = col
            return col

        # ── 通用卡槽金额解析（支持拆分卡片 _split_ + 日期过滤）──
        def _parse_slot_amount(slot_value, table_name, amount_col, apply_date_filter=True):
            """解析卡槽字符串，累加该槽所有卡片金额。
            当 apply_date_filter=True 且 start_date / end_date 存在时，仅累加日期范围内的卡片。
            支持 _split_ 子卡片（子卡片不受日期过滤，沿用父卡片逻辑）。

            apply_date_filter=False 用于"该卡槽已是明确匹配到项目的锚点记录"场景
            （例如"服务项目汇总"卡片在 project_context.sales_contract 未填写时，
            回退取该项目已关联的销项发票金额——发票已经通过卡槽显式匹配到这个
            项目，不应再因为发票开票日期落在筛选范围之外而被过滤成 0）。
            """
            if not slot_value or ':' not in slot_value:
                return 0.0, []
            import json as _json
            total    = 0.0
            card_ids = []

            # 构建日期过滤 SQL 片段
            date_col = _get_date_col(table_name) if (apply_date_filter and (start_date or end_date)) else None
            date_clauses = []
            date_params  = []
            if apply_date_filter and date_col and start_date:
                date_clauses.append(f"REPLACE(\"{date_col}\", '/', '-') >= ?")
                date_params.append(start_date)
            if apply_date_filter and date_col and end_date:
                date_clauses.append(f"REPLACE(\"{date_col}\", '/', '-') <= ?")
                date_params.append(end_date + ' 23:59:59')

            for entry in slot_value.split(','):
                parts = entry.strip().split(':', 1)
                if len(parts) < 2:
                    continue
                tbl, cid = parts[0].strip(), parts[1].strip()
                if tbl != table_name:
                    continue
                card_ids.append(cid)
                if '_split_' in str(cid):
                    try:
                        orig_id, split_idx = str(cid).rsplit('_split_', 1)
                        cursor.execute(
                            'SELECT splits_data FROM card_splits WHERE original_card_id=? ORDER BY created_at DESC LIMIT 1',
                            (orig_id,)
                        )
                        sr = cursor.fetchone()
                        if sr:
                            splits_list = _json.loads(sr[0])
                            matched = next((s for s in splits_list if int(s.get('index', 0)) == int(split_idx)), None)
                            if matched:
                                total += _ccy_to_cny(cursor, table_name, orig_id, abs(float(matched.get('amount', 0))))
                    except Exception:
                        pass
                else:
                    try:
                        # 探测该表是否有 _source 列（缓存避免重复 PRAGMA）
                        if table_name not in _date_col_cache.get('__src_check__', {}):
                            cursor.execute(f'PRAGMA table_info("{table_name}")')
                            _has_src = '_source' in {r[1] for r in cursor.fetchall()}
                            if '__src_check__' not in _date_col_cache:
                                _date_col_cache['__src_check__'] = {}
                            _date_col_cache['__src_check__'][table_name] = _has_src
                        has_src = _date_col_cache['__src_check__'].get(table_name, False)
                        company_clause = _company_filter_sql(has_src)

                        all_clauses = [company_clause] + date_clauses
                        where = ' AND '.join(all_clauses)
                        sql = f'SELECT "{amount_col}" FROM "{table_name}" WHERE rowid=? AND {where}'
                        cursor.execute(sql, [cid] + date_params)
                        row = cursor.fetchone()
                        if row and row[0] is not None:
                            total += _ccy_to_cny(cursor, table_name, cid, abs(parse_amount_str(row[0])))
                    except Exception:
                        pass
            return round(total, 2), card_ids

        # bank_flow 表元数据缓存（日期列 + 是否具备 _source 主体列），避免重复 PRAGMA
        _bank_meta_cache = {}
        def _get_bank_meta():
            if _bank_meta_cache:
                return _bank_meta_cache
            try:
                cursor.execute('PRAGMA table_info("bank_flow")')
                cols = {row[1] for row in cursor.fetchall()}
            except Exception:
                cols = set()
            _bank_meta_cache['date_col']   = next((c for c in ('记账日期', '交易时间') if c in cols), None)
            _bank_meta_cache['has_source'] = '_source' in cols
            _bank_meta_cache['debit_cols']  = [c for c in ('借方发生额(支取)', '借方发生额（支取）', '借方发生额') if c in cols]
            _bank_meta_cache['credit_cols'] = [c for c in ('贷方发生额(收入)', '贷方发生额（收入）', '贷方发生额') if c in cols]
            return _bank_meta_cache

        def _parse_bank_amount(slot_value, direction='pay', apply_date_filter=True):
            """解析银行流水卡槽，direction='pay'取借方，'recv'取贷方，支持 _split_。
            与 _parse_slot_amount 保持一致的过滤语义：
              - apply_date_filter=True 且 start_date / end_date 存在时，仅累加日期范围内的流水；
              - company != 'all' 且表存在 _source 列时，仅累加匹配主体的流水（始终生效）。

            apply_date_filter 语义说明（修复"已收银行流水显示为 ¥0.00"问题的核心）：
            卡槽里的 rowid 是人工/系统已经明确匹配（链接）到该项目的银行流水记录，
            一旦匹配成立，这笔款项就是该发票的实际结算证据，不应该因为记账日期
            与发票开具日期分处不同自然月（例如发票 6 月开出、款项 5 月底或 7 月初
            到账）而被日期范围过滤掉、进而被误判为"未回款/未付款"。
            因此调用方需要按"银行流水在这张卡片里扮演什么角色"区分两种用法：
              - 作为发票的"结算对方"金额（如待付款用已付款冲抵进项发票、
                销售未回款用已收流水冲抵销项发票）：应传 apply_date_filter=False，
                只要匹配关系存在就全额计入，不受日期范围限制；
              - 作为卡片本身的"锚点"金额（如上家欠票用付款流水本身判断是否
                属于当期、待开票用收款流水本身判断是否属于当期）：应保留
                apply_date_filter=True（默认值），因为此时银行流水的记账日期
                才是决定该记录归属哪个期间的唯一依据。
            """
            if not slot_value or ':' not in slot_value:
                return 0.0
            import json as _json
            total = 0.0
            # 借/贷方发生额在不同批次导入的数据中列名格式不完全一致（半角/全角括号），
            # 这里按优先级取第一个真实存在且非空的候选列，避免因列名不匹配读到 NULL
            debit_candidates  = ['借方发生额(支取)', '借方发生额（支取）', '借方发生额']
            credit_candidates = ['贷方发生额(收入)', '贷方发生额（收入）', '贷方发生额']

            meta = _get_bank_meta()
            date_col, has_source = meta['date_col'], meta['has_source']
            debit_cols  = meta['debit_cols']  or debit_candidates
            credit_cols = meta['credit_cols'] or credit_candidates
            select_cols = list(dict.fromkeys(debit_cols + credit_cols))  # 去重保序

            date_clauses = []
            date_params  = []
            if apply_date_filter and date_col and start_date:
                date_clauses.append(f"REPLACE(\"{date_col}\", '/', '-') >= ?")
                date_params.append(start_date)
            if apply_date_filter and date_col and end_date:
                date_clauses.append(f"REPLACE(\"{date_col}\", '/', '-') <= ?")
                date_params.append(end_date + ' 23:59:59')
            company_clause = _company_filter_sql(has_source)

            for entry in slot_value.split(','):
                parts = entry.strip().split(':', 1)
                if len(parts) < 2:
                    continue
                tbl, cid = parts[0].strip(), parts[1].strip()
                if tbl != 'bank_flow':
                    continue
                if '_split_' in str(cid):
                    # 拆分子卡片沿用父卡片逻辑，不做日期/主体过滤（与发票拆分卡片行为一致）
                    try:
                        orig_id, split_idx = str(cid).rsplit('_split_', 1)
                        cursor.execute(
                            'SELECT splits_data FROM card_splits WHERE original_card_id=? ORDER BY created_at DESC LIMIT 1',
                            (orig_id,)
                        )
                        sr = cursor.fetchone()
                        if sr:
                            splits_list = _json.loads(sr[0])
                            matched = next((s for s in splits_list if int(s.get('index', 0)) == int(split_idx)), None)
                            if matched:
                                total += _ccy_to_cny(cursor, 'bank_flow', orig_id, abs(parse_amount_str(matched.get('amount', 0))))
                    except Exception:
                        pass
                else:
                    try:
                        all_clauses = [company_clause] + date_clauses
                        where = ' AND '.join(all_clauses)
                        col_list_sql = ', '.join(f'"{c}"' for c in select_cols)
                        sql = f'SELECT {col_list_sql} FROM bank_flow WHERE rowid=? AND {where}'
                        cursor.execute(sql, [cid] + date_params)
                        row = cursor.fetchone()
                        if row:
                            col_idx = {c: i for i, c in enumerate(select_cols)}
                            def _first_nonzero(cols):
                                for c in cols:
                                    v = parse_amount_str(row[col_idx[c]])
                                    if v != 0:
                                        return v
                                return 0.0
                            debit_val  = _first_nonzero(debit_cols)
                            credit_val = _first_nonzero(credit_cols)
                            if direction == 'pay':
                                # 借方为 0 时 fallback 贷方（部分银行格式相反）
                                total += _ccy_to_cny(cursor, 'bank_flow', cid, debit_val if debit_val > 0 else abs(credit_val))
                            else:
                                total += _ccy_to_cny(cursor, 'bank_flow', cid, credit_val if credit_val > 0 else abs(debit_val))
                    except Exception:
                        pass
            return round(total, 2)

        # ── 税额列名缓存（探测 in_invoice/out_invoice 是否有税额列）────
        # 与 _sum_tax_col（第 3024 行，用于税务监控卡片的全表口径）保持一致的
        # 候选优先级：税额 → 合计税额 → tax_amount；没有税额列的历史数据
        # （如样例库里只有"价税合计"字段的进销项发票表）安全返回 0，不抛错。
        _tax_col_cache = {}
        def _get_tax_col(table_name):
            if table_name in _tax_col_cache:
                return _tax_col_cache[table_name]
            try:
                cursor.execute(f'PRAGMA table_info("{table_name}")')
                cols = {row[1] for row in cursor.fetchall()}
                col = next((c for c in ('税额', '合计税额', 'tax_amount') if c in cols), None)
            except Exception:
                col = None
            _tax_col_cache[table_name] = col
            return col

        def _parse_slot_tax_amount(slot_value, table_name):
            """按卡槽逐张累加进/销项发票的税额（用于"增值税汇总"与"纯利润"两张
            大盘卡片），过滤语义与 _parse_slot_amount 完全一致（日期范围 +
            主体过滤 + _split_ 拆分卡片），只是取的列不同。该表没有税额列时
            直接返回 0，不影响其余卡片渲染。
            """
            tax_col = _get_tax_col(table_name)
            if not tax_col:
                return 0.0
            amt, _ = _parse_slot_amount(slot_value, table_name, tax_col, apply_date_filter=True)
            return amt

        # ── 结算金额解析（银行流水 + 现金记录）───────────────────────
        # 现有 _parse_bank_amount 只处理卡槽里 tbl=='bank_flow' 的条目，
        # 卡槽字符串里混有 tbl=='cash_flow' 的条目（现金收付款）会被静默丢弃，
        # 导致"销售实收总额/采购实付总额"两张大盘卡片漏算现金记录。这里补一个
        # 同时处理两种表的结算口径，仅用于本次新增的大盘卡片，不改动
        # pending_payment/uncollected 两张卡片已有的 _parse_bank_amount 调用
        # （避免影响已上线且用户已验证过的既有口径）。
        def _parse_settlement_amount(slot_value, direction='pay'):
            """direction='pay' 累加支出方向（采购实付），'recv' 累加收入方向
            （销售实收）。不做日期过滤——与 bp_amt_settled/br_amt_settled 的
            "结算对方"语义一致：卡槽里的记录已经是人工/系统明确匹配到该项目的
            结算证据，只要匹配关系存在就全额计入，不受筛选/日期范围影响。
            """
            bank_total = _parse_bank_amount(slot_value, direction=direction, apply_date_filter=False)
            cash_total = 0.0
            if slot_value and ':' in slot_value:
                import json as _json
                cash_direction = '支出' if direction == 'pay' else '收入'
                for entry in slot_value.split(','):
                    parts = entry.strip().split(':', 1)
                    if len(parts) < 2:
                        continue
                    tbl, cid = parts[0].strip(), parts[1].strip()
                    if tbl != 'cash_flow':
                        continue
                    if '_split_' in str(cid):
                        try:
                            orig_id, split_idx = str(cid).rsplit('_split_', 1)
                            cursor.execute(
                                'SELECT splits_data FROM card_splits WHERE original_card_id=? ORDER BY created_at DESC LIMIT 1',
                                (orig_id,)
                            )
                            sr = cursor.fetchone()
                            if sr:
                                splits_list = _json.loads(sr[0])
                                matched = next((s for s in splits_list if int(s.get('index', 0)) == int(split_idx)), None)
                                if matched:
                                    cash_total += _ccy_to_cny(cursor, 'cash_flow', orig_id, abs(parse_amount_str(matched.get('amount', 0))))
                        except Exception:
                            pass
                    else:
                        try:
                            cursor.execute(
                                'SELECT amount FROM cash_flow WHERE id=? AND direction=?',
                                (cid, cash_direction)
                            )
                            row = cursor.fetchone()
                            if row and row[0] is not None:
                                cash_total += _ccy_to_cny(cursor, 'cash_flow', cid, abs(parse_amount_str(row[0])))
                        except Exception:
                            pass
            return round(bank_total + cash_total, 2)

        # ── 读取项目（数据隔离 + 主体筛选）────────────────────────
        # 数据隔离：sales 角色仅统计自己名下的项目，admin/finance 统计全局数据
        # 主体筛选：project_master.source 是项目自身的公司归属列（空值归默认主体）；
        # 此前该查询完全没有按 company 过滤，导致"项目总数/已完成/完成率"三个
        # 顶部指标在切换主体时纹丝不动——这里补齐 source 过滤，
        # 使其与其他卡片一样随主体切换联动。
        # 注：completion_rate 是项目级静态属性、不绑定具体某个月份，因此这三个
        # 指标按设计仅随【主体】筛选联动，不随【年份/季度/月份】联动
        # （其含义是"当前主体范围内的项目总览"，而非某一期间的发生额）。
        pm_cols_all = {row[1] for row in cursor.execute('PRAGMA table_info("project_master")').fetchall()}
        _has_pm_source = 'source' in pm_cols_all

        _pm_where = []
        _pm_params = []
        if get_current_role() == 'sales':
            _pm_where.append('owner_id = ?')
            _pm_params.append(get_current_user_id())
        if _has_pm_source and company != 'all':
            _pm_where.append(source_clause(company, 'source'))
        _pm_where_sql = ('WHERE ' + ' AND '.join(_pm_where)) if _pm_where else ''

        cursor.execute(f'''
            SELECT id, project_name,
                   slot_bank_pay, slot_in_invoice,
                   slot_out_invoice, slot_bank_receive,
                   completion_rate, is_verified, category,
                   slot_custom_1, slot_custom_2, slot_custom_3, slot_custom_4,
                   slot_config
            FROM project_master
            {_pm_where_sql}
            ORDER BY created_at DESC
        ''', _pm_params)
        projects = cursor.fetchall()

        _orphan_entries_all = set()
        for _p in projects:
            _row_cfg = {'slot_config': _p[13]}
            _cols = _project_slot_cols(_row_cfg)
            _vals = {'slot_bank_pay': _p[2], 'slot_in_invoice': _p[3], 'slot_out_invoice': _p[4],
                     'slot_bank_receive': _p[5], 'slot_custom_1': _p[9], 'slot_custom_2': _p[10],
                     'slot_custom_3': _p[11], 'slot_custom_4': _p[12]}
            for _c in _cols:
                _orphan_entries_all.update(_split_slot_entries(_vals.get(_c)))
        _orphan_missing_all = _find_missing_entries(cursor, _orphan_entries_all) if _orphan_entries_all else set()

        # ── 项目合同金额字典（project_context.sales_contract / purchase_contract）──
        # 这两个字段是手工录入的权威合同金额，与"服务项目汇总"卡片的取值口径
        # 完全一致（第 2360 行注释）。project_context 表若不存在（全新空库）时
        # 安全降级为空字典，8 张大盘卡片里涉及合同金额的部分按 0 处理，不抛错。
        _pm_contract_map = {}
        try:
            cursor.execute('SELECT project_id, sales_contract, purchase_contract FROM project_context')
            for _cpid, _csales, _cpurchase in cursor.fetchall():
                _pm_contract_map[_cpid] = (float(_csales or 0), float(_cpurchase or 0))
        except Exception:
            _pm_contract_map = {}

        # ── 关键人/销售代表分成参数字典（与《财务留档报表》net_profit 口径
        # 完全一致的原始比例/固定额字段），用于本区块"纯利润总计"及新增的
        # "过单留点/关键人分润"两张专项卡片，逐项目重算 kp1/kp2/kp3_pretax。
        # 表或字段不存在时安全降级为空字典，相关卡片按 0 处理，不抛错。
        _pm_kp_map = _load_kp_param_map(cursor)

        # 聚合变量
        pending_payment_amount = 0.0
        pending_payment_count  = 0
        pending_payment_ids    = []

        uncollected_amount = 0.0
        uncollected_count  = 0
        uncollected_ids    = []

        owe_invoice_amount = 0.0
        owe_invoice_count  = 0
        owe_invoice_ids    = []

        pending_issue_amount = 0.0
        pending_issue_count  = 0
        pending_issue_ids    = []

        recent_slots      = []
        total_projects    = len(projects)
        completed_projects = 0

        # ── 企业整体经营与资金大盘（8 张新卡片）聚合变量 ──────────────
        sales_contract_total    = 0.0
        purchase_contract_total = 0.0
        sales_received_total    = 0.0
        purchase_paid_total     = 0.0
        # 毛利润总计：Σ 主营业务项目（category 不属于工资/办公/财务费用/税收
        # 筹划 4 类纯支出分类）的 (销售合同 - 采购合同 - 增值税)。纯利润总计
        # 在主循环结束后一次性算出：毛利润 - 工资 - 办公 - 财务费用 -
        # 关键人分润 - 销售代表提成（sales_rep_bonus_total）。
        gross_profit_total       = 0.0
        net_profit_total         = 0.0
        sales_rep_bonus_total    = 0.0  # Σ 销售代表提成未税金额（sr_base），供纯利润扣减
        vat_grand_total         = 0.0
        # 销售应收款/采购应付款严禁用"大盘合同总额 - 大盘实收/实付总额"
        # 相减得出——这会让某些项目的超额回款/超额付款，把另一些项目真实存在
        # 的待收/待付差额抵消掉，导致仪表板显示的应收/应付比实际情况偏低甚至
        # 显示 ¥0.00。必须逐个项目算出 max(0, 合同 - 实收/实付) 后再累加。
        sales_pending_total     = 0.0  # Σ max(0, 单项目销售合同 - 单项目销售实收)
        purchase_pending_total  = 0.0  # Σ max(0, 单项目采购合同 - 单项目采购实付)

        # ── 新增 6 张专项汇总小卡片聚合变量 ──────────────────────────
        passthrough_total           = 0.0  # 过单留点：Σ kp1_passthrough_amt
        key_person_profit_total     = 0.0  # 关键人分润：Σ(kp1+kp2+kp3_pretax)，不含销售代表
        salary_purchase_total       = 0.0  # 工资：Σ 采购付款卡槽实际支出（category='salary'）
        admin_purchase_total        = 0.0  # 办公：Σ 采购付款卡槽实际支出（category='admin'）
        finance_fee_purchase_total  = 0.0  # 财务费用：Σ 采购付款卡槽实际支出（category='finance_fee'）
        tax_planning_purchase_total = 0.0  # 税收筹划：Σ 采购付款卡槽实际支出（category='tax_planning'）

        # ── 项目自身对账期间过滤（project_context.reconciliation_year/month）──
        # 待付款/销售未回款/上家欠票/待开票四张卡片此前只按发票/银行流水的
        # 日期落在 [start_date, end_date] 内来判定是否计入，完全没有考虑项目
        # 自己已经归属的对账期间。这会导致一个已在 5 月平账的项目，仅因为它
        # 关联的某笔发票或银行流水日期恰好落在 6 月，就被误算进 6 月的卡片
        # 和弹窗明细里（例如"和融期货宝兰德 [2026-05]"出现在 6 月弹窗中）。
        # 规则与"服务项目汇总"卡片保持一致：优先用 year/months 精确匹配，
        # 未提供 months 时按年份匹配；未提供 year 时回退到 start_date 的年份
        # 近似匹配。项目完全没有填写对账期间时不做任何排除，回退到原有的
        # 发票/流水日期范围过滤（避免影响尚未填写对账期间的项目）。
        _period_active  = bool(filter_year) or bool(start_date and len(start_date) >= 4)
        _allowed_year   = filter_year if filter_year else (start_date[:4] if start_date else None)
        _allowed_months = None
        if filter_year and filter_months:
            try:
                _allowed_months = {int(m.strip()) for m in filter_months.split(',') if m.strip()}
            except ValueError:
                _allowed_months = None

        _project_periods = {}
        if _period_active:
            try:
                cursor.execute('SELECT project_id, reconciliation_year, reconciliation_month FROM project_context')
                for _pid, _ry, _rm in cursor.fetchall():
                    if _ry is None and _rm is None:
                        continue
                    _project_periods.setdefault(_pid, set()).add(
                        (str(_ry or '').strip(), str(_rm or '').strip())
                    )
            except Exception:
                _project_periods = {}

        def _project_in_period(pid):
            """项目是否属于当前请求的对账期间；无对账期间记录时不限制（回退原逻辑）。"""
            if not _period_active:
                return True
            periods = _project_periods.get(pid)
            if not periods:
                return True
            for ry, rm in periods:
                if ry != _allowed_year:
                    continue
                if _allowed_months is None:
                    return True
                try:
                    if int(rm) in _allowed_months:
                        return True
                except (ValueError, TypeError):
                    continue
            return False

        # 工资/办公/财务费用/税收筹划 4 类纯支出项目不参与【第一行/第二行】主营
        # 业务大盘（销售合同/销售实收/销售应收、采购合同/采购实付/采购应付）的
        # 累加，避免与下方专门为它们统计的 4 张专项费用卡片重复计数。放在循环
        # 外定义一次，循环体内直接复用，不必每次迭代重建这个不变的集合。
        _MAIN_FLOW_EXPENSE_EXCLUDED_CATEGORIES = {'salary', 'admin', 'finance_fee', 'tax_planning'}

        # 跨主体联动：关联关系 + 当前统计范围内的项目集合。
        # 销售侧分成基于合并利润池，只有采购侧搭档也在本次统计范围内时才并入其毛利，
        # 避免单主体视图里分成基数大于该视图自身毛利。
        _link_map = plk.get_link_map(cursor)
        _scoped_pids = {_p[0] for _p in projects if _project_in_period(_p[0])}

        for pid, pname, slot_bp, slot_in, slot_out, slot_br, comp_rate, is_verified, pm_category, \
                slot_c1, slot_c2, slot_c3, slot_c4, slot_config_raw in projects:
            # 已完结统计按"有效引用"重算，数据库里存的 completion_rate 可能含已删除记录的悬挂引用
            _eff_row = {
                'slot_config': slot_config_raw,
                'slot_bank_pay': slot_bp, 'slot_in_invoice': slot_in,
                'slot_out_invoice': slot_out, 'slot_bank_receive': slot_br,
                'slot_custom_1': slot_c1, 'slot_custom_2': slot_c2,
                'slot_custom_3': slot_c3, 'slot_custom_4': slot_c4,
            }
            if _count_effective_completion(_eff_row, _orphan_missing_all) >= 100:
                completed_projects += 1

            if not _project_in_period(pid):
                # 该项目已归属其他对账期间（如已在 5 月平账），不计入当前期间的
                # 待付款/销售未回款/上家欠票/待开票卡片，避免跨月误计。
                #
                # 工资/办公/财务费用/税收筹划这 4 张专项卡片同样必须遵守这条
                # 期间过滤：口径是"当前筛选月份/期间内的实际支出"，不是历史
                # 全量支出。此前有过一版让这 4 类脱离期间过滤、无条件累加
                # 全部记录的实现，副作用是仪表板切换到任意月份筛选后，这 4
                # 张卡片仍然纹丝不动地显示全年累计金额——这正是当前要修复的
                # Bug，因此这里不再对这 4 个分类做早退例外，与其余卡片保持
                # 同一条件。
                continue

            # 特殊项目（配置了 slot_config，如把工资拆成"个税社保/公积金/多名
            # 员工薪资"4 个采购付款卡槽）把卡片挂在 slot_custom_1~4 而不是固定
            # 的 slot_bank_pay 等 4 列，此时固定列为空、下面的金额计算会全部
            # 得到 0。这里先按 slot_config 声明的类型把同类型自定义卡槽拼接进
            # 对应固定列，之后本循环剩余部分照常使用 slot_bp/slot_in/slot_out/
            # slot_br，不需要再改动任何计算逻辑。详见 merge_custom_pay_slots。
            slot_bp, slot_in, slot_out, slot_br = merge_custom_pay_slots(
                slot_bp, slot_in, slot_out, slot_br,
                (slot_c1, slot_c2, slot_c3, slot_c4), slot_config_raw,
            )

            in_amt,  in_ids  = _parse_slot_amount(slot_in,  'in_invoice',  in_amt_col)
            out_amt, out_ids = _parse_slot_amount(slot_out, 'out_invoice', out_amt_col)
            # 银行流水按"扮演角色"分别计算两个口径（详见 _parse_bank_amount 注释）：
            #   *_settled：作为发票的结算对方金额，不做日期过滤，只要匹配关系存在
            #              就全额计入——用于"待付款/销售未回款"两张卡片的冲抵计算，
            #              避免款项到账日期与发票日期跨月导致已收/已付被误算为 0；
            #   *_anchor： 作为卡片本身的归属期间锚点，保留日期过滤——用于
            #              "上家欠票/待开票"两张卡片本身按记账日期判断当期归属。
            bp_amt_settled = _parse_bank_amount(slot_bp, direction='pay',  apply_date_filter=False)
            br_amt_settled = _parse_bank_amount(slot_br, direction='recv', apply_date_filter=False)
            bp_amt_anchor  = _parse_bank_amount(slot_bp, direction='pay',  apply_date_filter=True)
            br_amt_anchor  = _parse_bank_amount(slot_br, direction='recv', apply_date_filter=True)

            # ── 企业整体经营与资金大盘（8 张新卡片）累加 ──────────────
            # 合同金额：project_context.sales_contract / purchase_contract（手工
            # 录入的权威金额，与"财务项目汇总"卡片同一取值口径，未填写按 0 处理）。
            _ctx_sales_contract, _ctx_purchase_contract = _pm_contract_map.get(pid, (0.0, 0.0))

            # 工资/办公/财务费用/税收筹划这 4 类是纯支出的日常管理费用/税筹垫资，
            # 没有对应的销售收入，且已经在下面单独累加进各自的专项费用卡片
            # （salary_purchase_total 等）。此前【第一行/第二行】企业整体经营
            # 大盘的 sales_contract_total / purchase_contract_total /
            # sales_received_total / purchase_paid_total / sales_pending_total /
            # purchase_pending_total 六个累加器对 pm_category 没有任何过滤，
            # 把这 4 类项目的采购合同、采购实付金额被重复累加进了主营业务大盘，
            # 导致【采购合同总额】【采购实付总额】比《对账记录汇总表》里"仅看
            # 主营业务类型"筛选出的口径多出一大笔（多出的部分恰好等于工资/
            # 办公/财务费用/税收筹划 4 张专项卡片各自的合同/实付金额）——这正
            # 是当前要修复的 Bug。修复：这 4 类项目完全跳过主营业务大盘的六个
            # 累加器，只进专项卡片，两边口径不再重叠计数。
            _is_expense_only_category = pm_category in _MAIN_FLOW_EXPENSE_EXCLUDED_CATEGORIES

            # 集团合并抵消：已关联项目的内部往来额 I 同时虚增了销售侧的采购合同/采购实付
            # 与采购侧的销售合同/销售实收，开启开关后从各累加器与待收/待付中扣除。
            _my_link = _link_map.get(pid)
            _elim = (plk.consolidation_eliminations(_my_link)
                     if (consolidate and _my_link) else
                     {'sales_contract': 0.0, 'purchase_contract': 0.0,
                      'sales_received': 0.0, 'purchase_paid': 0.0})
            _elim_sales_contract    = min(_elim['sales_contract'],    _ctx_sales_contract)
            _elim_purchase_contract = min(_elim['purchase_contract'], _ctx_purchase_contract)

            # 实收/实付：银行流水 + 现金记录的结算金额（补齐 cash_flow 分支），
            # 与待付款/未回款卡片一样不做日期过滤（结算证据已明确匹配到项目）。
            _settled_recv = _parse_settlement_amount(slot_br, direction='recv')
            _settled_pay  = _parse_settlement_amount(slot_bp, direction='pay')
            _elim_sales_received = min(_elim['sales_received'], _settled_recv)
            _elim_purchase_paid  = min(_elim['purchase_paid'],  _settled_pay)

            if not _is_expense_only_category:
                sales_contract_total    += _ctx_sales_contract    - _elim_sales_contract
                purchase_contract_total += _ctx_purchase_contract - _elim_purchase_contract
                sales_received_total    += _settled_recv - _elim_sales_received
                purchase_paid_total     += _settled_pay  - _elim_purchase_paid

            # 销售应收款/采购应付款：单项目先算 max(0, 合同 - 实收/实付)，
            # 再对所有项目求和——绝不能等所有项目都汇总完之后再用大盘合同总额
            # 减大盘实收/实付总额，那样会让 A 项目多收的钱，把 B 项目真实存在
            # 的应收差额冲抵掉。同样跳过工资/办公/财务费用/税收筹划这 4 类。
            if not _is_expense_only_category:
                sales_pending_total    += max(0.0, (_ctx_sales_contract - _elim_sales_contract)
                                                   - (_settled_recv - _elim_sales_received))
                purchase_pending_total += max(0.0, (_ctx_purchase_contract - _elim_purchase_contract)
                                                   - (_settled_pay - _elim_purchase_paid))

            # 工资/办公/财务费用/税收筹划 4 张专项卡片：与上面的应收/应付、
            # 待付款/未回款等卡片口径一致，都统计"当前筛选期间内"的实际支出
            # （本行代码执行到这里，已经过前面 `_project_in_period` 的期间
            # 过滤），不再脱离期间统计历史全量支出。
            if pm_category == 'salary':
                salary_purchase_total += _settled_pay
            elif pm_category == 'admin':
                admin_purchase_total += _settled_pay
            elif pm_category == 'finance_fee':
                finance_fee_purchase_total += _settled_pay
            elif pm_category == 'tax_planning':
                tax_planning_purchase_total += _settled_pay

            # 增值税：销项税额 - 进项税额，税务筹划项目也计入（用户口径：增值税
            # 汇总"含税务筹划"，仅纯利润排除）。
            _in_tax  = _parse_slot_tax_amount(slot_in,  'in_invoice')
            _out_tax = _parse_slot_tax_amount(slot_out, 'out_invoice')
            _project_vat = _out_tax - _in_tax
            vat_grand_total += _project_vat

            # 毛利润总计（Gross Profit）：Σ 主营业务项目的 (销售合同 - 采购合同
            # - 增值税)。工资/办公/财务费用/税收筹划这 4 类纯支出分类没有对应
            # 销售收入，不计入毛利润——它们各自的实际支出已经在专项费用卡片
            # （salary_purchase_total 等）里单独统计，会在纯利润总计里被整体
            # 扣减一次，不能同时又混进毛利润拉低这条"经营性毛利"指标。
            _is_expense = _is_expense_only_category
            _gross_i = (-_ctx_purchase_contract) if _is_expense else (_ctx_sales_contract - _ctx_purchase_contract)
            if not _is_expense:
                gross_profit_total += (_ctx_sales_contract - _ctx_purchase_contract - _project_vat)

            # 关键人1/2/3未税分成 + 销售代表未税提成：口径与《财务留档报表》
            # 单项目 net_profit 完全一致，逐项目基于 _gross_i（含工资/办公/
            # 财务费用/税收筹划这类支出项目本身的负毛利）计算，不受上面
            # "毛利润总计"排除范围的影响——两者用途不同：_gross_i 用于按项目
            # 拆分关键人/销售代表的分润基数，gross_profit_total 是企业整体
            # 经营性毛利指标。
            _kp = _pm_kp_map.get(pid, {})
            # 跨主体联动：采购侧不计提分成（兜底，防止历史脏数据）；销售侧分成基数 =
            # 自身毛利 + 搭档采购侧毛利（合并利润池）。大盘按期间聚合，对方项目不在
            # 当前筛选期间内时不并入。计算统一走 plk.calc_profit_split，与弹窗、
            # 汇总表、财务报表同一口径（含项目级过单留点与 calc_base）。
            _pool_extra_i = 0.0
            if _my_link and _my_link['role'] == plk.ROLE_PURCHASE:
                _kp = {}
            elif _my_link:
                _pool_extra_i = plk.pool_extra_for(
                    _my_link, _is_expense, _my_link['counterpart_id'] in _scoped_pids)
            _split_i = plk.calc_profit_split(_gross_i, _ctx_sales_contract, _kp, _pool_extra_i)
            _kp1_passthrough_amt = _split_i['kp1_passthrough_amount']
            _kp1_pretax = _split_i['kp1_pretax']
            _kp2_pretax = _split_i['kp2_pretax']
            _kp3_pretax = _split_i['kp3_pretax']
            _sr_base    = _split_i['sr_pretax']

            passthrough_total       += _kp1_passthrough_amt
            key_person_profit_total += (_kp1_pretax + _kp2_pretax + _kp3_pretax)
            sales_rep_bonus_total   += _sr_base

            # 待付款：进项发票总额 - 已付款（差额 > 0）
            pay_diff = in_amt - bp_amt_settled
            if pay_diff > 0:
                pending_payment_amount += pay_diff
                pending_payment_count  += 1
                pending_payment_ids.append(pid)

            # 未回款：销项发票总额 - 已收款（差额 > 0）
            recv_diff = out_amt - br_amt_settled
            if recv_diff > 0:
                uncollected_amount += recv_diff
                uncollected_count  += 1
                uncollected_ids.append(pid)

            # 上家欠票：有付款无进项（付款流水本身是归属期间的锚点，需按日期过滤）
            if bp_amt_anchor > 0 and in_amt == 0:
                owe_invoice_amount += bp_amt_anchor
                owe_invoice_count  += 1
                owe_invoice_ids.append(pid)

            # 待开票：有收款无销项（收款流水本身是归属期间的锚点，需按日期过滤）
            if br_amt_anchor > 0 and out_amt == 0:
                pending_issue_amount += br_amt_anchor
                pending_issue_count  += 1
                pending_issue_ids.append(pid)

            # 收集最近 4 条卡片动态
            for amt, ids, label in [
                (in_amt,  in_ids,  '进项发票'),
                (out_amt, out_ids, '销项发票'),
            ]:
                if amt > 0 and ids:
                    recent_slots.append({
                        'project_name': pname,
                        'type':         label,
                        'amount':       amt,
                        'card_count':   len(ids),
                    })

        recent_slots = recent_slots[:4]

        # ── 纯利润总计（Net Profit，核心大卡片） ──────────────────
        # 纯利润 = 毛利润总计 - 当期实际工资总额 - 当期实际办公费用总额 -
        # 当期实际财务费用总额 - Σ关键人分润金额(1/2/3) - Σ销售代表提成金额。
        # 5 项扣减复用上面已经算好的专项费用/分润汇总累加器，不重复遍历项目。
        net_profit_total = (
            gross_profit_total
            - salary_purchase_total
            - admin_purchase_total
            - finance_fee_purchase_total
            - key_person_profit_total
            - sales_rep_bonus_total
        )

        # ── 服务项目汇总（第 5 张卡片） ────────────────────────────
        # 统计"业务分类"中 display_name = '服务项目' 的项目在当前筛选范围内
        # 的合同/应收金额之和。
        # 分类 key 通过 category_definitions 动态查找（而非硬编码），因为该分类
        # 是用户自定义分类，key 可能是 custom_xxxxxx 之类的随机值，展示名才是
        # 确定可读的匹配依据。若该分类尚未创建，安全返回 0，不抛错。
        # 分类匹配严格基于 pm.category 字段精准比对（IN service_keys），
        # 不做任何项目名称模糊匹配 —— 与 /api/dashboard/detail 的
        # service_summary 分支、以及弹窗表格口径保持一致。
        #
        # 金额取值优先级（与弹窗明细行完全一致，避免卡片总额与弹窗合计不对等）：
        #   合同/应收金额 = pc.sales_contract（若已填写且非 0）
        #                  否则回退到该项目已关联的销项发票金额（slot_out_invoice，
        #                  不受日期范围过滤，尤其是已明确匹配的发票，属于"锚点"角色）
        #                  否则回退 0。
        service_summary_amount = 0.0
        service_summary_count  = 0
        try:
            _ensure_category_definitions_table(cursor)
            cursor.execute(
                "SELECT key FROM category_definitions WHERE display_name = ?",
                ('服务项目',)
            )
            _service_keys = [r[0] for r in cursor.fetchall()]

            if _service_keys:
                pm_cols_for_svc = {row[1] for row in cursor.execute('PRAGMA table_info("project_master")').fetchall()}
                _svc_has_source = 'source' in pm_cols_for_svc

                svc_where   = ['pm.category IN ({})'.format(','.join('?' for _ in _service_keys))]
                svc_params  = list(_service_keys)

                if _svc_has_source and company != 'all':
                    svc_where.append(source_clause(company, 'pm.source'))

                # 对账期间：优先使用 year/months（精确匹配，支持不连续多选月份），
                # 未提供时才回退到 start_date/end_date 派生的年份（近似匹配，
                # 与其他卡片行为保持一致，避免"服务项目"卡片在只传了日期范围的
                # 旧调用方式（完全不过滤）。
                if filter_year:
                    svc_where.append('pc.reconciliation_year = ?')
                    svc_params.append(filter_year)
                    if filter_months:
                        try:
                            month_list = [str(int(m.strip())) for m in filter_months.split(',') if m.strip()]
                        except ValueError:
                            month_list = []
                        if month_list:
                            svc_where.append(
                                'CAST(pc.reconciliation_month AS INTEGER) IN ({})'.format(
                                    ','.join('?' for _ in month_list)
                                )
                            )
                            svc_params.extend(month_list)
                elif start_date and len(start_date) >= 4:
                    svc_where.append('pc.reconciliation_year = ?')
                    svc_params.append(start_date[:4])

                svc_where_sql = ' AND '.join(svc_where)
                cursor.execute(f'''
                    SELECT pc.sales_contract, pm.slot_out_invoice
                    FROM project_context pc
                    JOIN project_master pm ON pm.id = pc.project_id
                    WHERE {svc_where_sql}
                ''', svc_params)
                svc_rows = cursor.fetchall()
                service_summary_count = len(svc_rows)
                for _sales_contract, _slot_out in svc_rows:
                    _contract_amt = float(_sales_contract or 0)
                    if not _contract_amt:
                        _contract_amt, _ = _parse_slot_amount(
                            _slot_out, 'out_invoice', out_amt_col, apply_date_filter=False
                        )
                    service_summary_amount += _contract_amt
        except Exception:
            # 分类表/项目上下文表异常时安全降级为 0，不影响其他卡片渲染
            service_summary_amount = 0.0
            service_summary_count  = 0

        return jsonify({
            'success': True,
            'data': {
                # ─── 主字段（新结构，amount 优先） ──────────────────
                'pending_payment': {
                    'amount':      round(pending_payment_amount, 2),
                    'count':       pending_payment_count,
                    'project_ids': pending_payment_ids,
                    'filter_link': '/project_canvas?filter=unpaid',
                },
                'uncollected': {
                    'amount':      round(uncollected_amount, 2),
                    'count':       uncollected_count,
                    'project_ids': uncollected_ids,
                    'filter_link': '/project_canvas?filter=uncollected',
                },
                'owe_invoice': {
                    'amount':      round(owe_invoice_amount, 2),
                    'count':       owe_invoice_count,
                    'project_ids': owe_invoice_ids,
                    'filter_link': '/project_canvas?filter=owe_invoice',
                },
                'pending_issue': {
                    'amount':      round(pending_issue_amount, 2),
                    'count':       pending_issue_count,
                    'project_ids': pending_issue_ids,
                    'filter_link': '/project_canvas?filter=pending_issue',
                },
                'service_project_summary': {
                    'amount':      round(service_summary_amount, 2),
                    'count':       service_summary_count,
                    'filter_link': '/project_canvas?filter=service_project',
                },
                # ── 企业整体经营与资金大盘（8 张新卡片） ──────────────
                # 销售应收款/采购应付款是"合同基准"口径：max(0, 合同 - 实收/实付)，
                # 与本区块其余 6 张卡片（合同总额/实收/实付/纯利润/增值税）统一使用
                # project_context 手工合同金额，避免与下方"发票金额 - 结算金额"口径
                # 的 pending_payment_amount/uncollected_amount（仍用于旧的
                # openDetailModal 明细弹窗数据源）混用导致同一页面出现两套结果。
                #
                # 严禁在这里用"大盘合同总额 - 大盘实收/实付总额"相减得出：那样
                # 算出来的是全公司层面的净差额，会被超额回款/超额付款的项目
                # 抵消掉别的项目真实存在的应收/应付差额（甚至抵成 0）。真正的
                # 口径是 sales_pending_total / purchase_pending_total ——在上面
                # 的逐项目循环里，每个项目各自算好 max(0, 合同 - 实收/实付)
                # 再累加，这里直接引用累加结果。
                #
                # gross_profit_total（毛利润总计）/ net_profit_total（纯利润
                # 总计）：前者是 Σ主营业务(销售合同-采购合同-增值税)，排除
                # 工资/办公/财务费用/税收筹划这 4 类纯支出分类；后者在此基础上
                # 依次扣减当期工资/办公/财务费用总额、关键人分润总额、销售
                # 代表提成总额，是全公司口径下真正到手的经营净利润。
                'consolidate': consolidate,
                'overview_metrics': {
                    'sales_contract_total':    round(sales_contract_total, 2),
                    'sales_received_total':    round(sales_received_total, 2),
                    'sales_uncollected_total': round(sales_pending_total, 2),
                    'gross_profit_total':      round(gross_profit_total, 2),
                    'net_profit_total':        round(net_profit_total, 2),
                    'purchase_contract_total': round(purchase_contract_total, 2),
                    'purchase_paid_total':     round(purchase_paid_total, 2),
                    'purchase_payable_total':  round(purchase_pending_total, 2),
                    'vat_grand_total':         round(vat_grand_total, 2),
                    'passthrough_total':           round(passthrough_total, 2),
                    'key_person_profit_total':     round(key_person_profit_total, 2),
                    'sales_rep_bonus_total':       round(sales_rep_bonus_total, 2),
                    'salary_purchase_total':       round(salary_purchase_total, 2),
                    'admin_purchase_total':        round(admin_purchase_total, 2),
                    'finance_fee_purchase_total':  round(finance_fee_purchase_total, 2),
                    'tax_planning_purchase_total': round(tax_planning_purchase_total, 2),
                },
                # ── 元数据 ──────────────────────────────────────────
                'recent_slots':      recent_slots,
                'total_projects':    total_projects,
                'completed_projects': completed_projects,
                # ── 兼容旧字段名（前端渐进迁移期保留） ──────────────
                'amount_to_pay':              round(pending_payment_amount, 2),
                'uncollected_revenue':         round(uncollected_amount, 2),
                'missing_in_invoices':         owe_invoice_count,
                'missing_in_invoice_amount':   round(owe_invoice_amount, 2),
                'pending_out_invoices':        pending_issue_count,
                'pending_out_invoice_amount':  round(pending_issue_amount, 2),
            }
        })

@api_bp.route('/api/dashboard/detail', methods=['GET'])
@api_error_handler
def get_dashboard_detail():
    """
    卡片明细弹窗数据接口。
    ?type=pending_pay|pending_receive|supplier_missing|pending_open|service_summary
    &company=all|<主体代号>&start_date=&end_date=&year=&months=

    过滤逻辑（主体/日期/数据隔离）与 /api/dashboard/summary 完全一致，确保弹窗表格
    合计金额/条数与卡片上显示的数字完全一致，不出现"卡片是 A、明细合计是 B"的偏差。
    本接口自成一套局部辅助函数（不与 summary 接口共享闭包），避免相互影响。
    """
    from flask import request as _req
    detail_type = _req.args.get('type', '').strip()
    start_date  = _req.args.get('start_date', '').strip()
    end_date    = _req.args.get('end_date',   '').strip()
    company     = _req.args.get('company',    'all').strip()
    filter_year   = _req.args.get('year',   '').strip()
    filter_months = _req.args.get('months', '').strip()
    _consolidate_arg = _req.args.get('consolidate', '').strip().lower()
    if _consolidate_arg in ('1', 'true', 'on', 'yes'):
        consolidate = True
    elif _consolidate_arg in ('0', 'false', 'off', 'no'):
        consolidate = False
    else:
        consolidate = (company == 'all')

    TITLE_MAP = {
        'pending_pay':      '待付款金额',
        'pending_receive':  '销售未回款',
        'supplier_missing': '上家欠票',
        'pending_open':     '待对外开票',
        'service_summary':  '服务项目汇总',
        'passthrough':          '过单留点',
        'key_person_profit':    '关键人分润',
        'salary_expense':       '工资',
        'admin_expense':        '办公',
        'finance_fee_expense':  '财务费用',
        'tax_planning_expense': '税收筹划',
        'sales_contract':       '销售合同总额',
        'sales_received':       '销售实收总额',
        'purchase_contract':    '采购合同总额',
        'purchase_paid':        '采购实付总额',
    }
    # 六张主营业务核心卡片（第一、二行）共用的口径：仅统计主营业务项目，
    # 与 /api/dashboard/summary 里 sales_contract_total / purchase_contract_total /
    # sales_received_total / purchase_paid_total / sales_pending_total /
    # purchase_pending_total 六个累加器排除工资/办公/财务费用/税收筹划这 4 个
    # 专项分类的口径完全一致，避免"卡片总额排除了专项支出项目，弹窗明细却
    # 混入了这些项目"的偏差。
    _MAIN_FLOW_TYPES = {
        'sales_contract', 'sales_received', 'pending_receive',
        'purchase_contract', 'purchase_paid', 'pending_pay',
    }
    if detail_type not in TITLE_MAP:
        return jsonify({'success': False, 'error': '未知的卡片类型'}), 400

    def _company_filter_sql(has_source_col, alias=''):
        prefix = f'"{alias}".' if alias else ''
        if not has_source_col or company == 'all':
            return '1=1'
        return source_clause(company, f'{prefix}"_source"')

    try:
        with db_connection() as conn:
            cursor = conn.cursor()

            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='project_master'")
            if not cursor.fetchone():
                return jsonify({'success': True, 'data': {
                    'type': detail_type, 'title': TITLE_MAP[detail_type],
                    'total_amount': 0, 'total_count': 0, 'rows': [],
                }})

            def _get_amount_col(table_name):
                try:
                    cursor.execute(f'PRAGMA table_info("{table_name}")')
                    cols = {row[1] for row in cursor.fetchall()}
                    for candidate in ('价税合计', '税价合计', '合计金额', 'amount'):
                        if candidate in cols:
                            return candidate
                except Exception:
                    pass
                return '价税合计'

            _date_col_cache = {}
            def _get_date_col(table_name):
                if table_name in _date_col_cache:
                    return _date_col_cache[table_name]
                try:
                    cursor.execute(f'PRAGMA table_info("{table_name}")')
                    cols = {row[1] for row in cursor.fetchall()}
                    col = next((c for c in ('开票日期', '发票日期', 'invoice_date', '交易时间', '记账日期') if c in cols), None)
                except Exception:
                    col = None
                _date_col_cache[table_name] = col
                return col

            _src_col_cache = {}
            def _table_has_source(table_name):
                if table_name not in _src_col_cache:
                    try:
                        cursor.execute(f'PRAGMA table_info("{table_name}")')
                        _src_col_cache[table_name] = '_source' in {row[1] for row in cursor.fetchall()}
                    except Exception:
                        _src_col_cache[table_name] = False
                return _src_col_cache[table_name]

            def _slot_amount_and_name(slot_value, table_name, amount_col, name_col, apply_date_filter=True):
                """解析卡槽字符串，返回 (总额, 去重后的对方名称串, card_ids)。
                _split_ 子卡片无法解析具体公司名，用"拆分卡片"占位。"""
                if not slot_value or ':' not in slot_value:
                    return 0.0, '', []
                import json as _json
                total, card_ids, names = 0.0, [], []

                date_col = _get_date_col(table_name) if (apply_date_filter and (start_date or end_date)) else None
                date_clauses, date_params = [], []
                if date_col and start_date:
                    date_clauses.append(f"REPLACE(\"{date_col}\", '/', '-') >= ?")
                    date_params.append(start_date)
                if date_col and end_date:
                    date_clauses.append(f"REPLACE(\"{date_col}\", '/', '-') <= ?")
                    date_params.append(end_date + ' 23:59:59')

                has_src = _table_has_source(table_name)
                company_clause = _company_filter_sql(has_src)

                for entry in slot_value.split(','):
                    parts = entry.strip().split(':', 1)
                    if len(parts) < 2:
                        continue
                    tbl, cid = parts[0].strip(), parts[1].strip()
                    if tbl != table_name:
                        continue
                    card_ids.append(cid)
                    if '_split_' in str(cid):
                        try:
                            orig_id, split_idx = str(cid).rsplit('_split_', 1)
                            cursor.execute(
                                'SELECT splits_data FROM card_splits WHERE original_card_id=? ORDER BY created_at DESC LIMIT 1',
                                (orig_id,)
                            )
                            sr = cursor.fetchone()
                            if sr:
                                splits_list = _json.loads(sr[0])
                                matched = next((s for s in splits_list if int(s.get('index', 0)) == int(split_idx)), None)
                                if matched:
                                    total += _ccy_to_cny(cursor, table_name, orig_id, abs(parse_amount_str(matched.get('amount', 0))))
                                    names.append('拆分卡片')
                        except Exception:
                            pass
                    else:
                        try:
                            all_clauses = [company_clause] + date_clauses
                            where = ' AND '.join(all_clauses)
                            sql = f'SELECT "{amount_col}", "{name_col}" FROM "{table_name}" WHERE rowid=? AND {where}'
                            cursor.execute(sql, [cid] + date_params)
                            row = cursor.fetchone()
                            if row and row[0] is not None:
                                total += _ccy_to_cny(cursor, table_name, cid, abs(parse_amount_str(row[0])))
                                nm = (row[1] or '').strip() if len(row) > 1 else ''
                                if nm:
                                    names.append(nm)
                        except Exception:
                            pass

                uniq_names = list(dict.fromkeys(names))
                name_str = '、'.join(uniq_names)
                return round(total, 2), name_str, card_ids

            _bank_meta_cache = {}
            def _get_bank_meta():
                if _bank_meta_cache:
                    return _bank_meta_cache
                try:
                    cursor.execute('PRAGMA table_info("bank_flow")')
                    cols = {row[1] for row in cursor.fetchall()}
                except Exception:
                    cols = set()
                _bank_meta_cache['date_col']   = next((c for c in ('记账日期', '交易时间') if c in cols), None)
                _bank_meta_cache['has_source'] = '_source' in cols
                _bank_meta_cache['debit_cols']  = [c for c in ('借方发生额(支取)', '借方发生额（支取）', '借方发生额') if c in cols]
                _bank_meta_cache['credit_cols'] = [c for c in ('贷方发生额(收入)', '贷方发生额（收入）', '贷方发生额') if c in cols]
                return _bank_meta_cache

            def _bank_amount_and_name(slot_value, direction='pay', name_col='对方户名', apply_date_filter=True):
                """解析银行流水卡槽，返回 (总额, 对方名称串)。
                apply_date_filter 语义与 /api/dashboard/summary 中的 _parse_bank_amount 完全一致：
                卡槽 rowid 是已明确匹配到该项目的银行流水，一旦匹配成立就是实际结算证据，
                不应因记账日期与发票日期跨月而被过滤掉、误判为"未回款/未付款"（这正是
                "已收银行流水显示为 ¥0.00"问题的根因）。
                  - 作为发票的结算对方金额（pending_pay/pending_receive 两张卡片）：
                    应传 apply_date_filter=False，全额计入，不受日期范围限制；
                  - 作为卡片本身的归属期间锚点（supplier_missing/pending_open 两张卡片）：
                    应保留 apply_date_filter=True（默认值）。
                """
                if not slot_value or ':' not in slot_value:
                    return 0.0, ''
                import json as _json
                total, names = 0.0, []
                # 借/贷方发生额在不同批次导入的数据中列名格式不完全一致（半角/全角括号），
                # 按优先级取第一个真实存在且非空的候选列，避免因列名不匹配读到 NULL
                debit_candidates  = ['借方发生额(支取)', '借方发生额（支取）', '借方发生额']
                credit_candidates = ['贷方发生额(收入)', '贷方发生额（收入）', '贷方发生额']

                meta = _get_bank_meta()
                date_col, has_source = meta['date_col'], meta['has_source']
                debit_cols  = meta['debit_cols']  or debit_candidates
                credit_cols = meta['credit_cols'] or credit_candidates
                select_cols = list(dict.fromkeys(debit_cols + credit_cols + [name_col]))
                date_clauses, date_params = [], []
                if apply_date_filter and date_col and start_date:
                    date_clauses.append(f"REPLACE(\"{date_col}\", '/', '-') >= ?")
                    date_params.append(start_date)
                if apply_date_filter and date_col and end_date:
                    date_clauses.append(f"REPLACE(\"{date_col}\", '/', '-') <= ?")
                    date_params.append(end_date + ' 23:59:59')
                company_clause = _company_filter_sql(has_source)

                for entry in slot_value.split(','):
                    parts = entry.strip().split(':', 1)
                    if len(parts) < 2:
                        continue
                    tbl, cid = parts[0].strip(), parts[1].strip()
                    if tbl != 'bank_flow':
                        continue
                    if '_split_' in str(cid):
                        try:
                            orig_id, split_idx = str(cid).rsplit('_split_', 1)
                            cursor.execute(
                                'SELECT splits_data FROM card_splits WHERE original_card_id=? ORDER BY created_at DESC LIMIT 1',
                                (orig_id,)
                            )
                            sr = cursor.fetchone()
                            if sr:
                                splits_list = _json.loads(sr[0])
                                matched = next((s for s in splits_list if int(s.get('index', 0)) == int(split_idx)), None)
                                if matched:
                                    total += _ccy_to_cny(cursor, 'bank_flow', orig_id, abs(parse_amount_str(matched.get('amount', 0))))
                                    names.append('拆分卡片')
                        except Exception:
                            pass
                    else:
                        try:
                            all_clauses = [company_clause] + date_clauses
                            where = ' AND '.join(all_clauses)
                            col_list_sql = ', '.join(f'"{c}"' for c in select_cols)
                            sql = f'SELECT {col_list_sql} FROM bank_flow WHERE rowid=? AND {where}'
                            cursor.execute(sql, [cid] + date_params)
                            row = cursor.fetchone()
                            if row:
                                col_idx = {c: i for i, c in enumerate(select_cols)}
                                def _first_nonzero(cols):
                                    for c in cols:
                                        v = parse_amount_str(row[col_idx[c]])
                                        if v != 0:
                                            return v
                                    return 0.0
                                debit_val  = _first_nonzero(debit_cols)
                                credit_val = _first_nonzero(credit_cols)
                                if direction == 'pay':
                                    total += _ccy_to_cny(cursor, 'bank_flow', cid, debit_val if debit_val > 0 else abs(credit_val))
                                else:
                                    total += _ccy_to_cny(cursor, 'bank_flow', cid, credit_val if credit_val > 0 else abs(debit_val))
                                nm = (row[col_idx[name_col]] or '').strip() if name_col in col_idx else ''
                                if nm:
                                    names.append(nm)
                        except Exception:
                            pass

                uniq_names = list(dict.fromkeys(names))
                return round(total, 2), '、'.join(uniq_names)

            in_amt_col  = _get_amount_col('in_invoice')
            out_amt_col = _get_amount_col('out_invoice')

            pm_cols_all = {row[1] for row in cursor.execute('PRAGMA table_info("project_master")').fetchall()}
            _has_pm_source = 'source' in pm_cols_all

            _pm_where, _pm_params = [], []
            if get_current_role() == 'sales':
                _pm_where.append('owner_id = ?')
                _pm_params.append(get_current_user_id())
            if _has_pm_source and company != 'all':
                _pm_where.append(source_clause(company, 'source'))
            _pm_where_sql = ('WHERE ' + ' AND '.join(_pm_where)) if _pm_where else ''

            rows = []
            total_amount = 0.0

            if detail_type == 'service_summary':
                # 服务项目汇总：复用"业务分类=服务项目"匹配逻辑（category_definitions 动态 key），
                # 逐行返回 project_context JOIN project_master 的记录。
                try:
                    _ensure_category_definitions_table(cursor)
                    cursor.execute("SELECT key FROM category_definitions WHERE display_name = ?", ('服务项目',))
                    service_keys = [r[0] for r in cursor.fetchall()]

                    if service_keys:
                        svc_where  = ['pm.category IN ({})'.format(','.join('?' for _ in service_keys))]
                        svc_params = list(service_keys)
                        if get_current_role() == 'sales':
                            svc_where.append('pm.owner_id = ?')
                            svc_params.append(get_current_user_id())
                        if _has_pm_source and company != 'all':
                            svc_where.append(source_clause(company, 'pm.source'))
                        if filter_year:
                            svc_where.append('pc.reconciliation_year = ?')
                            svc_params.append(filter_year)
                            if filter_months:
                                try:
                                    month_list = [str(int(m.strip())) for m in filter_months.split(',') if m.strip()]
                                except ValueError:
                                    month_list = []
                                if month_list:
                                    svc_where.append(
                                        'CAST(pc.reconciliation_month AS INTEGER) IN ({})'.format(
                                            ','.join('?' for _ in month_list)
                                        )
                                    )
                                    svc_params.extend(month_list)
                        elif start_date and len(start_date) >= 4:
                            svc_where.append('pc.reconciliation_year = ?')
                            svc_params.append(start_date[:4])

                        svc_where_sql = ' AND '.join(svc_where)
                        cursor.execute(f'''
                            SELECT pm.id, pm.project_name, pc.sales_contract, pc.cost_total, pc.sales_total,
                                   pm.slot_out_invoice, pm.slot_bank_receive
                            FROM project_context pc
                            JOIN project_master pm ON pm.id = pc.project_id
                            WHERE {svc_where_sql}
                            ORDER BY pm.id DESC
                        ''', svc_params)
                        svc_rows = cursor.fetchall()

                        for pid, pname, sales_contract, cost_total, sales_total, slot_out, slot_br in svc_rows:
                            # 客户名称：优先取销项发票购买方名称，取不到则回退银行流水对方户名，仍无则"-"
                            # 这里只为取名称，不参与金额过滤，因此不加发票日期过滤（避免与对账期间过滤重复限制）。
                            out_amt, out_name, _ids = _slot_amount_and_name(
                                slot_out, 'out_invoice', out_amt_col, '购买方名称', apply_date_filter=False
                            )
                            br_amt, br_name = _bank_amount_and_name(slot_br, direction='recv', apply_date_filter=False)
                            counterparty = out_name or br_name or '-'
                            is_reconciled = bool((cost_total or 0) != 0 or (sales_total or 0) != 0)
                            # 合同/应收金额优先级：project_context.sales_contract（手工填写的
                            # （销售合同金额）优先；未填写或为 0 时回退到该项目已关联的销项发票
                            # 金额（同一份数据，只是来源不同），仍为 0 才最终展示 0 —— 避免只是
                            # 忘记填写合同金额字段的服务项目在卡片/弹窗里被误判为 ¥0。
                            contract_amt = round(float(sales_contract or 0) or out_amt, 2)
                            rows.append({
                                'project_id':             pid,
                                'project_name':           pname,
                                'counterparty':           counterparty,
                                'business_type':          '服务项目',
                                'contract_amount':         contract_amt,
                                'received_amount':        br_amt,
                                'reconciliation_status':  '已对账' if is_reconciled else '未对账',
                            })
                            total_amount += contract_amt
                except Exception:
                    rows = []
                    total_amount = 0.0

                rows.sort(key=lambda r: r.get('contract_amount', 0), reverse=True)

            elif detail_type in ('salary_expense', 'admin_expense', 'finance_fee_expense', 'tax_planning_expense'):
                # 工资/办公/财务费用/税收筹划：这类期间费用/税筹通常不会录入虚拟
                # "采购合同"（project_context.purchase_contract），而是直接把银行
                # 支出流水/现金流出记录拖入项目的【采购付款】卡槽，按采购合同金额
                # 取值会全部读到 0。改为 Σ 采购付款卡槽内所有实际支出卡片金额
                # （银行支出流水 + 现金流出卡片），不做日期过滤——卡槽内记录已经
                # 是明确匹配到该项目的实际支出证据，口径与 /api/dashboard/summary
                # 里 _settled_pay（= _parse_settlement_amount(slot_bp, 'pay')）完全一致。
                _EXPENSE_CATEGORY_KEY = {
                    'salary_expense':       'salary',
                    'admin_expense':        'admin',
                    'finance_fee_expense':  'finance_fee',
                    'tax_planning_expense': 'tax_planning',
                }
                _cat_key = _EXPENSE_CATEGORY_KEY[detail_type]
                exp_where  = ['category = ?'] + _pm_where
                exp_params = [_cat_key] + _pm_params
                exp_where_sql = ' AND '.join(exp_where)
                cursor.execute(f'''
                    SELECT id, project_name, slot_bank_pay,
                           slot_custom_1, slot_custom_2, slot_custom_3, slot_custom_4,
                           slot_config
                    FROM project_master WHERE {exp_where_sql}
                    ORDER BY created_at DESC
                ''', exp_params)
                _exp_projects = cursor.fetchall()

                # 项目自身对账期间过滤（project_context.reconciliation_year/month），
                # 规则与 /api/dashboard/summary 里的 _project_in_period 完全一致：
                # 优先用 year/months 精确匹配，未提供 months 时按年份匹配，项目完全
                # 没有填写对账期间时不做排除。之前这里被有意跳过期间过滤（旧注释
                # 声称这 4 类"均不受期间筛选影响"），导致顶部筛选切到"1月"后，
                # 弹窗里仍然混进了 4/5/7/8 月等其它月份的工资记录——这正是当前
                # 要修复的 Bug，与 summary 接口早前的同类 Bug 是同一处误解，必须
                # 保持两个接口口径一致，否则又会出现"卡片是 A、明细合计是 B"。
                _exp_period_active  = bool(filter_year) or bool(start_date and len(start_date) >= 4)
                _exp_allowed_year    = filter_year if filter_year else (start_date[:4] if start_date else None)
                _exp_allowed_months  = None
                if filter_year and filter_months:
                    try:
                        _exp_allowed_months = {int(m.strip()) for m in filter_months.split(',') if m.strip()}
                    except ValueError:
                        _exp_allowed_months = None

                _exp_project_periods = {}
                if _exp_period_active:
                    try:
                        cursor.execute('SELECT project_id, reconciliation_year, reconciliation_month FROM project_context')
                        for _pid, _ry, _rm in cursor.fetchall():
                            if _ry is None and _rm is None:
                                continue
                            _exp_project_periods.setdefault(_pid, set()).add(
                                (str(_ry or '').strip(), str(_rm or '').strip())
                            )
                    except Exception:
                        _exp_project_periods = {}

                def _exp_project_in_period(pid):
                    if not _exp_period_active:
                        return True
                    periods = _exp_project_periods.get(pid)
                    if not periods:
                        return True
                    for ry, rm in periods:
                        if ry != _exp_allowed_year:
                            continue
                        if _exp_allowed_months is None:
                            return True
                        try:
                            if int(rm) in _exp_allowed_months:
                                return True
                        except (ValueError, TypeError):
                            continue
                    return False

                _exp_projects = [row for row in _exp_projects if _exp_project_in_period(row[0])]

                def _exp_cash_pay_amount(slot_value):
                    """采购付款卡槽内现金流出卡片（cash_flow, direction='支出'）金额之和，
                    与 _parse_settlement_amount 的 cash_total 分支口径一致，支持 _split_。
                    """
                    if not slot_value or ':' not in slot_value:
                        return 0.0
                    import json as _json
                    total = 0.0
                    for entry in slot_value.split(','):
                        parts = entry.strip().split(':', 1)
                        if len(parts) < 2:
                            continue
                        tbl, cid = parts[0].strip(), parts[1].strip()
                        if tbl != 'cash_flow':
                            continue
                        if '_split_' in str(cid):
                            try:
                                orig_id, split_idx = str(cid).rsplit('_split_', 1)
                                cursor.execute(
                                    'SELECT splits_data FROM card_splits WHERE original_card_id=? ORDER BY created_at DESC LIMIT 1',
                                    (orig_id,)
                                )
                                sr = cursor.fetchone()
                                if sr:
                                    splits_list = _json.loads(sr[0])
                                    matched = next((s for s in splits_list if int(s.get('index', 0)) == int(split_idx)), None)
                                    if matched:
                                        total += _ccy_to_cny(cursor, 'cash_flow', orig_id, abs(parse_amount_str(matched.get('amount', 0))))
                            except Exception:
                                pass
                        else:
                            try:
                                cursor.execute(
                                    'SELECT amount FROM cash_flow WHERE id=? AND direction=?',
                                    (cid, '支出')
                                )
                                row = cursor.fetchone()
                                if row and row[0] is not None:
                                    total += _ccy_to_cny(cursor, 'cash_flow', cid, abs(parse_amount_str(row[0])))
                            except Exception:
                                pass
                    return round(total, 2)

                # 工资/办公/财务费用/税收筹划 4 类费用的口径是"当前筛选期间内
                # 归属该期间的项目的实际支出"，已经在上面按 project_context 的
                # reconciliation_year/month 过滤过 _exp_projects，与
                # /api/dashboard/summary 里同名 4 张卡片的口径保持一致。这里不
                # 再对发票/银行流水本身的日期做二次过滤（apply_date_filter=False）
                # ——因为卡槽内的记录已经是明确匹配到该项目的实际支出证据，只要
                # 项目本身通过了期间过滤，其挂载的全部支出记录都应完整计入，不
                # 应因流水日期跨月而被再次剔除。
                for pid, pname, _slot_bp, _slot_c1, _slot_c2, _slot_c3, _slot_c4, _slot_cfg in _exp_projects:
                    # 特殊项目（工资拆成多个采购付款卡槽等）把卡片挂在
                    # slot_custom_1~4 上，固定列 slot_bank_pay 为空——与
                    # /api/dashboard/summary 里的合并逻辑保持同一处修复
                    # （merge_custom_pay_slots），否则会出现"卡片是 A 金额、
                    # 明细弹窗却是 0"的口径不一致。这里只关心采购付款方向，
                    # 其它三个返回值不使用。
                    _slot_bp, _, _, _ = merge_custom_pay_slots(
                        _slot_bp, None, None, None,
                        (_slot_c1, _slot_c2, _slot_c3, _slot_c4), _slot_cfg,
                    )
                    _bank_amt, _ = _bank_amount_and_name(_slot_bp, direction='pay', apply_date_filter=False)
                    _cash_amt = _exp_cash_pay_amount(_slot_bp)
                    amt = round(_bank_amt + _cash_amt, 2)
                    if not amt:
                        continue
                    rows.append({
                        'project_id': pid, 'project_name': pname,
                        'counterparty': '-', 'amount': amt,
                    })
                    total_amount += amt
                rows.sort(key=lambda r: r.get('amount', 0), reverse=True)

            elif detail_type in ('passthrough', 'key_person_profit'):
                # 过单留点 / 关键人分润：与 /api/dashboard/summary 完全同一份公式，
                # 逐项目重算 kp1_passthrough_amt / kp1+kp2+kp3_pretax，确保弹窗合计
                # 与卡片数字完全对齐。
                cursor.execute(f'''
                    SELECT id, project_name, category FROM project_master
                    {_pm_where_sql}
                    ORDER BY created_at DESC
                ''', _pm_params)
                _kp_projects = cursor.fetchall()

                _kp_contract_map = {}
                try:
                    cursor.execute('SELECT project_id, sales_contract, purchase_contract FROM project_context')
                    for _cpid, _csales, _cpurchase in cursor.fetchall():
                        _kp_contract_map[_cpid] = (float(_csales or 0), float(_cpurchase or 0))
                except Exception:
                    _kp_contract_map = {}

                _kp_param_map = _load_kp_param_map(cursor)

                _REP_EXPENSE_CATEGORIES = {'salary', 'admin', 'finance_fee', 'tax_planning'}

                # ── 项目自身对账期间过滤（与 /api/dashboard/summary 完全一致）──
                _kp_period_active  = bool(filter_year) or bool(start_date and len(start_date) >= 4)
                _kp_allowed_year   = filter_year if filter_year else (start_date[:4] if start_date else None)
                _kp_allowed_months = None
                if filter_year and filter_months:
                    try:
                        _kp_allowed_months = {int(m.strip()) for m in filter_months.split(',') if m.strip()}
                    except ValueError:
                        _kp_allowed_months = None

                _kp_project_periods = {}
                if _kp_period_active:
                    try:
                        cursor.execute('SELECT project_id, reconciliation_year, reconciliation_month FROM project_context')
                        for _pid, _ry, _rm in cursor.fetchall():
                            if _ry is None and _rm is None:
                                continue
                            _kp_project_periods.setdefault(_pid, set()).add(
                                (str(_ry or '').strip(), str(_rm or '').strip())
                            )
                    except Exception:
                        _kp_project_periods = {}

                def _kp_project_in_period(pid):
                    if not _kp_period_active:
                        return True
                    periods = _kp_project_periods.get(pid)
                    if not periods:
                        return True
                    for ry, rm in periods:
                        if ry != _kp_allowed_year:
                            continue
                        if _kp_allowed_months is None:
                            return True
                        try:
                            if int(rm) in _kp_allowed_months:
                                return True
                        except (ValueError, TypeError):
                            continue
                    return False

                _kp_link_map = plk.get_link_map(cursor)
                _kp_scoped_pids = {_p[0] for _p in _kp_projects if _kp_project_in_period(_p[0])}

                for pid, pname, pm_category in _kp_projects:
                    if not _kp_project_in_period(pid):
                        continue
                    _ctx_sales, _ctx_purchase = _kp_contract_map.get(pid, (0.0, 0.0))
                    _is_expense = pm_category in _REP_EXPENSE_CATEGORIES
                    _gross_i = (-_ctx_purchase) if _is_expense else (_ctx_sales - _ctx_purchase)

                    _kp = _kp_param_map.get(pid, {})
                    _my_link = _kp_link_map.get(pid)
                    _pool_extra_i = 0.0
                    if _my_link and _my_link['role'] == plk.ROLE_PURCHASE:
                        _kp = {}
                    elif _my_link:
                        _pool_extra_i = plk.pool_extra_for(
                            _my_link, _is_expense, _my_link['counterpart_id'] in _kp_scoped_pids)
                    _split_i = plk.calc_profit_split(_gross_i, _ctx_sales, _kp, _pool_extra_i)
                    _kp1_passthrough_amt = _split_i['kp1_passthrough_amount']
                    _kp1_pretax = _split_i['kp1_pretax']
                    _kp2_pretax = _split_i['kp2_pretax']
                    _kp3_pretax = _split_i['kp3_pretax']

                    if detail_type == 'passthrough':
                        amt = _kp1_passthrough_amt
                    else:
                        amt = round(_kp1_pretax + _kp2_pretax + _kp3_pretax, 2)

                    if amt:
                        rows.append({
                            'project_id': pid, 'project_name': pname,
                            'counterparty': '-', 'amount': amt,
                        })
                        total_amount += amt
                rows.sort(key=lambda r: r.get('amount', 0), reverse=True)

            else:
                cursor.execute(f'''
                    SELECT id, project_name, category, slot_bank_pay, slot_in_invoice,
                           slot_out_invoice, slot_bank_receive,
                           slot_custom_1, slot_custom_2, slot_custom_3, slot_custom_4, slot_config
                    FROM project_master
                    {_pm_where_sql}
                    ORDER BY created_at DESC
                ''', _pm_params)
                projects = cursor.fetchall()

                # ── 项目合同金额字典 + 对账期间标签（与 /api/dashboard/summary 的
                # _pm_contract_map 口径完全一致：project_context.sales_contract /
                # purchase_contract 是手工录入的权威合同金额）。表不存在时安全
                # 降级为空字典，涉及合同金额的卡片按 0 处理，不抛错。
                _pm_contract_map = {}
                _pm_period_label_map = {}
                try:
                    cursor.execute('''
                        SELECT project_id, sales_contract, purchase_contract,
                               reconciliation_year, reconciliation_month
                        FROM project_context
                    ''')
                    for _cpid, _csales, _cpurchase, _cry, _crm in cursor.fetchall():
                        _pm_contract_map[_cpid] = (float(_csales or 0), float(_cpurchase or 0))
                        _cry_s = str(_cry or '').strip()
                        _crm_s = str(_crm or '').strip()
                        if _cry_s or _crm_s:
                            _pm_period_label_map[_cpid] = (
                                f"{_cry_s}-{_crm_s.zfill(2)}" if _cry_s and _crm_s
                                else (_cry_s or _crm_s)
                            )
                except Exception:
                    _pm_contract_map = {}
                    _pm_period_label_map = {}

                _REP_EXPENSE_CATEGORIES = {'salary', 'admin', 'finance_fee', 'tax_planning'}

                def _slot_card_count(slot_value):
                    if not slot_value:
                        return 0
                    return len([e for e in str(slot_value).split(',') if e.strip()])

                # ── 项目自身对账期间过滤（与 /api/dashboard/summary 完全一致）──
                # 避免已在其他月份平账的项目（如"和融期货宝兰德 [2026-05]"）因为
                # 关联发票/流水日期恰好落在当前查询月份，而被误算进本月弹窗明细。
                # 项目未填写对账期间时不做排除，回退到原有的日期范围过滤行为。
                _period_active  = bool(filter_year) or bool(start_date and len(start_date) >= 4)
                _allowed_year   = filter_year if filter_year else (start_date[:4] if start_date else None)
                _allowed_months = None
                if filter_year and filter_months:
                    try:
                        _allowed_months = {int(m.strip()) for m in filter_months.split(',') if m.strip()}
                    except ValueError:
                        _allowed_months = None

                _project_periods = {}
                if _period_active:
                    try:
                        cursor.execute('SELECT project_id, reconciliation_year, reconciliation_month FROM project_context')
                        for _pid, _ry, _rm in cursor.fetchall():
                            if _ry is None and _rm is None:
                                continue
                            _project_periods.setdefault(_pid, set()).add(
                                (str(_ry or '').strip(), str(_rm or '').strip())
                            )
                    except Exception:
                        _project_periods = {}

                def _project_in_period(pid):
                    if not _period_active:
                        return True
                    periods = _project_periods.get(pid)
                    if not periods:
                        return True
                    for ry, rm in periods:
                        if ry != _allowed_year:
                            continue
                        if _allowed_months is None:
                            return True
                        try:
                            if int(rm) in _allowed_months:
                                return True
                        except (ValueError, TypeError):
                            continue
                    return False

                _dl_link_map = plk.get_link_map(cursor) if consolidate else {}

                for pid, pname, pm_category, slot_bp, slot_in, slot_out, slot_br, \
                        slot_c1, slot_c2, slot_c3, slot_c4, slot_config_raw in projects:
                    if not _project_in_period(pid):
                        continue

                    # 特殊项目（配置了 slot_config，把卡片拆到 slot_custom_1~4）先合并回
                    # 固定 4 列，保持与 /api/dashboard/summary 完全一致的口径，避免弹窗
                    # 明细合计与卡片数字出现偏差。
                    slot_bp, slot_in, slot_out, slot_br = merge_custom_pay_slots(
                        slot_bp, slot_in, slot_out, slot_br,
                        (slot_c1, slot_c2, slot_c3, slot_c4), slot_config_raw,
                    )

                    # 6 张主营业务核心卡片（合同/实收/实付/未回款/待付款）仅统计主营业务
                    # 项目，工资/办公/财务费用/税收筹划这 4 个专项分类不计入——与卡片
                    # 大盘总额口径完全一致。
                    if detail_type in _MAIN_FLOW_TYPES and pm_category in _REP_EXPENSE_CATEGORIES:
                        continue

                    _ctx_sales_contract, _ctx_purchase_contract = _pm_contract_map.get(pid, (0.0, 0.0))
                    _period_label = _pm_period_label_map.get(pid, '-')

                    # 集团合并抵消：与 /api/dashboard/summary 同一份扣减口径
                    _dl_link = _dl_link_map.get(pid)
                    _dl_elim = (plk.consolidation_eliminations(_dl_link) if _dl_link else
                                {'sales_contract': 0.0, 'purchase_contract': 0.0,
                                 'sales_received': 0.0, 'purchase_paid': 0.0})
                    _ctx_sales_contract    = max(0.0, _ctx_sales_contract    - _dl_elim['sales_contract'])
                    _ctx_purchase_contract = max(0.0, _ctx_purchase_contract - _dl_elim['purchase_contract'])

                    in_amt,  in_name,  _ = _slot_amount_and_name(slot_in,  'in_invoice',  in_amt_col,  '销方名称')
                    out_amt, out_name, _ = _slot_amount_and_name(slot_out, 'out_invoice', out_amt_col, '购买方名称')

                    if detail_type == 'sales_contract':
                        # 销售合同总额：项目名称、所属客户、销售合同金额、签订/对账期间
                        if _ctx_sales_contract > 0:
                            rows.append({
                                'project_id': pid, 'project_name': pname,
                                'counterparty':     out_name or '-',
                                'contract_amount':  round(_ctx_sales_contract, 2),
                                'period':           _period_label,
                            })
                            total_amount += _ctx_sales_contract

                    elif detail_type == 'sales_received':
                        # 销售实收总额：不按日期过滤，只要卡槽已匹配该银行流水就全额计入，
                        # 与"待付款/未回款"两张卡片的结算对方口径完全一致。
                        br_amt, br_name = _bank_amount_and_name(slot_br, direction='recv', apply_date_filter=False)
                        br_amt = round(br_amt - min(_dl_elim['sales_received'], br_amt), 2)
                        if br_amt > 0:
                            rows.append({
                                'project_id': pid, 'project_name': pname,
                                'counterparty':     br_name or out_name or '-',
                                'received_amount':  br_amt,
                                'card_count':        _slot_card_count(slot_br),
                            })
                            total_amount += br_amt

                    elif detail_type == 'purchase_contract':
                        # 采购合同总额：项目名称、供应商/进项单位、采购合同金额、对账期间
                        if _ctx_purchase_contract > 0:
                            rows.append({
                                'project_id': pid, 'project_name': pname,
                                'counterparty':     in_name or '-',
                                'contract_amount':  round(_ctx_purchase_contract, 2),
                                'period':           _period_label,
                            })
                            total_amount += _ctx_purchase_contract

                    elif detail_type == 'purchase_paid':
                        bp_amt, bp_name = _bank_amount_and_name(slot_bp, direction='pay', apply_date_filter=False)
                        bp_amt = round(bp_amt - min(_dl_elim['purchase_paid'], bp_amt), 2)
                        if bp_amt > 0:
                            rows.append({
                                'project_id': pid, 'project_name': pname,
                                'counterparty':     bp_name or in_name or '-',
                                'paid_amount':      bp_amt,
                                'card_count':        _slot_card_count(slot_bp),
                            })
                            total_amount += bp_amt

                    elif detail_type == 'pending_pay':
                        # Bug 修复：待付差额必须按【采购合同金额 - 实际已付金额】计算，
                        # 而不是【进项发票金额 - 已付流水】——否则合同已签但对方尚未
                        # 开票的项目会被漏出（进项发票金额读到 0，diff 计算不出来）。
                        # 已付款作为结算对方金额：不按日期过滤，只要卡槽已匹配该银行
                        # 流水就全额计入，避免付款到账日期与发票日期跨月导致已付款
                        # 被误算为 ¥0.00。
                        bp_amt, bp_name = _bank_amount_and_name(slot_bp, direction='pay', apply_date_filter=False)
                        bp_amt = round(bp_amt - min(_dl_elim['purchase_paid'], bp_amt), 2)
                        diff = round(_ctx_purchase_contract - bp_amt, 2)
                        if diff > 0:
                            rows.append({
                                'project_id': pid, 'project_name': pname,
                                'counterparty':     in_name or bp_name or '-',
                                'contract_amount':  round(_ctx_purchase_contract, 2),
                                'paid_amount':      bp_amt, 'diff_amount': diff,
                            })
                            total_amount += diff

                    elif detail_type == 'pending_receive':
                        # Bug 修复：未回款差额必须按【销售合同金额 - 实际已收金额】计算，
                        # 而不是【销项发票金额 - 已收流水】——否则合同已签但尚未开票的
                        # 项目会被漏出（销项发票金额读到 0，diff 计算不出来，这正是弹窗
                        # 内容为空白的根因）。已收流水作为结算对方金额：不按日期过滤，
                        # 只要卡槽已匹配该银行流水就全额计入。
                        br_amt, br_name = _bank_amount_and_name(slot_br, direction='recv', apply_date_filter=False)
                        br_amt = round(br_amt - min(_dl_elim['sales_received'], br_amt), 2)
                        diff = round(_ctx_sales_contract - br_amt, 2)
                        if diff > 0:
                            rows.append({
                                'project_id': pid, 'project_name': pname,
                                'counterparty':     out_name or br_name or '-',
                                'contract_amount':  round(_ctx_sales_contract, 2),
                                'received_amount':  br_amt, 'diff_amount': diff,
                            })
                            total_amount += diff

                    elif detail_type == 'supplier_missing':
                        # 付款流水本身是"上家欠票"归属期间的锚点，仍需按日期过滤
                        bp_amt, bp_name = _bank_amount_and_name(slot_bp, direction='pay', apply_date_filter=True)
                        if bp_amt > 0 and in_amt == 0:
                            rows.append({
                                'project_id': pid, 'project_name': pname,
                                'counterparty':   bp_name or '-',
                                'paid_amount':    bp_amt, 'invoice_amount': 0.0, 'diff_amount': bp_amt,
                            })
                            total_amount += bp_amt

                    elif detail_type == 'pending_open':
                        # 收款流水本身是"待开票"归属期间的锚��，仍需按日期过滤
                        br_amt, br_name = _bank_amount_and_name(slot_br, direction='recv', apply_date_filter=True)
                        if br_amt > 0 and out_amt == 0:
                            rows.append({
                                'project_id': pid, 'project_name': pname,
                                'counterparty':     br_name or '-',
                                'received_amount':  br_amt, 'invoice_amount': 0.0, 'diff_amount': br_amt,
                            })
                            total_amount += br_amt

                rows.sort(
                    key=lambda r: r.get('diff_amount', r.get('contract_amount',
                        r.get('received_amount', r.get('paid_amount', 0)))),
                    reverse=True,
                )

            return jsonify({
                'success': True,
                'data': {
                    'type':         detail_type,
                    'title':        TITLE_MAP[detail_type],
                    'total_amount': round(total_amount, 2),
                    'total_count':  len(rows),
                    'rows':         rows,
                }
            })
    except Exception:
        # 明细弹窗接口异常时安全降级为空列表，不影响卡片本身渲染（与 summary/advanced 一致的防御性风格）
        return jsonify({'success': True, 'data': {
            'type': detail_type, 'title': TITLE_MAP.get(detail_type, ''),
            'total_amount': 0, 'total_count': 0, 'rows': [],
        }})

@api_bp.route('/api/dashboard/advanced', methods=['GET'])
@api_error_handler
def get_dashboard_advanced():
    """
    仪表盘进阶数据：
      1. 税务监控  - 本月预计增值税（销项税额 - 进项税额）
      2. 发票穿透  - 上家欠票清单（款付票未回）/ 待开票清单（款回票未开）
      3. 分账看板  - 关键人/销售代表 总额、已发金额、待发金额及明细
      4. 销售分析  - 月度销售额趋势 / 销售人员毛利润排行
    只读 project_context、project_master，不修改任何数据。
    """
    from core.db_connection import db_connection
    from flask import request as _req
    import datetime

    company = _req.args.get('company', 'all').strip()  # all | <主体代号>
    # 与 /api/dashboard/summary 的时间筛选口径保持一致：用于"发票穿透"清单
    # （上家欠票 / 待对外开票）的日期范围过滤。税务监控（VAT）单独使用
    # year/month 作为"某一期间点"查询，语义不同，不受此参数影响。
    start_date = _req.args.get('start_date', '').strip()   # YYYY-MM-DD
    end_date   = _req.args.get('end_date',   '').strip()   # YYYY-MM-DD

    # 数据隔离：sales 角色仅统计自己名下项目（project_master.owner_id）关联的数据；
    # admin/finance 统计全局数据。增值税监控卡片直接汇总全公司发票税额，
    # 不与任何单一项目绑定，不具备"归属人"概念，因此不参与本次隔离改造。
    _is_sales = get_current_role() == 'sales'
    _sales_uid = get_current_user_id() if _is_sales else None

    def _adv_source_filter(cols_set, table_alias=''):
        """返回 AND 可拼接的 source 过滤片段"""
        prefix = f'"{table_alias}".' if table_alias else ''
        if '_source' not in cols_set or company == 'all':
            return '1=1'
        return source_clause(company, f'{prefix}"_source"')

    def _get_cols(cursor, table):
        cursor.execute(f'PRAGMA table_info("{table}")')
        return {r[1] for r in cursor.fetchall()}

    with db_connection() as conn:
        cursor = conn.cursor()

        # ── 确认表存在 ───────────────────────────────────────────
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='project_master'")
        if not cursor.fetchone():
            empty = {'vat_monitor': {}, 'invoice_drill': {}, 'commission_board': {}, 'sales_analysis': {}}
            return jsonify({'success': True, 'data': empty})

        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='project_context'")
        has_context = bool(cursor.fetchone())

        # ── 1. 税务监控（VAT：直查 in_invoice / out_invoice）──────
        # 优先使用前端传入的 year/month（与时间筛选联动），缺省回落到服务器当前月
        now = datetime.datetime.now()
        _req_year  = _req.args.get('year',  '').strip()
        _req_month = _req.args.get('month', '').strip()
        try:
            cur_year  = str(int(_req_year))             if _req_year  else str(now.year)
            cur_month = str(int(_req_month)).zfill(2)   if _req_month else str(now.month).zfill(2)
        except ValueError:
            cur_year  = str(now.year)
            cur_month = str(now.month).zfill(2)

        vat_period = f'{cur_year}-{cur_month}'
        vat_data = {'estimated_vat': 0, 'out_tax': 0, 'in_tax': 0, 'month': vat_period}

        def _sum_tax_col(table_name, company_override=None, year_override=None, month_override=None):
            """从 in_invoice / out_invoice 表中累加税额列。
            - year_override / month_override：双公司对比时指定查询期（缺省用 cur_year/cur_month）
            - company_override：双公司对比时指定主体代号
            - 自动排除作废票（探测 status / 发票状态 / 状态 列）
            """
            _company = company_override if company_override else company
            _year    = str(year_override)  if year_override  else cur_year
            _month   = str(month_override).zfill(2) if month_override else cur_month
            try:
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table_name,))
                if not cursor.fetchone():
                    return 0.0
                cols = _get_cols(cursor, table_name)
                tax_col    = next((c for c in ('税额', '合计税额', 'tax_amount') if c in cols), None)
                if not tax_col:
                    return 0.0
                date_col   = next((c for c in ('开票日期', '发票日期', 'invoice_date') if c in cols), None)
                status_col = next((c for c in ('status', '发票状态', '状态') if c in cols), None)

                # 公司过滤
                if '_source' not in cols or _company == 'all':
                    src_clause = '1=1'
                else:
                    src_clause = source_clause(_company)

                # 排除作废票
                if status_col:
                    void_clause = f'(LOWER("{status_col}") NOT IN (\'voided\', \'作废\', \'void\') OR "{status_col}" IS NULL)'
                else:
                    void_clause = '1=1'

                params = []
                if date_col:
                    date_clause = f'substr(REPLACE("{date_col}", "/", "-"), 1, 7) = ?'
                    params.append(f'{_year}-{_month}')
                else:
                    date_clause = '1=1'

                cursor.execute(f'''
                    SELECT COALESCE(SUM(CAST(REPLACE("{tax_col}", ",", "") AS REAL)), 0)
                    FROM "{table_name}"
                    WHERE {date_clause}
                      AND {src_clause}
                      AND {void_clause}
                ''', params)
                row = cursor.fetchone()
                return round(abs(float(row[0] or 0)), 2)
            except Exception:
                return 0.0

        out_tax = _sum_tax_col('out_invoice')
        in_tax  = _sum_tax_col('in_invoice')
        vat_data['out_tax']       = out_tax
        vat_data['in_tax']        = in_tax
        vat_data['estimated_vat'] = round(out_tax - in_tax, 2)

        # fallback：如果直查发票表结果为 0，则从 project_context.vat_total 汇总
        if vat_data['estimated_vat'] == 0 and has_context:
            # 逐项目走与项目属性弹窗相同的「卡槽实时计算优先 + 历史非零值兜底」，
            # 而不是直接累加 project_context.vat_total 存储列（新项目该列恒为 0）。
            cursor.execute('''
                SELECT project_id, vat_total
                FROM project_context
                WHERE reconciliation_year = ? AND reconciliation_month = ?
            ''', (cur_year, cur_month))
            _fb_rows = cursor.fetchall()
            _fb_pos = 0.0
            _fb_neg = 0.0
            for _fb_pid, _fb_stored in _fb_rows:
                _fb_vat = resolve_project_vat_total(cursor, _fb_pid, _fb_stored)
                if _fb_vat > 0:
                    _fb_pos += _fb_vat
                elif _fb_vat < 0:
                    _fb_neg += abs(_fb_vat)
            if _fb_pos or _fb_neg:
                vat_data['out_tax']       = round(_fb_pos, 2)
                vat_data['in_tax']        = round(_fb_neg, 2)
                vat_data['estimated_vat'] = round(_fb_pos - _fb_neg, 2)

        # ── 2. 发票穿透 ──────────────────────────────────────────
        # 读取 project_master 项目，按【主体 + 数据隔离】过滤，复用卡槽解析逻辑。
        # 修复说明：此前该查询和下方 _slot_amount 均未接入 start_date/end_date
        # 与 company 过滤——导致"上家欠票清单/待对外开票清单"永远展示全量历史
        # 数据，与其正上方基于同一时间范围过滤后的汇总卡片（Card 3/4）数字不一致，
        # 用户体验为"卡片数字变了、下面明细列表却纹丝不动"。现已对齐两者口径。
        _adv_pm_cols   = _get_cols(cursor, 'project_master')
        _has_pm_source = 'source' in _adv_pm_cols

        _idrill_where  = []
        _idrill_params = []
        if _is_sales:
            _idrill_where.append('owner_id = ?')
            _idrill_params.append(_sales_uid)
        if _has_pm_source and company != 'all':
            _idrill_where.append(source_clause(company, 'source'))
        _idrill_where_sql = ('WHERE ' + ' AND '.join(_idrill_where)) if _idrill_where else ''

        _proj_company_expr = 'source' if _has_pm_source else "'" + _dflt_src() + "'"
        cursor.execute(f'''
            SELECT id, project_name, slot_bank_pay, slot_in_invoice,
                   slot_out_invoice, slot_bank_receive, {_proj_company_expr} AS proj_company
            FROM project_master
            {_idrill_where_sql}
            ORDER BY updated_at DESC
        ''', _idrill_params)
        projects = cursor.fetchall()

        # 卡槽来源表元数据缓存（日期列 + 是否具备 _source 主体列）
        _idrill_meta_cache = {}
        def _idrill_table_meta(table_name):
            if table_name in _idrill_meta_cache:
                return _idrill_meta_cache[table_name]
            try:
                cursor.execute(f'PRAGMA table_info("{table_name}")')
                cols = {r[1] for r in cursor.fetchall()}
            except Exception:
                cols = set()
            meta = {
                'date_col':   next((c for c in ('开票日期', '发票日期', '记账日期', '交易时间') if c in cols), None),
                'has_source': '_source' in cols,
            }
            _idrill_meta_cache[table_name] = meta
            return meta

        def _slot_amount(slot_val, table_name, conn_ref):
            """解析卡槽字符串，返回金额总和。
            与 /api/dashboard/summary 的 _parse_slot_amount / _parse_bank_amount
            保持一致的过滤语义：start_date/end_date 存在时按日期范围过滤，
            company != 'all' 且表具备 _source 列时按主体过滤。
            """
            if not slot_val or ':' not in slot_val:
                return 0.0
            total = 0.0
            meta = _idrill_table_meta(table_name)
            date_col, has_source = meta['date_col'], meta['has_source']

            date_clauses = []
            date_params  = []
            if date_col and start_date:
                date_clauses.append(f"REPLACE(\"{date_col}\", '/', '-') >= ?")
                date_params.append(start_date)
            if date_col and end_date:
                date_clauses.append(f"REPLACE(\"{date_col}\", '/', '-') <= ?")
                date_params.append(end_date + ' 23:59:59')
            if not has_source or company == 'all':
                company_clause = '1=1'
            else:
                company_clause = source_clause(company)

            for part in slot_val.split(','):
                if ':' not in part:
                    continue
                tbl, cid = part.split(':', 1)
                if tbl != table_name:
                    continue
                try:
                    c2 = conn_ref.cursor()
                    where = ' AND '.join([company_clause] + date_clauses)
                    if table_name == 'bank_flow':
                        c2.execute(
                            f'SELECT "借方发生额(支取)", "贷方发生额(收入)" FROM bank_flow WHERE rowid=? AND {where}',
                            [cid] + date_params
                        )
                        r = c2.fetchone()
                        if r:
                            # 借/贷方发生额在实际数据中常以"¥283,788.00"这类格式化字符串
                            # 存储，直接 float() 会抛异常并被静默吞掉，读到 0——
                            # 用 parse_amount_str 统一安全解析（与 summary/detail 接口一致）
                            d, cr = parse_amount_str(r[0]), parse_amount_str(r[1])
                            total += d if d > 0 else cr
                    elif table_name in ('in_invoice', 'out_invoice'):
                        c2.execute(
                            f'SELECT "税价合计", "价税合计" FROM {table_name} WHERE rowid=? AND {where}',
                            [cid] + date_params
                        )
                        r = c2.fetchone()
                        if r:
                            total += parse_amount_str(r[0]) or parse_amount_str(r[1])
                except Exception:
                    pass
            return round(total, 2)

        # 上家欠票：款已付、票未回（slot_bank_pay 有值，slot_in_invoice 无值）
        owe_invoice_list  = []
        # 待开票：款已回、票未开（slot_bank_receive 有值，slot_out_invoice 无值）
        pending_issue_list = []

        for pid, pname, s_bp, s_in, s_out, s_br, proj_company in projects:
            bp_amt  = _slot_amount(s_bp, 'bank_flow',   conn)
            in_amt  = _slot_amount(s_in, 'in_invoice',  conn)
            br_amt  = _slot_amount(s_br, 'bank_flow',   conn)
            out_amt = _slot_amount(s_out, 'out_invoice', conn)

            # 项目自身归属公司（project_master.source），用于前端主体标签；
            # 此前未返回该字段，导致前端 r.company 判断始终为 undefined，
            # 主体标签永远不会显示
            item_company = proj_company or _dflt_src()

            if bp_amt > 0 and in_amt == 0:
                owe_invoice_list.append({
                    'project_id': pid, 'project_name': pname,
                    'amount': bp_amt, 'company': item_company,
                })

            if br_amt > 0 and out_amt == 0:
                pending_issue_list.append({
                    'project_id': pid, 'project_name': pname,
                    'amount': br_amt, 'company': item_company,
                })

        invoice_drill = {
            'owe_invoice': {
                'list':  owe_invoice_list[:20],
                'total': round(sum(x['amount'] for x in owe_invoice_list), 2),
                'count': len(owe_invoice_list)
            },
            'pending_issue': {
                'list':  pending_issue_list[:20],
                'total': round(sum(x['amount'] for x in pending_issue_list), 2),
                'count': len(pending_issue_list)
            }
        }

        # ── 3. 分账看板 ───────────────────────────────────────────
        commission_board = {
            'key_persons': [],   # 关键人汇总
            'sales_reps':  [],   # 销售代表汇总
            'kp_total':    0,
            'kp_pending':  0,
            'sr_total':    0,
            'sr_pending':  0,
        }

        if has_context:
            _cb_where = "(pc.key_person_name  != '' OR pc.key_person2_name != '' OR pc.key_person3_name != '' OR pc.sales_rep_name   != '')"
            _cb_params = []
            if _is_sales:
                _cb_where += " AND pm.owner_id = ?"
                _cb_params.append(_sales_uid)
            cursor.execute(f'''
                SELECT
                    pm.id, pm.project_name,
                    pc.key_person_name,  pc.key_person_net,
                    pc.key_person2_name, pc.key_person2_net,
                    pc.key_person3_name, pc.key_person3_net,
                    pc.sales_rep_name,   pc.sales_rep_bonus,
                    pc.reconciliation_year, pc.reconciliation_month,
                    pm.is_verified
                FROM project_context pc
                JOIN project_master pm ON pc.project_id = pm.id
                WHERE {_cb_where}
                ORDER BY pc.updated_at DESC
            ''', _cb_params)
            ctx_rows = cursor.fetchall()

            kp_map = {}   # name -> {total, pending, rows}
            sr_map = {}

            for row in ctx_rows:
                (pid, pname, kp1n, kp1net, kp2n, kp2net, kp3n, kp3net,
                 srn, srbonus, yr, mo, is_verified) = row
                paid = bool(is_verified)

                for name, net in [(kp1n, kp1net), (kp2n, kp2net), (kp3n, kp3net)]:
                    if not name or not net:
                        continue
                    net = round(float(net or 0), 2)
                    if name not in kp_map:
                        kp_map[name] = {'name': name, 'total': 0, 'paid': 0, 'pending': 0, 'detail': []}
                    kp_map[name]['total'] += net
                    if paid:
                        kp_map[name]['paid'] += net
                    else:
                        kp_map[name]['pending'] += net
                    kp_map[name]['detail'].append({
                        'project_name': pname, 'amount': net,
                        'period': f'{yr}-{mo}' if yr and mo else '-',
                        'paid': paid
                    })

                if srn and srbonus:
                    bonus = round(float(srbonus or 0), 2)
                    if srn not in sr_map:
                        sr_map[srn] = {'name': srn, 'total': 0, 'paid': 0, 'pending': 0, 'detail': []}
                    sr_map[srn]['total'] += bonus
                    if paid:
                        sr_map[srn]['paid'] += bonus
                    else:
                        sr_map[srn]['pending'] += bonus
                    sr_map[srn]['detail'].append({
                        'project_name': pname, 'amount': bonus,
                        'period': f'{yr}-{mo}' if yr and mo else '-',
                        'paid': paid
                    })

            # 四舍五入
            for v in kp_map.values():
                v['total']   = round(v['total'],   2)
                v['paid']    = round(v['paid'],     2)
                v['pending'] = round(v['pending'],  2)
            for v in sr_map.values():
                v['total']   = round(v['total'],   2)
                v['paid']    = round(v['paid'],     2)
                v['pending'] = round(v['pending'],  2)

            commission_board['key_persons'] = sorted(kp_map.values(), key=lambda x: -x['total'])
            commission_board['sales_reps']  = sorted(sr_map.values(), key=lambda x: -x['total'])
            commission_board['kp_total']    = round(sum(v['total']   for v in kp_map.values()), 2)
            commission_board['kp_pending']  = round(sum(v['pending'] for v in kp_map.values()), 2)
            commission_board['sr_total']    = round(sum(v['total']   for v in sr_map.values()), 2)
            commission_board['sr_pending']  = round(sum(v['pending'] for v in sr_map.values()), 2)

        # ── 4. 销售分析 ──────────────────────────────────────────
        sales_analysis = {'monthly_trend': [], 'rep_ranking': []}

        if has_context:
            # project_master 列集合（确认 source、category 是否已迁移）
            pm_cols       = _get_cols(cursor, 'project_master')
            has_pm_source   = 'source'   in pm_cols
            has_pm_category = 'category' in pm_cols

            # ─ 公司 + 分类 JOIN 子句构建 ─────────────────────────────
            # 销售分析始终只统计 category='business' 的项目（排除工资/手续费等）
            join_clauses = []
            where_parts  = []
            trend_params = []

            # 两者都需要 JOIN project_master 时复用同一个 JOIN
            # sales 角色需要按 owner_id 过滤，同样必须 JOIN project_master
            need_pm_join = (has_pm_source and company != 'all') or has_pm_category or _is_sales

            if need_pm_join:
                join_clauses.append('JOIN project_master pm ON pc.project_id = pm.id')

            if has_pm_source and company != 'all':
                pm_src_clause = source_clause(company, 'pm.source')
                where_parts.append(pm_src_clause)
            else:
                pm_src_clause = None

            if has_pm_category:
                where_parts.append("(pm.category = 'business' OR pm.category IS NULL)")

            # 数据隔离：sales 仅统计自己名下的项目
            if _is_sales:
                where_parts.append("pm.owner_id = ?")
                trend_params.append(_sales_uid)

            ctx_join_prefix = (' '.join(join_clauses) + ' WHERE ' + ' AND '.join(where_parts) + ' AND') \
                              if (join_clauses and where_parts) \
                              else ('WHERE' if not join_clauses else join_clauses[0] + ' WHERE')

            # 月度销售额趋势（近12个月，仅 business 项目）
            cursor.execute(f'''
                SELECT
                    pc.reconciliation_year || '-' || printf('%02d', CAST(pc.reconciliation_month AS INTEGER)) AS period,
                    COALESCE(SUM(pc.sales_contract), 0),
                    COALESCE(SUM(pc.gross_profit),   0)
                FROM project_context pc
                {ctx_join_prefix} pc.reconciliation_year IS NOT NULL AND pc.reconciliation_month IS NOT NULL
                GROUP BY period
                ORDER BY period DESC
                LIMIT 12
            ''', trend_params)
            trend_rows = cursor.fetchall()
            sales_analysis['monthly_trend'] = [
                {'period': r[0], 'sales': round(r[1], 2), 'profit': round(r[2], 2)}
                for r in reversed(trend_rows)
            ]

            # 销售人员毛利润排行（仅 business 项目，含所属公司列）
            rep_extra_where_parts = list(where_parts)  # 复制（已含 sales 的 owner_id 过滤）
            rep_extra_where_parts.append("pc.sales_rep_name IS NOT NULL AND pc.sales_rep_name != ''")
            rep_params = list(trend_params)  # 与 where_parts 中的占位符一一对应

            # sales 角色需要按 owner_id 过滤，同样必须 JOIN project_master
            if has_pm_source:
                rep_src_select = "COALESCE(NULLIF(pm.source, ''), '" + _dflt_src() + "')"
                rep_join = 'JOIN project_master pm ON pc.project_id = pm.id'
            elif _is_sales:
                rep_src_select = "'" + _dflt_src() + "'"
                rep_join = 'JOIN project_master pm ON pc.project_id = pm.id'
            else:
                rep_src_select = "'" + _dflt_src() + "'"
                rep_join = ''

            rep_where_sql = (rep_join + ' WHERE ' + ' AND '.join(rep_extra_where_parts)) \
                            if rep_extra_where_parts else rep_join

            cursor.execute(f'''
                SELECT
                    pc.sales_rep_name,
                    COALESCE(SUM(pc.gross_profit),   0),
                    COALESCE(SUM(pc.sales_contract), 0),
                    COUNT(*),
                    {rep_src_select} AS rep_company
                FROM project_context pc
                {rep_where_sql}
                GROUP BY pc.sales_rep_name
                ORDER BY SUM(pc.gross_profit) DESC
                LIMIT 10
            ''', rep_params)
            rep_rows = cursor.fetchall()
            sales_analysis['rep_ranking'] = [
                {
                    'name':       r[0],
                    'profit':     round(r[1], 2),
                    'sales':      round(r[2], 2),
                    'count':      r[3],
                    'margin_pct': round(r[1] / r[2] * 100, 1) if r[2] > 0 else 0,
                    'company':    r[4] or _dflt_src(),
                }
                for r in rep_rows
            ]

        # ── 5. 分成池（profit_pool）──────────────────────────────
        # 系统中无独立存在的 profit_distributions 表，分成池数据来自
        # project_context 中的 key_person_net / sales_rep_bonus，
        # 用 project_master.is_verified 区分已发放（1）/ 待发放（0）。
        profit_pool = {
            'pending_amount': 0.0,   # 待发放分成总额
            'paid_amount':    0.0,   # 已发放分成总额
            'pending_count':  0,     # 待发放项目数
            'paid_count':     0,     # 已发放项目数
            'filter_link_pending': '/project_canvas?filter=commission_pending',
            'filter_link_paid':    '/project_canvas?filter=commission_paid',
        }

        if has_context:
            # 数据隔离：sales 仅统计自己名下项目的分成池
            _pool_where = ' WHERE pm.owner_id = ?' if _is_sales else ''
            _pool_params = [_sales_uid] if _is_sales else []
            cursor.execute(f'''
                SELECT
                    pm.is_verified,
                    COALESCE(pc.key_person_net,  0) AS kp1_net,
                    COALESCE(pc.key_person2_net, 0) AS kp2_net,
                    COALESCE(pc.key_person3_net, 0) AS kp3_net,
                    COALESCE(pc.sales_rep_bonus, 0) AS sr_bonus
                FROM project_context pc
                JOIN project_master pm ON pc.project_id = pm.id
                {_pool_where}
            ''', _pool_params)
            pool_rows = cursor.fetchall()
            for is_verified, kp1, kp2, kp3, sr in pool_rows:
                row_total = round(float(kp1 or 0) + float(kp2 or 0) + float(kp3 or 0) + float(sr or 0), 2)
                if row_total == 0:
                    continue
                if is_verified:
                    profit_pool['paid_amount']  += row_total
                    profit_pool['paid_count']   += 1
                else:
                    profit_pool['pending_amount'] += row_total
                    profit_pool['pending_count']  += 1
            profit_pool['pending_amount'] = round(profit_pool['pending_amount'], 2)
            profit_pool['paid_amount']    = round(profit_pool['paid_amount'],    2)

        # ─ 6. 双公司对比数据（company_breakdown）──────────────────
        company_breakdown = {
            e['code']: {'name': e['short_name'], 'sales': 0, 'profit': 0, 'out_tax': 0, 'in_tax': 0, 'vat': 0}
            for e in list_entities(enabled_only=True)
        }

        if has_context:
            pm_cols_bd    = _get_cols(cursor, 'project_master')
            has_pm_src_bd = 'source'   in pm_cols_bd
            has_pm_cat_bd = 'category' in pm_cols_bd

            # 毛利润汇总口径：严格排除税务筹划（tax_planning）类项目——这类项目只有
            # 进项发票/采购付款，没有对应销售收入，毛利润恒为负的纯支出成本，若纳入
            # 双公司毛利润对比会把正常业务的经营利润拉偏为负数。增值税不受此限制
            # （见下方 _sum_tax_col，直查发票表，税务筹划的进项留抵税额仍全额参与
            # 增值税汇总的正负相抵）。
            _tax_planning_exclude = "(pm.category IS NULL OR pm.category != 'tax_planning')" if has_pm_cat_bd else '1=1'

            for co_key, co_clause in [(c, source_clause(c, 'pm.source')) for c in company_breakdown]:
                if has_pm_src_bd:
                    try:
                        # 数据隔离：sales 仅统计自己名下项目的销售额/毛利
                        _bd_where = (f'WHERE {co_clause} AND {_tax_planning_exclude} AND pm.owner_id = ?'
                                     if _is_sales else
                                     f'WHERE {co_clause} AND {_tax_planning_exclude}')
                        _bd_params = [_sales_uid] if _is_sales else []
                        cursor.execute(f'''
                            SELECT
                                COALESCE(SUM(pc.sales_contract), 0),
                                COALESCE(SUM(pc.gross_profit),   0)
                            FROM project_context pc
                            JOIN project_master pm ON pc.project_id = pm.id
                            {_bd_where}
                        ''', _bd_params)
                        r = cursor.fetchone()
                        company_breakdown[co_key]['sales']  = round(float(r[0] or 0), 2)
                        company_breakdown[co_key]['profit'] = round(float(r[1] or 0), 2)
                    except Exception:
                        pass

                # 进销项税额直接汇总全公司发票表，不与任何单一项目绑定，
                # 不具备"归属人"概念（与 vat_monitor 同理），此处不做 sales 隔离。
                for tbl, tax_key in [('out_invoice', 'out_tax'), ('in_invoice', 'in_tax')]:
                    company_breakdown[co_key][tax_key] = _sum_tax_col(tbl, company_override=co_key)

                vat_val = company_breakdown[co_key]['out_tax'] - company_breakdown[co_key]['in_tax']
                company_breakdown[co_key]['vat'] = round(vat_val, 2)

        # 分税预警追加到 vat_monitor
        vat_data['by_company'] = {code: v['vat'] for code, v in company_breakdown.items()}

        return jsonify({
            'success': True,
            'data': {
                'vat_monitor':       vat_data,
                'invoice_drill':     invoice_drill,
                'commission_board':  commission_board,
                'sales_analysis':    sales_analysis,
                'profit_pool':       profit_pool,
                'company_breakdown': company_breakdown,
                'active_company':    company,
            }
        })

# ─── 管理支出 API ──────────────────────────────────────────────

@api_bp.route('/api/dashboard/expense', methods=['GET'])
@api_error_handler
@require_roles('admin', 'finance')  # 工资/手续费/行政费用等公司内部管理支出，销售不可见
def get_dashboard_expense():
    """
    管理支出仪表板：
      - salary:      工资（category='salary'）
      - finance_fee: 手续费（category='finance_fee'）
      - admin:       行政费用（category='admin'）
      - net_profit:  净利润估算（业务毛利润 - 各类管理支出）
    支持 company / year / month 参数。
    """
    from core.db_connection import db_connection
    from flask import request as _req
    import datetime

    company = _req.args.get('company', 'all').strip()

    now = datetime.datetime.now()
    _req_year  = _req.args.get('year',  '').strip()
    _req_month = _req.args.get('month', '').strip()
    try:
        q_year  = str(int(_req_year))           if _req_year  else str(now.year)
        q_month = str(int(_req_month)).zfill(2) if _req_month else str(now.month).zfill(2)
    except ValueError:
        q_year, q_month = str(now.year), str(now.month).zfill(2)

    import json as _json_exp

    with db_connection() as conn:
        cursor = conn.cursor()

        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='project_master'")
        if not cursor.fetchone():
            return jsonify({'success': True, 'data': {
                'salary': {'total': 0, 'count': 0, 'items': []},
                'finance_fee': {'total': 0, 'count': 0, 'items': []},
                'admin': {'total': 0, 'count': 0, 'items': []},
                'net_profit': {'gross_profit': 0, 'total_expense': 0, 'net': 0},
            }})

        pm_cols       = {r[1] for r in cursor.execute('PRAGMA table_info(project_master)').fetchall()}
        has_category  = 'category' in pm_cols
        has_source    = 'source'   in pm_cols
        has_context   = cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='project_context'"
        ).fetchone() is not None

        result = {}

        if not has_category or not has_context:
            for cat_key, cat_label in [('salary', '工资'), ('finance_fee', '手续费'), ('admin', '行政费用')]:
                result[cat_key] = {'label': cat_label, 'total': 0, 'count': 0, 'items': []}
            result['net_profit'] = {
                'gross_profit': 0, 'salary': 0, 'finance_fee': 0, 'admin': 0,
                'total_expense': 0, 'net': 0, 'period': f'{q_year}-{q_month}',
            }
            return jsonify({'success': True, 'data': result})

        def _company_match(source):
            """公司归属过滤：与旧版 SQL 片段语义保持一致，改为 Python 侧判断。"""
            if company == 'all' or not has_source:
                return True
            if company == _dflt_src():
                return source is None or source == '' or source == company
            return source == company

        # 期间字符串规整：reconciliation_year/month 均为 TEXT 列，历史数据中
        # 月份存在 '8' 与 '08' 两种写法混用。若直接用 SQL "col = ?" 绑定整型月份，
        # SQLite 会按列的 TEXT 亲和性把参数转成字符串再比较，只能命中其中一种写法，
        # 导致该月数据被重复统计、或恰好命中另一条却属于不同月份的记录（即页面上
        # "统计数量对但金额/月份错乱"的直接原因）。这里改为一次性取出该分类下的
        # 全部记录，在 Python 侧用规整后的字符串严格比较，两种写法都能正确匹配。
        def _norm_period(y, m):
            y_str = str(y).strip() if y not in (None, '') else ''
            m_str = str(m).strip() if m not in (None, '') else ''
            if m_str:
                try:
                    m_str = str(int(m_str)).zfill(2)
                except ValueError:
                    pass
            return y_str, m_str

        # 卡槽类型 → (表名, 金额列)：仅覆盖支出侧（银行支出 / 进项发票），
        # 与 view2_financial_report 报表口径保持一致
        _EXP_SLOT_MAP = {
            'bank_pay':   ('bank_flow',  '借方发生额(支取)'),
            'in_invoice': ('in_invoice', '价税合计'),
        }
        _EXP_SLOT_FALLBACK = {'bank_pay': ('bank_flow', '借方发生额')}

        def _slot_pay_amount(slot_val, slot_type):
            if not slot_val:
                return 0.0
            tbl, col = _EXP_SLOT_MAP.get(slot_type, _EXP_SLOT_MAP['bank_pay'])
            v = _sum_slot_core(cursor, slot_val, tbl, col)
            if v == 0 and slot_type in _EXP_SLOT_FALLBACK:
                f_tbl, f_col = _EXP_SLOT_FALLBACK[slot_type]
                v = _sum_slot_core(cursor, slot_val, f_tbl, f_col)
            return v

        def _project_expense_amount(row):
            """按卡槽聚合计算单个支出类项目的实际金额（工资/手续费/行政费用）。
            支出类项目的真实金额记录在卡槽（银行流水/进项发票），而不是
            project_context.sales_contract —— 两者对此类项目基本不会填写，
            这就是此前金额恒为 ¥0.00 的根本原因。卡槽为空时才回退到合同字段。
            """
            (slot_bank_pay, slot_in_invoice, slot_c1, slot_c2, slot_c3, slot_c4,
             slot_config_raw, purchase_contract, sales_contract) = row

            slot_config = {}
            if slot_config_raw:
                try:
                    slot_config = _json_exp.loads(slot_config_raw)
                except Exception:
                    pass

            total = 0.0
            total += _slot_pay_amount(slot_bank_pay,   'bank_pay')
            total += _slot_pay_amount(slot_in_invoice, 'in_invoice')
            for slot_key, slot_val in [('slot1', slot_c1), ('slot2', slot_c2),
                                        ('slot3', slot_c3), ('slot4', slot_c4)]:
                if not slot_val:
                    continue
                slot_type = slot_config.get(slot_key, 'bank_pay')
                if slot_type in _EXP_SLOT_MAP:
                    total += _slot_pay_amount(slot_val, slot_type)
            total = round(total, 2)

            if total == 0:
                # 卡槽未挂载任何数据：回退到合同字段（取非零的那个，取绝对值）
                total = round(abs(purchase_contract or 0) or abs(sales_contract or 0), 2)
            return total

        # ── 各分类汇总 ─────────────────────────────────────────
        for cat_key, cat_label in [
            ('salary',      '工资'),
            ('finance_fee', '手续费'),
            ('admin',       '行政费用'),
        ]:
            try:
                cursor.execute('''
                    SELECT pm.project_name, pm.source,
                           pm.slot_bank_pay, pm.slot_in_invoice,
                           pm.slot_custom_1, pm.slot_custom_2, pm.slot_custom_3, pm.slot_custom_4,
                           pm.slot_config,
                           pc.purchase_contract, pc.sales_contract,
                           pc.reconciliation_year, pc.reconciliation_month
                    FROM project_master pm
                    JOIN project_context pc ON pc.project_id = pm.id
                    WHERE pm.category = ?
                ''', (cat_key,))
                rows = cursor.fetchall()

                matched_items  = []   # 精确匹配当前 年-月 的条目
                unlabeled_items = []  # 周期字段缺失/不完整的条目：始终展示，避免被静默过滤丢弃

                for r in rows:
                    (pname, source, slot_bank_pay, slot_in_invoice,
                     slot_c1, slot_c2, slot_c3, slot_c4, slot_config_raw,
                     purchase_contract, sales_contract, ry, rm) = r

                    if not _company_match(source):
                        continue

                    ry_str, rm_str = _norm_period(ry, rm)
                    amount_row = (slot_bank_pay, slot_in_invoice, slot_c1, slot_c2, slot_c3, slot_c4,
                                  slot_config_raw, purchase_contract, sales_contract)

                    if ry_str and rm_str:
                        if ry_str != q_year or rm_str != q_month:
                            continue  # 精确周期不匹配当前筛选月份，不计入
                        amount = _project_expense_amount(amount_row)
                        matched_items.append({
                            'name': pname, 'amount': amount, 'period': f'{ry_str}-{rm_str}',
                        })
                    else:
                        # 周期字段不完整（只有年份，或年月均缺失）：无法归属到具体月份，
                        # 不能直接丢弃（会导致行政费用中"招标保证金"之类的条目彻底消失），
                        # 因此始终展示并计入合计，同时用明确的标签提示需要补齐周期。
                        amount = _project_expense_amount(amount_row)
                        period_label = f'{ry_str}-未设置月份' if ry_str else '未设置周期'
                        unlabeled_items.append({
                            'name': pname, 'amount': amount, 'period': period_label,
                        })

                items = sorted(matched_items, key=lambda x: x['amount'], reverse=True) + unlabeled_items
                total = round(sum(i['amount'] for i in items), 2)

                result[cat_key] = {
                    'label': cat_label,
                    'total': total,
                    'count': len(items),
                    'items': items[:20],
                }
            except Exception:
                result[cat_key] = {'label': cat_label, 'total': 0, 'count': 0, 'items': []}

        # ── 净利润估算 ─────────────────────────────────────────────
        # 业务毛利润：同样改为 Python 侧周期比较，避免与支出侧同样的 TEXT/INT 比较陷阱。
        # 分类口径：只统计 business（普通业务，含旧数据 category 为空的情况）——这一
        # WHERE 条件本身就天然排除了 salary/admin/finance_fee/guodan/yahuo，也排除了
        # tax_planning（税务筹划）纯支出类项目，与"全局毛利润/净利润汇总严格排除税务
        # 筹划类项目"的口径要求一致，避免税务筹划的负毛利润把正常业务的经营利润拉偏
        # 为负数。
        # 注：此前这里还有一段用 SQL COALESCE(SUM(...)) 重新计算并覆盖 gross_profit 的
        # 代码，其中引用了本函数内根本不存在的 co_clause 变量（该名字只在另一个函数
        # get_dashboard_advanced 里定义），必然抛出 NameError 被 except 吞掉，导致
        # gross_profit 每次都被强制重置为 0——净利润估算大卡因此永远只显示"-总支出"，
        # 业务毛利润完全消失。现在移除该覆盖逻辑，只保留下面这段真正生效、且已正确按
        # business 口径过滤的 Python 侧汇总。
        gross_profit = 0.0
        try:
            cat_clause = "(pm.category = 'business' OR pm.category IS NULL)" if has_category else '1=1'
            cursor.execute(f'''
                SELECT pc.gross_profit, pc.reconciliation_year, pc.reconciliation_month, pm.source
                FROM project_context pc
                JOIN project_master pm ON pc.project_id = pm.id
                WHERE {cat_clause}
            ''')
            gp_total = 0.0
            for gp, gp_ry, gp_rm, gp_src in cursor.fetchall():
                gp_ry_str, gp_rm_str = _norm_period(gp_ry, gp_rm)
                if gp_ry_str != q_year or gp_rm_str != q_month:
                    continue
                if not _company_match(gp_src):
                    continue
                gp_total += float(gp or 0)
            gross_profit = round(gp_total, 2)
        except Exception:
            gross_profit = 0.0

        total_expense = round(
            result.get('salary', {}).get('total', 0)
            + result.get('finance_fee', {}).get('total', 0)
            + result.get('admin', {}).get('total', 0),
            2
        )
        net = round(gross_profit - total_expense, 2)

        result['net_profit'] = {
            'gross_profit':  gross_profit,
            'salary':        result.get('salary', {}).get('total', 0),
            'finance_fee':   result.get('finance_fee', {}).get('total', 0),
            'admin':         result.get('admin', {}).get('total', 0),
            'total_expense': total_expense,
            'net':           net,
            'period':        f'{q_year}-{q_month}',
        }

        return jsonify({'success': True, 'data': result})


# ──── 轨道式项目画布 API ──────────────────────────────────────────

def _ensure_project_master_table(cursor):
    """确保 project_master 表存在"""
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
                      created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                      updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
    
    # 检查并添加缺失的列
    cursor.execute("PRAGMA table_info(project_master)")
    columns = [row[1] for row in cursor.fetchall()]
    
    if 'slot_project_context' not in columns:
        cursor.execute('ALTER TABLE project_master ADD COLUMN slot_project_context TEXT')
    if 'is_verified' not in columns:
        cursor.execute('ALTER TABLE project_master ADD COLUMN is_verified INTEGER DEFAULT 0')
    if 'slot_config' not in columns:
        cursor.execute('ALTER TABLE project_master ADD COLUMN slot_config TEXT')
    
    # 特殊项目的自定义卡槽字段
    if 'slot_custom_1' not in columns:
        cursor.execute('ALTER TABLE project_master ADD COLUMN slot_custom_1 TEXT')
    if 'slot_custom_2' not in columns:
        cursor.execute('ALTER TABLE project_master ADD COLUMN slot_custom_2 TEXT')
    if 'slot_custom_3' not in columns:
        cursor.execute('ALTER TABLE project_master ADD COLUMN slot_custom_3 TEXT')
    if 'slot_custom_4' not in columns:
        cursor.execute('ALTER TABLE project_master ADD COLUMN slot_custom_4 TEXT')
    if 'source' not in columns:
        # 存量记录全部归属默认主体
        cursor.execute("ALTER TABLE project_master ADD COLUMN source TEXT DEFAULT '" + _dflt_src() + "'")
    if 'project_type' not in columns:
        # normal / special / guodan / yahuo
        cursor.execute("ALTER TABLE project_master ADD COLUMN project_type TEXT DEFAULT 'normal'")

    # 三角色权限体系：项目归属 + 锁定
    if 'owner_id' not in columns:
        # 创建该项目的用户 id；NULL = 存量历史数据，无归属（仅 admin/finance 可见）
        cursor.execute('ALTER TABLE project_master ADD COLUMN owner_id INTEGER')
    if 'is_locked' not in columns:
        cursor.execute('ALTER TABLE project_master ADD COLUMN is_locked INTEGER DEFAULT 0')
    if 'locked_by' not in columns:
        # 锁定操作人的用户名，用于前端展示"由谁锁定"
        cursor.execute('ALTER TABLE project_master ADD COLUMN locked_by TEXT')
    if 'locked_at' not in columns:
        cursor.execute('ALTER TABLE project_master ADD COLUMN locked_at TIMESTAMP')

def _ensure_project_context_table(cursor):
    """确保 project_context 表存在"""
    cursor.execute('''CREATE TABLE IF NOT EXISTS project_context (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      project_id INTEGER NOT NULL,
                      reconciliation_year TEXT,
                      reconciliation_month TEXT,
                      cost_total REAL DEFAULT 0,
                      sales_total REAL DEFAULT 0,
                      gross_profit REAL DEFAULT 0,
                      remark TEXT DEFAULT '',
                      created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                      updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')

    # 先查询已有列，只对缺失列执行 ALTER TABLE，避免异常污染当前事务
    # 原 bare-except 写法在 Python sqlite3 线程缓存连接上，
    # ALTER TABLE 失败 + pass 会使连接残留在"事务出错"状态，
    # 导致后续 UPDATE 语句报 OperationalError -> 500
    cursor.execute("PRAGMA table_info(project_context)")
    existing_cols = {row[1] for row in cursor.fetchall()}

    for col_name, col_def in [
        ("remark",                        "TEXT DEFAULT ''"),
        ("purchase_contract",             "REAL DEFAULT 0"),
        ("sales_contract",                "REAL DEFAULT 0"),
        # view2 新增字段 - 关键人
        ("key_person_name",               "TEXT DEFAULT ''"),
        ("key_person_ratio",              "REAL DEFAULT 0"),
        ("key_person_passthrough_rate",   "REAL DEFAULT 0"),
        ("key_person_amount",             "REAL DEFAULT 0"),
        ("key_person_vat_rate",           "REAL DEFAULT 0"),
        ("key_person_income_tax_rate",    "REAL DEFAULT 0"),
        ("key_person_vat",                "REAL DEFAULT 0"),
        ("key_person_income_tax",         "REAL DEFAULT 0"),
        ("key_person_net",                "REAL DEFAULT 0"),
        # view2 新增字段 - 关键人2
        ("key_person2_name",              "TEXT DEFAULT ''"),
        ("key_person2_ratio",             "REAL DEFAULT 0"),
        ("key_person2_passthrough_rate",  "REAL DEFAULT 0"),
        ("key_person2_amount",            "REAL DEFAULT 0"),
        ("key_person2_vat_rate",          "REAL DEFAULT 0"),
        ("key_person2_income_tax_rate",   "REAL DEFAULT 0"),
        ("key_person2_vat",               "REAL DEFAULT 0"),
        ("key_person2_income_tax",        "REAL DEFAULT 0"),
        ("key_person2_net",               "REAL DEFAULT 0"),
        # view2 新增字段 - 关键人3
        ("key_person3_name",              "TEXT DEFAULT ''"),
        ("key_person3_ratio",             "REAL DEFAULT 0"),
        ("key_person3_passthrough_rate",  "REAL DEFAULT 0"),
        ("key_person3_amount",            "REAL DEFAULT 0"),
        ("key_person3_vat_rate",          "REAL DEFAULT 0"),
        ("key_person3_income_tax_rate",   "REAL DEFAULT 0"),
        ("key_person3_vat",               "REAL DEFAULT 0"),
        ("key_person3_income_tax",        "REAL DEFAULT 0"),
        ("key_person3_net",               "REAL DEFAULT 0"),
        # view2 新增字段 - 销售代表
        ("sales_rep_name",                "TEXT DEFAULT ''"),
        ("sales_rep_bonus_rate",          "REAL DEFAULT 0"),
        ("sales_rep_vat_rate",            "REAL DEFAULT 0"),
        ("sales_rep_pretax",              "REAL DEFAULT 0"),
        ("sales_rep_vat_calc",            "REAL DEFAULT 0"),
        ("sales_rep_bonus",               "REAL DEFAULT 0"),
        # view2 新增字段 - 增值税汇总 / 所得税汇总
        ("vat_total",                     "REAL DEFAULT 0"),
        ("income_tax_total",              "REAL DEFAULT 0"),
        # 发票增值税率（整数存储，如 13 代表 13%，默认 13）
        ("invoice_vat_rate",              "REAL DEFAULT 13"),
        # 项目属性配置大弹窗新增字段 - 过单（is_passthrough 为真时，
        # 留点金额取 passthrough_amount 或 毛利润×passthrough_rate 二者之一，前端互斥。
        ("is_passthrough",                "INTEGER DEFAULT 0"),
        ("passthrough_rate",              "REAL DEFAULT 0"),
        ("passthrough_amount",            "REAL DEFAULT 0"),
        ("passthrough_note",              "TEXT DEFAULT ''"),
        # 项目属性配置大弹窗新增字段 - 税务筹划 / 无票采购核销开关
        ("is_tax_planning_no_profit",     "INTEGER DEFAULT 0"),
        # 项目属性配置大弹窗新增字段 - 关键人1/2/3 分成计算基数：
        # 'contract'(销售合同额) / 'gross_profit'(毛利润) / 'net_profit'(纯利润) / 'fixed'(固定金额)
        # 默认值特意选择 'net_profit'，而不是计划草稿里的 'contract'：
        # 现有公式（改造前）本来就是"(毛利润 - 工序扣减) × 比例% + 固定金额"这种
        # net_profit 风格的算法，如果默认改成 'contract'（销售合同额），所有历史
        # 已配置项目在这次改造上线的瞬间就会改用一个数量级完全不同的基数重新计算
        # 关键人分成——这是必须避免的静默数据回归。默认 'net_profit' 才能保证
        # 未主动修改配置的历史项目算出的分成金额与改造前完全一致。
        ("key_person1_calc_base",         "TEXT DEFAULT 'net_profit'"),
        ("key_person2_calc_base",         "TEXT DEFAULT 'net_profit'"),
        ("key_person3_calc_base",         "TEXT DEFAULT 'net_profit'"),
    ]:
        if col_name not in existing_cols:
            cursor.execute(f"ALTER TABLE project_context ADD COLUMN {col_name} {col_def}")

@api_bp.route('/api/projects', methods=['GET'])
@api_error_handler
def get_projects():
    """获取项目列表。
    销售（sales）角色只能看到自己创建的项目（owner_id = 自己）；
    存量历史项目（owner_id 为空）以及他人创建的项目对销售不可见。
    管理员（admin）/财务（finance）不受归属限制，可见全部项目。"""
    with db_connection() as conn:
        cursor = conn.cursor()
        _ensure_project_master_table(cursor)

        role = get_current_role()
        if role == 'sales':
            # 本文件内的 safe_read_sql(query, conn) 不支持参数化占位符，
            # 这里的 user_id 来自 session（int，非用户可控字符串），直接拼接安全。
            uid = int(get_current_user_id())
            query = f'SELECT * FROM project_master WHERE owner_id = {uid} ORDER BY created_at DESC'
        else:
            query = 'SELECT * FROM project_master ORDER BY created_at DESC'
        df = safe_read_sql(query, conn)
        # locked_at 允许为空，pandas 会把 NULL 读成 NaT，jsonify 无法序列化 NaT，需先转为 None
        if 'locked_at' in df.columns:
            df['locked_at'] = df['locked_at'].astype(object).where(df['locked_at'].notna(), None)
        data = df.to_dict(orient='records')

        # 补充 owner_username：前端项目卡头部展示「所属业务员」需要用户名而非纯 id
        if data:
            cursor.execute('SELECT id, username FROM users')
            uid_to_name = {r[0]: r[1] for r in cursor.fetchall()}
            for item in data:
                oid = item.get('owner_id')
                item['owner_username'] = uid_to_name.get(oid) if oid else None

        # 标记每个项目里已失效（指向已删除记录）的引用，并用有效完成度覆盖返回值
        _annotate_projects_with_orphans(cursor, data)

        # 跨主体协作关联：项目卡标题旁的联动徽标
        _link_map = plk.get_link_map(cursor)
        for item in data:
            _lk = _link_map.get(item.get('id'))
            item['cross_link'] = None if not _lk else {
                'role': _lk['role'],
                'counterpart_id': _lk['counterpart_id'],
                'counterpart_name': _lk['counterpart_name'],
                'counterpart_source': _lk['counterpart_source'],
                'internal_status': _lk['internal_status'],
                'status_label': _lk['status_label'],
                'delta_alert': _lk['delta_alert'],
            }

        print(f"[v0 API] /api/projects 返回 {len(data)} 个项目")
        return jsonify({'success': True, 'data': data})

@api_bp.route('/api/projects', methods=['POST'])
@api_error_handler
def create_project():
    """创建新项目"""
    data = request.json
    project_name = data.get('project_name', '').strip()
    slot_config  = data.get('slot_config')           # 卡槽配置（仅特殊项目）
    source       = normalize_source(data.get('source'))
    if source not in get_all_entity_codes():
        raise ValidationError(f"无效的所属主体: {source}")
    category     = data.get('category', 'business')  # 项目分类
    project_type = data.get('project_type', 'normal') # 项目类型

    VALID_TYPES = {'normal', 'special', 'guodan', 'yahuo'}
    if project_type not in VALID_TYPES:
        project_type = 'normal'

    if not project_name:
        raise ValidationError("项目名称不能为空")

    from core.db_connection import db_cursor
    from datetime import datetime
    import json

    try:
        with db_cursor() as cursor:
            _ensure_project_master_table(cursor)
            _ensure_project_context_table(cursor)
            _ensure_category_definitions_table(cursor)
            # 动态校验：从数据库读取合法分类 key
            if category not in _get_valid_category_keys(cursor):
                category = 'business'
            cols = {r[1] for r in cursor.execute('PRAGMA table_info(project_master)').fetchall()}
            has_category     = 'category'     in cols
            has_project_type = 'project_type' in cols

            # 动态构建 INSERT 字段列表
            fields = ['project_name', 'source']
            values = [project_name, source]
            if has_category:
                fields.append('category'); values.append(category)
            if has_project_type:
                fields.append('project_type'); values.append(project_type)
            if slot_config:
                fields.append('slot_config'); values.append(json.dumps(slot_config))
            # 记录创建者归属：sales 角色的项目列表按此字段过滤
            fields.append('owner_id'); values.append(get_current_user_id())

            placeholders = ', '.join(['?'] * len(fields))
            cursor.execute(
                f"INSERT INTO project_master ({', '.join(fields)}) VALUES ({placeholders})",
                values
            )
            
            project_id = cursor.lastrowid
            print(f"[v0 API] 项目ID: {project_id}")
            
            # 创建项目属性卡片（对账卡）
            current_year = datetime.now().year
            current_month = datetime.now().month
            print(f"[v0 API] 创建对账卡: year={current_year}, month={current_month}")
            cursor.execute(
                'INSERT INTO project_context (project_id, reconciliation_year, reconciliation_month) VALUES (?, ?, ?)',
                (project_id, str(current_year), str(current_month))
            )
            context_id = cursor.lastrowid
            print(f"[v0 API] 对账卡ID: {context_id}")
            
            # 关联项目属性卡到槽位（项目属性不计入完成度）
            slot_value = f"project_context:{context_id}"
            cursor.execute(
                'UPDATE project_master SET slot_project_context = ? WHERE id = ?',
                (slot_value, project_id)
            )
            print(f"[v0 API] 项目创建成功: {project_id}")
            
        return jsonify({'success': True, 'project_id': project_id, 'message': '项目创建成功'})
    except Exception as e:
        print(f"[v0 API ERROR] 创建项目失败: {str(e)}")
        import traceback
        traceback.print_exc()
        raise

@api_bp.route('/api/projects/batch', methods=['POST'])
@api_error_handler
def create_projects_batch():
    """批量创建项目"""
    data = request.json
    project_names = data.get('project_names', [])
    reconciliation_year = data.get('reconciliation_year')
    reconciliation_month = data.get('reconciliation_month')
    source = normalize_source(data.get('source'))
    if source not in get_all_entity_codes():
        raise ValidationError(f"无效的所属主体: {source}")

    if not project_names or not isinstance(project_names, list):
        raise ValidationError("项目名称列表不能为空")

    if not reconciliation_year or not reconciliation_month:
        raise ValidationError("对账年份和月份不能为空")
    
    from core.db_connection import db_cursor
    from datetime import datetime
    import json
    
    created = []
    skipped = []
    errors = []
    
    with db_cursor() as cursor:
        _ensure_project_master_table(cursor)
        _ensure_project_context_table(cursor)
        
        # 获取当前已存在的项目名称
        cursor.execute('SELECT project_name FROM project_master')
        existing_names = {row[0] for row in cursor.fetchall()}
        
        for project_name in project_names:
            project_name = project_name.strip()
            if not project_name:
                continue
            
            # 检查是否已存在
            if project_name in existing_names:
                skipped.append(project_name)
                continue
            
            try:
                # 创建项目（含来源标记 + 创建者归属）
                cursor.execute(
                    'INSERT INTO project_master (project_name, source, owner_id) VALUES (?, ?, ?)',
                    (project_name, source, get_current_user_id())
                )
                project_id = cursor.lastrowid
                
                # 创建对账卡（使用传入的年份和月份）
                cursor.execute(
                    'INSERT INTO project_context (project_id, reconciliation_year, reconciliation_month) VALUES (?, ?, ?)',
                    (project_id, str(reconciliation_year), str(reconciliation_month))
                )
                context_id = cursor.lastrowid
                
                # 关联对账卡到项目
                slot_value = f"project_context:{context_id}"
                cursor.execute(
                    'UPDATE project_master SET slot_project_context = ? WHERE id = ?',
                    (slot_value, project_id)
                )
                
                created.append({'id': project_id, 'name': project_name})
                existing_names.add(project_name)
                
            except Exception as e:
                errors.append({'name': project_name, 'error': str(e)})
    
    return jsonify({
        'success': True,
        'created': created,
        'skipped': skipped,
        'errors': errors,
        'message': f'成功创建 {len(created)} 个项目，跳过 {len(skipped)} 个重复项目，失败 {len(errors)} 个'
    })

@api_bp.route('/api/projects/<int:project_id>/verify', methods=['POST'])
@api_error_handler
def verify_project(project_id):
    """标记项目为已验证（正常）"""
    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_project_master_table(cursor)
        _check_project_editable(cursor, project_id)
        cursor.execute(
            'UPDATE project_master SET is_verified = 1, updated_at = CURRENT_TIMESTAMP WHERE id = ?',
            (project_id,)
        )
        if cursor.rowcount == 0:
            raise NotFoundError(f"项目不存在: {project_id}")
    
    return jsonify({'success': True, 'message': '项目已标记为正常'})

@api_bp.route('/api/projects/<int:project_id>/lock', methods=['POST'])
@api_error_handler
@require_roles('admin', 'finance')
def lock_project(project_id):
    """锁定项目：仅 admin/finance 可操作。锁定后 sales 角色无法再编辑
    该项目下的卡槽拖拽、项目属性表单、卡槽配置及删除操作。"""
    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_project_master_table(cursor)
        cursor.execute(
            'UPDATE project_master SET is_locked = 1, locked_by = ?, locked_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP WHERE id = ?',
            (get_current_username(), project_id)
        )
        if cursor.rowcount == 0:
            raise NotFoundError(f"项目不存在: {project_id}")
    return jsonify({'success': True, 'message': '项目已锁定'})

@api_bp.route('/api/projects/<int:project_id>/unlock', methods=['POST'])
@api_error_handler
@require_roles('admin', 'finance')
def unlock_project(project_id):
    """解锁项目：仅 admin/finance 可操作。"""
    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_project_master_table(cursor)
        cursor.execute(
            'UPDATE project_master SET is_locked = 0, locked_by = NULL, locked_at = NULL, updated_at = CURRENT_TIMESTAMP WHERE id = ?',
            (project_id,)
        )
        if cursor.rowcount == 0:
            raise NotFoundError(f"项目不存在: {project_id}")
    return jsonify({'success': True, 'message': '项目已解锁'})

@api_bp.route('/api/projects/<int:project_id>', methods=['PUT'])
@api_error_handler
def update_project(project_id):
    """更新项目信息：project_name / category 为必传的基础字段（向后兼容原有
    调用方，如项目属性配置大弹窗、卡槽标题重命名场景）；source（所属主体）、
    is_locked（项目锁定）、is_verified（财务人工核实）三个字段为可选——请求体
    里出现某个 key 才会触碰对应列，不出现则完全不动，避免影响只传
    project_name/category ���旧调用方。

    is_locked 仅 admin/finance 可携带（与独立的 /lock、/unlock 端点权限语义
    保持一致）；is_verified 无角色限制（与独立的 /verify 端点一致，但这里额外
    支持置 0——/verify 端点历史上只能单向标记为"正常"，从未支持取消标记，
    这是本次新增的唯一真正的新能力）。这三个可选字段和独立端点最终写的是
    同一批 project_master 列，两条路径操作后状态永远一致。
    """
    data = request.json
    project_name = data.get('project_name', '').strip()
    category     = data.get('category', '').strip()

    if not project_name:
        raise ValidationError("项目名称不能为空")

    has_source      = 'source' in data
    has_is_locked   = 'is_locked' in data
    has_is_verified = 'is_verified' in data

    source = (data.get('source') or '').strip() if has_source else None
    if has_source and source and source not in get_all_entity_codes():
        raise ValidationError(f"无效的所属主体: {source}")

    if has_is_locked:
        # 与 lock_project/unlock_project 完全一致的角色限制：仅 admin/finance
        # 可以携带这个字段，其他角色若尝试传入直接拒绝，不能绕过独立端点的权限收敛。
        role = get_current_role()
        if role not in ('admin', 'finance'):
            raise ForbiddenError('仅管理员/财务可操作项目锁定状态')
    is_locked = bool(data.get('is_locked')) if has_is_locked else None

    is_verified = bool(data.get('is_verified')) if has_is_verified else None

    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_project_master_table(cursor)
        _check_project_editable(cursor, project_id)
        _ensure_category_definitions_table(cursor)
        # 动态校验
        if category and category not in _get_valid_category_keys(cursor):
            raise ValidationError(f"无效的分类值: {category}")
        cols = {r[1] for r in cursor.execute('PRAGMA table_info(project_master)').fetchall()}

        set_clauses = ['project_name = ?', 'updated_at = CURRENT_TIMESTAMP']
        params = [project_name]

        if category and 'category' in cols:
            set_clauses.append('category = ?')
            params.append(category)

        if has_source and 'source' in cols:
            set_clauses.append('source = ?')
            params.append(source or None)

        if has_is_locked and 'is_locked' in cols:
            set_clauses.append('is_locked = ?')
            params.append(1 if is_locked else 0)
            if is_locked:
                set_clauses.append('locked_by = ?')
                params.append(get_current_username())
                set_clauses.append('locked_at = CURRENT_TIMESTAMP')
            else:
                set_clauses.append('locked_by = NULL')
                set_clauses.append('locked_at = NULL')

        if has_is_verified and 'is_verified' in cols:
            set_clauses.append('is_verified = ?')
            params.append(1 if is_verified else 0)

        params.append(project_id)
        cursor.execute(
            f'UPDATE project_master SET {", ".join(set_clauses)} WHERE id = ?',
            params
        )

        if cursor.rowcount == 0:
            raise NotFoundError(f"项目不存在: {project_id}")

    return jsonify({'success': True, 'message': '项目已更新', 'category': category or 'business'})


@api_bp.route('/api/projects/<int:project_id>/assign_owner', methods=['POST'])
@api_error_handler
@require_roles('admin')  # 仅管理员可重新分配项目归属；非管理员请求由 require_roles 统一返回 403
def assign_project_owner(project_id):
    """管理员将项目重新分配给指定业务员（role='sales' 的用户）。

    请求体: { "owner_id": <int> }         → 分配给指定业务员（必须是 sales 角色）
            { "owner_id": null }          → 取消归属（项目变为未分配，历史数据兼容行为）
    分配后目标业务员刷新页面即可在 /api/projects、看板汇总、仪表板中看到该项目
    ——这些接口均已按 owner_id 过滤，此接口只需更新 project_master.owner_id 本身。
    """
    data = request.json or {}
    owner_id = data.get('owner_id', None)

    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_project_master_table(cursor)

        cursor.execute('SELECT id FROM project_master WHERE id = ?', (project_id,))
        if not cursor.fetchone():
            raise NotFoundError(f"项目不存在: {project_id}")

        if owner_id in (None, '', 0):
            cursor.execute(
                'UPDATE project_master SET owner_id = NULL, updated_at = CURRENT_TIMESTAMP WHERE id = ?',
                (project_id,)
            )
            return jsonify({'success': True, 'message': '已取消项目归属分配',
                             'owner_id': None, 'owner_username': None})

        try:
            owner_id = int(owner_id)
        except (TypeError, ValueError):
            raise ValidationError("owner_id 必须为有效的用户ID")

        cursor.execute('SELECT id, username, role FROM users WHERE id = ?', (owner_id,))
        target_user = cursor.fetchone()
        if not target_user:
            raise ValidationError(f"目标用户不存在: {owner_id}")
        if target_user[2] != 'sales':
            raise ValidationError("只能将项目分配给角色为「业务员」(sales) 的用户")

        cursor.execute(
            'UPDATE project_master SET owner_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?',
            (owner_id, project_id)
        )

    return jsonify({'success': True, 'message': f'项目已重新分配给 {target_user[1]}',
                     'owner_id': owner_id, 'owner_username': target_user[1]})


@api_bp.route('/api/projects/<int:project_id>/slot_config', methods=['PATCH'])
@api_error_handler
def update_slot_config(project_id):
    """
    更新项目卡槽配置（普通项目 → 特殊项目，或修改已有特殊项目的卡槽）。

    请求体:
        {
          "slot_config": {
              "slot1": "bank_pay",
              "slot2": "in_invoice",
              "slot3": "out_invoice",
              "slot4": "bank_receive"
          }
        }

    规则:
    - 允许的类型值: bank_pay | bank_receive | in_invoice | out_invoice | disabled
    - 非 disabled 的槽数量不超过 4
    - 数据迁移: 普通项目首次改配置，将原 slot_bank_pay/in_invoice/out_invoice/bank_receive
      的值迁移到对应类型的第一个 slot_custom_N，防止数据丢失
    """
    import json as _json

    data = request.json or {}
    raw_config = data.get('slot_config')
    if raw_config is None:
        raise ValidationError("缺少必要参数: slot_config")

    ALLOWED_TYPES = {'bank_pay', 'bank_receive', 'in_invoice', 'out_invoice', 'disabled'}
    SLOT_KEYS = ['slot1', 'slot2', 'slot3', 'slot4']

    # 补全缺失 key（默认 disabled）
    config = {}
    for k in SLOT_KEYS:
        v = raw_config.get(k, 'disabled')
        if v not in ALLOWED_TYPES:
            raise ValidationError(f"非法卡槽类型 '{v}'，允许值: {', '.join(sorted(ALLOWED_TYPES))}")
        config[k] = v

    active_count = sum(1 for v in config.values() if v != 'disabled')
    if active_count > 4:
        raise ValidationError(f"非 disabled 的卡槽不能超过 4 个，当前: {active_count}")

    from core.db_connection import db_cursor

    with db_cursor() as cursor:
        _ensure_project_master_table(cursor)
        _check_project_editable(cursor, project_id)

        cursor.execute(
            'SELECT slot_config, slot_bank_pay, slot_in_invoice, slot_out_invoice, slot_bank_receive FROM project_master WHERE id = ?',
            (project_id,)
        )
        row = cursor.fetchone()
        if not row:
            raise NotFoundError(f"项目不存在: {project_id}")

        old_config_raw, old_pay, old_in_inv, old_out_inv, old_receive = row

        # ── 数据迁移：普通项目首次转为特殊项目时 ──────────────────────
        # 将原固定槽的数据迁移到类型对应的第一个 slot_custom_N
        type_to_old_value = {
            'bank_pay':     old_pay,
            'in_invoice':   old_in_inv,
            'out_invoice':  old_out_inv,
            'bank_receive': old_receive
        }

        # 构建新的 slot_custom_1~4 值
        custom_values = {}
        for idx, key in enumerate(SLOT_KEYS):
            slot_num = idx + 1
            slot_type = config[key]
            if slot_type == 'disabled':
                custom_values[f'slot_custom_{slot_num}'] = None
            else:
                # 如果已有特殊项目配置，保留原 slot_custom_N 的数据；
                # 首次迁移时，若新槽类型与旧固定槽类型匹配，则复用旧数据
                if old_config_raw:
                    # 已是特殊项目，旧 slot_custom_N 的值通过直接读取获得
                    cursor.execute(f'SELECT slot_custom_{slot_num} FROM project_master WHERE id = ?', (project_id,))
                    existing = cursor.fetchone()
                    custom_values[f'slot_custom_{slot_num}'] = existing[0] if existing else None
                else:
                    # 普通项目首次迁移：迁移对应类型的旧值
                    migrated_val = type_to_old_value.get(slot_type)
                    custom_values[f'slot_custom_{slot_num}'] = migrated_val

        config_json = _json.dumps(config, ensure_ascii=False)

        cursor.execute(
            '''UPDATE project_master
               SET slot_config    = ?,
                   slot_custom_1  = ?,
                   slot_custom_2  = ?,
                   slot_custom_3  = ?,
                   slot_custom_4  = ?,
                   updated_at     = CURRENT_TIMESTAMP
               WHERE id = ?''',
            (
                config_json,
                custom_values.get('slot_custom_1'),
                custom_values.get('slot_custom_2'),
                custom_values.get('slot_custom_3'),
                custom_values.get('slot_custom_4'),
                project_id
            )
        )

    return jsonify({'success': True, 'message': '卡槽配置已更新', 'slot_config': config})


@api_bp.route('/api/projects/<int:project_id>', methods=['DELETE'])
@api_error_handler
def delete_project(project_id):
    """删除项目"""
    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_project_master_table(cursor)
        _check_project_editable(cursor, project_id)
        try:
            plk.assert_project_deletable(cursor, project_id)
        except plk.LinkError as e:
            raise ValidationError(str(e))
        cursor.execute('DELETE FROM project_master WHERE id = ?', (project_id,))
        if cursor.rowcount == 0:
            raise NotFoundError(f"项目不存在: {project_id}")
    
    return jsonify({'success': True, 'message': '项目已删除'})

# ───────────────────── 跨主体项目协作关联 ─────────────────────

@api_bp.route('/api/project_links/candidates', methods=['GET'])
@require_roles('admin', 'finance')
@api_error_handler
def project_link_candidates():
    """可作为关联对象的候选项目：与当前项目不同主体、未被关联、非纯支出分类。支持名称搜索。"""
    from core.db_connection import db_cursor
    project_id = request.args.get('project_id', type=int)
    keyword = (request.args.get('q') or '').strip()
    if not project_id:
        raise ValidationError('缺少 project_id')
    with db_cursor() as cursor:
        _ensure_project_master_table(cursor)
        plk.ensure_project_links_table(cursor)
        _ensure_project_context_table(cursor)
        ent_sql = plk.project_entity_sql(cursor)
        cursor.execute(f'SELECT {ent_sql} FROM project_master pm {plk.PROJECT_CONTEXT_JOIN} '
                       'WHERE pm.id = ?', (project_id,))
        me = cursor.fetchone()
        if not me:
            raise NotFoundError(f'项目不存在: {project_id}')
        my_source = plk.resolve_entity_code(me[0])
        cursor.execute(f'SELECT pm.id, pm.project_name, {ent_sql}, pm.category '
                       f'FROM project_master pm {plk.PROJECT_CONTEXT_JOIN} '
                       'WHERE pm.id != ? ORDER BY pm.id DESC', (project_id,))
        rows = cursor.fetchall()
        linked = plk.get_link_map(cursor)
        items = []
        for pid, name, src, cat in rows:
            code = plk.resolve_entity_code(src)
            if code == my_source or pid in linked:
                continue
            if (cat or 'business') in plk.EXPENSE_ONLY_CATEGORIES:
                continue
            if keyword and keyword.lower() not in (name or '').lower():
                continue
            label = plk.entity_label(code)
            items.append({'id': pid, 'project_name': name, 'source': code,
                          'source_name': label,
                          'display_name': f'[{label}] {name}'})
            if len(items) >= 100:
                break
    return jsonify({'success': True, 'data': items, 'my_source': my_source,
                    'my_source_name': plk.entity_label(my_source)})


@api_bp.route('/api/project_links/by_project/<int:project_id>', methods=['GET'])
@api_error_handler
def get_project_link_detail(project_id):
    """弹窗用：返回该项目的跨主体关联明细（含合并毛利与 Δ_I），无关联时 data 为 null。"""
    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_project_master_table(cursor)
        detail = plk.get_link_detail(cursor, project_id)
    return jsonify({'success': True, 'data': detail})


@api_bp.route('/api/project_links/map', methods=['GET'])
@api_error_handler
def get_project_link_badges():
    """画布用：{project_id: {role, counterpart_name, internal_status}}，用于联动徽标。"""
    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_project_master_table(cursor)
        link_map = plk.get_link_map(cursor)
        data = {str(pid): {'role': v['role'], 'counterpart_name': v['counterpart_name']}
                for pid, v in link_map.items()}
    return jsonify({'success': True, 'data': data})


@api_bp.route('/api/project_links', methods=['POST'])
@require_roles('admin', 'finance')
@api_error_handler
def create_project_link():
    """建立跨主体关联。body: sales_project_id, purchase_project_id, internal_amount?, internal_status?, remark?"""
    from core.db_connection import db_cursor
    data = request.json or {}
    try:
        sid = int(data.get('sales_project_id'))
        pid = int(data.get('purchase_project_id'))
    except (TypeError, ValueError):
        raise ValidationError('缺少销售侧或采购侧项目')
    with db_cursor() as cursor:
        _ensure_project_master_table(cursor)
        _ensure_project_context_table(cursor)
        try:
            link_id = plk.create_link(
                cursor, sid, pid,
                internal_amount=data.get('internal_amount'),
                internal_status=data.get('internal_status') or 'unbilled',
                remark=data.get('remark') or '',
                created_by=get_current_username())
        except plk.LinkError as e:
            raise ValidationError(str(e))
    return jsonify({'success': True, 'link_id': link_id, 'message': '跨主体关联已建立'})


@api_bp.route('/api/project_links/<int:link_id>', methods=['PATCH'])
@require_roles('admin', 'finance')
@api_error_handler
def update_project_link(link_id):
    """更新内部结算金额 / 内部状态 / 备注。"""
    from core.db_connection import db_cursor
    data = request.json or {}
    with db_cursor() as cursor:
        try:
            plk.update_link(cursor, link_id,
                            internal_amount=data.get('internal_amount'),
                            internal_status=data.get('internal_status'),
                            remark=data.get('remark'))
        except plk.LinkError as e:
            raise ValidationError(str(e))
    return jsonify({'success': True, 'message': '关联信息已更新'})


@api_bp.route('/api/project_links/<int:link_id>', methods=['DELETE'])
@require_roles('admin', 'finance')
@api_error_handler
def delete_project_link(link_id):
    """解除关联；两侧项目数据保持不变，仅恢复各自独立口径。"""
    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        try:
            plk.delete_link(cursor, link_id)
        except plk.LinkError as e:
            raise ValidationError(str(e))
    return jsonify({'success': True, 'message': '关联已解除'})


@api_bp.route('/api/project_links/generate_counterpart', methods=['POST'])
@require_roles('admin', 'finance')
@api_error_handler
def generate_counterpart_project():
    """一键生成配套项目并自动关联。
    body: project_id（当前项目）, target_source（对方主体）, internal_amount?, internal_status?
    当前项目为销售侧时生成采购侧配套项目，反之亦然；业务员归属沿用当前项目。
    配套项目预填内部合同额：销售侧的"采购合同额"与采购侧的"销售合同额"都等于 I。"""
    from core.db_connection import db_cursor
    data = request.json or {}
    my_id = data.get('project_id')
    target_source = normalize_source(data.get('target_source'))
    my_role = data.get('my_role') or plk.ROLE_SALES
    if my_role not in (plk.ROLE_SALES, plk.ROLE_PURCHASE):
        raise ValidationError('无效的角色')
    if target_source not in get_all_entity_codes():
        raise ValidationError(f'无效的所属主体: {target_source}')
    with db_cursor() as cursor:
        _ensure_project_master_table(cursor)
        _ensure_project_context_table(cursor)
        plk.ensure_project_links_table(cursor)
        cursor.execute('SELECT project_name, source, category, owner_id FROM project_master WHERE id = ?',
                       (my_id,))
        me = cursor.fetchone()
        if not me:
            raise NotFoundError(f'项目不存在: {my_id}')
        my_name, my_src, my_cat, my_owner = me[0], normalize_source(me[1]), me[2] or 'business', me[3]
        if target_source == my_src:
            raise ValidationError('配套项目必须属于不同的所属主体')
        if plk.get_project_link(cursor, my_id):
            raise ValidationError('当前项目已存在跨主体关联，请先解除')
        if my_cat in plk.EXPENSE_ONLY_CATEGORIES:
            raise ValidationError('纯支出分类项目不能建立跨主体关联')

        my_sales, my_purchase = plk.contract_pair(cursor, my_id)
        if data.get('internal_amount') in (None, ''):
            amount = my_purchase if my_role == plk.ROLE_SALES else my_sales
        else:
            try:
                amount = float(data.get('internal_amount'))
            except (TypeError, ValueError):
                raise ValidationError('内部结算金额必须为数值')
        if amount < 0:
            raise ValidationError('内部结算金额不能为负数')
        amount = round(amount, 2)

        new_name = f"{my_name}（{_entity_display_name(target_source)}配套）"
        cursor.execute(
            'INSERT INTO project_master (project_name, source, category, project_type, owner_id) '
            'VALUES (?, ?, ?, ?, ?)', (new_name, target_source, my_cat, 'normal', my_owner))
        new_id = cursor.lastrowid
        from datetime import datetime
        now = datetime.now()
        cursor.execute(
            'INSERT INTO project_context (project_id, reconciliation_year, reconciliation_month) '
            'VALUES (?, ?, ?)', (new_id, str(now.year), str(now.month)))
        ctx_id = cursor.lastrowid
        cursor.execute('UPDATE project_master SET slot_project_context = ? WHERE id = ?',
                       (f'project_context:{ctx_id}', new_id))
        # 预填配套项目的内部合同额
        col = 'sales_contract' if my_role == plk.ROLE_SALES else 'purchase_contract'
        cursor.execute(f'UPDATE project_context SET {col} = ? WHERE id = ?', (amount, ctx_id))

        sid, pid = (my_id, new_id) if my_role == plk.ROLE_SALES else (new_id, my_id)
        try:
            link_id = plk.create_link(
                cursor, sid, pid, internal_amount=amount,
                internal_status=data.get('internal_status') or 'unbilled',
                created_by=get_current_username())
        except plk.LinkError as e:
            raise ValidationError(str(e))
    return jsonify({'success': True, 'project_id': new_id, 'link_id': link_id,
                    'project_name': new_name, 'message': '配套项目已生成并关联'})


def _dflt_src():
    """默认主体代号（business_entities 中 enabled 且 sort_order 最小）。"""
    from core.app_config import get_default_entity_code
    return get_default_entity_code()


def _project_source(cursor, project_id):
    """项目所属主体代号（空值归默认主体）。"""
    from core.app_config import normalize_source
    cursor.execute('SELECT source FROM project_master WHERE id = ?', (project_id,))
    row = cursor.fetchone()
    if not row:
        raise NotFoundError(f"项目不存在: {project_id}")
    return normalize_source(row[0])


def _entity_display_name(code):
    from core.app_config import get_entity
    ent = get_entity(code)
    return (ent or {}).get('short_name') or code


def _assert_card_source_matches_project(cursor, project_id, card_id, source_table):
    """入槽前校验卡片所属主体与项目所属主体一致，防止跨主体混拖。
    现金记录 _source 为空表示未归属（历史数据），不拦截；银行流水 _source 为空按默认主体处理。
    发票按购/销方名称匹配主体，没有 _source 语义，此处不校验。
    受系统配置 enforce_same_entity_slot 控制：默认关闭（允许跨主体入槽），设置页开启后恢复拦截。"""
    from core.app_config import get_enforce_same_entity_slot, normalize_source
    if not get_enforce_same_entity_slot():
        return
    base_id = str(card_id).split('_split')[0].strip()
    if not base_id.isdigit():
        return
    if source_table == 'cash_flow':
        sql, blank_ok = 'SELECT _source FROM cash_flow WHERE id = ?', True
    elif source_table == 'bank_flow':
        sql, blank_ok = 'SELECT _source FROM bank_flow WHERE rowid = ?', False
    elif source_table in ('in_invoice', 'out_invoice'):
        # 发票历史上不按主体强校验；仅对已建立跨主体关联的项目启用，
        # 防止内部转手业务里把另一主体的发票误拖进本侧项目造成口径串账。
        try:
            if not plk.get_project_link(cursor, project_id):
                return
        except Exception:
            return
        sql, blank_ok = f'SELECT _source FROM {source_table} WHERE rowid = ?', False
    else:
        return
    try:
        cursor.execute(sql, (int(base_id),))
        row = cursor.fetchone()
    except Exception:
        return
    if not row:
        return
    raw = (row[0] or '').strip()
    if not raw and blank_ok:
        return
    card_source = normalize_source(raw)
    project_source = _project_source(cursor, project_id)
    if card_source != project_source:
        raise ValidationError(
            f'卡片所属主体（{_entity_display_name(card_source)}）与项目所属主体'
            f'（{_entity_display_name(project_source)}）不一致，不能入槽'
        )


def _attach_card_to_slot(cursor, project_id, slot_name, card_id, source_table):
    """核心吸附逻辑：把 "{source_table}:{card_id}" 追加进指定槽位并重算完成度。

    从 attach_to_project 中抽出，供该接口本身与"现金记录手工录入时直接指派
    项目"场景共同调用，避免重复实现同一段追加/去重/完成度重算逻辑。
    调用方需要自行先完成 _ensure_project_master_table / _check_project_editable /
    槽位名合法性校验。
    """
    cursor.execute(f'SELECT {slot_name}, slot_config FROM project_master WHERE id = ?', (project_id,))
    row = cursor.fetchone()
    if not row:
        raise NotFoundError(f"项目不存在: {project_id}")

    current_value = row[0]
    slot_config = row[1]

    _assert_card_source_matches_project(cursor, project_id, card_id, source_table)

    # 添加新卡片到槽位（而不是删除）
    new_card = f"{source_table}:{card_id}"
    if current_value:
        # 检查是否已存在，避免重复
        existing_cards = current_value.split(',')
        if new_card not in existing_cards:
            slot_value = current_value + ',' + new_card
        else:
            slot_value = current_value  # 已存在，不重复添加
    else:
        slot_value = new_card

    cursor.execute(
        f'UPDATE project_master SET {slot_name} = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?',
        (slot_value, project_id)
    )

    # 重新计算完成度（失效的悬挂引用不计入）
    _recalc_project_completion(cursor, project_id)


@api_bp.route('/api/projects/<int:project_id>/attach', methods=['POST'])
@api_error_handler
def attach_to_project(project_id):
    """将卡片吸附到项目槽位"""
    data = request.json
    slot_name = data.get('slot_name')
    card_id = data.get('card_id')
    source_table = data.get('source_table')
    
    # 支持普通槽位和特殊项目自定义槽位
    valid_slots = ['slot_bank_pay', 'slot_in_invoice', 'slot_out_invoice', 'slot_bank_receive',
                   'slot_custom_1', 'slot_custom_2', 'slot_custom_3', 'slot_custom_4']
    if slot_name not in valid_slots:
        raise ValidationError(f"非法槽位名: {slot_name}")
    if not card_id or not source_table:
        raise ValidationError("缺少必要参数: card_id, source_table")
    
    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_project_master_table(cursor)
        _check_project_editable(cursor, project_id)
        _attach_card_to_slot(cursor, project_id, slot_name, card_id, source_table)
    
    return jsonify({'success': True, 'message': '卡片已吸附到槽位'})

@api_bp.route('/api/projects/<int:project_id>/detach', methods=['POST'])
@api_error_handler
def detach_from_project(project_id):
    """从项目槽位解除指定卡片（支持多卡）"""
    data = request.json
    slot_name = data.get('slot_name')
    card_id = data.get('card_id')
    source_table = data.get('source_table')
    
    print(f"[v0 API] detach 请求: project_id={project_id}, slot_name={slot_name}, card_id={card_id}, source_table={source_table}")
    
    # 支持普通槽位和特殊项目自定义槽位
    valid_slots = ['slot_bank_pay', 'slot_in_invoice', 'slot_out_invoice', 'slot_bank_receive',
                   'slot_custom_1', 'slot_custom_2', 'slot_custom_3', 'slot_custom_4']
    if slot_name not in valid_slots:
        print(f"[v0 API] 错误: 非法槽位名 {slot_name}")
        raise ValidationError(f"非法槽位名: {slot_name}")
    
    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_project_master_table(cursor)
        _check_project_editable(cursor, project_id)
        
        # 获取当前槽位值和项目槽位配置
        cursor.execute(f'SELECT {slot_name}, slot_config FROM project_master WHERE id = ?', (project_id,))
        row = cursor.fetchone()
        if not row:
            raise NotFoundError(f"项目不存在: {project_id}")
        
        current_value = row[0]
        slot_config = row[1]
        
        if current_value and card_id and source_table:
            # 删除指定卡片
            target_card = f"{source_table}:{card_id}"
            cards = current_value.split(',')
            cards = [c for c in cards if c != target_card]
            new_value = ','.join(cards) if cards else None
        else:
            # 没有指定卡片则清空整个槽位
            new_value = None
        
        cursor.execute(
            f'UPDATE project_master SET {slot_name} = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?',
            (new_value, project_id)
        )
        
        # 重新计算完成度（失效的悬挂引用不计入）
        _recalc_project_completion(cursor, project_id)
    
    return jsonify({'success': True, 'message': '卡片已从槽位解除'})


# ── 失效（悬挂）引用：单点移除 / 全局扫描 / 批量清理 / 审计日志 ──────────────
_SLOT_LABELS = {
    'slot_bank_pay': '银行付款', 'slot_in_invoice': '进项发票',
    'slot_out_invoice': '销项发票', 'slot_bank_receive': '银行收款',
    'slot_custom_1': '自定义槽位1', 'slot_custom_2': '自定义槽位2',
    'slot_custom_3': '自定义槽位3', 'slot_custom_4': '自定义槽位4',
}


@api_bp.route('/api/projects/<int:project_id>/remove_orphan', methods=['POST'])
@api_error_handler
def remove_orphan_ref(project_id):
    """画布"记录已删除"占位的移除按钮：服务端再次确认条目确实已失效才移除，
    仍然有效（例如前端只是没加载该卡片）会被拒绝，不会误删。"""
    data = request.json or {}
    slot_name = data.get('slot_name')
    entry = (data.get('entry') or '').strip()
    if not slot_name or not entry:
        raise ValidationError('缺少 slot_name 或 entry')

    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_project_master_table(cursor)
        _check_project_editable(cursor, project_id)
        removed, skipped = _remove_orphan_entries(cursor, project_id, [(slot_name, entry)], 'canvas')

    if not removed:
        raise ValidationError('该引用对应的记录仍然存在，未做移除，请刷新页面后重试')
    return jsonify({'success': True, 'message': '已移除失效引用'})


@api_bp.route('/api/projects/orphan_refs', methods=['GET'])
@api_error_handler
@require_roles('admin', 'finance')
def scan_orphan_refs():
    """全局扫描：列出所有项目里指向已不存在记录的卡槽引用（只读预览，不改数据）。"""
    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_project_master_table(cursor)
        cursor.execute('SELECT * FROM project_master')
        rows = [dict(r) for r in cursor.fetchall()]

        entries = set()
        for row in rows:
            for col in _project_slot_cols(row):
                entries.update(_split_slot_entries(row.get(col)))
        missing = _find_missing_entries(cursor, entries) if entries else set()

        items = []
        for row in rows:
            for col in _project_slot_cols(row):
                for e in _split_slot_entries(row.get(col)):
                    if e in missing:
                        items.append({
                            'project_id': row['id'],
                            'project_name': row.get('project_name'),
                            'slot_name': col,
                            'slot_label': _SLOT_LABELS.get(col, col),
                            'entry': e,
                        })
        affected = len({i['project_id'] for i in items})
    return jsonify({
        'success': True,
        'data': {'items': items, 'total': len(items), 'affected_projects': affected,
                 'scanned_projects': len(rows)},
    })


@api_bp.route('/api/projects/orphan_refs/clean', methods=['POST'])
@api_error_handler
@require_roles('admin', 'finance')
def clean_orphan_refs():
    """批量清理失效引用。请求体 items=[{project_id, slot_name, entry}]；
    服务端逐条复核，仍有效的条目跳过；每条清理写入审计日志。"""
    data = request.json or {}
    items = data.get('items') or []
    if not isinstance(items, list) or not items:
        raise ValidationError('请先选择要清理的失效引用')
    if len(items) > 5000:
        raise ValidationError('单次最多清理 5000 条')

    grouped = {}
    for it in items:
        try:
            pid = int(it.get('project_id'))
        except (TypeError, ValueError):
            raise ValidationError('project_id 非法')
        grouped.setdefault(pid, []).append((it.get('slot_name'), (it.get('entry') or '').strip()))

    from core.db_connection import db_cursor
    removed_total, skipped_total = 0, 0
    with db_cursor() as cursor:
        _ensure_project_master_table(cursor)
        for pid, removals in grouped.items():
            removed, skipped = _remove_orphan_entries(cursor, pid, removals, 'settings_tool')
            removed_total += len(removed)
            skipped_total += len(skipped)
    return jsonify({
        'success': True,
        'message': '已清理 {} 条失效引用{}'.format(
            removed_total, '，{} 条因记录仍存在被跳过'.format(skipped_total) if skipped_total else ''),
        'data': {'removed': removed_total, 'skipped': skipped_total},
    })


@api_bp.route('/api/projects/orphan_refs/log', methods=['GET'])
@api_error_handler
@require_roles('admin', 'finance')
def orphan_refs_cleanup_log():
    """最近的失效引用清理审计日志。"""
    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_orphan_log_table(cursor)
        cursor.execute(
            'SELECT id, project_id, project_name, slot_name, entry, old_value, new_value, source, operator, created_at '
            'FROM slot_orphan_cleanup_log ORDER BY id DESC LIMIT 200')
        cols = [c[0] for c in cursor.description]
        logs = [dict(zip(cols, r)) for r in cursor.fetchall()]
    for l in logs:
        l['slot_label'] = _SLOT_LABELS.get(l.get('slot_name'), l.get('slot_name'))
    return jsonify({'success': True, 'data': logs})


# ── 现金记录（cash_flow）专属端点 ───────────────────────────────────────────
# 现金记录与银行流水共用 slot_bank_pay / slot_bank_receive 槽位（归属关系
# 同样只靠 project_master.slot_* 里 "cash_flow:<id>" 字符串承载），
# 指派/解绑直接复用上面通用的 attach_to_project / detach_from_project
# 接口（source_table='cash_flow'）——这里只新增现金记录本身的增删改查，
# 以及"录入时直接指派项目"所需的一步到位创建接口。

def _ensure_cash_flow_table(cursor):
    """确保 cash_flow 表存在（与 _ensure_project_master_table 同一模式）。
    正常情况下 app 启动时 init_database() 已经建过表，这里只是防御性兜底。"""
    cursor.execute('''CREATE TABLE IF NOT EXISTS cash_flow (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      entry_date TEXT NOT NULL,
                      direction TEXT NOT NULL CHECK(direction IN ('支出','收入')),
                      amount REAL NOT NULL,
                      counterparty TEXT,
                      remark TEXT,
                      entered_by TEXT,
                      created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
    cursor.execute('PRAGMA table_info(cash_flow)')
    cash_cols = [r[1] for r in cursor.fetchall()]
    if 'currency' not in cash_cols:
        cursor.execute('ALTER TABLE cash_flow ADD COLUMN currency TEXT')
    if '_source' not in cash_cols:
        cursor.execute('ALTER TABLE cash_flow ADD COLUMN _source TEXT')


def _normalize_cash_currency(raw):
    """校验现金记录币种：为空按 CNY；必须是币种字典里已有的代码。"""
    from core.app_config import DEFAULT_CURRENCY, get_currency_symbols
    code = str(raw or '').strip().upper() or DEFAULT_CURRENCY
    if code not in get_currency_symbols():
        raise ValidationError(f'未知币种: {code}，请先在系统设置中添加该币种')
    return code


def _normalize_cash_source(raw):
    """现金记录所属主体：为空表示未归属；非空必须是已存在的主体代号。"""
    from core.app_config import get_all_entity_codes
    code = str(raw or '').strip()
    if not code:
        return None
    if code not in get_all_entity_codes():
        raise ValidationError(f'未知主体: {code}')
    return code


_CASH_DIRECTION_TO_SLOT = {'支出': 'slot_bank_pay', '收入': 'slot_bank_receive'}


def _build_cash_flow_attachment_map(cursor):
    """扫描所有项目的 slot_bank_pay / slot_bank_receive，构建
    {cash_flow_card_id(str): {project_id, project_name, slot_name}} 映射，
    用于批量给现金记录列表标注"入槽状态"，避免对每条记录都单独查一遍
    project_master（否则是 O(记录数 × 项目数) 的重复全表扫描）。"""
    mapping = {}
    cursor.execute('SELECT id, project_name, slot_bank_pay, slot_bank_receive FROM project_master')
    for pid, pname, slot_pay, slot_receive in cursor.fetchall():
        for slot_name, slot_val in (('slot_bank_pay', slot_pay), ('slot_bank_receive', slot_receive)):
            if not slot_val:
                continue
            for part in slot_val.split(','):
                part = part.strip()
                if part.startswith('cash_flow:'):
                    cid = part.split(':', 1)[1].strip()
                    mapping[cid] = {
                        'attached_project_id': pid,
                        'attached_project_name': pname,
                        'attached_slot': slot_name,
                    }
    return mapping


@api_bp.route('/api/cash_flow', methods=['GET'])
@api_error_handler
def list_cash_flow():
    """现金记录列表。筛选/分页交给前端做（与现有银行流水/发票 Tab
    的 /api/get_data/<table> 一致的模式），这里只负责按可选的日期范围/
    方向/关键字做服务端预过滤，并附带每条记录的入槽状态供前端渲染
    徽章与"解绑"按钮使用。"""
    start_date = request.args.get('start_date', '').strip()
    end_date = request.args.get('end_date', '').strip()
    direction = request.args.get('direction', '').strip()
    keyword = request.args.get('keyword', '').strip()

    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_cash_flow_table(cursor)

        where_clauses = []
        params = []
        if start_date:
            where_clauses.append('entry_date >= ?')
            params.append(start_date)
        if end_date:
            where_clauses.append('entry_date <= ?')
            params.append(end_date)
        if direction in ('支出', '收入'):
            where_clauses.append('direction = ?')
            params.append(direction)
        if keyword:
            where_clauses.append('(counterparty LIKE ? OR remark LIKE ?)')
            params.extend([f'%{keyword}%', f'%{keyword}%'])

        sql = ('SELECT id, entry_date, direction, amount, COALESCE(NULLIF(currency, \'\'), \'CNY\') AS currency, '
               'counterparty, remark, entered_by, created_at, _source FROM cash_flow')
        if where_clauses:
            sql += ' WHERE ' + ' AND '.join(where_clauses)
        sql += ' ORDER BY entry_date DESC, id DESC'

        cursor.execute(sql, params)
        cols = [d[0] for d in cursor.description]
        rows = [dict(zip(cols, r)) for r in cursor.fetchall()]

        attachment_map = _build_cash_flow_attachment_map(cursor)
        for row in rows:
            info = attachment_map.get(str(row['id']))
            if info:
                row.update(info)
                row['is_attached'] = True
            else:
                row['attached_project_id'] = None
                row['attached_project_name'] = None
                row['attached_slot'] = None
                row['is_attached'] = False

        cash_link_map = _build_link_map(cursor, 'cash_flow')
        for row in rows:
            projs = cash_link_map.get(str(row['id']), [])
            row['linked_status'] = 'linked' if projs else 'unlinked'
            row['linked_projects'] = projs

    return jsonify({'success': True, 'data': rows})


@api_bp.route('/api/cash_flow', methods=['POST'])
@api_error_handler
def create_cash_flow():
    """新增一条现金记录。请求体可选 project_id：若提供，则在同一个数据库
    连接内创建记录后立即按 direction 指派到对应槽位（支出→slot_bank_pay，
    收入→slot_bank_receive），无需前端再补发一次 attach 请求，也避免
    "创建成功但指派失败"导致的记录悬空在待入槽池之外的中间态。"""
    data = request.json or {}
    entry_date = str(data.get('entry_date') or '').strip()
    direction = str(data.get('direction') or '').strip()
    amount = data.get('amount')
    counterparty = str(data.get('counterparty') or '').strip()
    remark = str(data.get('remark') or '').strip()
    project_id = data.get('project_id')

    if not entry_date:
        raise ValidationError('缺少必要参数: entry_date')
    if direction not in ('支出', '收入'):
        raise ValidationError('direction 必须是"支出"或"收入"')
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        raise ValidationError('amount 必须是数字')
    if amount <= 0:
        raise ValidationError('amount 必须为正数')

    currency = _normalize_cash_currency(data.get('currency'))
    source = _normalize_cash_source(data.get('source'))
    entered_by = get_current_username()

    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_cash_flow_table(cursor)
        if project_id:
            _ensure_project_master_table(cursor)
            _check_project_editable(cursor, project_id)
            project_source = _project_source(cursor, project_id)
            if source and source != project_source:
                from core.app_config import get_enforce_same_entity_slot
                if get_enforce_same_entity_slot():
                    raise ValidationError('现金记录所属主体与目标项目所属主体不一致')
            source = source or project_source
        cursor.execute(
            'INSERT INTO cash_flow (entry_date, direction, amount, currency, counterparty, remark, entered_by, _source) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
            (entry_date, direction, amount, currency, counterparty, remark, entered_by, source)
        )
        new_id = cursor.lastrowid

        if project_id:
            _ensure_project_master_table(cursor)
            _check_project_editable(cursor, project_id)
            slot_name = _CASH_DIRECTION_TO_SLOT[direction]
            _attach_card_to_slot(cursor, project_id, slot_name, new_id, 'cash_flow')

    return jsonify({'success': True, 'message': '现金记录已创建', 'id': new_id})


@api_bp.route('/api/cash_flow/<int:cash_id>', methods=['PUT'])
@api_error_handler
def update_cash_flow(cash_id):
    """编辑现金记录。若记录已入槽，禁止修改 direction——一旦方向与
    所在槽位（支出槽/收入槽）不一致，_sum_slot_core 会按方向过滤把这条
    记录排除在合计之外，造成"金额凭空消失"的静默错误，因此改方向前
    必须先解绑。"""
    data = request.json or {}

    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_cash_flow_table(cursor)
        cursor.execute('SELECT direction FROM cash_flow WHERE id = ?', (cash_id,))
        row = cursor.fetchone()
        if not row:
            raise NotFoundError(f'现金记录不存在: {cash_id}')
        current_direction = row[0]

        updates = []
        params = []

        if 'entry_date' in data:
            entry_date = str(data.get('entry_date') or '').strip()
            if not entry_date:
                raise ValidationError('entry_date 不能为空')
            updates.append('entry_date = ?')
            params.append(entry_date)

        if 'direction' in data:
            new_direction = str(data.get('direction') or '').strip()
            if new_direction not in ('支出', '收入'):
                raise ValidationError('direction 必须是"支出"或"收入"')
            if new_direction != current_direction:
                attachment_map = _build_cash_flow_attachment_map(cursor)
                if str(cash_id) in attachment_map:
                    raise ValidationError('该记录已入槽，请先解绑后再修改资金流向')
            updates.append('direction = ?')
            params.append(new_direction)

        if 'amount' in data:
            try:
                amount = float(data.get('amount'))
            except (TypeError, ValueError):
                raise ValidationError('amount 必须是数字')
            if amount <= 0:
                raise ValidationError('amount 必须为正数')
            updates.append('amount = ?')
            params.append(amount)

        if 'currency' in data:
            updates.append('currency = ?')
            params.append(_normalize_cash_currency(data.get('currency')))

        if 'source' in data:
            new_source = _normalize_cash_source(data.get('source'))
            if new_source:
                info = _build_cash_flow_attachment_map(cursor).get(str(cash_id))
                if info and _project_source(cursor, info['attached_project_id']) != new_source:
                    raise ValidationError('该记录已入槽到其他主体的项目，请先解绑后再修改所属主体')
            updates.append('_source = ?')
            params.append(new_source)

        if 'counterparty' in data:
            updates.append('counterparty = ?')
            params.append(str(data.get('counterparty') or '').strip())

        if 'remark' in data:
            updates.append('remark = ?')
            params.append(str(data.get('remark') or '').strip())

        if not updates:
            return jsonify({'success': True, 'message': '无变更'})

        params.append(cash_id)
        cursor.execute(f'UPDATE cash_flow SET {", ".join(updates)} WHERE id = ?', params)

    return jsonify({'success': True, 'message': '现金记录已更新'})


@api_bp.route('/api/cash_flow/<int:cash_id>', methods=['DELETE'])
@api_error_handler
def delete_cash_flow(cash_id):
    """删除现金记录。若已入槽，拒绝删除并提示先解绑——避免槽位里残留
    指向已删除记录的 "cash_flow:<id>" 引用（该引用会被 _sum_slot_core
    静默按 0 处理，且项目完成度/卡片计数也会与实际不一致）。"""
    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_cash_flow_table(cursor)
        cursor.execute('SELECT id FROM cash_flow WHERE id = ?', (cash_id,))
        if not cursor.fetchone():
            raise NotFoundError(f'现金记录不存在: {cash_id}')

        attachment_map = _build_cash_flow_attachment_map(cursor)
        info = attachment_map.get(str(cash_id))
        if info:
            raise ValidationError(
                f"该记录已指派到项目「{info['attached_project_name']}」，请先解绑后再删除"
            )

        cursor.execute('DELETE FROM cash_flow WHERE id = ?', (cash_id,))

    return jsonify({'success': True, 'message': '现金记录已删除'})


@api_bp.route('/api/projects/<int:project_id>/auto_link', methods=['POST'])
@api_error_handler
def auto_link_project(project_id):
    """根据已吸附的卡片自动查找关联并填充其他槽位"""
    data = request.json
    trigger_slot = data.get('trigger_slot')
    trigger_table = data.get('trigger_table')
    trigger_card_id = data.get('trigger_card_id')
    
    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_project_master_table(cursor)
        _check_project_editable(cursor, project_id)
        
        # 获取当前项目槽位状态
        cursor.execute('SELECT slot_bank_pay, slot_in_invoice, slot_out_invoice, slot_bank_receive FROM project_master WHERE id = ?', (project_id,))
        project_row = cursor.fetchone()
        if not project_row:
            raise NotFoundError(f"项目不存在: {project_id}")
        
        current_slots = {
            'slot_bank_pay': project_row[0],
            'slot_in_invoice': project_row[1],
            'slot_out_invoice': project_row[2],
            'slot_bank_receive': project_row[3]
        }
        
        # 根据触发卡片查找关联
        linked_cards = []
        
        if trigger_table == 'bank_flow':
            # 银行流水：查找关联的发票
            cursor.execute(
                'SELECT invoice_rowid, invoice_type FROM matched_links WHERE bank_rowid = ?',
                (trigger_card_id,)
            )
            for row in cursor.fetchall():
                invoice_id, invoice_type = row
                if invoice_type == 'in' and not current_slots['slot_in_invoice']:
                    linked_cards.append(('slot_in_invoice', 'in_invoice', invoice_id))
                elif invoice_type == 'out' and not current_slots['slot_out_invoice']:
                    linked_cards.append(('slot_out_invoice', 'out_invoice', invoice_id))
        
        elif trigger_table == 'in_invoice':
            # 进项发票：查找关联的银行流水和销项发票
            cursor.execute(
                'SELECT bank_rowid FROM matched_links WHERE invoice_rowid = ? AND invoice_type = ?',
                (trigger_card_id, 'in')
            )
            bank_rows = cursor.fetchall()
            for row in bank_rows:
                bank_id = row[0]
                # 判断是支出还是收入
                cursor.execute('SELECT _direction FROM bank_flow WHERE rowid = ?', (bank_id,))
                direction_row = cursor.fetchone()
                if direction_row:
                    direction = direction_row[0]
                    if direction == '支出' and not current_slots['slot_bank_pay']:
                        linked_cards.append(('slot_bank_pay', 'bank_flow', bank_id))
                    elif direction == '收入' and not current_slots['slot_bank_receive']:
                        linked_cards.append(('slot_bank_receive', 'bank_flow', bank_id))
            
            # 查找关联的销项发票
            cursor.execute(
                'SELECT out_invoice_rowid FROM invoice_matched_links WHERE in_invoice_rowid = ?',
                (trigger_card_id,)
            )
            out_rows = cursor.fetchall()
            for row in out_rows:
                out_id = row[0]
                if not current_slots['slot_out_invoice']:
                    linked_cards.append(('slot_out_invoice', 'out_invoice', out_id))
                    break
        
        elif trigger_table == 'out_invoice':
            # 进项发票：查找关联的银行流水和进项发票
            cursor.execute(
                'SELECT bank_rowid FROM matched_links WHERE invoice_rowid = ? AND invoice_type = ?',
                (trigger_card_id, 'out')
            )
            bank_rows = cursor.fetchall()
            for row in bank_rows:
                bank_id = row[0]
                cursor.execute('SELECT _direction FROM bank_flow WHERE rowid = ?', (bank_id,))
                direction_row = cursor.fetchone()
                if direction_row:
                    direction = direction_row[0]
                    if direction == '支出' and not current_slots['slot_bank_pay']:
                        linked_cards.append(('slot_bank_pay', 'bank_flow', bank_id))
                    elif direction == '收入' and not current_slots['slot_bank_receive']:
                        linked_cards.append(('slot_bank_receive', 'bank_flow', bank_id))
            
            # 查找关联的进项发票
            cursor.execute(
                'SELECT in_invoice_rowid FROM invoice_matched_links WHERE out_invoice_rowid = ?',
                (trigger_card_id,)
            )
            in_rows = cursor.fetchall()
            for row in in_rows:
                in_id = row[0]
                if not current_slots['slot_in_invoice']:
                    linked_cards.append(('slot_in_invoice', 'in_invoice', in_id))
                    break
        
        # 批量更新槽位
        # Bug 根因：此前直接对每条 linked_cards 记录执行
        # `UPDATE project_master SET {slot_name} = "{table}:{card_id}"`，是整列覆盖式写入。
        # matched_links 对同一张发票允许存在多条匹配的银行流水记录（拆分付款场景，
        # 例如一张 ¥105,000 的发票由 ¥80,000 + ¥25,000 两笔银行转账支付），此时
        # linked_cards 会包含多条 slot_name 相同（如均为 slot_bank_pay）但 card_id
        # 不同的记录；这里原来的循环逐条执行覆盖式 UPDATE，同一槽位的第二次写入会
        # 直接覆盖并丢失第一次写入的卡片，最终槽位只保留最后一张卡片，导致该槽位
        # 汇总金额少算（"多笔卡槽未正确累加"）。改为调用与手动拖拽吸附共用的
        # `_attach_card_to_slot`（追加去重语义，逐条累加进逗号分隔的槽位值），
        # 确保同一槽位命中多张匹配卡片时全部保留、正确累加。
        for slot_name, table, card_id in linked_cards:
            _attach_card_to_slot(cursor, project_id, slot_name, card_id, table)
    
    return jsonify({
        'success': True, 
        'linked_count': len(linked_cards),
        'message': f'自动关联了 {len(linked_cards)} 张卡片'
    })

@api_bp.route('/api/project_context/<int:context_id>', methods=['GET'])
@api_error_handler
def get_project_context(context_id):
    """获取项目属性详情"""
    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_project_context_table(cursor)
        cursor.execute('SELECT * FROM project_context WHERE id = ?', (context_id,))
        row = cursor.fetchone()
        if not row:
            raise NotFoundError(f"项目属性不存在: {context_id}")
        
        columns = [desc[0] for desc in cursor.description]
        data = dict(zip(columns, row))
        _merge_project_master_fields(cursor, data)
        data['vat_total'] = resolve_project_vat_total(cursor, data.get('project_id'), data.get('vat_total'))
        return jsonify({'success': True, 'data': data})

@api_bp.route('/api/project_context/by_project/<int:project_id>', methods=['GET'])
@api_error_handler
def get_or_create_project_context_by_project(project_id):
    """按 project_id 获取 project_context 记录；不存在则创建一条空记录再返回。

    项目属性配置大弹窗（ProjectContextModal）统一通过这个接口打开——不管调用方
    手里有没有 context_id（汇总表 view2.html 那种"整行点击打开"场景，往往只有
    project_id，项目还可能从来没配置过任何属性，也就没有 context 行），都能拿到
    一个可编辑的完整行，避免弹窗内部再区分"创建模式"和"编辑模式"两套逻辑。
    """
    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_project_context_table(cursor)
        _ensure_project_master_table(cursor)

        proj_exists = cursor.execute(
            "SELECT id FROM project_master WHERE id = ?", (project_id,)
        ).fetchone()
        if not proj_exists:
            raise NotFoundError(f"项目不存在: {project_id}")

        row = cursor.execute(
            "SELECT * FROM project_context WHERE project_id = ? ORDER BY id DESC LIMIT 1",
            (project_id,)
        ).fetchone()

        if not row:
            cursor.execute(
                "INSERT INTO project_context (project_id) VALUES (?)", (project_id,)
            )
            new_id = cursor.lastrowid
            row = cursor.execute(
                "SELECT * FROM project_context WHERE id = ?", (new_id,)
            ).fetchone()

        columns = [desc[0] for desc in cursor.description]
        data = dict(zip(columns, row))
        _merge_project_master_fields(cursor, data)
        data['vat_total'] = resolve_project_vat_total(cursor, data.get('project_id'), data.get('vat_total'))
        return jsonify({'success': True, 'data': data})

@api_bp.route('/api/project_context/<int:context_id>', methods=['PUT'])
@api_error_handler
def update_project_context(context_id):
    """更新项目属性"""
    data = request.json
    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_project_context_table(cursor)
        _ensure_project_master_table(cursor)

        # ── 项目锁定检查（sales 角色在项目被锁定时不可编辑项目属性表单）──
        proj_row = cursor.execute(
            "SELECT project_id FROM project_context WHERE id = ? LIMIT 1", (context_id,)
        ).fetchone()
        if proj_row and proj_row[0] is not None:
            _check_project_editable(cursor, proj_row[0])

        # ── 月度锁定检查 ───────────────────────────────────────────
        ctx_row = cursor.execute(
            "SELECT reconciliation_year, reconciliation_month FROM project_context WHERE id = ? LIMIT 1",
            (context_id,)
        ).fetchone()
        if ctx_row and _is_period_locked(cursor, ctx_row[0], ctx_row[1]):
            return jsonify({'success': False, 'error': f"该月数据已锁定（{ctx_row[0]} 年 {ctx_row[1]} 月），无法修改"}), 403
        
        # ── 跨主体关联：采购侧不计提分成/奖金/过单留点，后端强制清零 ──
        # 分成与销售代表奖金统一挂在销售侧合并利润池上，避免两边重复计提
        if proj_row and proj_row[0] is not None:
            _lk = plk.get_project_link(cursor, proj_row[0])
            if _lk and _lk['role'] == plk.ROLE_PURCHASE:
                data = dict(data or {})
                data.update(plk.PURCHASE_SIDE_ZERO_FIELDS)

        # 构建更新语句
        fields = ['reconciliation_year', 'reconciliation_month', 'cost_total',
                  'sales_total', 'gross_profit', 'remark',
                  'purchase_contract', 'sales_contract',
                  'key_person_name', 'key_person_ratio', 'key_person_passthrough_rate',
                  'key_person_amount', 'key_person_vat_rate',
                  'key_person_income_tax_rate', 'key_person_vat', 'key_person_income_tax', 'key_person_net',
                  'key_person2_name', 'key_person2_ratio', 'key_person2_passthrough_rate',
                  'key_person2_amount', 'key_person2_vat_rate', 'key_person2_income_tax_rate',
                  'key_person2_vat', 'key_person2_income_tax', 'key_person2_net',
                  'key_person3_name', 'key_person3_ratio', 'key_person3_passthrough_rate',
                  'key_person3_amount', 'key_person3_vat_rate', 'key_person3_income_tax_rate',
                  'key_person3_vat', 'key_person3_income_tax', 'key_person3_net',
                  'sales_rep_name', 'sales_rep_bonus_rate', 'sales_rep_vat_rate',
                  'sales_rep_pretax', 'sales_rep_vat_calc', 'sales_rep_bonus',
                  'vat_total', 'income_tax_total', 'invoice_vat_rate',
                  # 项目属性配置大弹窗新增字段 - 过单 / 税务筹划 / 关键人分成计算基数
                  'is_passthrough', 'passthrough_rate', 'passthrough_amount', 'passthrough_note',
                  'is_tax_planning_no_profit',
                  'key_person1_calc_base', 'key_person2_calc_base', 'key_person3_calc_base']
        updates = []
        values = []
        for field in fields:
            if field in data:
                updates.append(f"{field} = ?")
                values.append(data[field])
        
        if updates:
            updates.append("updated_at = CURRENT_TIMESTAMP")
            values.append(context_id)
            cursor.execute(
                f"UPDATE project_context SET {', '.join(updates)} WHERE id = ?",
                values
            )
        
        return jsonify({'success': True, 'message': '项目属性已更新'})

@api_bp.route('/api/project_context/vat_rate/<int:project_id>', methods=['PATCH'])
@api_error_handler
def upsert_project_context_vat_rate(project_id):
    """按 project_id 更新或创建发票增值税率（invoice_vat_rate）。
    用于无 context_id 时的 upsert 场景，只处理税率字段。"""
    data = request.json or {}
    raw_rate = data.get('invoice_vat_rate')
    if raw_rate is None:
        raise ValidationError("缺少 invoice_vat_rate 字段")
    try:
        new_rate = float(raw_rate)
    except (TypeError, ValueError):
        raise ValidationError("invoice_vat_rate 必须为数值")
    if new_rate not in (0, 1, 3, 6, 9, 13):
        raise ValidationError(f"无效税率值: {new_rate}，允许 0/1/3/6/9/13")

    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_project_context_table(cursor)
        _ensure_project_master_table(cursor)
        _check_project_editable(cursor, project_id)

        existing = cursor.execute(
            "SELECT id FROM project_context WHERE project_id = ? ORDER BY id DESC LIMIT 1",
            (project_id,)
        ).fetchone()

        if existing:
            cursor.execute(
                "UPDATE project_context SET invoice_vat_rate = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (new_rate, existing[0])
            )
            ctx_id = existing[0]
        else:
            cursor.execute(
                "INSERT INTO project_context (project_id, invoice_vat_rate) VALUES (?, ?)",
                (project_id, new_rate)
            )
            ctx_id = cursor.lastrowid

    return jsonify({'success': True, 'context_id': ctx_id, 'invoice_vat_rate': new_rate})


@api_bp.route('/api/project_context/by_project/<int:project_id>', methods=['PATCH'])
@api_error_handler
def upsert_project_context_period(project_id):
    """按 project_id 更新或创建对账期间（reconciliation_year / reconciliation_month）。
    仅处理这两个字段，不干扰其他字段。"""
    data = request.json or {}
    new_year  = str(data.get('reconciliation_year',  '') or '').strip()
    new_month = str(data.get('reconciliation_month', '') or '').strip()

    if not new_year and not new_month:
        raise ValidationError("reconciliation_year 和 reconciliation_month 至少填写一个")

    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        _ensure_project_context_table(cursor)
        _ensure_project_master_table(cursor)
        _check_project_editable(cursor, project_id)

        # 查询是否已有 context 记录
        existing = cursor.execute(
            "SELECT id FROM project_context WHERE project_id = ? ORDER BY id DESC LIMIT 1",
            (project_id,)
        ).fetchone()

        if existing:
            # 有记录：仅更新两个期间字段
            updates, values = [], []
            if new_year:
                updates.append("reconciliation_year = ?");  values.append(new_year)
            if new_month:
                updates.append("reconciliation_month = ?"); values.append(new_month)
            updates.append("updated_at = CURRENT_TIMESTAMP")
            values.append(existing[0])
            cursor.execute(
                f"UPDATE project_context SET {', '.join(updates)} WHERE id = ?", values
            )
            ctx_id = existing[0]
        else:
            # 无记录：新建最简行
            cursor.execute(
                """INSERT INTO project_context
                   (project_id, reconciliation_year, reconciliation_month)
                   VALUES (?, ?, ?)""",
                (project_id, new_year, new_month)
            )
            ctx_id = cursor.lastrowid

    return jsonify({
        'success': True,
        'context_id': ctx_id,
        'reconciliation_year':  new_year,
        'reconciliation_month': new_month,
    })


@api_bp.route('/api/get_all_project_cards')
@api_error_handler
def get_all_project_cards():
    """获取所有卡片（用于槽位渲染，包含已吸附），仅返回前端需要的投影字段"""
    with db_connection() as conn:
        return jsonify({'success': True, 'data': build_all_cards(conn)})


@api_bp.route('/api/get_pending_cards')
@api_error_handler
def get_pending_cards():
    """获取待分配卡片池：已吸附的卡片在 SQL 层直接排除，仅返回前端需要的投影字段"""
    with db_connection() as conn:
        return jsonify({'success': True, 'data': build_pending_cards(conn)})


@api_bp.route('/api/check_duplicate_cards')
@api_error_handler
def check_duplicate_cards():
    """检查卡片池和卡槽中是否存在重复的卡片记录"""
    with db_connection() as conn:
        cursor = conn.cursor()
        duplicates = []
        
        # 检查四种卡片类型
        card_sources = [
            ('bank_flow', 'bank_pay', "银行付款"),
            ('in_invoice', 'in_invoice', "进项发票"),
            ('out_invoice', 'out_invoice', "销项发票"),
            ('bank_flow', 'bank_receive', "银行收款")
        ]
        
        for table_name, card_type, card_type_cn in card_sources:
            try:
                # 检查表是否存在
                cursor.execute(f"SELECT name FROM sqlite_master WHERE type='table' AND name='{table_name}'")
                if not cursor.fetchone():
                    continue
                
                # 获取表的id列信息
                cursor.execute(f"PRAGMA table_info({table_name})")
                cols = {row[1] for row in cursor.fetchall()}
                has_id = 'id' in cols
                
                # 构建查询
                if has_id:
                    id_col = 'id'
                else:
                    id_col = 'rowid'
                
                # 查找重复的id
                if card_type in ['bank_pay', 'bank_receive']:
                    # 银行流水需要按方向过滤
                    if '_direction' in cols:
                        direction = '支出' if card_type == 'bank_pay' else '收入'
                        query = f"SELECT {id_col} as id, COUNT(*) as cnt FROM {table_name} WHERE _direction = '{direction}' GROUP BY {id_col} HAVING cnt > 1"
                    else:
                        query = f"SELECT {id_col} as id, COUNT(*) as cnt FROM {table_name} GROUP BY {id_col} HAVING cnt > 1"
                else:
                    query = f"SELECT {id_col} as id, COUNT(*) as cnt FROM {table_name} GROUP BY {id_col} HAVING cnt > 1"
                
                cursor.execute(query)
                dup_ids = cursor.fetchall()
                
                if dup_ids:
                    for dup_id, count in dup_ids:
                        duplicates.append({
                            'card_type': card_type_cn,
                            'table': table_name,
                            'card_id': dup_id,
                            'count': count
                        })
            except Exception as e:
                print(f"[v0 API] 检查 {table_name} 重复失败: {str(e)}")
        
        has_duplicates = len(duplicates) > 0
        return jsonify({
            'success': True,
            'has_duplicates': has_duplicates,
            'duplicates': duplicates,
            'total_duplicate_count': len(duplicates)
        })

@api_bp.route('/api/projects/<int:project_id>/detail')
@api_error_handler
def get_project_detail(project_id):
    """获取项目详细信息（普通项目4个固定槽；特殊项目按slot_config动态槽）"""
    import json as _json
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM project_master WHERE id = ?', (project_id,))
        row = cursor.fetchone()
        if not row:
            raise NotFoundError(f"项目不存在: {project_id}")

        project = dict(row)

        # 补充 owner_username：卡片局部刷新（refreshProject）走的是这个接口，
        # 需要与 /api/projects 列表接口保持同样的字段，否则分配归属后单卡刷新会丢失显示
        if project.get('owner_id'):
            cursor.execute('SELECT username FROM users WHERE id = ?', (project['owner_id'],))
            urow = cursor.fetchone()
            project['owner_username'] = urow[0] if urow else None
        else:
            project['owner_username'] = None

        def get_card_data(slot_value):
            if not slot_value or ':' not in str(slot_value):
                return None
            table, card_id = str(slot_value).split(':', 1)
            cursor.execute(f'SELECT rowid as id, * FROM "{table}" WHERE rowid = ?', (card_id,))
            card_row = cursor.fetchone()
            # 对卡片所有字段执行 NaN/Inf 清洗，防止发票金额字段导致 JSON 序列化失败
            return sanitize_row(dict(card_row)) if card_row else None

        slot_config_raw = project.get('slot_config')

        if slot_config_raw:
            # ── 特殊项目：按 slot_config 动态读取 slot_custom_1~4 ──
            try:
                slot_config = _json.loads(slot_config_raw)
            except Exception:
                slot_config = {}

            SLOT_TYPE_LABELS = {
                'bank_pay':      ('采购付款', '#f87171'),
                'in_invoice':    ('进项发票', '#fb923c'),
                'out_invoice':   ('销项发票', '#818cf8'),
                'bank_receive':  ('销售收款', '#34d399'),
            }

            slot_keys   = ['slot1', 'slot2', 'slot3', 'slot4']
            custom_cols = ['slot_custom_1', 'slot_custom_2', 'slot_custom_3', 'slot_custom_4']

            all_slots = []
            for i, (sk, col) in enumerate(zip(slot_keys, custom_cols)):
                slot_type = slot_config.get(sk, '')
                card_data = get_card_data(project.get(col))
                label, color = SLOT_TYPE_LABELS.get(slot_type, (slot_type, '#94a3b8'))
                all_slots.append({
                    'slot_key':  sk,
                    'slot_type': slot_type,
                    'label':     label,
                    'color':     color,
                    'card':      card_data,
                })

            project['is_special']  = True
            project['all_slots']   = all_slots
            # 兼容旧字段名（汇总表 gross_profit 等已由 view2 API 计算，此处不重算）
            project['bank_pay_card']     = None
            project['in_invoice_card']   = None
            project['out_invoice_card']  = None
            project['bank_receive_card'] = None

        else:
            # ─── 普通项目 4 个固定槽 ──
            project['is_special']        = False
            project['all_slots']         = []
            project['bank_pay_card']     = get_card_data(project.get('slot_bank_pay'))
            project['in_invoice_card']   = get_card_data(project.get('slot_in_invoice'))
            project['out_invoice_card']  = get_card_data(project.get('slot_out_invoice'))
            project['bank_receive_card'] = get_card_data(project.get('slot_bank_receive'))

        # 与列表接口保持一致：局部刷新（refreshProject）也要带上失效引用与有效完成度
        _annotate_projects_with_orphans(cursor, [project])

        # 出口兜底：对整个 project dict 执行 sanitize_row，确保万无一失
        return jsonify({'success': True, 'data': sanitize_row(project)})


# ===== 拆分卡片功能 =====
def _ensure_card_splits_table(cursor):
    """确保card_splits表存在"""
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS card_splits (
            split_id TEXT PRIMARY KEY,
            original_card_id INTEGER NOT NULL,
            source_table TEXT NOT NULL,
            split_count INTEGER NOT NULL,
            splits_data TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')


@api_bp.route('/api/split_card', methods=['POST'])
@api_error_handler
def split_card():
    """保存卡片拆分记录"""
    data = request.get_json()
    
    if not data:
        raise ValidationError("请求体为空")
    
    original_card_id = data.get('original_card_id')
    source_table = data.get('source_table')
    splits = data.get('splits', [])
    
    if not original_card_id or not source_table or not splits:
        raise ValidationError("缺少必要字段: original_card_id, source_table, splits")
    
    from core.db_connection import db_cursor
    import json
    import uuid
    
    split_id = str(uuid.uuid4())
    
    with db_cursor() as cursor:
        _ensure_card_splits_table(cursor)
        
        # 保存拆分记录
        cursor.execute('''
            INSERT INTO card_splits (split_id, original_card_id, source_table, split_count, splits_data)
            VALUES (?, ?, ?, ?, ?)
        ''', (split_id, original_card_id, source_table, len(splits), json.dumps(splits)))
    
    return jsonify({'success': True, 'split_id': split_id, 'message': f'拆分{len(splits)}张卡片已保存'})


@api_bp.route('/api/restore_split/<original_card_id>/<source_table>', methods=['DELETE'])
@api_error_handler
def restore_split(original_card_id, source_table):
    """删除拆分记录，复原卡片"""
    if not original_card_id or not source_table:
        raise ValidationError("缺少必要参数: original_card_id, source_table")
    
    from core.db_connection import db_cursor
    
    with db_cursor() as cursor:
        _ensure_card_splits_table(cursor)
        
        # 查找并删除对应的拆分记录
        cursor.execute('SELECT split_id, split_count FROM card_splits WHERE original_card_id = ? AND source_table = ?',
                      (original_card_id, source_table))
        result = cursor.fetchone()
        
        if not result:
            raise NotFoundError("未找到对应的拆分记录")
        
        split_id, split_count = result

        # 拆分卡片（id 形如 12_split_2）已被项目卡槽引用时，还原拆分会让引用悬空
        refs = [r for r in _find_slot_references(cursor, 'bank_flow', [original_card_id])
                .get(_norm_record_id(original_card_id), []) if r['is_split']]
        if refs:
            raise ValidationError(
                '该卡片的拆分卡片已入槽（{}），请先解绑拆分卡片后再还原拆分'.format(
                    '、'.join(_describe_slot_refs(refs))))

        cursor.execute('DELETE FROM card_splits WHERE split_id = ?', (split_id,))
    
    return jsonify({'success': True, 'message': f'已还原拆分记录，删除{split_count}张拆分卡片'})


@api_bp.route('/api/get_card_splits')
@api_error_handler
def get_card_splits():
    """获取所有拆分记录"""
    source_table = request.args.get('source_table', 'bank_pay')
    
    from core.db_connection import db_cursor
    import json
    
    try:
        with db_cursor() as cursor:
            _ensure_card_splits_table(cursor)
            
            cursor.execute('''
                SELECT split_id, original_card_id, source_table, split_count, splits_data, created_at
                FROM card_splits WHERE source_table = ?
                ORDER BY created_at DESC
            ''', (source_table,))
            
            rows = cursor.fetchall()
            splits = []
            
            for row in rows:
                splits.append({
                    'split_id': row[0],
                    'original_card_id': row[1],
                    'source_table': row[2],
                    'split_count': row[3],
                    'splits_data': json.loads(row[4]),
                    'created_at': row[5]
                })
        
        print(f"[v0 API] 获取拆分记录 source_table={source_table}: {len(splits)}条")
        return jsonify({'success': True, 'splits': splits})
    except Exception as e:
        print(f"[v0 API] 获取拆分记录失败: {str(e)}")
        # 如果表不存在或其他错误，返回空列表而不是错误
        return jsonify({'success': True, 'splits': []})


# ─── 手工录入记录 ───────────────────────────────────────────────

@api_bp.route('/api/get_table_columns/<table_name>')
@api_error_handler
def get_table_columns(table_name):
    """获取指定表的列信息，用于手工录入表单渲染"""
    if not is_safe_table_name(table_name):
        raise ValidationError(f"非法表名: {table_name}")

    # 仅允许三张核心业务表
    if table_name not in ('bank_flow', 'in_invoice', 'out_invoice'):
        raise ValidationError("仅支持 bank_flow、in_invoice、out_invoice 三张表")

    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table_name,))
        if not cursor.fetchone():
            raise NotFoundError(f"表 '{table_name}' 尚未创建，请先导入一次数据")

        cursor.execute(f'PRAGMA table_info("{table_name}")')
        cols = [row[1] for row in cursor.fetchall()]

    # 过滤内部字段，避免在表格中暴露
    skip = {'id', 'rowid', '_direction', '_amount', '_unique_id', '_company_name'}
    user_cols = [c for c in cols if c not in skip]
    return jsonify({'success': True, 'columns': user_cols})


@api_bp.route('/api/manual_insert_record', methods=['POST'])
@api_error_handler
def manual_insert_record():
    """手工向 bank_flow / in_invoice / out_invoice 插入一条记录"""
    data = request.json or {}
    table_name = data.get('table_name', '')
    record = data.get('record', {})

    if not table_name:
        raise ValidationError("缺少必要参数: table_name")
    if not is_safe_table_name(table_name):
        raise ValidationError(f"非法表名: {table_name}")
    if table_name not in ('bank_flow', 'in_invoice', 'out_invoice'):
        raise ValidationError("仅支持 bank_flow、in_invoice、out_invoice 三张表")
    if not record:
        raise ValidationError("record 不能为空")

    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        # 确认表存在
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table_name,))
        if not cursor.fetchone():
            raise NotFoundError(f"表 '{table_name}' 尚未创建，请先导入一次数据")

        # 获取表实际列，防止注入非法列名
        cursor.execute(f'PRAGMA table_info("{table_name}")')
        valid_cols = {row[1] for row in cursor.fetchall()}

        # 过滤：只保留表中存在的列，且排除内部字段
        skip = {'id', 'rowid', '_direction', '_amount', '_unique_id', '_company_name'}
        insert_data = {k: v for k, v in record.items() if k in valid_cols and k not in skip}

        if not insert_data:
            raise ValidationError("没有可插入的有效字段")

        # 对银行流水：自动计算 _direction / _amount / _company_name
        # 同时确保金额回写到正确的中文列，保证 /view 显示与对账逻辑一致
        if table_name == 'bank_flow':
            from core.logic import identify_bank_direction, normalize_amount
            import pandas as pd

            # ── Step 1: 处理前端简化字段 _manual_amount + _manual_type ──
            # 前端可以只传 _manual_amount（金额）+ _manual_type（income/expense）
            # 后端将其展开到对应的中文列，再删除临时字段
            manual_amount = insert_data.pop('_manual_amount', None)
            manual_type   = insert_data.pop('_manual_type', None)   # 'income' | 'expense'

            if manual_amount is not None and manual_type:
                try:
                    amt_str = str(manual_amount).replace(',', '').strip()
                    float(amt_str)  # 验证合法数字
                    if manual_type == 'income':
                        # 收款 → 贷方发生额(收入)
                        if '贷方发生额(收入)' in valid_cols:
                            insert_data['贷方发生额(收入)'] = amt_str
                        if '借方发生额(支取)' in valid_cols:
                            insert_data.setdefault('借方发生额(支取)', '')
                    else:
                        # 付款 → 借方发生额(支取)
                        if '借方发生额(支取)' in valid_cols:
                            insert_data['借方发生额(支取)'] = amt_str
                        if '贷方发生额(收入)' in valid_cols:
                            insert_data.setdefault('贷方发生额(收入)', '')
                except (ValueError, TypeError):
                    pass  # 非法数字忽略，依赖后续正常字段

            # ── Step 2: 识别方向和标准金额 ──
            row_series = pd.Series(insert_data)
            direction = identify_bank_direction(row_series)
            amount    = normalize_amount(row_series)

            if '_direction' in valid_cols:
                insert_data['_direction'] = direction
            if '_amount' in valid_cols:
                insert_data['_amount'] = str(amount)

            # ── Step 3: 若 _amount > 0 但用户填了的中文列均为空，则回写到对应中文列 ──
            # 这修复了用户直接填 借方发生额(支取)/贷方发生额(收入) 时画布读不到金额的问题
            if amount and amount > 0:
                out_col = '借方发生额(支取)'
                in_col  = '贷方发生额(收入)'
                if direction == '支出' and out_col in valid_cols:
                    existing = str(insert_data.get(out_col, '')).replace(',', '').strip()
                    if not existing:
                        insert_data[out_col] = str(amount)
                elif direction == '收入' and in_col in valid_cols:
                    existing = str(insert_data.get(in_col, '')).replace(',', '').strip()
                    if not existing:
                        insert_data[in_col] = str(amount)

            # ── Step 4: 公司名 ──
            if '_company_name' in valid_cols:
                insert_data['_company_name'] = insert_data.get('对方户名', '')

        # 对发票时自动填充 _company_name
        if table_name in ('in_invoice', 'out_invoice') and '_company_name' in valid_cols:
            if table_name == 'in_invoice':
                insert_data['_company_name'] = insert_data.get('销方名称', '')
            else:
                insert_data['_company_name'] = insert_data.get('购买方名称', '')

        col_names = ', '.join([f'"{c}"' for c in insert_data.keys()])
        placeholders = ', '.join(['?' for _ in insert_data])
        values = list(insert_data.values())

        cursor.execute(
            f'INSERT INTO "{table_name}" ({col_names}) VALUES ({placeholders})',
            values
        )
        new_rowid = cursor.lastrowid

    return jsonify({'success': True, 'message': '记录已成功录入', 'rowid': new_rowid})


# ─── 重复记录查询 ───────────────────────────────────────────────

@api_bp.route('/api/get_duplicate_records/<table_name>')
@api_error_handler
@require_roles('admin', 'finance')
def get_duplicate_records(table_name):
    """返回指定来源表被去重跳过的记录列表"""
    if table_name not in ('in_invoice', 'out_invoice', 'bank_flow'):
        raise ValidationError("仅支持 in_invoice、out_invoice、bank_flow")

    import json as _json
    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='duplicate_records'"
        )
        if not cursor.fetchone():
            return jsonify({'success': True, 'records': [], 'columns': []})

        cursor.execute(
            'SELECT id, row_data, imported_at, filename FROM duplicate_records '
            'WHERE source_table = ? ORDER BY id DESC',
            (table_name,)
        )
        rows = cursor.fetchall()

    if not rows:
        return jsonify({'success': True, 'records': [], 'columns': []})

    records = []
    col_set = []
    for row_id, row_data_str, imported_at, filename in rows:
        try:
            data = _json.loads(row_data_str)
        except Exception:
            data = {}
        data['_dup_id']          = row_id
        data['_dup_imported_at'] = imported_at
        data['_dup_filename']    = filename or ''
        records.append(data)
        if not col_set:
            col_set = [k for k in data.keys() if not k.startswith('_dup_') and not k.startswith('_')]

    return jsonify({'success': True, 'records': records, 'columns': col_set})


@api_bp.route('/api/clear_duplicate_records/<table_name>', methods=['POST'])
@api_error_handler
@require_roles('admin', 'finance')
def clear_duplicate_records(table_name):
    """清空指定来源表的重复记录快照"""
    if table_name not in ('in_invoice', 'out_invoice', 'bank_flow'):
        raise ValidationError("仅支持 in_invoice、out_invoice、bank_flow")

    from core.db_connection import db_cursor
    with db_cursor() as cursor:
        cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='duplicate_records'"
        )
        if cursor.fetchone():
            cursor.execute(
                'DELETE FROM duplicate_records WHERE source_table = ?', (table_name,)
            )
    return jsonify({'success': True, 'message': '已清空重复记录'})


# ─── View2 对账记录汇总 ────────────────────────────────────────

@api_bp.route('/api/view2/financial_report')
@api_error_handler
def view2_financial_report():
    """生成正式财务留档报告（打印模式 HTML）。
    后端重新计算所有字段，与界面合计保持完全一致。
    查询参数均可选，不传则导出全量数据）：
      year, month, search, sales_rep, key_person, maker, reviewer
      category: 分类键名，支持逗号分隔多选，如 "business,salary"
      company:  归属公司（主体代号）
    """
    year       = request.args.get('year',       '').strip()
    month      = request.args.get('month',      '').strip()
    maker      = request.args.get('maker',      '').strip()    # 财务制单人
    reviewer   = request.args.get('reviewer',   '').strip()    # 审核人
    # 与前端 filterData() 保持完全一致的筛选维度
    # category 现支持多选：前端以逗号拼接多个分类键名传入（如 "business,salary"），
    # 空字符串表示"全部业务类型”，不过滤
    _f_category_raw = request.args.get('category', '').strip()
    f_categories = [c.strip() for c in _f_category_raw.split(',') if c.strip()]
    f_company   = request.args.get('company',    '').strip()   # 归属公司（主体代号），空表示全部公司
    f_search    = request.args.get('search',     '').strip().lower()  # 项目名称关键词（大小写不敏感）
    f_sales_rep = request.args.get('sales_rep',  '').strip().lower()  # 销售代表名称关键词
    f_key_person= request.args.get('key_person', '').strip().lower()  # 关键人名称关键词

    from core.db_connection import db_cursor
    from datetime import datetime

    with db_cursor() as cursor:
        _ensure_project_master_table(cursor)
        _ensure_project_context_table(cursor)
        _ensure_category_definitions_table(cursor)

        # 数据隔离：sales 角色仅能看到自己创建的项目；admin/finance 看全局数据
        if get_current_role() == 'sales':
            projects = [dict(p) for p in cursor.execute(
                "SELECT * FROM project_master WHERE owner_id = ? ORDER BY created_at DESC",
                (get_current_user_id(),)
            ).fetchall()]
        else:
            projects = [dict(p) for p in cursor.execute(
                "SELECT * FROM project_master ORDER BY created_at DESC"
            ).fetchall()]

        ctx_map = {}
        for c in cursor.execute("SELECT * FROM project_context").fetchall():
            cd = dict(c)
            ctx_map[cd['project_id']] = cd

        cat_labels = {r[0]: r[1] for r in cursor.execute(
            "SELECT key, display_name FROM category_definitions"
        ).fetchall()}

        # ── 内部工具函数（与 view2_summary 完全相同的 sum_slot 实现）──────
        import json as _json_rep

        def _safe_float_rep(val):
            if val is None:
                return 0.0
            try:
                clean = str(val).replace(',', '').replace('¥', '').strip()
                return abs(float(clean)) if clean else 0.0
            except Exception:
                return 0.0

        def sum_slot_rep(slot_value, table, amount_col):
            """报表版卡槽金额聚合，委托给唯一权威实现 _sum_slot_core。"""
            return _sum_slot_core(cursor, slot_value, table, amount_col)

        # ── 构建报表行数据（与 view2_summary 完全相同的公式链）──────────────
        rows = []
        _rep_link_map = plk.get_link_map(cursor)
        for p in projects:
            pid = p.get('id')
            ctx = ctx_map.get(pid, {})
            _rep_link = _rep_link_map.get(pid)
            # 跨主体联动：采购侧不计提分成（兜底，防止历史脏数据）
            if _rep_link and _rep_link['role'] == plk.ROLE_PURCHASE:
                ctx = {**ctx, **plk.PURCHASE_SIDE_ZERO_FIELDS}
            ry  = ctx.get('reconciliation_year',  '')
            rm  = ctx.get('reconciliation_month', '')

            if year  and str(ry) != year:  continue
            if month and str(rm) != month: continue

            # ── 与前端 filterData() 保持一致的额外筛选 ────────────────────
            # 分类过滤：多选数组包含匹配（空值归为 business），未选择任何分类时不过滤
            _p_category = (p.get('category') or 'business').strip()
            if f_categories and _p_category not in f_categories:
                continue

            # 归属公司过滤：精确匹配 source 字段（空值归默认主体），
            # 未选择时（f_company 为空）不过滤
            _p_company = (p.get('source') or _dflt_src()).strip()
            if f_company and _p_company != f_company:
                continue

            # 项目名称搜索：含关键词即通过（大小写不敏感）
            _p_name = str(p.get('project_name') or '').lower()
            if f_search and f_search not in _p_name:
                continue

            # 销售代表名称搜索：匹配 project_context.sales_rep_name
            _sr_name = str(ctx.get('sales_rep_name') or '').lower()
            if f_sales_rep and f_sales_rep not in _sr_name:
                continue

            # 关键人名称搜索：只要 1/2/3 中任一匹配即通过
            if f_key_person:
                _kp_names = ' '.join([
                    str(ctx.get('key_person_name',  '') or ''),
                    str(ctx.get('key_person2_name', '') or ''),
                    str(ctx.get('key_person3_name', '') or ''),
                ]).lower()
                if f_key_person not in _kp_names:
                    continue

            # ── 全槽位迭代聚合（8 个槽位全覆盖）───────────────────────────
            # 解析 slot_config，确定 custom 槽的类型映射
            _slot_config_raw = p.get('slot_config')
            _slot_config = {}
            if _slot_config_raw:
                try:
                    _slot_config = _json_rep.loads(_slot_config_raw)
                except Exception:
                    pass

            # slot 类型 → 目标 (table, amount_col, pay_or_recv)
            # pay_or_recv: 'pay'=采购/支出, 'recv'=销项/收入
            _SLOT_TYPE_MAP = {
                'bank_pay':     ('bank_flow',   '借方发生额(支取)', 'pay'),
                'in_invoice':   ('in_invoice',  '价税合计',         'pay'),
                'out_invoice':  ('out_invoice', '价税合计',         'recv'),
                'bank_receive': ('bank_flow',   '贷方发生额(收入)', 'recv'),
            }
            _SLOT_TYPE_FALLBACK = {
                'bank_pay':     ('bank_flow',   '借方发生额'),
                'bank_receive': ('bank_flow',   '贷方发生额'),
            }

            # 初始化四个维度累加器
            bank_pay_total    = 0.0
            in_invoice_total  = 0.0
            out_invoice_total = 0.0
            bank_recv_total   = 0.0

            # 辅助：按 slot_type 聚合并累加到对应维度
            def _accum(slot_val, slot_type):
                nonlocal bank_pay_total, in_invoice_total, out_invoice_total, bank_recv_total
                if not slot_val:
                    return
                cfg = _SLOT_TYPE_MAP.get(slot_type)
                if not cfg:
                    return
                _tbl, _col, _side = cfg
                _v = sum_slot_rep(slot_val, _tbl, _col)
                # fallback：借方/贷方字段名可能不带括号
                if _v == 0 and slot_type in _SLOT_TYPE_FALLBACK:
                    _f_tbl, _f_col = _SLOT_TYPE_FALLBACK[slot_type]
                    _v = sum_slot_rep(slot_val, _f_tbl, _f_col)
                if _side == 'pay':
                    if slot_type == 'bank_pay':
                        bank_pay_total    = round(bank_pay_total    + _v, 2)
                    else:
                        in_invoice_total  = round(in_invoice_total  + _v, 2)
                else:
                    if slot_type == 'bank_receive':
                        bank_recv_total   = round(bank_recv_total   + _v, 2)
                    else:
                        out_invoice_total = round(out_invoice_total + _v, 2)

            # 互斥口径（与 view2_summary 一致）：任一 slot_custom_* 有卡片即视为已切换
            # 自定义卡槽，只累加自定义卡槽；否则只累加 4 个固定槽。固定列里残留的是
            # 切换时迁移前的旧数据，两边都加会把第一个卡槽重复计算一次。
            _uses_custom_slots = any(p.get(f'slot_custom_{_i}') for _i in range(1, 5))
            _rep_in_tax_slots  = []
            _rep_out_tax_slots = []
            if _uses_custom_slots:
                # 4 个自定义槽（slot_config 决定类型，无配置时跳过）
                for _ci, _ckey in enumerate(['slot1', 'slot2', 'slot3', 'slot4'], 1):
                    _ctype = _slot_config.get(_ckey, '')
                    _cval  = p.get(f'slot_custom_{_ci}')
                    if _ctype and _cval:
                        _accum(_cval, _ctype)
                        if _ctype == 'in_invoice':
                            _rep_in_tax_slots.append(_cval)
                        elif _ctype == 'out_invoice':
                            _rep_out_tax_slots.append(_cval)
            else:
                # 4 个固定槽
                _accum(p.get('slot_bank_pay'),     'bank_pay')
                _accum(p.get('slot_in_invoice'),   'in_invoice')
                _accum(p.get('slot_out_invoice'),  'out_invoice')
                _accum(p.get('slot_bank_receive'), 'bank_receive')
                _rep_in_tax_slots  = [p.get('slot_in_invoice')]
                _rep_out_tax_slots = [p.get('slot_out_invoice')]

            # 合同金额——双键名兜底：部分项目存的是 contract_purchase_amount，
            # 另一部分存的是 purchase_contract，两者都要尝试，取非零值。
            # 录入口径变更：采购/销售合同金额统一由「项目属性卡片」手工录入
            # （project_context.purchase_contract / sales_contract），严禁系统
            # 根据卡槽内的发票/银行流水金额自动计算或带入——用户填多少就是多少，
            # 未填写时保持 0，不再用 bank_pay_total/in_invoice_total 之类的槽位
            # 汇总值去覆盖。
            purchase_contract = (ctx_float(ctx, 'purchase_contract')
                                 or ctx_float(ctx, 'contract_purchase_amount'))
            sales_contract    = (ctx_float(ctx, 'sales_contract')
                                 or ctx_float(ctx, 'contract_sales_amount'))

            # 特殊类型识别（工资/行政/财务费用/税务筹划等纯支出项目）——与 view2_summary 保持一致
            _REP_EXPENSE_CATEGORIES = {'salary', 'admin', 'finance_fee', 'tax_planning'}
            _rep_category = p.get('category') or 'business'
            _rep_is_expense = _rep_category in _REP_EXPENSE_CATEGORIES

            if _rep_is_expense:
                # 纯支出类项目没有销售合同，毛利润 = -采购合同金额（同样只读取手工
                # 录入的 purchase_contract，不再用槽位汇总值覆盖）
                gross_profit = sanitize_float(round(-purchase_contract, 2))
            else:
                # 普通业务项目：毛利润 = 销售合同 - 采购合同
                gross_profit = sanitize_float(round(sales_contract - purchase_contract, 2))

            # 增值税汇总
            invoice_vat_rate = ctx_float(ctx, 'invoice_vat_rate', default=13.0)
            def _rep_tax(slot_vals, table):
                _t = 0.0
                for _sv in slot_vals:
                    if not _sv:
                        continue
                    _x = sum_slot_rep(_sv, table, '税额')
                    if _x == 0:
                        _x = sum_slot_rep(_sv, table, '合计税额')
                    _t += _x
                return round(_t, 2)
            in_tax_total  = _rep_tax(_rep_in_tax_slots,  'in_invoice')
            out_tax_total = _rep_tax(_rep_out_tax_slots, 'out_invoice')
            # 与项目属性弹窗、汇总表、大盘共用 resolve_project_vat_total：卡槽有发票或
            # 实时税额非 0 时取实时值；卡槽无发票时保留 project_context.vat_total 历史值。
            vat_total = resolve_project_vat_total(cursor, pid, ctx.get('vat_total'))

            # 关键人1/2/3 + 销售代表：统一走 plk.calc_profit_split（与弹窗、汇总表、大盘同一口径），
            # 支持项目级过单留点与 key_person{1,2,3}_calc_base；销售侧联动时基数为合并利润池。
            _rep_pool_extra = plk.pool_extra_for(_rep_link, _rep_is_expense)
            _rep_split = plk.calc_profit_split(gross_profit, sales_contract, ctx, _rep_pool_extra)
            _pool_gp             = sanitize_float(_rep_split['effective_pool'])

            kp1_ratio            = ctx_float(ctx, 'key_person_ratio')
            kp1_passthrough_rate = ctx_float(ctx, 'key_person_passthrough_rate')
            kp1_amount           = ctx_float(ctx, 'key_person_amount')
            kp1_vat_rate         = ctx_float(ctx, 'key_person_vat_rate')
            kp1_itx_rate         = ctx_float(ctx, 'key_person_income_tax_rate')
            kp1_passthrough_amt  = _rep_split['kp1_passthrough_amount']
            kp1_pretax           = _rep_split['kp1_pretax']
            kp1_vat              = _rep_split['kp1_vat']
            kp1_itx              = _rep_split['kp1_income_tax']
            kp1_net              = _rep_split['kp1_net']

            kp2_ratio            = ctx_float(ctx, 'key_person2_ratio')
            kp2_amount           = ctx_float(ctx, 'key_person2_amount')
            kp2_vat_rate         = ctx_float(ctx, 'key_person2_vat_rate')
            kp2_itx_rate         = ctx_float(ctx, 'key_person2_income_tax_rate')
            kp2_pretax           = _rep_split['kp2_pretax']
            kp2_vat              = _rep_split['kp2_vat']
            kp2_itx              = _rep_split['kp2_income_tax']
            kp2_net              = _rep_split['kp2_net']

            kp3_ratio            = ctx_float(ctx, 'key_person3_ratio')
            kp3_amount           = ctx_float(ctx, 'key_person3_amount')
            kp3_vat_rate         = ctx_float(ctx, 'key_person3_vat_rate')
            kp3_itx_rate         = ctx_float(ctx, 'key_person3_income_tax_rate')
            kp3_pretax           = _rep_split['kp3_pretax']
            kp3_vat              = _rep_split['kp3_vat']
            kp3_itx              = _rep_split['kp3_income_tax']
            kp3_net              = _rep_split['kp3_net']

            # 销售代表
            sr_bonus_rate        = ctx_float(ctx, 'sales_rep_bonus_rate')
            sr_vat_rate          = ctx_float(ctx, 'sales_rep_vat_rate')
            sr_base              = _rep_split['sr_pretax']
            sr_vat_amt           = _rep_split['sr_vat']
            sr_bonus             = _rep_split['sr_bonus']

            # 纯利润 = 毛利润 - 关键人1未税金额 - 关键人2未税金额 - 关键人3未税金额 - 销售代表未去税金额
            net_profit = sanitize_float(round(gross_profit - kp1_pretax - kp2_pretax - kp3_pretax - sr_base, 2))

            category  = p.get('category') or 'business'
            cat_label = cat_labels.get(category, category)
            period_str = f"{ry}-{str(rm).zfill(2)}" if ry and rm else (str(ry) or str(rm) or '—')

            # 报表"采购总额"/"销项总额"取值优先级：
            # 第1优先：运行时 purchase_contract（已被 _rep_is_expense 分支用卡槽聚合值覆盖）
            # 第2优先：DB 原始字段 contract_purchase_amount（合同留存值）
            # 第3优先：DB 原始字段 purchase_contract
            # 此顺序确保支出类项目报表与项目画布/汇总表显示的实际卡槽金额完全对齐
            contract_purchase_amount = (purchase_contract
                                        or ctx_float(ctx, 'contract_purchase_amount')
                                        or ctx_float(ctx, 'purchase_contract'))
            contract_sales_amount    = (sales_contract
                                        or ctx_float(ctx, 'contract_sales_amount')
                                        or ctx_float(ctx, 'sales_contract'))

            # 断言兜底：特殊类型若 cost 仍为 0（卡槽为空且运行时变量也为 0），
            # 以全槽位实际支出汇总再试一次，再不行才遍历 ctx 备用键
            if _rep_is_expense and contract_purchase_amount == 0:
                _fb_all_pay = round(bank_pay_total + in_invoice_total, 2)
                if _fb_all_pay != 0:
                    contract_purchase_amount = _fb_all_pay
                    purchase_contract        = _fb_all_pay
                    gross_profit             = sanitize_float(round(-_fb_all_pay, 2))
                else:
                    for _fallback_key in ('contract_purchase_amount', 'purchase_contract',
                                         'total_amount', 'amount'):
                        _fb_val = ctx_float(ctx, _fallback_key)
                        if _fb_val != 0:
                            contract_purchase_amount = _fb_val
                            purchase_contract        = _fb_val
                            gross_profit             = sanitize_float(round(-_fb_val, 2))
                            break

            # ── 工资发放专项：按 Slot1/2/3-8 拆分聚合明细 ──────────────
            # Slot1 = 社保（slot_custom_1，类型通常为 bank_pay）
            # Slot2 = 公积金（slot_custom_2 类型通常为 bank_pay）
            # Slot3-8 = 工资流水（slot_custom_3/4 + 固定的 slot_bank_pay 等）
            salary_social   = 0.0   # 社保汇总
            salary_provident= 0.0   # 公积金汇总
            salary_wages    = 0.0   # 工资汇总（slot3-8）
            salary_details  = []    # [(姓名, 金额), ...]

            if category == 'salary':
                # Slot1 社保
                _s1_val  = p.get('slot_custom_1')
                _s1_type = _slot_config.get('slot1', 'bank_pay')
                if _s1_val:
                    _s1_tbl, _s1_col, _ = _SLOT_TYPE_MAP.get(_s1_type, ('bank_flow', '借方发生额(支取)', 'pay'))
                    salary_social = sum_slot_rep(_s1_val, _s1_tbl, _s1_col)
                    if salary_social == 0:
                        salary_social = sum_slot_rep(_s1_val, 'bank_flow', '借方发生额')

                # Slot2 公积金
                _s2_val  = p.get('slot_custom_2')
                _s2_type = _slot_config.get('slot2', 'bank_pay')
                if _s2_val:
                    _s2_tbl, _s2_col, _ = _SLOT_TYPE_MAP.get(_s2_type, ('bank_flow', '借方发生额(支取)', 'pay'))
                    salary_provident = sum_slot_rep(_s2_val, _s2_tbl, _s2_col)
                    if salary_provident == 0:
                        salary_provident = sum_slot_rep(_s2_val, 'bank_flow', '借方发生额')

                # Slot3-4（slot_custom_3/4）+ 固定槽 slot_bank_pay = 工资流水
                _wage_slots = [
                    (p.get('slot_custom_3'), _slot_config.get('slot3', 'bank_pay')),
                    (p.get('slot_custom_4'), _slot_config.get('slot4', 'bank_pay')),
                    (p.get('slot_bank_pay'),     'bank_pay'),
                    (p.get('slot_in_invoice'),   'in_invoice'),
                ]
                for _wval, _wtype in _wage_slots:
                    if not _wval:
                        continue
                    _w_tbl, _w_col, _ = _SLOT_TYPE_MAP.get(_wtype, ('bank_flow', '借方发生额(支取)', 'pay'))
                    _wamt = sum_slot_rep(_wval, _w_tbl, _w_col)
                    if _wamt == 0:
                        _wamt = sum_slot_rep(_wval, 'bank_flow', '借方发生额')
                    if _wamt == 0:
                        continue
                    salary_wages = round(salary_wages + _wamt, 2)

                    # 提取人员明细（对方户名 + 金额）
                    for _entry in _wval.split(','):
                        _parts = _entry.strip().split(':')
                        if len(_parts) < 2:
                            continue
                        _card_id = _parts[1].strip()
                        try:
                            _rid = int(_card_id.split('_split_')[0])
                            cursor.execute(
                                'SELECT COALESCE("对方户名", "_company_name", \'未知\'),'
                                '       COALESCE("借方发生额(支取)", "借方发生额", 0)'
                                ' FROM bank_flow WHERE rowid=? LIMIT 1', (_rid,))
                            _row = cursor.fetchone()
                            if _row and _row[0]:
                                _name = str(_row[0]).strip() or '未知'
                                _amt  = abs(float(_row[1] or 0))
                                if _amt > 0:
                                    salary_details.append((_name, _amt))
                        except Exception:
                            pass

            # 格式化工资明细字符串，使用 | 作为分隔符（避免金额中的逗号干扰标签分割）
            # 金额格式：手动构建千分位，严禁数字内部出现空格
            def _fmt_salary_amt(v):
                """将浮点金额格式化为无空格的千分位字符串，如 3323.98 → '3,323.98'"""
                v = float(v or 0)
                int_part = int(v)
                dec_part  = round(v - int_part, 2)
                dec_str   = f'{dec_part:.2f}'[1:]          # '.98'
                int_str   = f'{int_part:,}'                 # '3,323'  (Python 无 locale 空格)
                return int_str + dec_str                     # '3,323.98'

            salary_detail_str = '|'.join(
                f'{n}\u00a0(¥{_fmt_salary_amt(a)})' for n, a in salary_details
            ) if salary_details else ''

            rows.append({
                'name':       p.get('project_name', ''),
                'category':   category,
                'cat_label':  cat_label,
                'period':     period_str,
                # 采购总额/销项总额改为读取 project_context 合同金额（留档报表口径）
                'cost':       contract_purchase_amount,
                'sales':      contract_sales_amount,
                # 工资发放专项字段
                'salary_social':    salary_social,
                'salary_provident': salary_provident,
                'salary_wages':     salary_wages,
                'salary_detail_str': salary_detail_str,
                'bank_pay':   bank_pay_total,
                'in_inv':     in_invoice_total,
                'out_inv':    out_invoice_total,
                'bank_recv':  bank_recv_total,
                'gross':      gross_profit,
                'vat':        vat_total,
                # 关键人1：完整三维度
                'kp1_name':   ctx.get('key_person_name',  '') or '',
                'kp1_ratio':  kp1_ratio,
                'kp1_pretax': kp1_pretax,
                'kp1_vat':    kp1_vat,
                'kp1_itx':    kp1_itx,
                'kp1_net':    kp1_net,
                # 关键人2：完整三维度
                'kp2_name':   ctx.get('key_person2_name', '') or '',
                'kp2_ratio':  kp2_ratio,
                'kp2_pretax': kp2_pretax,
                'kp2_vat':    kp2_vat,
                'kp2_itx':    kp2_itx,
                'kp2_net':    kp2_net,
                # 关键人3：完整三维度
                'kp3_name':   ctx.get('key_person3_name', '') or '',
                'kp3_ratio':  kp3_ratio,
                'kp3_pretax': kp3_pretax,
                'kp3_vat':    kp3_vat,
                'kp3_itx':    kp3_itx,
                'kp3_net':    kp3_net,
                # 销售代表：完整四维度
                'sr_name':    ctx.get('sales_rep_name', '') or '',
                'sr_ratio':   sr_bonus_rate,
                'sr_base':    sr_base,
                'sr_vat':     sr_vat_amt,
                'sr_bonus':   sr_bonus,
                'net_profit': net_profit,
            })

    if not rows:
        return "<p style='font-family:sans-serif;padding:2rem;'>当前筛选条件下无数据。</p>", 200

    # 按分类分组
    # tax_planning（税务筹划）此前未列入 CATEGORY_ORDER，导致该分类的项目行数据
    # 虽然被计算出来、却从未进入下方按 CATEGORY_ORDER 遍历渲染的 group_html_parts，
    # 在报表页面上彻底"消失"。现在补齐，使其正常显示（毛利润/纯利润按下方专项
    # 逻辑显示为空横杠，不展示负成本数额）。
    # service_project 与自定义分类（custom_xxx）同样不在固定顺序里，会被静默漏掉；
    # 先按固定顺序渲染已知分类，再把其余出现过的分类按显示名追加在后面。
    _BASE_CATEGORY_ORDER = ['business', 'guodan', 'yahuo', 'service_project', 'salary', 'finance_fee', 'admin', 'tax_planning']
    groups = {}
    for r in rows:
        cat = r['category']
        if cat not in groups:
            groups[cat] = []
        groups[cat].append(r)
    _extra_cats = sorted(
        (c for c in groups if c not in _BASE_CATEGORY_ORDER),
        key=lambda c: str(cat_labels.get(c, c) or c),
    )
    CATEGORY_ORDER = _BASE_CATEGORY_ORDER + _extra_cats

    def fmt(v):
        """带千分位的金额格式"""
        try:
            return f"¥{float(v):,.2f}"
        except:
            return "¥0.00"

    def pct(v):
        try:
            return f"{float(v):.1f}%"
        except:
            return "0.0%"

    # ── 分口径汇总合计（闭环重构）─────────────────────────────────────
    # 经营业务口径：除工资/财务手续费/行政办公（期间支出）与税务筹划外的所有分类，
    # 包括业务/过单/压货、服务项目以及全部自定义分类，与总纯利润的统计范围保持一致。
    _EXPENSE_CATS  = {'salary', 'finance_fee', 'admin'}
    _NON_BIZ_CATS  = _EXPENSE_CATS | {'tax_planning'}
    _biz_rows      = [r for r in rows if r.get('category') not in _NON_BIZ_CATS]
    _expense_rows  = [r for r in rows if r.get('category') in _EXPENSE_CATS]
    _yahuo_rows    = [r for r in rows if r.get('category') == 'yahuo']

    # ── 压货过单专项 ─────────────────────────────────────────────────
    yahuo_cost  = round(sum(r['cost']  for r in _yahuo_rows), 2)
    yahuo_sales = round(sum(r['sales'] for r in _yahuo_rows), 2)
    yahuo_count = len(_yahuo_rows)

    # ── 指标 A：期间运营支出 ──────────────────────────────────────────
    # 仅统计 salary / finance_fee / admin 三类的实际卡槽支出（bank_pay + in_invoice）
    # 严禁纳入 business / guodan / yahuo 的采购合同
    op_expenditure = round(sum(
        r['bank_pay'] + r['in_inv']
        if (r['bank_pay'] + r['in_inv']) != 0
        else abs(r['gross'])    # 无卡槽时回退 gross 绝对值（已为负，取绝对值为实际支出）
        for r in _expense_rows
    ), 2)

    # ── 指标 B：总成本（重新定义）────────────────────────────────────
    # = 业务/压货过单类的采购合同总额 + 期间运营支出
    biz_purchase   = round(sum(r['cost'] for r in _biz_rows), 2)
    total_cost_new = round(biz_purchase + op_expenditure, 2)

    # ── 指标 C：总收入（重新定义）─────────────────────────────────────
    # 业务类：销售合同总额（bank_recv 优先，回落 out_inv，再回落 sales 字段）
    # 严禁纳入支出类（salary / finance_fee / admin）的任何金额
    def _biz_recv(r):
        """计算业务行的实际收入：到账优先，无到账时取销项发票，无发票时取合同金额"""
        if r['bank_recv'] != 0:
            return r['bank_recv']
        if r['out_inv'] != 0:
            return r['out_inv']
        return r['sales']

    biz_revenue    = round(sum(_biz_recv(r) for r in _biz_rows), 2)
    # 其他类型（非业务、非支出）若有贷方到账也纳入，但当前分类已穷举，此处扩展预留
    total_revenue  = biz_revenue

    # ── 指标 D：总纯利润（校验闭环）────────────────────────────────
    # 从 rows 汇总各项目已计算好的 net_profit（每项均已扣除 KP / SR / 税）
    # 校验：total_net ≈ total_revenue - total_cost_new - total_vat（可能因 KP/SR 有差异）
    #
    # 税务筹划（tax_planning）口径：这类项目只有进项发票/采购付款，没有对应销售
    # 收入，毛利润恒为负的纯支出成本，全局【总毛利润】【总纯利润】汇总必须严格
    # 排除这类项目，否则会把它们的负值计入，将正常业务的经营利润拉偏为负数。
    # 增值税不受此限制——total_vat 仍对全部 rows（含 tax_planning）求和，因为
    # 税务筹划项目取得的进项发票代表真实的进项留抵税额，需要全额纳入当期应纳
    # 增值税总额的正负相抵计算，才能反映抵减后企业实际应缴纳的增值税。
    _profit_rows = [r for r in rows if r.get('category') != 'tax_planning']
    total_vat    = round(sum(r['vat']        for r in rows), 2)
    total_kp_out = round(sum(r['kp1_pretax'] + r['kp2_pretax'] + r['kp3_pretax'] + r['sr_base'] for r in _profit_rows), 2)
    total_net    = round(sum(r['net_profit'] for r in _profit_rows), 2)

    # 保留旧别名，供尚未迁移的模板变量引用（不改动表格行）
    total_cost        = biz_purchase      # 业务口径采购合同额（原 biz_cost）
    total_sales       = biz_revenue       # 业务口径实际收入
    total_gross       = round(sum(r['gross'] for r in _profit_rows), 2)   # 各项目 gross 累计（表格小计用，排除税务筹划）
    total_expenditure = op_expenditure    # 更名后的期间运营支出

    now_str = datetime.now().strftime('%Y年%m月%d日 %H:%M')
    period_title = f"{year}年{month}月" if year and month else (year or "全部期间")

    def _kp_cell(name, ratio, pretax, vat, itx, net):
        """生成关键人单格 HTML：姓名 (比例%)\n税前\n税金\n税后"""
        if not name:
            return ''
        return (
            f'<div style="font-size:12px;line-height:1.4;">'
            f'<strong>{name}</strong> ({pct(ratio)})<br>'
            f'税前：{fmt(pretax)}<br>'
            f'税金：{fmt(vat + itx)}<br>'
            f'税后：{fmt(net)}'
            f'</div>'
        )

    def _sr_cell(name, ratio, base, vat, bonus):
        """生成销售代表单格 HTML"""
        if not name:
            return ''
        return (
            f'<div style="font-size:12px;line-height:1.4;">'
            f'<strong>{name}</strong><br>'
            f'比例：{pct(ratio)}<br>'
            f'未税：{fmt(base)}<br>'
            f'税金：{fmt(vat)}<br>'
            f'税后：{fmt(bonus)}'
            f'</div>'
        )

    # 分组 HTML
    group_html_parts = []
    for cat_key in CATEGORY_ORDER:
        if cat_key not in groups:
            continue
        cat_rows = groups[cat_key]
        cat_label = cat_labels.get(cat_key, cat_key)
        cat_cost       = sum(r['cost']       for r in cat_rows)
        cat_sales      = sum(r['sales']      for r in cat_rows)
        cat_gross      = sum(r['gross']      for r in cat_rows)
        cat_vat        = sum(r['vat']        for r in cat_rows)
        cat_kp_pretax  = sum(r['kp1_pretax'] + r['kp2_pretax'] + r['kp3_pretax'] for r in cat_rows)
        cat_kp_tax     = sum(r['kp1_vat'] + r['kp1_itx'] + r['kp2_vat'] + r['kp2_itx'] + r['kp3_vat'] + r['kp3_itx'] for r in cat_rows)
        cat_kp_net     = sum(r['kp1_net'] + r['kp2_net'] + r['kp3_net'] for r in cat_rows)
        cat_sr_base    = sum(r['sr_base']    for r in cat_rows)
        cat_sr_vat     = sum(r['sr_vat']     for r in cat_rows)
        cat_sr_bonus   = sum(r['sr_bonus']   for r in cat_rows)
        cat_net        = sum(r['net_profit'] for r in cat_rows)

        if cat_key == 'salary':
            # ── 工资发放专属表格 ─────────────────────────────────────────
            cat_social    = sum(r['salary_social']    for r in cat_rows)
            cat_provident = sum(r['salary_provident'] for r in cat_rows)
            cat_wages     = sum(r['salary_wages']     for r in cat_rows)
            cat_total_pay = round(cat_social + cat_provident + cat_wages, 2)

            row_html = ''
            for idx, r in enumerate(cat_rows, 1):
                net_cls = 'td-loss' if r['net_profit'] < 0 else ''
                # 工资明细：微型标签列表
                detail_html = ''
                if r['salary_detail_str']:
                    tags = ''.join(
                        f'<span class="salary-tag">{item.strip()}</span>'
                        for item in r['salary_detail_str'].split('|') if item.strip()
                    )
                    detail_html = f'<div class="salary-tags-container">{tags}</div>'
                else:
                    detail_html = '<span style="color:#94a3b8;">—</span>'

                row_html += f"""
                <tr class="{'row-alt' if idx % 2 == 0 else ''}">
                    <td class="td-center td-gray">{idx}</td>
                    <td class="td-name">{r['name']}</td>
                    <td class="td-center">{r['period']}</td>
                    <td class="td-right">{fmt(r['cost'])}</td>
                    <td class="td-right td-salary-social">{fmt(r['salary_social'])}</td>
                    <td class="td-right td-salary-prov">{fmt(r['salary_provident'])}</td>
                    <td class="td-kp">{detail_html}</td>
                    <td class="td-right td-salary-wages">{fmt(r['salary_wages'])}</td>
                    <td class="td-right td-profit {net_cls}">{fmt(r['net_profit'])}</td>
                </tr>"""

            group_html_parts.append(f"""
        <div class="group-block">
            <div class="group-title">{cat_label}（共 {len(cat_rows)} 项）</div>
            <table class="report-table">
                <thead>
                    <tr>
                        <th class="th-no">序号</th>
                        <th class="th-name">项目名称</th>
                        <th class="th-period">对账期间</th>
                        <th class="th-amount">总支出</th>
                        <th class="th-amount">社保汇总</th>
                        <th class="th-amount">公积金汇总</th>
                        <th class="th-kp">工资明细（人名/金额）</th>
                        <th class="th-amount">工资汇总</th>
                        <th class="th-amount">纯利润</th>
                    </tr>
                </thead>
                <tbody>{row_html}</tbody>
                <tfoot>
                    <tr class="subtotal-row">
                        <td colspan="3" class="td-right td-subtotal-label">小计（{len(cat_rows)} 项）</td>
                        <td class="td-right td-subtotal">{fmt(cat_total_pay)}</td>
                        <td class="td-right td-subtotal">{fmt(cat_social)}</td>
                        <td class="td-right td-subtotal">{fmt(cat_provident)}</td>
                        <td></td>
                        <td class="td-right td-subtotal">{fmt(cat_wages)}</td>
                        <td class="td-right td-subtotal td-loss">{fmt(cat_net)}</td>
                    </tr>
                </tfoot>
            </table>
        </div>""")

        else:
            # ── 普通商业项目表格（原有逻辑完全保留）────────────────────
            row_html = ''
            for idx, r in enumerate(cat_rows, 1):
                kp_parts = []
                for kn, kr, kpre, kv, ki, knet in [
                    (r['kp1_name'], r['kp1_ratio'], r['kp1_pretax'], r['kp1_vat'], r['kp1_itx'], r['kp1_net']),
                    (r['kp2_name'], r['kp2_ratio'], r['kp2_pretax'], r['kp2_vat'], r['kp2_itx'], r['kp2_net']),
                    (r['kp3_name'], r['kp3_ratio'], r['kp3_pretax'], r['kp3_vat'], r['kp3_itx'], r['kp3_net']),
                ]:
                    cell = _kp_cell(kn, kr, kpre, kv, ki, knet)
                    if cell:
                        kp_parts.append(cell)
                kp_cell = ''.join(kp_parts) if kp_parts else '<span style="color:#94a3b8;">—</span>'
                sr_cell = _sr_cell(r['sr_name'], r['sr_ratio'], r['sr_base'], r['sr_vat'], r['sr_bonus']) or '<span style="color:#94a3b8;">—</span>'
                net_cls = 'td-loss' if r['net_profit'] < 0 else ''

                # 税务筹划（tax_planning）类项目只有进项发票/采购付款，没有对应销售
                # 收入，毛利润恒为负的纯支出成本——单行展示上【毛利润】【纯利润】
                # 两列不展示这个负成本数额，直接显示空横杠，与全局汇总口径排除该类
                # 项目保持一致。增值税金列不受影响，仍按实际税额展示。
                is_tax_planning_row = (r['category'] == 'tax_planning')
                gross_display = '-' if is_tax_planning_row else fmt(r['gross'])
                net_display   = '-' if is_tax_planning_row else fmt(r['net_profit'])
                if is_tax_planning_row:
                    net_cls = ''

                row_html += f"""
                <tr class="{'row-alt' if idx % 2 == 0 else ''}">
                    <td class="td-center td-gray">{idx}</td>
                    <td class="td-name">{r['name']}</td>
                    <td class="td-center">{r['period']}</td>
                    <td class="td-right">{fmt(r['cost'])}</td>
                    <td class="td-right">{fmt(r['sales'])}</td>
                    <td class="td-right td-highlight">{gross_display}</td>
                    <td class="td-right td-warn">{fmt(r['vat'])}</td>
                    <td class="td-kp">{kp_cell}</td>
                    <td class="td-kp">{sr_cell}</td>
                    <td class="td-right td-profit {net_cls}">{net_display}</td>
                </tr>"""

            # 小计行：KP 税前/税金/税后 + SR 未税/税金/税后 分别汇总
            subtotal_kp = (
                f'<div style="font-size:11px;line-height:1.5;">'
                f'税前合计：{fmt(cat_kp_pretax)}<br>'
                f'税金合计：{fmt(cat_kp_tax)}<br>'
                f'税后合计：{fmt(cat_kp_net)}'
                f'</div>'
            )
            subtotal_sr = (
                f'<div style="font-size:11px;line-height:1.5;">'
                f'未税合计：{fmt(cat_sr_base)}<br>'
                f'税金合计：{fmt(cat_sr_vat)}<br>'
                f'税后合计：{fmt(cat_sr_bonus)}'
                f'</div>'
            )

            group_html_parts.append(f"""
        <div class="group-block">
            <div class="group-title">{cat_label}（共 {len(cat_rows)} 项）</div>
            <table class="report-table">
                <thead>
                    <tr>
                        <th class="th-no">序号</th>
                        <th class="th-name">项目名称</th>
                        <th class="th-period">对账期间</th>
                        <th class="th-amount">采购总额</th>
                        <th class="th-amount">销项总额</th>
                        <th class="th-amount">毛利润</th>
                        <th class="th-amount">增值税金</th>
                        <th class="th-kp">关键人（姓名/比例/税前/税金/税后）</th>
                        <th class="th-kp">销售代表（姓名/比例/未税/税金/税后）</th>
                        <th class="th-amount">纯利润</th>
                    </tr>
                </thead>
                <tbody>{row_html}</tbody>
                <tfoot>
                    <tr class="subtotal-row">
                        <td colspan="3" class="td-right td-subtotal-label">小计（{len(cat_rows)} 项）</td>
                        <td class="td-right td-subtotal">{fmt(cat_cost)}</td>
                        <td class="td-right td-subtotal">{fmt(cat_sales)}</td>
                        <td class="td-right td-subtotal">{'-' if cat_key == 'tax_planning' else fmt(cat_gross)}</td>
                        <td class="td-right td-subtotal">{fmt(cat_vat)}</td>
                        <td class="td-subtotal">{subtotal_kp}</td>
                        <td class="td-subtotal">{subtotal_sr}</td>
                        <td class="td-right td-subtotal {'' if cat_key == 'tax_planning' else ('td-loss' if cat_net < 0 else '')}">{'-' if cat_key == 'tax_planning' else fmt(cat_net)}</td>
                    </tr>
                </tfoot>
            </table>
        </div>""")

    groups_html = '\n'.join(group_html_parts)

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>财务核算报表 — {period_title}</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ font-family: "Microsoft YaHei", "PingFang SC", sans-serif; font-size: 12px; color: #1e293b; background: #fff; }}
  .page {{ max-width: 1200px; margin: 0 auto; padding: 24px 32px 48px; }}

  .report-header {{ text-align: center; margin-bottom: 28px; border-bottom: 2px solid #1e293b; padding-bottom: 16px; }}
  .report-header h1 {{ font-size: 20px; font-weight: 700; letter-spacing: .06em; margin-bottom: 6px; }}
  .report-header .meta {{ font-size: 11px; color: #475569; display: flex; justify-content: center; gap: 24px; }}

  .group-block {{ margin-bottom: 32px; page-break-inside: avoid; }}
  .group-title {{ font-size: 13px; font-weight: 700; background: #1e293b; color: #f1f5f9;
                  padding: 6px 12px; border-radius: 4px 4px 0 0; }}

  .report-table {{ width: 100%; border-collapse: collapse; font-size: 11px; }}
  .report-table th {{ background: #334155; color: #f1f5f9; padding: 6px 8px; text-align: center;
                      font-weight: 600; border: 1px solid #475569; white-space: nowrap; }}
  .report-table td {{ padding: 5px 8px; border: 1px solid #e2e8f0; vertical-align: top; }}
  .row-alt td {{ background: #f8fafc; }}

  .th-no     {{ width: 36px; }}
  .th-name   {{ min-width: 140px; }}
  .th-period {{ width: 70px; }}
  .th-amount {{ width: 90px; }}
  .th-kp     {{ min-width: 160px; }}

  .td-center  {{ text-align: center; }}
  .td-right   {{ text-align: right; font-variant-numeric: tabular-nums; }}
  .td-gray    {{ color: #94a3b8; }}
  .td-name    {{ font-weight: 600; }}
  .td-highlight {{ font-weight: 700; color: #0f766e; }}
  .td-warn    {{ color: #b45309; }}
  .td-profit  {{ font-weight: 700; color: #15803d; }}
  .td-loss    {{ color: #b91c1c !important; }}
  .td-kp      {{ font-size: 10.5px; line-height: 1.6; color: #334155; }}

  .td-salary-social {{ color: #0369a1; font-weight: 600; }}
  .td-salary-prov   {{ color: #0f766e; font-weight: 600; }}
  .td-salary-wages  {{ color: #7c3aed; font-weight: 600; }}
  .salary-tags-container {{
    display: flex;
    flex-wrap: wrap;
    gap: 4px;
    align-items: center;
    padding: 2px 0;
  }}
  .salary-tag {{
    display: inline-block;
    white-space: nowrap;
    background-color: #e3f2fd;
    color: #0369a1;
    padding: 2px 8px;
    border-radius: 4px;
    font-family: 'Menlo', 'Consolas', 'Courier New', monospace;
    font-size: 11px;
    line-height: 1.6;
    border: 1px solid #bae6fd;
    vertical-align: middle;
  }}

  .subtotal-row td {{ background: #f0fdf4; font-weight: 700; border-top: 2px solid #86efac; }}
  .td-subtotal-label {{ text-align: right; color: #475569; }}
  .td-subtotal {{ color: #15803d; }}

  .total-section {{ margin-top: 32px; padding: 16px 20px; background: #f8fafc; border: 1px solid #e2e8f0;
                    border-radius: 8px; page-break-inside: avoid; }}
  .total-section h3 {{ font-size: 13px; font-weight: 700; margin-bottom: 12px; color: #1e293b; }}
  .total-grid {{ display: grid; grid-template-columns: repeat(5, 1fr); gap: 12px; }}
  .total-item {{ text-align: center; padding: 10px; background: #fff; border: 1px solid #e2e8f0; border-radius: 6px; }}
  .total-item .label {{ font-size: 10px; color: #64748b; margin-bottom: 4px; }}
  .total-item .value {{ font-size: 16px; font-weight: 700; color: #1e293b; }}
  .total-item.cost         .value {{ color: #1e40af; }}
  .total-item.sales        .value {{ color: #0369a1; }}
  .total-item.gross        .value {{ color: #0f766e; }}
  .total-item.vat          .value {{ color: #b45309; }}
  .total-item.bonus        .value {{ color: #7c3aed; }}
  .total-item.net          .value {{ color: #15803d; }}
  .total-item.expenditure  .value {{ color: #dc2626; }}
  .total-item.revenue      .value {{ color: #16a34a; }}
  .total-item.yahuo        .value {{ color: #9333ea; }}
  .total-item .sublabel {{
    font-size: 10px;
    color: #94a3b8;
    margin-top: 4px;
    line-height: 1.3;
  }}
  .total-row-label {{
    font-size: 11px;
    font-weight: 600;
    color: #64748b;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    margin-bottom: 6px;
    padding-left: 2px;
    border-left: 3px solid #cbd5e1;
    padding-left: 8px;
  }}

  .signature-section {{ margin-top: 40px; display: flex; justify-content: flex-end; gap: 80px; font-size: 12px; }}
  .sig-item {{ text-align: center; }}
  .sig-item .sig-label {{ color: #475569; margin-bottom: 40px; }}
  .sig-item .sig-line {{ border-top: 1px solid #1e293b; padding-top: 4px; width: 120px; color: #94a3b8; font-size: 10px; }}

  .print-note {{ text-align: center; margin-top: 24px; font-size: 10px; color: #94a3b8; }}

  @media print {{
    .page {{ padding: 12px 16px 32px; max-width: 100%; }}
    .no-print {{ display: none !important; }}
    .group-block {{ page-break-inside: avoid; }}
    body {{ font-size: 11px; }}
  }}
</style>
</head>
<body>
<div class="page">

  <div class="report-header">
    <h1>财务核算留档报表</h1>
    <div class="meta">
      <span>对账期间：{period_title}</span>
      <span>项目总数：{len(rows)} 项</span>
      <span>生成时间：{now_str}</span>
    </div>
  </div>

  {groups_html}

  <div class="total-section">
    <h3>本期汇总合计</h3>

    <!-- 第一行：总收入 vs 总成本（并排对比，逻辑闭环）-->
    <div class="total-row-label">业务总览</div>
    <div class="total-grid">
      <div class="total-item">
        <div class="label">项目总数</div>
        <div class="value">{len(rows)}</div>
        <div class="sublabel">当前筛选范围 {len(rows)} 项</div>
      </div>
      <div class="total-item revenue">
        <div class="label">总收入</div>
        <div class="value">{fmt(total_revenue)}</div>
        <div class="sublabel">含销售合同及其他到账收入</div>
      </div>
      <div class="total-item cost">
        <div class="label">总成本</div>
        <div class="value">{fmt(total_cost_new)}</div>
        <div class="sublabel">总采购合同及运营支出</div>
      </div>
      <div class="total-item vat">
        <div class="label">总纳税额（增值税）</div>
        <div class="value">{fmt(total_vat)}</div>
        <div class="sublabel">业务口径增值税合计</div>
      </div>
      <div class="total-item net">
        <div class="label">总纯利润</div>
        <div class="value">{fmt(total_net)}</div>
        <div class="sublabel">全口径（已扣 KP/SR/税）</div>
      </div>
    </div>

    <!-- 第二行：成本拆解 + 压货过单专项 -->
    <div class="total-row-label" style="margin-top:12px;">成本构成明细</div>
    <div class="total-grid">
      <div class="total-item cost">
        <div class="label">业务采购合同额</div>
        <div class="value">{fmt(biz_purchase)}</div>
        <div class="sublabel">业务/压货/过单口径，排除支出类</div>
      </div>
      <div class="total-item expenditure">
        <div class="label">期间运营支出</div>
        <div class="value">{fmt(op_expenditure)}</div>
        <div class="sublabel">工资/财务手续费/行政办公实际支出</div>
      </div>
      <div class="total-item bonus">
        <div class="label">总奖金支出（未税）</div>
        <div class="value">{fmt(total_kp_out)}</div>
        <div class="sublabel">关键人 + 销售代表税前合计</div>
      </div>
      <div class="total-item yahuo">
        <div class="label">压货过单项目数</div>
        <div class="value">{yahuo_count} 项</div>
        <div class="sublabel">采购 {fmt(yahuo_cost)} / 销售 {fmt(yahuo_sales)}</div>
      </div>
    </div>
  </div>

  <div class="signature-section">
    <div class="sig-item">
      <div class="sig-label">财务制单人</div>
      <div class="sig-line">{maker or '　'}</div>
    </div>
    <div class="sig-item">
      <div class="sig-label">审核人</div>
      <div class="sig-line">{reviewer or '　'}</div>
    </div>
    <div class="sig-item">
      <div class="sig-label">日期</div>
      <div class="sig-line">{now_str[:10]}</div>
    </div>
  </div>

  <p class="print-note no-print">使用浏览器 Ctrl+P 打印或另存为 PDF</p>

  <div class="no-print" style="text-align:center; margin-top:24px;">
    <button onclick="window.print()"
      style="padding:8px 24px; background:#1e293b; color:#fff; border:none; border-radius:6px; font-size:13px; cursor:pointer;">
      打印 / 导出 PDF
    </button>
    <button onclick="window.close()"
      style="padding:8px 24px; background:transparent; color:#64748b; border:1px solid #e2e8f0; border-radius:6px; font-size:13px; cursor:pointer; margin-left:12px;">
      关闭
    </button>
  </div>

</div>
</body>
</html>"""

    from flask import make_response
    resp = make_response(html.encode('utf-8'))
    resp.headers['Content-Type'] = 'text/html; charset=utf-8'
    return resp


@api_bp.route('/api/view2/summary')
@api_error_handler
def view2_summary():
    """
    汇总每个项目的财务数据，供对账记录汇总页面使用。
    通过 project_master 关联 project_context，再聚合各卡槽卡片金额。
    """
    import json as _json

    with db_connection() as conn:
        cursor = conn.cursor()
        _ensure_project_master_table(cursor)
        _ensure_project_context_table(cursor)

        # 可选参数 project_id：仅返回该项目这一行（行结构、公式、权限隔离与全量
        # 查询完全一致），供前端保存单个项目后做局部刷新，避免整表重新聚合。
        # 不传时行为与此前完全一致，返回全部项目。
        only_pid = request.args.get('project_id', type=int)

        # 拉取所有项目；数据隔离：sales 仅能看到自己创建的项目，admin/finance 看全局数据
        if get_current_role() == 'sales':
            if only_pid is not None:
                cursor.execute('SELECT * FROM project_master WHERE owner_id = ? AND id = ? ORDER BY created_at DESC', (get_current_user_id(), only_pid))
            else:
                cursor.execute('SELECT * FROM project_master WHERE owner_id = ? ORDER BY created_at DESC', (get_current_user_id(),))
        else:
            if only_pid is not None:
                cursor.execute('SELECT * FROM project_master WHERE id = ? ORDER BY created_at DESC', (only_pid,))
            else:
                cursor.execute('SELECT * FROM project_master ORDER BY created_at DESC')
        col_names = [d[0] for d in cursor.description]
        projects  = [dict(zip(col_names, r)) for r in cursor.fetchall()]

        # 拉取 project_context（以 project_id 为 key）；单项目模式只取该项目的上下文
        if only_pid is not None:
            cursor.execute('SELECT * FROM project_context WHERE project_id = ?', (only_pid,))
        else:
            cursor.execute('SELECT * FROM project_context')
        ctx_cols = [d[0] for d in cursor.description]
        ctx_map  = {}
        for r in cursor.fetchall():
            row = dict(zip(ctx_cols, r))
            ctx_map[row['project_id']] = row

        # 历史导入项目：金额直接取导入时保存的快照，不走下方公式重算（见 core/legacy_cost_sheet.py）。
        # 非历史项目不在快照表中，行为与此前完全一致。
        try:
            from core.legacy_cost_sheet import load_legacy_snapshots
            _legacy_map = load_legacy_snapshots(cursor, only_pid)
        except Exception:
            _legacy_map = {}

        # 预加载所需的原始卡片表，用于金额聚合
        def sum_slot(slot_value, table, amount_col, _debug_project_name=''):
            """汇总版卡槽金额聚合，委托给唯一权威实现 _sum_slot_core。"""
            return _sum_slot_core(cursor, slot_value, table, amount_col, _debug_project_name)

        def collect_names_slot(slot_value, table, *name_fields):
            """
            收集卡槽中所有卡片的公司名称，去重后用 / 连接。
            name_fields 按优先级传入精确列名，逐个尝试直接 SELECT。
            """
            if not slot_value:
                return ''
            names = []
            for entry in slot_value.split(','):
                parts = entry.strip().split(':')
                if len(parts) < 2:
                    continue
                card_id = parts[1].strip()
                if not card_id:
                    continue
                for field in name_fields:
                    try:
                        cursor.execute(
                            f'SELECT "{field}" FROM "{table}" WHERE rowid=?',
                            (card_id,)
                        )
                        row_data = cursor.fetchone()
                        if row_data and row_data[0]:
                            val = str(row_data[0]).strip()
                            if val and val not in ('nan', 'None', '-', '未知', ''):
                                if val not in names:
                                    names.append(val)
                                break  # 该张卡片取到名称，跳出字段尝试
                    except Exception:
                        continue
            return '\n'.join(names)

        rows = []
        _st_link_map = plk.get_link_map(cursor)
        for p in projects:
            pid = p['id']
            ctx = ctx_map.get(pid, {})
            _st_link = _st_link_map.get(pid)
            # 跨主体联动：采购侧不计提分成（兜底，防止历史脏数据）
            if _st_link and _st_link['role'] == plk.ROLE_PURCHASE:
                ctx = {**ctx, **plk.PURCHASE_SIDE_ZERO_FIELDS}

            # 卡槽金额聚合
            _slot_recv_raw  = p.get('slot_bank_receive')
            _pname          = str(p.get('project_name') or p.get('name') or '').strip()
            bank_pay_total    = sum_slot(p.get('slot_bank_pay'),    'bank_flow',  '借方发生额(支取)', _pname)
            in_invoice_total  = sum_slot(p.get('slot_in_invoice'),  'in_invoice', '价税合计',        _pname)
            out_invoice_total = sum_slot(p.get('slot_out_invoice'), 'out_invoice','价税合计',        _pname)
            bank_recv_total   = sum_slot(_slot_recv_raw,            'bank_flow',  '贷方发生额(收入)',_pname)

            # 如果借方/贷方字段取不到（字段名可能不同），做 fallback
            if bank_pay_total == 0:
                bank_pay_total  = sum_slot(p.get('slot_bank_pay'), 'bank_flow', '借方发生额',  _pname)
            if bank_recv_total == 0:
                bank_recv_total = sum_slot(_slot_recv_raw,         'bank_flow', '贷方发生额',  _pname)

            # 卡槽公司名称聚合
            in_invoice_company  = collect_names_slot(p.get('slot_in_invoice'),  'in_invoice',  '销方名称', '销售方名称', '_company_name')
            out_invoice_company = collect_names_slot(p.get('slot_out_invoice'), 'out_invoice', '购买方名称', '购方名称',  '_company_name')

            # ── 特殊项目识别（工资/行政/财务费用/税务筹划等纯支出或纯进项类型）──────
            # 这些类型没有对应销售收入，应用卡槽实际支出金额作为采购总额，毛利润强制为负。
            # 此前遗漏了 'tax_planning'（税务筹划）：这类项目同样只有采购付款/进项发票，
            # 没有销项发票/销售收款，理应享受与工资/行政/手续费同样的"纯支出"计算口径。
            EXPENSE_ONLY_CATEGORIES = {'salary', 'admin', 'finance_fee', 'tax_planning'}
            _category = p.get('category') or 'business'
            # 项目属性配置大弹窗中「税务筹划/无票采购核销」开关（is_tax_planning_no_profit）
            # 与分类字段（category='tax_planning'）是两套独立机制：分类是项目创建时选定
            # 的固定类型，开关是后续可随时调整的属性配置。任一为真都意味着该项目只有
            # 进项发票/采购付款、没有对应销售收入，因此复用同一条"纯支出"分支
            # （毛利润 = -采购合同金额），不重新发明计算方式。
            _is_expense_only = _category in EXPENSE_ONLY_CATEGORIES or bool(ctx.get('is_tax_planning_no_profit'))

            # ── 自定义槽位精准聚合（引入 slot_config 消除盲猜）──────────
            # 解析 slot_config，确定 slot_custom_1~4 各自的类型
            import json as _json_sum
            _slot_config_raw = p.get('slot_config')
            _slot_config = {}
            if _slot_config_raw:
                try:
                    _slot_config = _json_sum.loads(_slot_config_raw)
                except Exception:
                    pass

            # 类型 → (table, amount_col, fallback_col_or_None)
            _SUM_SLOT_TYPE_MAP = {
                'bank_pay':     ('bank_flow',   '借方发生额(支取)', '借方发生额'),
                'in_invoice':   ('in_invoice',  '价税合计',         None),
                'out_invoice':  ('out_invoice', '价税合计',         None),
                'bank_receive': ('bank_flow',   '贷方发生额(收入)', '贷方发生额'),
            }

            # Bug 根因：特殊项目（配置了 slot_config）的卡片实际挂在 slot_custom_1~4，
            # 固定列 slot_bank_pay / slot_in_invoice / slot_out_invoice / slot_bank_receive
            # 对这类项目永远是空的（见 get_project_detail 的 is_special 分支）。但此前
            # 这里只按"支出/收入"两个大类合并累加（_all_slot_pay_total 把 bank_pay 和
            # in_invoice 混在一起、_all_slot_recv_total 把 bank_receive 和 out_invoice
            # 混在一起），且数值桥接只回填 bank_pay_total、只在 _is_expense_only 时生效——
            # 于是"进项发票金额""进项发票公司名称""销项发票金额/公司名称""销售收款金额"
            # 这些字段无论项目类型如何都从未被桥接，永远读取空的固定列，最终在汇总表里
            # 全部显示为 0/'-'。改为按 4 种槽位类型分别累加金额，并单独收集
            # in_invoice/out_invoice 类型自定义槽位的公司名称，之后对全部特殊项目
            # （不再局限于 EXPENSE_ONLY_CATEGORIES）逐项做数值桥接。
            _custom_totals = {'bank_pay': 0.0, 'in_invoice': 0.0, 'out_invoice': 0.0, 'bank_receive': 0.0}
            _custom_in_invoice_names  = []
            _custom_out_invoice_names = []

            for _ci, _ckey in enumerate(['slot1', 'slot2', 'slot3', 'slot4'], 1):
                _cval = p.get(f'slot_custom_{_ci}')
                if not _cval:
                    continue
                _ctype = _slot_config.get(_ckey, '')
                if not _ctype or _ctype not in _SUM_SLOT_TYPE_MAP:
                    # 无配置时保留旧的穷举兜底（向后兼容），归入 bank_pay 累加器
                    _v = sum_slot(_cval, 'bank_flow', '借方发生额(支取)', _pname)
                    if _v == 0:
                        _v = sum_slot(_cval, 'bank_flow', '借方发生额', _pname)
                    if _v == 0:
                        _v = sum_slot(_cval, 'in_invoice', '价税合计', _pname)
                    _custom_totals['bank_pay'] = round(_custom_totals['bank_pay'] + _v, 2)
                    continue
                _tbl, _col, _fb_col = _SUM_SLOT_TYPE_MAP[_ctype]
                _v = sum_slot(_cval, _tbl, _col, _pname)
                if _v == 0 and _fb_col:
                    _v = sum_slot(_cval, _tbl, _fb_col, _pname)
                _custom_totals[_ctype] = round(_custom_totals[_ctype] + _v, 2)
                # 公司名称与税额同样按类型收集，供后面桥接"进项/销项发票公司名称"及"增值税汇总"列
                if _ctype == 'in_invoice':
                    _nm = collect_names_slot(_cval, 'in_invoice', '销方名称', '销售方名称', '_company_name')
                    if _nm:
                        _custom_in_invoice_names.append(_nm)
                elif _ctype == 'out_invoice':
                    _nm = collect_names_slot(_cval, 'out_invoice', '购买方名称', '购方名称', '_company_name')
                    if _nm:
                        _custom_out_invoice_names.append(_nm)

            # ── 数值桥接（Value Bridge）───────────────────────────────
            # 特殊项目的卡片可能挂在 slot_custom_* 而非固定的 slot_bank_pay 等列，
            # 此时对应 total 为 0，需将 custom 槽聚合结果回写，确保前端"采购付款
            # 金额""进项发票金额""销项发票金额""销售收款金额"及其公司名称列都能
            # 正确回显实际数据——四个槽位类型逐一桥接，不再局限于 _is_expense_only。
            # 互斥口径：只要项目任一 slot_custom_* 有卡片，就视为已切换到自定义卡槽，
            # 金额/公司名称/税额只按类型累加全部自定义卡槽，完全不读固定列——固定列
            # 里残留的是切换那一刻迁移前的旧数据，若"固定列非 0 才回退"会导致第 2~4
            # 个同类型卡槽被忽略、迁移后的增删也不反映。未切换的项目只读固定列。
            _uses_custom_slots = any(p.get(f'slot_custom_{_i}') for _i in range(1, 5))
            if _uses_custom_slots:
                bank_pay_total      = _custom_totals['bank_pay']
                in_invoice_total    = _custom_totals['in_invoice']
                out_invoice_total   = _custom_totals['out_invoice']
                bank_recv_total     = _custom_totals['bank_receive']
                in_invoice_company  = '\n'.join(_custom_in_invoice_names)
                out_invoice_company = '\n'.join(_custom_out_invoice_names)

            # ctx_float 替代 ctx.get(..., 0) or 0，正确拦截 nan（nan 是 truthy，or 0 对其无效）
            # 录入口径变更：采购/销售合同金额统一由「项目属性卡片」手工录入，
            # 严禁系统根据卡槽内的发票/银行流水金额自动计算或带入——用户填多少
            # 就是多少，未填写时保持 0，不再用 bank_pay_total/in_invoice_total 等
            # 槽位汇总值覆盖此处读取到的手工录入值。汇总表在此处只做只读展示。
            purchase_contract = ctx_float(ctx, 'purchase_contract')
            sales_contract    = ctx_float(ctx, 'sales_contract')

            # ── 自动计算公式（仅计算毛利润，合同金额本身不参与推导）──────
            if _is_expense_only:
                # 特殊类型（纯支出，无销售收入）：毛利润 = -采购合同金额
                gross_profit = sanitize_float(round(-purchase_contract, 2))
            else:
                # 普通业务项目：毛利润 = 销售合同金额 - 采购合同金额
                gross_profit = sanitize_float(round(sales_contract - purchase_contract, 2))

            # 发票增值税率（整数，如 13 代表 13%，空值默认 13）
            invoice_vat_rate = ctx_float(ctx, 'invoice_vat_rate', default=13.0)

            # ── 项目级「过单」配置（is_passthrough）──────────────────────
            # 与关键人各自的历史遗留"过单留点比例%"字段是两套独立机制：这里是项目
            # 属性配置大弹窗新增的项目级开关，一旦启用，先从毛利润里整体扣除一笔
            # 留点金额（固定金额优先，否则按比例 = 毛利润 × passthrough_rate%），
            # 得到本项目实际可在关键人/销售代表之间分配的利润池 effective_profit_pool。
            # 开关关闭（历史项目默认状态）时 project_passthrough_amount = 0，
            # effective_profit_pool 恒等于 gross_profit，不影响任何历史计算结果。
            _is_passthrough_on = bool(ctx.get('is_passthrough'))
            # 销售侧分成基数 = 自身毛利 + 搭档采购侧毛利（合并利润池）；毛利润列仍显示自身毛利。
            # 利润池/关键人/销售代表统一走 plk.calc_profit_split，与弹窗、财务报表、大盘同一口径。
            _st_pool_extra = plk.pool_extra_for(_st_link, _is_expense_only)
            _split = plk.calc_profit_split(gross_profit, sales_contract, ctx, _st_pool_extra)
            project_passthrough_amount = sanitize_float(_split['project_passthrough_amount'])
            effective_profit_pool = sanitize_float(_split['effective_pool'])

            # 增值税汇总 = 销项发票税额 - 进项发票税额（从卡槽所有卡片税额字段累加）。
            # 与项目属性弹窗接口、大盘共用 resolve_project_vat_total：卡槽有发票或实时税额非 0
            # 时取实时值；卡槽无发票时保留 project_context.vat_total 的历史导入非零值。
            vat_total = resolve_project_vat_total(cursor, pid, ctx.get('vat_total'))

            # ── 关键人1/2/3 参数与结果（计算全部来自 _split，保持与历史字段名一致）──
            key_person_ratio            = ctx_float(ctx, 'key_person_ratio')
            key_person_passthrough_rate = ctx_float(ctx, 'key_person_passthrough_rate')
            key_person_amount           = ctx_float(ctx, 'key_person_amount')
            key_person_vat_rate         = ctx_float(ctx, 'key_person_vat_rate')
            key_person_income_tax_rate  = ctx_float(ctx, 'key_person_income_tax_rate')
            if sales_contract is None:
                sales_contract = 0.0
            key_person_passthrough_amount = _split['kp1_passthrough_amount']
            key_person_pretax      = _split['kp1_pretax']
            key_person_vat         = _split['kp1_vat']
            key_person_income_tax  = _split['kp1_income_tax']
            key_person_net         = _split['kp1_net']

            kp2_ratio             = ctx_float(ctx, 'key_person2_ratio')
            kp2_passthrough_rate  = ctx_float(ctx, 'key_person2_passthrough_rate')
            kp2_amount            = ctx_float(ctx, 'key_person2_amount')
            kp2_vat_rate          = ctx_float(ctx, 'key_person2_vat_rate')
            kp2_income_tax_rate   = ctx_float(ctx, 'key_person2_income_tax_rate')
            kp2_passthrough_amount = _split['kp2_passthrough_amount']
            kp2_pretax = _split['kp2_pretax']
            kp2_vat    = _split['kp2_vat']
            kp2_itx    = _split['kp2_income_tax']
            kp2_net    = _split['kp2_net']

            kp3_ratio             = ctx_float(ctx, 'key_person3_ratio')
            kp3_passthrough_rate  = ctx_float(ctx, 'key_person3_passthrough_rate')
            kp3_amount            = ctx_float(ctx, 'key_person3_amount')
            kp3_vat_rate          = ctx_float(ctx, 'key_person3_vat_rate')
            kp3_income_tax_rate   = ctx_float(ctx, 'key_person3_income_tax_rate')
            kp3_passthrough_amount = _split['kp3_passthrough_amount']
            kp3_pretax = _split['kp3_pretax']
            kp3_vat    = _split['kp3_vat']
            kp3_itx    = _split['kp3_income_tax']
            kp3_net    = _split['kp3_net']

            rows.append({
                '项目名称':         p.get('project_name', ''),
                '采购付款金额':     bank_pay_total,
                '进项发票金额':     in_invoice_total,
                '进项发票公司名称': in_invoice_company,
                '销项发票金额':     out_invoice_total,
                '销项发票公司名称': out_invoice_company,
                '销售收款金额':     bank_recv_total,
                '采购合同金额':     purchase_contract,
                '销售合同金额':     sales_contract,
                '毛利润':           gross_profit,
                '增值税汇总':       vat_total,
                '发票税率%':        invoice_vat_rate,
                '关键人名称':         ctx.get('key_person_name',    '') or '',
                '关键人比例%':        key_person_ratio,
                '过单留点比例%':      key_person_passthrough_rate,
                '过单金额':           key_person_passthrough_amount,
                '关键人金额':         key_person_amount,
                '关键人未税金额':   key_person_pretax,
                '关键人增值税率':   key_person_vat_rate,
                '关键人所得税率':   key_person_income_tax_rate,
                '关键人增值税':     key_person_vat,
                '关键人所得税':     key_person_income_tax,
                '关键人去税合计':   key_person_net,
                # 关键人2
                '关键人2名称':       ctx.get('key_person2_name',    '') or '',
                '关键人2过单留点比例%': kp2_passthrough_rate,
                '关键人2过单金额':   kp2_passthrough_amount,
                '关键人2比例%':      kp2_ratio,
                '关键人2金额':       kp2_amount,
                '关键人2未税金额':   kp2_pretax,
                '关键人2增值税率':   kp2_vat_rate,
                '关键人2所得税率':   kp2_income_tax_rate,
                '关键人2增值税':     kp2_vat,
                '关键人2所得税':     kp2_itx,
                '关键人2去税合计':   kp2_net,
                # 关键人3
                '关键人3名称':       ctx.get('key_person3_name',    '') or '',
                '关键人3过单留点比例%': kp3_passthrough_rate,
                '关键人3过单金额':   kp3_passthrough_amount,
                '关键人3比例%':      kp3_ratio,
                '关键人3金额':       kp3_amount,
                '关键人3未税金额':   kp3_pretax,
                '关键人3增值税率':   kp3_vat_rate,
                '关键人3所得税率':   kp3_income_tax_rate,
                '关键人3增值税':     kp3_vat,
                '关键人3所得税':     kp3_itx,
                '关键人3去税合计':   kp3_net,
                # ── 销售代表公式 ──────────────────────────────────────
                # 未去税合计 = (利润池 - 过单金额 - 关键人去税合计 - 关键人2去税合计 - 关键人3去税合计) × 奖金比例% / 100
                # 增值税     = 未去税合计 × 销售代表增值税率% / 100
                # 奖金       = 未去税合计 - 增值税
                # 这里用 effective_profit_pool 而不是原始 gross_profit：项目级过单开关
                # 关闭时两者恒等，不影响历史结果；开启时销售代表的奖金基数也应先扣除
                # 项目级留点，与关键人分成基数使用同一个利润池保持口径一致。
                '销售代表名称':     ctx.get('sales_rep_name',          '') or '',
                '销售代表奖金比例': ctx_float(ctx, 'sales_rep_bonus_rate'),
                '销售代表增值税率': ctx.get('sales_rep_vat_rate',       0) or 0,
                '销售代表未去税金额': sanitize_float(_split['sr_pretax']),
                '销售代表增值税':     sanitize_float(_split['sr_vat']),
                '销售代表奖金':       sanitize_float(_split['sr_bonus']),
                # 项目属性配置大弹窗新增：项目级过单/税务筹划状态透传给前端，
                # 供弹窗打开时预填开关，以及未来可能的汇总表展示需求
                '是否过单':           1 if _is_passthrough_on else 0,
                '过单留点金额':       project_passthrough_amount,
                '是否税务筹划核销':   1 if bool(ctx.get('is_tax_planning_no_profit')) else 0,
                # 供前端内联编辑 / 年月筛选 / 分类筛选使用
                '_context_id':           ctx.get('id'),
                '_project_id':           pid,
                '_reconciliation_year':  ctx.get('reconciliation_year'),
                '_reconciliation_month': ctx.get('reconciliation_month'),
                # 分类：旧数据 category 为 None 时统一归为 business（业务项目）
                '_category':             p.get('category') or 'business',
                # 归属公司：旧数据 source 为 None 时统一归为默认主体，
                # 与 project_master 表 ALTER COLUMN 的默认值约定保持一致
                '_source':               p.get('source') or _dflt_src(),
                '_link_role':            _st_link['role'] if _st_link else '',
                '_link_counterpart':     _st_link['counterpart_name'] if _st_link else '',
                '_link_pool_extra':      _st_pool_extra,
            })
            if pid in _legacy_map:
                rows[-1].update(_legacy_map[pid])

    # 在序列化前对所有行的数值字段执行 NaN/Inf 清洗，防止 JSON 序列化异常
    rows = [sanitize_row(r) for r in rows]
    return jsonify({'success': True, 'data': rows})


@api_bp.route('/api/fix_source_field', methods=['POST'])
@api_error_handler
@require_roles('admin', 'finance')
def fix_source_field():
    """
    一次性修复历史数据的 _source 字段：
    - 对 in_invoice / out_invoice / bank_flow 表中 _source 为 NULL 或空的记录，补为默认主体
    - 支持传入 { "table": "in_invoice", "ids": [1,2,3], "source": "<主体代号>" } 强制指定某些记录的来源
    """
    from core.db_connection import db_cursor
    data = request.json or {}
    tables = ['bank_flow', 'in_invoice', 'out_invoice']
    report = {}

    with db_cursor() as cursor:
        for table in tables:
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,))
            if not cursor.fetchone():
                report[table] = {'skipped': True}
                continue

            cursor.execute(f"PRAGMA table_info({table})")
            cols = [row[1] for row in cursor.fetchall()]
            if '_source' not in cols:
                report[table] = {'skipped': True, 'reason': '_source 列不存在'}
                continue

            cursor.execute(
                f"UPDATE \"{table}\" SET _source=? WHERE _source IS NULL OR _source=''",
                (_dflt_src(),),
            )
            report[table] = {'filled_default': cursor.rowcount}

        # 若传入了指定行的强制来源修改：表名白名单 + 主体代号必须已存在
        force_table = data.get('table')
        force_ids   = data.get('ids', [])
        force_src   = str(data.get('source') or '').strip()
        if force_table and force_ids:
            if force_table not in tables:
                raise ValidationError('不支持的表')
            if force_src not in get_all_entity_codes():
                raise ValidationError('来源主体不存在')
            force_ids = [int(i) for i in force_ids]
            placeholders = ','.join(['?' for _ in force_ids])
            cursor.execute(
                f"UPDATE \"{force_table}\" SET _source=? WHERE rowid IN ({placeholders})",
                [force_src] + force_ids
            )
            report[force_table] = report.get(force_table, {})
            report[force_table]['force_updated'] = cursor.rowcount

    return jsonify({'success': True, 'report': report})


