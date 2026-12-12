"""按业务主体配置的银行流水导入规则。

规则来源：config.yaml 的 import_profiles.<主体代号>（见 config.example.yaml）。

规则字段：
- bank_flow_header_row: 银行流水表头所在行（从 0 开始）；缺省按普通表头读取。
- bank_flow_field_map:  导出列名 -> 主表标准列名。
- account_name:         导入后写入「账户名称」列的值。
"""
from config import get_config


def get_import_profile(source):
    """返回主体的导入规则字典；没有任何规则时返回空字典。"""
    code = (source or '').strip()
    if not code:
        return {}
    configured = get_config('import_profiles', code, default=None)
    return dict(configured) if isinstance(configured, dict) else {}


def bank_flow_header_row(source):
    row = get_import_profile(source).get('bank_flow_header_row')
    return row if isinstance(row, int) and row >= 0 else None


def bank_flow_field_map(source):
    mapping = get_import_profile(source).get('bank_flow_field_map')
    return dict(mapping) if isinstance(mapping, dict) else {}


def account_name_override(source):
    name = get_import_profile(source).get('account_name')
    return str(name).strip() if name else ''
