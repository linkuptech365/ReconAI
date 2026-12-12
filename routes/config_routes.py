"""
系统配置 API：品牌信息、业务主体、按主体查询最后导入时间。
读取接口对所有登录用户开放；写入接口仅管理员。
"""
from flask import Blueprint, Response, jsonify, request

from core.app_config import (
    THEMES, create_currency, create_entity, get_brand, get_currency_symbols, get_default_entity_code, get_entity,
    get_enforce_same_entity_slot, get_logo, list_currencies, list_entities, save_brand,
    set_currency_rate, set_enforce_same_entity_slot, set_entity_enabled,
    update_entity,
    validate_logo,
)
from core.ai_bank_parser import test_ai_connection
from core.ai_settings import get_ai_settings, get_ai_settings_public, save_ai_settings
from core.auth import api_login_required, require_roles
from core.db_connection import db_cursor
from core.error_handling import api_error_handler

config_bp = Blueprint('config', __name__)


def _fail(message, status=400):
    return jsonify({'success': False, 'error': {'message': message}}), status


# ── 公共读取 ──────────────────────────────────────────────────────────────────

@config_bp.route('/api/config/public', methods=['GET'])
@api_login_required
def api_config_public():
    return jsonify({
        'success': True,
        'brand': get_brand(),
        'entities': list_entities(enabled_only=True),
        'currencies': get_currency_symbols(),
        'currency_list': list_currencies(),
        'enforce_same_entity_slot': get_enforce_same_entity_slot(),
    })


@config_bp.route('/api/config/slot-policy', methods=['GET'])
@api_login_required
def api_get_slot_policy():
    return jsonify({'success': True, 'enforce_same_entity_slot': get_enforce_same_entity_slot()})


@config_bp.route('/api/config/slot-policy', methods=['PUT'])
@require_roles('admin')
def api_set_slot_policy():
    data = request.get_json(silent=True) or {}
    set_enforce_same_entity_slot(bool(data.get('enforce_same_entity_slot')))
    return jsonify({'success': True, 'enforce_same_entity_slot': get_enforce_same_entity_slot()})


@config_bp.route('/api/config/currencies', methods=['GET'])
@api_login_required
def api_list_currencies():
    return jsonify({'success': True, 'data': list_currencies()})


@config_bp.route('/api/config/currencies', methods=['POST'])
@require_roles('admin')
def api_create_currency():
    data = request.get_json(silent=True) or {}
    ok, err = create_currency(data.get('code'), data.get('name'), data.get('symbol'))
    if not ok:
        return _fail(err)
    return jsonify({'success': True, 'data': list_currencies()})


@config_bp.route('/api/config/currencies/<code>/rate', methods=['PUT'])
@require_roles('admin')
def api_set_currency_rate(code):
    data = request.get_json(silent=True) or {}
    ok, err = set_currency_rate(code, data.get('rate_to_cny'))
    if not ok:
        return _fail(err)
    return jsonify({'success': True, 'data': list_currencies()})


@config_bp.route('/api/config/logo/file', methods=['GET'])
def api_logo_file():
    """Logo 不含敏感信息，登录页也可展示；加严响应头防止 SVG 被当作页面执行。"""
    data, mime = get_logo()
    if data is None:
        return Response(status=404)
    resp = Response(data, mimetype=mime)
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['Content-Security-Policy'] = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
    resp.headers['Cache-Control'] = 'public, max-age=86400'
    return resp


# ── 品牌（管理员） ────────────────────────────────────────────────────────────

@config_bp.route('/api/config/brand', methods=['POST'])
@require_roles('admin')
def api_save_brand():
    """multipart/form-data：app_name、app_subtitle、可选 logo 文件、可选 reset_logo=1。"""
    logo_bytes = None
    logo_mime = None
    reset_logo = request.form.get('reset_logo') == '1'

    logo_file = request.files.get('logo')
    if logo_file and logo_file.filename:
        logo_bytes = logo_file.read(512 * 1024 + 1)
        logo_mime, err = validate_logo(logo_file.filename, logo_bytes)
        if err:
            return _fail(err)

    ok, err = save_brand(
        request.form.get('app_name', ''),
        request.form.get('app_subtitle', ''),
        logo_bytes=logo_bytes,
        logo_mime=logo_mime,
        reset_logo=reset_logo,
    )
    if not ok:
        return _fail(err)
    return jsonify({'success': True, 'brand': get_brand()})


# ── AI 智能表头识别（管理员） ─────────────────────────────────────────────────

@config_bp.route('/api/config/ai', methods=['GET'])
@require_roles('admin')
def api_get_ai_settings():
    return jsonify({'success': True, 'data': get_ai_settings_public()})


@config_bp.route('/api/config/ai', methods=['PUT'])
@require_roles('admin')
def api_save_ai_settings():
    data = request.get_json(silent=True) or {}
    ok, err = save_ai_settings(
        bool(data.get('enabled')),
        data.get('base_url'),
        data.get('model'),
        api_key=data.get('api_key'),
        clear_api_key=bool(data.get('clear_api_key')),
    )
    if not ok:
        return _fail(err)
    return jsonify({'success': True, 'data': get_ai_settings_public()})


@config_bp.route('/api/config/ai/test', methods=['POST'])
@require_roles('admin')
def api_test_ai_settings():
    ok, message = test_ai_connection(get_ai_settings())
    return jsonify({'success': ok, 'message': message})


# ── 业务主体（管理员） ────────────────────────────────────────────────────────

@config_bp.route('/api/config/entities', methods=['GET'])
@require_roles('admin')
def api_list_entities():
    return jsonify({
        'success': True,
        'data': list_entities(with_usage=True),
        'currencies': get_currency_symbols(),
        'currency_list': list_currencies(),
        'themes': list(THEMES),
    })


@config_bp.route('/api/config/entities', methods=['POST'])
@require_roles('admin')
def api_create_entity():
    data = request.get_json(silent=True) or {}
    ok, err = create_entity(
        data.get('code'), data.get('short_name'), data.get('full_name'),
        data.get('currency'), data.get('theme'),
    )
    if not ok:
        return _fail(err)
    return jsonify({'success': True, 'entity': get_entity((data.get('code') or '').strip())})


@config_bp.route('/api/config/entities/<code>', methods=['PUT'])
@require_roles('admin')
def api_update_entity(code):
    data = request.get_json(silent=True) or {}
    ok, err = update_entity(
        code, data.get('short_name'), data.get('full_name'),
        data.get('currency'), data.get('theme'),
    )
    if not ok:
        return _fail(err, 404 if err == '业务主体不存在' else 400)
    return jsonify({'success': True, 'entity': get_entity(code)})


@config_bp.route('/api/config/entities/<code>/toggle', methods=['POST'])
@require_roles('admin')
def api_toggle_entity(code):
    data = request.get_json(silent=True) or {}
    ok, err = set_entity_enabled(code, bool(data.get('enabled')))
    if not ok:
        return _fail(err, 404)
    return jsonify({'success': True, 'entity': get_entity(code)})


# ── 按主体查询最后导入时间 ────────────────────────────────────────────────────

_LAST_TIME_FIELDS = {
    'bank_flow': '交易时间',
    'in_invoice': '开票日期',
    'out_invoice': '开票日期',
}


@config_bp.route('/api/get_last_record_times_by_source/<code>', methods=['GET'])
@api_error_handler
@require_roles('admin', 'finance')
def get_last_record_times_by_source(code):
    """通用版：按主体代号过滤（默认主体含 _source 为空的历史记录）。"""
    if not get_entity(code):
        return _fail('业务主体不存在', 404)

    result = {}
    with db_cursor() as cursor:
        for table, date_field in _LAST_TIME_FIELDS.items():
            result[table] = None
            try:
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,))
                if not cursor.fetchone():
                    continue
                cursor.execute(f'PRAGMA table_info("{table}")')
                cols = [r[1] for r in cursor.fetchall()]
                if date_field not in cols or '_source' not in cols:
                    continue
                if code == get_default_entity_code():
                    where = '("_source" IS NULL OR "_source" = \'\' OR "_source" = ?)'
                else:
                    where = '"_source" = ?'
                cursor.execute(
                    f'SELECT "{date_field}" FROM "{table}" '
                    f'WHERE "{date_field}" IS NOT NULL AND "{date_field}" != "" '
                    f'AND "{date_field}" GLOB \'[0-9][0-9][0-9][0-9]*\' AND {where} '
                    f'ORDER BY "{date_field}" DESC LIMIT 1',
                    (code,),
                )
                row = cursor.fetchone()
                result[table] = row[0] if row else None
            except Exception as e:
                print(f'[config] {code}.{table} 最后导入时间查询失败: {e}')
    return jsonify({'success': True, 'data': result})
