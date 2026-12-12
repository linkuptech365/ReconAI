from flask import Blueprint, request, jsonify, session
import pandas as pd
import os
from config import UPLOAD_FOLDER
from core.database import auto_sync_schema
from core.logic import identify_bank_direction, normalize_amount, dehydrate
from core.db_connection import db_connection
from core.error_handling import api_error_handler, ValidationError, FileUploadError, DatabaseError
from core.sql_utils import is_safe_table_name
from core.bank_fingerprint import split_new_and_duplicate
from core.invoice_fingerprint import split_new_and_duplicate as split_new_and_duplicate_invoice
from core.invoice_fingerprint import normalize_invoice_dates
from core.bank_row_filter import drop_bank_summary_rows
from core.hsbc_parser import read_csv_rows, find_header_row, parse_hsbc_rows
from core.upload_utils import UploadSecurity
from core.auth import require_roles
from core.app_config import get_default_entity_code
from core.import_profiles import bank_flow_header_row, bank_flow_field_map, account_name_override
from core.ai_bank_parser import plan_bank_import, apply_mapping

upload_bp = Blueprint('upload', __name__)


@upload_bp.before_request
def _upload_require_login():
    """此前 upload_bp 未挂载任何登录校验，未登录也能直接调用 /upload_all 写库。"""
    if 'user' not in session:
        return jsonify({'success': False, 'error': {'message': '请先登录', 'status': 401}}), 401


def _persist_duplicates(conn, df_duplicates, table_type, filename):
    """把被跳过的重复行写入 duplicate_records，供查看页面查阅。"""
    if len(df_duplicates) == 0:
        return
    import json as _json
    from datetime import datetime
    import_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    dup_rows = [{
        'source_table': table_type,
        'row_data':     _json.dumps(r.to_dict(), ensure_ascii=False, default=str),
        'imported_at':  import_time,
        'filename':     filename,
    } for _, r in df_duplicates.iterrows()]
    conn.execute('''
        CREATE TABLE IF NOT EXISTS duplicate_records (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            source_table TEXT NOT NULL,
            row_data     TEXT NOT NULL,
            imported_at  TEXT NOT NULL,
            filename     TEXT
        )
    ''')
    conn.commit()
    pd.DataFrame(dup_rows).to_sql('duplicate_records', conn, if_exists='append', index=False)


@upload_bp.route('/upload_all', methods=['POST'])
@api_error_handler
@require_roles('admin', 'finance')
def upload_all():
    file = request.files.get('file')
    table_type = request.form.get('table_type')
    source = request.form.get('source') or get_default_entity_code()
    
    if not file:
        raise ValidationError("请选择要上传的文件")
    if not table_type:
        raise ValidationError("请选择数据表类型")

    from core.app_config import get_active_entity_codes
    if source not in get_active_entity_codes():
        raise ValidationError(f"业务主体 {source} 不存在或已停用，无法导入")
    
    # 安全检查表名
    if not is_safe_table_name(table_type):
        raise ValidationError(f"非法表类型: {table_type}")
    
    filepath = None
    df_final = pd.DataFrame()   # 初始化，防止异常路径 NameError
    db_dup_count = 0
    file_dup_count = 0
    try:
        # 安全保存上传的文件
        filepath, safe_filename = UploadSecurity.save_uploaded_file(file, UPLOAD_FOLDER)
        
        # 确定Excel引擎
        file_ext = os.path.splitext(filepath)[1].lower()
        engine = 'openpyxl' if file_ext == '.xlsx' else 'xlrd'

        # 提前读取 source，用于决定 header 行号
        source = request.form.get('source') or get_default_entity_code()

        # 汇丰香港（HSBC HK）账单：命中表头特征时走专属清洗分支，其它银行读取逻辑保持不变
        df = None
        hsbc_meta = None
        bank_plan = None

        if file_ext == '.csv':
            if table_type != 'bank_flow':
                raise FileUploadError("CSV 格式目前仅支持银行流水（汇丰香港网银导出），发票请使用 Excel 文件")
            csv_rows = read_csv_rows(filepath)
            header_idx = find_header_row(csv_rows)
            if header_idx is None:
                raise FileUploadError("无法识别的 CSV 格式：目前仅支持汇丰香港网银导出账单（需含「日期 / 详情 / 支出 / 存入」表头）")
            df, hsbc_meta = parse_hsbc_rows(csv_rows, header_idx)
        else:
            # 读取Excel文件（只读取第一个sheet页面）
            with pd.ExcelFile(filepath, engine=engine) as xl:
                first_sheet = xl.sheet_names[0]

                if table_type == 'bank_flow':
                    try:
                        head_rows = pd.read_excel(
                            xl, sheet_name=first_sheet, header=None, nrows=15, dtype=str
                        ).values.tolist()
                    except Exception:
                        head_rows = []
                    if find_header_row(head_rows) is not None:
                        all_rows = pd.read_excel(xl, sheet_name=first_sheet, header=None, dtype=str).values.tolist()
                        df, hsbc_meta = parse_hsbc_rows(all_rows, find_header_row(all_rows))

                if hsbc_meta is None:
                    # 部分主体的银行流水前几行是账户信息，真正的列头不在第一行，
                    # 表头行号由该主体的导入规则（core/import_profiles.py）决定
                    profile_header_row = bank_flow_header_row(source) if table_type == 'bank_flow' else None
                    if profile_header_row is not None:
                        df = pd.read_excel(xl, sheet_name=first_sheet, header=profile_header_row)
                        df.dropna(how='all', inplace=True)
                        df.reset_index(drop=True, inplace=True)
                    else:
                        plan = None
                        if table_type == 'bank_flow':
                            try:
                                plan_rows = pd.read_excel(
                                    xl, sheet_name=first_sheet, header=None, nrows=40, dtype=str
                                ).values.tolist()
                                plan = plan_bank_import(plan_rows)
                            except Exception as e:
                                print(f'[银行流水导入] 表头识别异常，按默认方式读取: {e}')
                        if plan is not None:
                            bank_plan = plan
                        if plan is not None and plan['strategy'] == 'mapped':
                            df = pd.read_excel(xl, sheet_name=first_sheet, header=plan['mapping']['header_row'])
                            df.dropna(how='all', inplace=True)
                            df.reset_index(drop=True, inplace=True)
                        else:
                            df = pd.read_excel(xl, sheet_name=first_sheet)

        if hsbc_meta is not None:
            if df.empty:
                raise FileUploadError("文件中没有有效的银行流水数据（期初/期末余额行已被忽略）")
            from core.currency_detect import find_unregistered_currencies
            unknown_ccy = find_unregistered_currencies(hsbc_meta['currencies'])
            if unknown_ccy:
                raise ValidationError(
                    f"账单币种 {'、'.join(unknown_ccy)} 不在系统币种字典中，请先在「系统设置」添加该币种后再导入"
                )
            from core.app_config import get_entity
            entity = get_entity(source) or {}
            df['账户名称'] = entity.get('full_name') or entity.get('short_name') or hsbc_meta['account_title']
        elif df.empty:
            raise FileUploadError("Excel文件为空或无法读取")
        
        # 清理列名
        df.columns = [str(c).strip().replace('\n', '').replace('（', '(').replace('）', ')') for c in df.columns]

        # 智能表头识别得到的列映射：先统一成系统标准列，后面的汇总行剔除、方向判定、指纹逻辑都无需区分来源
        if table_type == 'bank_flow' and bank_plan is not None and bank_plan['strategy'] == 'mapped':
            df = apply_mapping(df, bank_plan['mapping'])

        # 银行流水：在指纹计算与入库之前剔除尾部汇总/统计行
        summary_rows_dropped = 0
        if hsbc_meta is not None:
            summary_rows_dropped = hsbc_meta['skipped']
        elif table_type == 'bank_flow':
            df, summary_rows_dropped = drop_bank_summary_rows(df)
            if df.empty:
                raise FileUploadError("文件中没有有效的银行流水数据（汇总行已被忽略）")

        # ── 按主体导入规则做字段映射：将该主体银行流水字段名统一映射为主表字段名 ──
        if table_type == 'bank_flow':
            profile_field_map = bank_flow_field_map(source)
            if profile_field_map:
                df.rename(columns=profile_field_map, inplace=True)
                # 标记数据来源，方便后续查询区分
                df['_source'] = source

        # 借/贷方发生额表头带单位或括号变体（如 借方发生额/元(支取)、贷方发生额/元(收入)）时，
        # 统一映射为标准列名，方向、金额、指纹和后续各处按标准列读取的逻辑才能一致
        if table_type == 'bank_flow':
            from core.bank_columns import canonical_rename_map
            amount_rename = canonical_rename_map(list(df.columns))
            if amount_rename:
                print(f"[银行流水导入] 金额列标准化: {amount_rename}")
                df.rename(columns=amount_rename, inplace=True)

        # 所有表、所有来源统一写入 _source（bank_flow 的主体专属分支已在上面写入，此处补其余主体及发票统一写）
        if '_source' not in df.columns:
            df['_source'] = source

        # 标准化处理
        if table_type == 'bank_flow':
            df['_direction'] = df.apply(identify_bank_direction, axis=1)
            df['_amount'] = df.apply(normalize_amount, axis=1)
            name_col = next((c for c in df.columns if '对方户名' in c or '户名' in c), None)
            if name_col:
                df['_company_name'] = df[name_col].astype(str).str.strip().replace(['nan', 'None', 'NaT'], '')
                if '摘要' in df.columns:
                    blank_name = df['_company_name'] == ''
                    df.loc[blank_name, '_company_name'] = df.loc[blank_name, '摘要'].astype(str).str.strip().replace(['nan', 'None', 'NaT'], '')
            flow_id_col = next((c for c in df.columns if '流水号' in c or '编号' in c), None)
            if flow_id_col:
                df['_unique_id'] = df[flow_id_col].astype(str).str.strip()
        elif table_type in ['in_invoice', 'out_invoice']:
            kw = '销方' if table_type == 'in_invoice' else '购方'
            name_col = next((c for c in df.columns if kw in c), None)
            if name_col:
                df['_company_name'] = df[name_col].astype(str).str.strip().replace('nan', '')
            # 标记来源，与银行流水保持一致
            df['_source'] = source
            # 开票日期统一为 YYYY-MM-DD HH:MM:SS，去掉微秒尾巴；只作用于本次导入的行
            df, date_normalized = normalize_invoice_dates(df)
            if date_normalized:
                print(f"[发票导入] 开票日期已规整 {date_normalized} 行（去除微秒/统一格式）")

        # 币种识别：币种列 > 金额符号前缀 > 继承业务主体结算货币；只写新导入的行，存量记录不动
        currency_stats = None
        if table_type in ('bank_flow', 'in_invoice', 'out_invoice'):
            from core.currency_detect import attach_currency_column, entity_currency
            df, currency_stats = attach_currency_column(df, entity_currency(source))

        # 自动同步表结构
        auto_sync_schema(df, table_type)
        
        # 数据格式标准化处理（在去重前进行，确保一致性）
        # 1. 处理账号、编号等字段的格式
        target_cols = [c for c in df.columns if any(k in c for k in ['账号', '号', '编号', '流水', '凭证'])]
        for col in target_cols:
            df[col] = df[col].fillna('').astype(str).str.replace(r'\.0$', '', regex=True)
        
        # 2. 将所有 NaN 转为空字符串（确保与数据库中的 NULL 值一致）
        df = df.fillna('')
        
        # 数据去重和入库
        with db_connection() as conn:
            # 获取现有数据
            # 银行流水与增值税发票改用指纹比对，不需要把整表读入内存
            uses_fingerprint = table_type in ('bank_flow', 'in_invoice', 'out_invoice')
            df_existing = pd.DataFrame() if uses_fingerprint else pd.read_sql(f"SELECT * FROM \"{table_type}\"", conn)
            
            if table_type in ('in_invoice', 'out_invoice'):
                # 业务指纹去重：文件内去重 -> 仅查当前主体已有指纹 -> 仅增量入库
                df_final, df_db_dup, df_file_dup = split_new_and_duplicate_invoice(conn, df, table_type, source)
                db_dup_count = len(df_db_dup)
                file_dup_count = len(df_file_dup)
                _persist_duplicates(conn, df_file_dup, table_type, safe_filename)
                _persist_duplicates(conn, df_db_dup, table_type, safe_filename)
            elif table_type == 'bank_flow':
                # 指纹去重：自动补列、回填存量指纹 -> 文件自查 -> 库内指纹集合比对 -> 仅增量入库
                loose_mode = None
                if hsbc_meta is not None:
                    loose_mode = 'all' if hsbc_meta['format'] == 'hsbc_overview' else 'balanceless'
                df_final, df_db_dup, df_file_dup = split_new_and_duplicate(conn, df, loose_mode=loose_mode)
                db_dup_count = len(df_db_dup)
                file_dup_count = len(df_file_dup)
                _persist_duplicates(conn, pd.concat([df_db_dup, df_file_dup]), table_type, safe_filename)
            elif len(df_existing) == 0:
                # 库中没有数据，全部导入
                df_final = df.copy()
            else:
                exclude_from_compare = {'rowid', 'id', 'created_at', 'updated_at', '_source', '账户名称'}
                compare_cols = [c for c in df.columns if c in df_existing.columns and c not in exclude_from_compare]
                
                if len(compare_cols) == 0:
                    df_final = df.copy()
                else:
                    df_new_compare = df[compare_cols].copy()
                    df_existing_compare = df_existing[compare_cols].copy()
                    
                    for col in compare_cols:
                        is_numeric_new = df_new_compare[col].dtype in ['float64', 'int64', 'float32', 'int32']
                        is_numeric_existing = df_existing_compare[col].dtype in ['float64', 'int64', 'float32', 'int32']
                        if is_numeric_new:
                            df_new_compare[col] = df_new_compare[col].apply(
                                lambda x: '' if pd.isna(x) else f'{int(x)}' if float(x) == int(x) else str(x)
                            )
                        else:
                            df_new_compare[col] = df_new_compare[col].fillna('').astype(str)
                        if is_numeric_existing:
                            df_existing_compare[col] = df_existing_compare[col].apply(
                                lambda x: '' if pd.isna(x) else f'{int(x)}' if float(x) == int(x) else str(x)
                            )
                        else:
                            df_existing_compare[col] = df_existing_compare[col].fillna('').astype(str)
                    
                    # 使用 pandas 的 duplicated 进行完全去重
                    # 将新旧数据合并，标记重复行
                    combined = pd.concat([
                        df_existing_compare, 
                        df_new_compare
                    ], ignore_index=True)
                    
                    # 标记重复：保留第一次出现的（即现有数据优先）
                    is_duplicate = combined.duplicated(keep='first')
                    
                    # 提取新数据部分的重复标记
                    new_data_start_idx = len(df_existing_compare)
                    is_new_mask = ~is_duplicate[new_data_start_idx:].values
                    
                    df_final = df[is_new_mask].copy()
                    df_duplicates = df[~is_new_mask].copy()

                    duplicates_count = len(df_duplicates)

                    # 将重复行持久化到 duplicate_records 表，方便 view 页面查阅
                    if duplicates_count > 0:
                        import json as _json
                        from datetime import datetime
                        # 每行序列化为 JSON 存储，并记录来源表、导入时间
                        dup_rows = []
                        import_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                        for _, r in df_duplicates.iterrows():
                            dup_rows.append({
                                'source_table': table_type,
                                'row_data':     _json.dumps(r.to_dict(), ensure_ascii=False, default=str),
                                'imported_at':  import_time,
                                'filename':     safe_filename
                            })
                        dup_df = pd.DataFrame(dup_rows)
                        # 建表（若不存在）再 append
                        conn.execute('''
                            CREATE TABLE IF NOT EXISTS duplicate_records (
                                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                                source_table TEXT NOT NULL,
                                row_data     TEXT NOT NULL,
                                imported_at  TEXT NOT NULL,
                                filename     TEXT
                            )
                        ''')
                        conn.commit()
                        dup_df.to_sql('duplicate_records', conn, if_exists='append', index=False)

            if len(df_final) > 0:
                # 账户名称仅银行流水表存在此列，发票表无此字段
                if table_type == 'bank_flow' and '_source' in df_final.columns:
                    for src_code in df_final['_source'].dropna().unique():
                        override_name = account_name_override(src_code)
                        if override_name:
                            df_final.loc[df_final['_source'] == src_code, '账户名称'] = override_name
                df_final.to_sql(table_type, conn, if_exists='append', index=False)

            # 补填存量记录的 _source 字段：对 _source 为空的旧数据默认标记为默认主体
            # 确保前端来源筛选逻辑准确，不依赖前端的默认主体兜底
            try:
                cursor = conn.cursor()
                cursor.execute(f"PRAGMA table_info('{table_type}')")
                existing_cols = [row[1] for row in cursor.fetchall()]
                if '_source' in existing_cols:
                    cursor.execute(
                        f"UPDATE \"{table_type}\" SET _source = ? "
                        f"WHERE _source IS NULL OR _source = ''",
                        (get_default_entity_code(),),
                    )
                    conn.commit()
            except Exception:
                pass
        
        # 清理临时文件
        UploadSecurity.cleanup_file(filepath)
        
        if table_type in ('bank_flow', 'in_invoice', 'out_invoice'):
            duplicates_skipped = file_dup_count + db_dup_count
        else:
            duplicates_skipped = len(df) - len(df_final)
        message = f'数据导入成功！新增 {len(df_final)} 条记录，跳过重复 {duplicates_skipped} 条。'
        if hsbc_meta is not None:
            ccy = (currency_stats or {}).get('by_code') or {}
            label = '汇丰《交易总览》多币种账单' if hsbc_meta['format'] == 'hsbc_overview' else '汇丰香港账单'
            message += f'（已识别为{label}，币种 {"/".join(ccy) or "-"}）'
            if hsbc_meta.get('skipped_other_bank'):
                message += f'另有 {hsbc_meta["skipped_other_bank"]} 行非汇丰银行记录已忽略。'
        header_summary = bank_plan['summary'] if bank_plan else None
        header_notice = bank_plan['notice'] if bank_plan else None
        if header_summary:
            message += f'\n表头识别：{header_summary}'
        if header_notice:
            message += f'\n{header_notice}'

        return jsonify({
            'success': True,
            'msg': message,
            'message': message,
            'total_read': len(df),
            'new_added': len(df_final),
            'duplicates_skipped': duplicates_skipped,
            'duplicates_in_file': file_dup_count,
            'duplicates_in_db': db_dup_count,
            'stats': {
                'total_read': len(df),
                'new_added': len(df_final),
                'duplicates_skipped': duplicates_skipped,
                'duplicates_in_file': file_dup_count,
                'duplicates_in_db': db_dup_count,
                'summary_rows_ignored': summary_rows_dropped,
                'filename': safe_filename,
                'bank_format': hsbc_meta['format'] if hsbc_meta else None,
                'header_recognition': {
                    'origin': bank_plan['origin'] if bank_plan else None,
                    'summary': header_summary,
                    'notice': header_notice,
                },
                'currency': currency_stats
            }
        })
        
    except Exception as e:
        # 确保清理临时文件
        if filepath:
            UploadSecurity.cleanup_file(filepath)
        # 重新抛出异常，让错误处理器处理
        if isinstance(e, (ValidationError, FileUploadError)):
            raise e
        raise FileUploadError(f"文件处理失败: {str(e)}")
