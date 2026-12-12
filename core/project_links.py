"""跨主体项目协作关联（project_links）。

场景：集团内两个不同主体（如 主体A / 主体B）对同一笔业务做内部转手——
销售侧项目 S 对外销售合同额 X、向内部采购合同额 I；采购侧项目 P 对内部销售合同额 I、
对外采购合同额 C。各自单边毛利为 X-I 与 I-C，相加得到合并毛利 X-C（内部往来 I 自然抵消）。

本模块只放"与具体接口无关"的共用逻辑：建表、关系读取、合并口径计算、关联增删校验，
供弹窗、汇总表、财务报表、大盘统一调用，避免多处各自计算而口径漂移。
"""

from config import get_config
from core.app_config import get_default_entity_code

# 纯支出分类不参与内部转手业务，禁止建立关联
EXPENSE_ONLY_CATEGORIES = {'salary', 'admin', 'finance_fee', 'tax_planning'}

INTERNAL_STATUSES = ('unbilled', 'invoiced', 'settled')
INTERNAL_STATUS_LABELS = {
    'unbilled': '内部挂账待结算',
    'invoiced': '已内部开票',
    'settled':  '已内部转账结算',
}

# Δ_I 判定为"有差异"的容差（元）
DELTA_TOLERANCE = 0.005

ROLE_SALES = 'sales'
ROLE_PURCHASE = 'purchase'

# 主体别名：中文简称 / 繁体 / 全称统一归一到英文代号，历史数据里混用写法也视为同一主体。
# 后续新增主体在 business_entities 中登记后会自动并入别名表（代号、简称、全称均可识别）。
#
# 别名来自 business_entities 与 config.yaml 的 entities.aliases（历史数据里混用的简称、繁体、旧称在此登记）。


def _builtin_entity_aliases():
    aliases = {}
    configured = get_config('entities', 'aliases', default={})
    if isinstance(configured, dict):
        for code, names in configured.items():
            if isinstance(names, str):
                names = [names]
            if isinstance(names, (list, tuple)):
                aliases[str(code)] = tuple(aliases.get(str(code), ())) + tuple(str(n) for n in names)
    return aliases


def _builtin_entity_label(code):
    return code

# 取项目最新一条 project_context，避免一个项目有多条上下文时重复出现
PROJECT_CONTEXT_JOIN = ('LEFT JOIN project_context pc ON pc.id = '
                        '(SELECT MAX(id) FROM project_context WHERE project_id = pm.id)')


def _entity_alias_table():
    table = {}
    for code, names in _builtin_entity_aliases().items():
        table[code] = code
        for n in names:
            table[n.lower()] = code
    try:
        from core.app_config import list_entities
        for e in list_entities():
            code = e['code']
            table[code.lower()] = code
            for n in (e.get('short_name'), e.get('full_name')):
                if n:
                    table[n.strip().lower()] = code
    except Exception:
        pass
    return table


def resolve_entity_code(value):
    """主体归一化：空值归默认主体；中文简称/繁体/全称/英文代号统一为英文代号；未知值原样保留。"""
    raw = (value or '').strip()
    if not raw:
        return get_default_entity_code()
    return _entity_alias_table().get(raw.lower(), raw)


def entity_label(code):
    """主体显示名：优先系统主体配置的简称，其次内置名称，最后回退代号。"""
    code = resolve_entity_code(code)
    try:
        from core.app_config import get_entity
        ent = get_entity(code)
        if ent and ent.get('short_name'):
            return ent['short_name']
    except Exception:
        pass
    return _builtin_entity_label(code)


def project_entity_sql(cursor):
    """项目所属主体的 SQL 表达式（需配合 pm=project_master 与 PROJECT_CONTEXT_JOIN 的 pc 使用）。
    优先级：project_context.entity > project_master.entity > project_master.source > 默认主体。
    只引用实际存在的列，兼容尚未添加 entity 列的库。"""
    def cols(table):
        try:
            return {r[1] for r in cursor.execute(f'PRAGMA table_info({table})').fetchall()}
        except Exception:
            return set()
    parts = []
    if 'entity' in cols('project_context'):
        parts.append("NULLIF(TRIM(pc.entity), '')")
    if 'entity' in cols('project_master'):
        parts.append("NULLIF(TRIM(pm.entity), '')")
    parts.append("NULLIF(TRIM(pm.source), '')")
    default_code = get_default_entity_code().replace("'", "''")
    return "COALESCE(" + ", ".join(parts) + f", '{default_code}')"


def _build_purchase_side_zero_fields():
    """采购侧项目必须清零的关键人分成 / 销售代表奖金 / 项目级过单留点字段。
    数值字段置 0，名称/备注字段置空串。"""
    fields = {}
    for prefix in ('key_person', 'key_person2', 'key_person3'):
        fields[f'{prefix}_name'] = ''
        for suffix in ('ratio', 'passthrough_rate', 'amount', 'vat_rate',
                       'income_tax_rate', 'vat', 'income_tax', 'net'):
            fields[f'{prefix}_{suffix}'] = 0
    fields['sales_rep_name'] = ''
    for col in ('sales_rep_bonus_rate', 'sales_rep_vat_rate', 'sales_rep_pretax',
                'sales_rep_vat_calc', 'sales_rep_bonus'):
        fields[col] = 0
    fields['is_passthrough'] = 0
    fields['passthrough_rate'] = 0
    fields['passthrough_amount'] = 0
    fields['passthrough_note'] = ''
    return fields


PURCHASE_SIDE_ZERO_FIELDS = _build_purchase_side_zero_fields()


class LinkError(Exception):
    """业务校验失败；接口层转换为 ValidationError。"""


def ensure_project_links_table(cursor):
    cursor.execute('''CREATE TABLE IF NOT EXISTS project_links (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sales_project_id INTEGER NOT NULL,
        purchase_project_id INTEGER NOT NULL,
        internal_amount REAL DEFAULT 0,
        internal_status TEXT DEFAULT 'unbilled',
        remark TEXT DEFAULT '',
        created_by TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
    # v1 严格 1 对 1：两个外键列各自唯一，任一项目最多只能出现在一条关联里
    cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS ux_project_links_sales '
                   'ON project_links(sales_project_id)')
    cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS ux_project_links_purchase '
                   'ON project_links(purchase_project_id)')


def _num(val):
    try:
        f = float(val or 0)
    except (TypeError, ValueError):
        return 0.0
    if f != f or f in (float('inf'), float('-inf')):
        return 0.0
    return f


def contract_pair(cursor, project_id):
    """读取项目最新 project_context 的 (销售合同额, 采购合同额)。"""
    cursor.execute(
        'SELECT sales_contract, purchase_contract FROM project_context '
        'WHERE project_id = ? ORDER BY id DESC LIMIT 1', (project_id,))
    row = cursor.fetchone()
    if not row:
        return 0.0, 0.0
    return _num(row[0]), _num(row[1])


def internal_settled_amount(internal_amount, internal_status):
    """内部资金已实际转账的金额（只有 settled 才认为银行流水里含内部往来）。"""
    return _num(internal_amount) if internal_status == 'settled' else 0.0


def _calc_summary(link):
    """基于已读入的两侧合同额，计算合并毛利与内部对账差异 Δ_I。"""
    s_sales, s_purchase = link['sales_contracts']
    p_sales, p_purchase = link['purchase_contracts']
    s_gross = round(s_sales - s_purchase, 2)
    p_gross = round(p_sales - p_purchase, 2)
    delta_i = round(s_purchase - p_sales, 2)
    internal_amount = _num(link.get('internal_amount'))
    return {
        'sales_side_gross': s_gross,
        'purchase_side_gross': p_gross,
        'merged_gross': round(s_gross + p_gross, 2),
        'delta_i': delta_i,
        'delta_alert': abs(delta_i) > DELTA_TOLERANCE,
        # 登记的内部结算金额与任一侧合同额不一致，也提示（不影响毛利）
        'internal_amount_mismatch': bool(
            internal_amount > 0 and (
                abs(s_purchase - internal_amount) > DELTA_TOLERANCE
                or abs(p_sales - internal_amount) > DELTA_TOLERANCE)
        ),
    }


def _fetch_links(cursor, where_sql='', params=()):
    ensure_project_links_table(cursor)
    cursor.execute(f'''
        SELECT l.id, l.sales_project_id, l.purchase_project_id,
               l.internal_amount, l.internal_status, l.remark,
               sp.project_name, sp.source, pp.project_name, pp.source,
               (SELECT sales_contract    FROM project_context WHERE project_id = l.sales_project_id    ORDER BY id DESC LIMIT 1),
               (SELECT purchase_contract FROM project_context WHERE project_id = l.sales_project_id    ORDER BY id DESC LIMIT 1),
               (SELECT sales_contract    FROM project_context WHERE project_id = l.purchase_project_id ORDER BY id DESC LIMIT 1),
               (SELECT purchase_contract FROM project_context WHERE project_id = l.purchase_project_id ORDER BY id DESC LIMIT 1)
        FROM project_links l
        JOIN project_master sp ON sp.id = l.sales_project_id
        JOIN project_master pp ON pp.id = l.purchase_project_id
        {where_sql}
    ''', params)
    links = []
    for r in cursor.fetchall():
        link = {
            'link_id': r[0],
            'sales_project_id': r[1], 'purchase_project_id': r[2],
            'internal_amount': _num(r[3]),
            'internal_status': r[4] or 'unbilled',
            'remark': r[5] or '',
            'sales_project_name': r[6], 'sales_source': resolve_entity_code(r[7]),
            'purchase_project_name': r[8], 'purchase_source': resolve_entity_code(r[9]),
            'sales_contracts': (_num(r[10]), _num(r[11])),
            'purchase_contracts': (_num(r[12]), _num(r[13])),
        }
        link['status_label'] = INTERNAL_STATUS_LABELS.get(link['internal_status'], '')
        link.update(_calc_summary(link))
        links.append(link)
    return links


def get_link_map(cursor):
    """{project_id: 联动信息}。同一条关联会为两端项目各生成一条视角信息。

    字段：role(sales/purchase)、link_id、counterpart_id/name/source、internal_amount、
    internal_status、pool_extra（销售侧分成池要额外并入的采购侧毛利，采购侧恒为 0）、
    merged_gross、delta_i、delta_alert。
    关联表尚不存在或查询失败时返回空字典，不影响原有口径。
    """
    try:
        links = _fetch_links(cursor)
    except Exception:
        return {}
    result = {}
    for lk in links:
        common = {
            'link_id': lk['link_id'],
            'internal_amount': lk['internal_amount'],
            'internal_status': lk['internal_status'],
            'status_label': lk['status_label'],
            'merged_gross': lk['merged_gross'],
            'delta_i': lk['delta_i'],
            'delta_alert': lk['delta_alert'],
            'internal_amount_mismatch': lk['internal_amount_mismatch'],
        }
        result[lk['sales_project_id']] = dict(
            common, role=ROLE_SALES,
            counterpart_id=lk['purchase_project_id'],
            counterpart_name=lk['purchase_project_name'],
            counterpart_source=lk['purchase_source'],
            pool_extra=lk['purchase_side_gross'],
            own_gross=lk['sales_side_gross'],
        )
        result[lk['purchase_project_id']] = dict(
            common, role=ROLE_PURCHASE,
            counterpart_id=lk['sales_project_id'],
            counterpart_name=lk['sales_project_name'],
            counterpart_source=lk['sales_source'],
            pool_extra=0.0,
            own_gross=lk['purchase_side_gross'],
        )
    return result


def get_project_link(cursor, project_id):
    """单个项目的联动视角信息，无关联返回 None。"""
    return get_link_map(cursor).get(project_id)


def pool_extra_for(link, is_expense=False, counterpart_in_scope=None):
    """销售侧分成利润池要额外并入的采购侧毛利。

    只有销售侧、且非纯支出项目才并入；采购侧恒为 0（不计提分成）。
    counterpart_in_scope 为 False 时不并入：大盘按期间聚合，对方项目不在当前
    筛选期间内就不能把它的毛利算进本期；传 None 表示不做范围限制（汇总表、
    财务报表、弹窗始终并入）。
    """
    if not link or link.get('role') != ROLE_SALES or is_expense:
        return 0.0
    if counterpart_in_scope is False:
        return 0.0
    return _num(link.get('pool_extra'))


def project_passthrough_amount(params, gross_profit):
    """项目级「过单留点」金额：固定金额优先，否则按 自身毛利 × 比例%。开关关闭为 0。"""
    if not params.get('is_passthrough'):
        return 0.0
    fixed = _num(params.get('passthrough_amount'))
    if fixed:
        return round(fixed, 2)
    return round(_num(gross_profit) * _num(params.get('passthrough_rate')) / 100, 2)


def _kp_pretax(calc_base, ratio, amount, contract, pool, net_base):
    """关键人未税分成。calc_base: fixed / contract / gross_profit / net_profit(默认)。"""
    if calc_base == 'fixed':
        return round(amount, 2)
    if calc_base == 'contract':
        base = contract
    elif calc_base == 'gross_profit':
        base = pool
    else:
        base = net_base
    return round(base * ratio / 100 + amount, 2)


def calc_profit_split(gross_profit, sales_contract, params, pool_extra=0.0):
    """全站统一的 利润池 → 关键人 1/2/3 分成 → 销售代表奖金 计算。

    利润池 = 自身毛利 + pool_extra(销售侧并入的采购侧毛利) - 项目级过单留点。
    关键人 1/2/3 与销售代表奖金的基数全部由这个利润池派生，弹窗、汇总表、财务报表、
    大盘、大盘明细都调用本函数，保证同一项目在各处数字一致。

    params 使用 project_context 的字段名：is_passthrough / passthrough_rate /
    passthrough_amount、key_person{,2,3}_{ratio,amount,vat_rate,income_tax_rate,
    calc_base}、key_person{,2,3}_passthrough_rate、sales_rep_bonus_rate /
    sales_rep_vat_rate。缺失字段按 0 处理（calc_base 缺失按 net_profit）。
    """
    gross = _num(gross_profit)
    contract = _num(sales_contract)

    def g(key):
        return _num(params.get(key))

    pt_amount = project_passthrough_amount(params, gross)
    pool = round(gross + _num(pool_extra) - pt_amount, 2)

    out = {'gross_profit': gross, 'pool_extra': round(_num(pool_extra), 2),
           'project_passthrough_amount': pt_amount, 'effective_pool': pool}

    # 关键人 1：过单金额为其专属历史字段（销售合同 × 比例%）
    kp1_pt = round(contract * g('key_person_passthrough_rate') / 100, 2)
    kp1 = _kp_pretax(params.get('key_person1_calc_base') or 'net_profit',
                     g('key_person_ratio'), g('key_person_amount'), contract, pool,
                     round(pool - kp1_pt, 2))
    # 关键人 2：net_profit 基数 = 利润池 - 关键人1
    kp2_pt = round(contract * g('key_person2_passthrough_rate') / 100, 2)
    kp2 = _kp_pretax(params.get('key_person2_calc_base') or 'net_profit',
                     g('key_person2_ratio'), g('key_person2_amount'), contract, pool,
                     round(pool - kp1, 2))
    # 关键人 3：net_profit 基数 = 利润池 - 关键人1 - 关键人2
    kp3_pt = round(contract * g('key_person3_passthrough_rate') / 100, 2)
    kp3 = _kp_pretax(params.get('key_person3_calc_base') or 'net_profit',
                     g('key_person3_ratio'), g('key_person3_amount'), contract, pool,
                     round(pool - kp1 - kp2, 2))

    out['kp1_passthrough_amount'] = kp1_pt
    out['kp2_passthrough_amount'] = kp2_pt
    out['kp3_passthrough_amount'] = kp3_pt
    for idx, (pretax, prefix) in enumerate(((kp1, 'key_person'), (kp2, 'key_person2'),
                                            (kp3, 'key_person3')), start=1):
        vat = round(pretax * g(prefix + '_vat_rate') / 100, 2)
        itx = round(pretax * g(prefix + '_income_tax_rate') / 100, 2)
        out['kp%d_pretax' % idx] = pretax
        out['kp%d_vat' % idx] = vat
        out['kp%d_income_tax' % idx] = itx
        out['kp%d_net' % idx] = round(pretax - vat - itx, 2)

    # 销售代表：(利润池 - 关键人1过单金额 - 关键人1/2/3未税分成) × 奖金比例%
    sr_raw = (pool - kp1_pt - kp1 - kp2 - kp3) * g('sales_rep_bonus_rate') / 100
    sr_vat_rate = g('sales_rep_vat_rate')
    out['sr_base_amount'] = round(pool - kp1_pt - kp1 - kp2 - kp3, 2)
    out['sr_pretax'] = round(sr_raw, 2)
    out['sr_vat'] = round(sr_raw * sr_vat_rate / 100, 2)
    out['sr_bonus'] = round(sr_raw * (1 - sr_vat_rate / 100), 2)
    return out


def get_link_detail(cursor, project_id):
    """弹窗用：返回完整关联明细（含两侧合同额与合并毛利、Δ_I）。无关联返回 None。"""
    ensure_project_links_table(cursor)
    links = _fetch_links(
        cursor, 'WHERE l.sales_project_id = ? OR l.purchase_project_id = ?',
        (project_id, project_id))
    if not links:
        return None
    lk = links[0]
    lk['my_role'] = ROLE_SALES if lk['sales_project_id'] == project_id else ROLE_PURCHASE
    lk['counterpart_id'] = (lk['purchase_project_id'] if lk['my_role'] == ROLE_SALES
                            else lk['sales_project_id'])
    lk['counterpart_name'] = (lk['purchase_project_name'] if lk['my_role'] == ROLE_SALES
                              else lk['sales_project_name'])
    lk['counterpart_source'] = (lk['purchase_source'] if lk['my_role'] == ROLE_SALES
                                else lk['sales_source'])
    # 元组不便 JSON 序列化，转列表
    lk['sales_contracts'] = list(lk['sales_contracts'])
    lk['purchase_contracts'] = list(lk['purchase_contracts'])
    return lk


def consolidation_eliminations(link_info):
    """集团合并抵消口径：某个项目在大盘里需要从各累加器中扣除的内部往来金额。

    - 销售侧：采购合同额里含 I（向内部采购）→ 扣 purchase_contract；
      内部已转账（settled）时采购实付里也含 I → 同步扣 purchase_paid。
    - 采购侧：销售合同额里含 I（对内部销售）→ 扣 sales_contract；
      内部已转账时销售实收里也含 I → 同步扣 sales_received。
    扣减额不超过对应合同额；无关联返回全 0。
    """
    zero = {'sales_contract': 0.0, 'purchase_contract': 0.0,
            'sales_received': 0.0, 'purchase_paid': 0.0}
    if not link_info:
        return zero
    amount = _num(link_info.get('internal_amount'))
    if amount <= 0:
        return zero
    settled = internal_settled_amount(amount, link_info.get('internal_status'))
    out = dict(zero)
    if link_info['role'] == ROLE_SALES:
        out['purchase_contract'] = amount
        out['purchase_paid'] = settled
    else:
        out['sales_contract'] = amount
        out['sales_received'] = settled
    return out


# ──────────────────────────── 关联增删校验 ────────────────────────────

def _load_project(cursor, project_id):
    try:
        ent_sql = project_entity_sql(cursor)
        cursor.execute(
            f'SELECT pm.id, pm.project_name, {ent_sql}, pm.category FROM project_master pm '
            f'{PROJECT_CONTEXT_JOIN} WHERE pm.id = ?', (project_id,))
    except Exception:
        cursor.execute('SELECT id, project_name, source, category FROM project_master WHERE id = ?',
                       (project_id,))
    row = cursor.fetchone()
    if not row:
        raise LinkError(f'项目不存在: {project_id}')
    return {'id': row[0], 'name': row[1], 'source': resolve_entity_code(row[2]),
            'category': row[3] or 'business'}


def _validate_status(status):
    status = (status or 'unbilled').strip()
    if status not in INTERNAL_STATUSES:
        raise LinkError(f'无效的内部状态: {status}')
    return status


def _validate_amount(amount):
    try:
        value = float(amount if amount not in (None, '') else 0)
    except (TypeError, ValueError):
        raise LinkError('内部结算金额必须为数值')
    if value != value or value < 0:
        raise LinkError('内部结算金额不能为负数')
    return round(value, 2)


def zero_purchase_side_fields(cursor, purchase_project_id):
    """把采购侧项目的关键人分成 / 销售代表奖金 / 项目级过单字段强制清零。"""
    cols = {r[1] for r in cursor.execute('PRAGMA table_info(project_context)').fetchall()}
    sets, values = [], []
    for col, val in PURCHASE_SIDE_ZERO_FIELDS.items():
        if col in cols:
            sets.append(f'{col} = ?')
            values.append(val)
    if not sets:
        return
    sets.append('updated_at = CURRENT_TIMESTAMP')
    values.append(purchase_project_id)
    cursor.execute(f'UPDATE project_context SET {", ".join(sets)} WHERE project_id = ?', values)


def create_link(cursor, sales_project_id, purchase_project_id, internal_amount=None,
                internal_status='unbilled', remark='', created_by=None):
    """建立 1 对 1 关联。返回新关联 id。"""
    ensure_project_links_table(cursor)
    if sales_project_id == purchase_project_id:
        raise LinkError('不能把项目与自身关联')
    sp = _load_project(cursor, sales_project_id)
    pp = _load_project(cursor, purchase_project_id)
    if sp['source'] == pp['source']:
        raise LinkError('跨主体关联的两个项目必须属于不同的所属主体')
    for p in (sp, pp):
        if p['category'] in EXPENSE_ONLY_CATEGORIES:
            raise LinkError(f'项目「{p["name"]}」属于纯支出分类，不能建立跨主体关联')
    status = _validate_status(internal_status)
    if internal_amount in (None, ''):
        # 未指定内部结算金额时，默认取销售侧"向内部采购"的合同额
        amount = round(contract_pair(cursor, sales_project_id)[1], 2)
    else:
        amount = _validate_amount(internal_amount)

    cursor.execute(
        'SELECT sales_project_id, purchase_project_id FROM project_links '
        'WHERE sales_project_id IN (?, ?) OR purchase_project_id IN (?, ?)',
        (sales_project_id, purchase_project_id, sales_project_id, purchase_project_id))
    if cursor.fetchone():
        raise LinkError('其中一个项目已存在跨主体关联（v1 仅支持 1 对 1），请先解除原关联')

    cursor.execute(
        'INSERT INTO project_links (sales_project_id, purchase_project_id, internal_amount, '
        'internal_status, remark, created_by) VALUES (?, ?, ?, ?, ?, ?)',
        (sales_project_id, purchase_project_id, amount, status, remark or '', created_by))
    link_id = cursor.lastrowid
    # 分成与奖金只挂销售侧：采购侧立即清零，杜绝两边重复计提
    zero_purchase_side_fields(cursor, purchase_project_id)
    return link_id


def update_link(cursor, link_id, internal_amount=None, internal_status=None, remark=None):
    ensure_project_links_table(cursor)
    cursor.execute('SELECT id FROM project_links WHERE id = ?', (link_id,))
    if not cursor.fetchone():
        raise LinkError('关联不存在')
    sets, values = [], []
    if internal_amount is not None:
        sets.append('internal_amount = ?')
        values.append(_validate_amount(internal_amount))
    if internal_status is not None:
        sets.append('internal_status = ?')
        values.append(_validate_status(internal_status))
    if remark is not None:
        sets.append('remark = ?')
        values.append(str(remark))
    if not sets:
        return
    sets.append('updated_at = CURRENT_TIMESTAMP')
    values.append(link_id)
    cursor.execute(f'UPDATE project_links SET {", ".join(sets)} WHERE id = ?', values)


def delete_link(cursor, link_id):
    ensure_project_links_table(cursor)
    cursor.execute('DELETE FROM project_links WHERE id = ?', (link_id,))
    if cursor.rowcount == 0:
        raise LinkError('关联不存在')


def assert_project_deletable(cursor, project_id):
    """删除项目前的拦截：存在有效关联必须先解除。"""
    ensure_project_links_table(cursor)
    cursor.execute(
        'SELECT l.id, sp.project_name, pp.project_name FROM project_links l '
        'LEFT JOIN project_master sp ON sp.id = l.sales_project_id '
        'LEFT JOIN project_master pp ON pp.id = l.purchase_project_id '
        'WHERE l.sales_project_id = ? OR l.purchase_project_id = ?',
        (project_id, project_id))
    row = cursor.fetchone()
    if row:
        raise LinkError(
            f'该项目已存在跨主体协作关联（「{row[1] or ""}」↔「{row[2] or ""}」），'
            '请先在项目属性弹窗中解除关联后再删除')
