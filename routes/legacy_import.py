"""
历史成本表（v3.0 Excel）迁移导入接口。仅 admin / finance 可用。
"""
from flask import Blueprint, jsonify, request

from core.app_config import get_active_entity_codes
from core.auth import get_current_user_id, require_roles
from core.db_connection import db_cursor
from core.error_handling import api_error_handler, ValidationError
from core.legacy_cost_sheet import LegacySheetError, import_records, parse_legacy_workbook

legacy_bp = Blueprint('legacy_import', __name__)

MAX_FILE_BYTES = 20 * 1024 * 1024


@legacy_bp.route('/api/import/legacy_cost_sheet', methods=['POST'])
@api_error_handler
@require_roles('admin', 'finance')
def import_legacy_cost_sheet():
    """multipart/form-data：file（.xlsx）、source（业务主体 code）、dry_run（可选，1 = 仅预检不写入）。"""
    source = (request.form.get('source') or '').strip()
    if source not in get_active_entity_codes():
        raise ValidationError('请选择有效的业务主体')

    upload = request.files.get('file')
    if not upload or not upload.filename:
        raise ValidationError('请选择要导入的 Excel 文件')
    if not upload.filename.lower().endswith('.xlsx'):
        raise ValidationError('仅支持 .xlsx 格式的 Excel 文件')

    data = upload.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ValidationError('文件超过 20MB，请拆分后再导入')

    dry_run = request.form.get('dry_run') == '1'

    try:
        parsed = parse_legacy_workbook(data)
    except LegacySheetError as exc:
        raise ValidationError(str(exc))

    with db_cursor() as cursor:
        result = import_records(cursor, parsed['records'], source, get_current_user_id(), dry_run=dry_run)

    stats = parsed['stats']
    warnings = list(parsed['warnings'])
    if result['unmapped_categories']:
        warnings.append('以下「项目分类」在系统中不存在，已归入「业务项目」：'
                        + '、'.join(c or '(空)' for c in result['unmapped_categories']))

    skipped = result['skipped_existing'] + stats['duplicate_in_file']
    return jsonify({
        'success': True,
        'dry_run': dry_run,
        'total_read': stats['total_read'],
        'imported': result['imported'],
        'skipped': skipped,
        'skipped_existing': result['skipped_existing'],
        'skipped_duplicate_in_file': stats['duplicate_in_file'],
        'invalid': stats['invalid'],
        'invalid_rows': parsed['invalid_rows'],
        'children_merged': stats['children_merged'],
        'warnings': warnings,
    })
