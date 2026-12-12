from flask import Flask, render_template, abort
from config import ensure_folders, DB_FILE, get_config, get_secret_key
from core.db_connection import init_database
from core.error_handling import setup_error_handlers
from core.compression import setup_gzip
from core.auth import login_required, init_auth_table, get_current_role
from routes.upload import upload_bp
from routes.api import api_bp
from routes.auth_routes import auth_bp
from routes.backup_routes import backup_bp
from routes.config_routes import config_bp
from routes.legacy_import import legacy_bp
from routes.ai_reconcile_routes import ai_reconcile_bp
from core.app_config import init_app_config_tables, get_brand, list_entities
from modules import module_manager
import os
import math
from datetime import timedelta
from flask.json.provider import DefaultJSONProvider


class UpdatedJSONProvider(DefaultJSONProvider):
    """全局序列化熔断：将字典/列表/float 中的 NaN/Inf 强制转为 0.0。
    兼容 Flask 2.2+ / 3.0+，替代已废弃的 app.json_encoder。
    """
    @staticmethod
    def _sanitize(o):
        if isinstance(o, dict):
            return {k: UpdatedJSONProvider._sanitize(v) for k, v in o.items()}
        if isinstance(o, list):
            return [UpdatedJSONProvider._sanitize(i) for i in o]
        if isinstance(o, float) and (math.isnan(o) or math.isinf(o)):
            return 0.0
        return o

    def dumps(self, obj, **kwargs):
        return super().dumps(self._sanitize(obj), **kwargs)


app = Flask(__name__)
app.json = UpdatedJSONProvider(app)
# 优先级：环境变量 SECRET_KEY > config.yaml 的 security.secret_key > 自动生成并持久化的随机密钥
app.secret_key = get_secret_key()
app.permanent_session_lifetime = timedelta(days=7)

# 设置错误处理器
setup_error_handlers(app)

# JSON 响应 Gzip 压缩（卡片池等大响应）
setup_gzip(app)

# 注册蓝图（不带 url_prefix，保持 /api/... 路径不变）
app.register_blueprint(upload_bp)
app.register_blueprint(api_bp)
app.register_blueprint(auth_bp)
app.register_blueprint(backup_bp)
app.register_blueprint(config_bp)
app.register_blueprint(legacy_bp)
app.register_blueprint(ai_reconcile_bp)


@app.context_processor
def inject_brand():
    """向所有模板注入品牌信息（软件名称、副标题、Logo）"""
    return {'brand': get_brand()}


@app.context_processor
def inject_entities():
    """向所有模板注入已启用的业务主体列表（路由显式传入 entities 时以路由为准）"""
    return {'entities': list_entities(enabled_only=True)}


@app.context_processor
def inject_currencies():
    """向所有模板注入币种字典（预置 + 管理员自定义），读取失败时回退预置币种"""
    from core.app_config import list_currencies
    return {'currencies': list_currencies()}


# 初始化模块系统
module_manager.load_module_config()
module_manager.initialize_modules(app=app, api_bp=api_bp)

# 模板上下文处理器：注入模块代码
@app.context_processor
def inject_modules():
    """向所有模板注入模块代码"""
    def get_module_js():
        """获取所有启用模块的JavaScript代码"""
        js_code = ""
        for module_name in module_manager.get_enabled_modules():
            if module_name in module_manager.modules:
                try:
                    module = module_manager.modules[module_name]()
                    js_code += module.get_js_code() + "\n\n"
                except Exception as e:
                    print(f"[ERROR] 获取模块 '{module_name}' 的JS代码失败: {e}")
        return js_code
    
    def get_module_css():
        """获取所有启用模块的CSS代码"""
        css_code = ""
        for module_name in module_manager.get_enabled_modules():
            if module_name in module_manager.modules:
                try:
                    module = module_manager.modules[module_name]()
                    css_code += module.get_css_code() + "\n\n"
                except Exception as e:
                    print(f"[ERROR] 获取模块 '{module_name}' 的CSS代码失败: {e}")
        return css_code
    
    def get_module_html():
        """获取所有启用模块的HTML代码"""
        html_code = ""
        for module_name in module_manager.get_enabled_modules():
            if module_name in module_manager.modules:
                try:
                    module = module_manager.modules[module_name]()
                    html_code += module.get_html_code() + "\n\n"
                except Exception as e:
                    print(f"[ERROR] 获取模块 '{module_name}' 的HTML代码失败: {e}")
        return html_code
    
    def get_module_globals():
        """获取所有启用模块的全局变量和事件处理器"""
        globals_dict = {
            'variables': {},
            'event_handlers': {}
        }
        for module_name in module_manager.get_enabled_modules():
            if module_name in module_manager.modules:
                try:
                    module = module_manager.modules[module_name]()
                    module_globals = module.get_required_globals()
                    if module_globals:
                        if 'variables' in module_globals:
                            globals_dict['variables'].update(module_globals['variables'])
                        if 'event_handlers' in module_globals:
                            globals_dict['event_handlers'].update(module_globals['event_handlers'])
                except Exception as e:
                    print(f"[ERROR] 获取模块 '{module_name}' 的全局变量失败: {e}")
        return globals_dict
    
    return {
        'module_js': get_module_js,
        'module_css': get_module_css,
        'module_html': get_module_html,
        'module_globals': get_module_globals,
        'enabled_modules': module_manager.get_enabled_modules()
    }

# 确保这三个核心路由在主文件中（或对应的蓝图中）
@app.route('/')
@login_required
def index():
    return render_template('import_hub.html', entities=list_entities(enabled_only=True))

@app.route('/match')
@login_required
def match_page():
    from flask import redirect
    return redirect('/match_with_no_reconciliation')

@app.route('/match_clean')
@login_required
def match_clean_page():
    return render_template('matching_clean.html')

@app.route('/match_with_no_reconciliation')
@login_required
def match_with_no_reconciliation_page():
    return render_template('matching_clean_with_no_reconciliation.html')

@app.route('/invoice_match')
@login_required
def invoice_match_page():
    return render_template('invoice_matching.html')

@app.route('/view')
@login_required
def view_page():
    """导入数据查询记录：仅 admin/finance 可访问，销售无数据导入权限"""
    if get_current_role() == 'sales':
        abort(403)
    return render_template('view_data.html', can_delete=get_current_role() in ('admin', 'finance'))

@app.route('/view2')
@login_required
def view2_page():
    """对账记录汇总页面"""
    return render_template('view2.html')

@app.route('/project_canvas')
@login_required
def project_canvas():
    """项目画布页面"""
    return render_template('project_canvas.html')

@app.route('/dashboard')
@login_required
def dashboard():
    """财务数据仪表板"""
    return render_template('dashboard.html')

@app.route('/backup')
@login_required
def backup_page():
    """数据库备份与恢复页面"""
    return render_template('backup.html')

@app.route('/test_api_debug')
@login_required
def test_api_debug():
    """API调试测试页面"""
    return render_template('project_canvas_minimal.html')

def _check_db_writable():
    """
    启动时检查数据库文件及其目录的写入权限。
    attempt to write a readonly database 是纯粹的 OS 权限问题，
    代码层面的连接参数完全正确，此函数提前给出明确提示。
    """
    db_path = os.path.abspath(DB_FILE)
    db_dir  = os.path.dirname(db_path)

    # 检查目录写权限
    if not os.access(db_dir, os.W_OK):
        raise PermissionError(
            f"[启动失败] 数据库目录无写入权限: {db_dir}\n"
            f"请在 Windows 资源管理器中右键该文件夹 -> 属性 -> 取消勾选'只读'，\n"
            f"或以管理员身份运行: icacls \"{db_dir}\" /grant %USERNAME%:F /T"
        )

    # 文件存在时检查文件写权限
    if os.path.exists(db_path) and not os.access(db_path, os.W_OK):
        # 尝试自动清除只读属性（Windows stat.S_IWRITE）
        try:
            import stat
            current_mode = os.stat(db_path).st_mode
            os.chmod(db_path, current_mode | stat.S_IWRITE | stat.S_IWGRP | stat.S_IWOTH)
            print(f"[启动] 已自动清除数据库文件的只读属性: {db_path}")
        except Exception as e:
            raise PermissionError(
                f"[启动失败] 数据库文件为只读且无法自动修复: {db_path}\n"
                f"请手动执行: attrib -R \"{db_path}\"\n"
                f"或右键文件 -> 属性 -> 取消勾选'只读'\n"
                f"底层错误: {e}"
            )

    # 做一次实际写入测试（WAL 日志文件也需要可写）
    try:
        import sqlite3 as _sqlite3
        _conn = _sqlite3.connect(db_path)
        _conn.execute("PRAGMA user_version")   # 触发写锁申请
        _conn.close()
    except _sqlite3.OperationalError as e:
        if 'readonly' in str(e).lower():
            raise PermissionError(
                f"[启动失败] SQLite 写入测试失败，数据库仍为只读: {db_path}\n"
                f"常见原因：文件或目录被其他安全软件锁定，或父目录权限继承导致。\n"
                f"请运行项目根目录下的 fix_db_permission.py 进行自动修复。\n"
                f"底层错误: {e}"
            )

def _prepare_bank_flow_fingerprint():
    """启动时为 bank_flow 补 _fingerprint 列并回填存量指纹；失败不阻止启动，导入时会再次执行。"""
    try:
        from core.db_connection import db_connection
        from core.bank_fingerprint import prepare_bank_flow
        with db_connection() as conn:
            filled = prepare_bank_flow(conn)
        if filled:
            print(f"[银行流水指纹] 已为 {filled} 条存量记录回填指纹")
    except Exception as e:
        print(f"[银行流水指纹] 启动预检跳过: {e}")


def _prepare_invoice_fingerprint():
    """后台线程为发票表补 _fingerprint 列并回填存量指纹，不阻塞启动；导入时会再次兜底执行。"""
    def _run():
        try:
            from core.db_connection import db_connection
            from core.invoice_fingerprint import INVOICE_TABLES, prepare_invoice_table
            with db_connection() as conn:
                for table in INVOICE_TABLES:
                    filled = prepare_invoice_table(conn, table)
                    if filled:
                        print(f"[发票指纹] {table} 已为 {filled} 条存量记录回填指纹")
        except Exception as e:
            print(f"[发票指纹] 启动预检跳过: {e}")

    import threading
    threading.Thread(target=_run, name='invoice-fingerprint-backfill', daemon=True).start()


def _prepare_perf_indexes():
    """启动时为卡片池查询创建复合索引；表或列还不存在时跳过，接口首次调用时会再补。"""
    try:
        from core.db_connection import db_connection
        from core.card_pool import ensure_perf_indexes
        with db_connection() as conn:
            ensure_perf_indexes(conn)
    except Exception as e:
        print(f"[卡片池索引] 启动预检跳过: {e}")


if __name__ == '__main__':
    ensure_folders()
    _check_db_writable()
    init_database()
    init_auth_table()
    init_app_config_tables()
    _prepare_bank_flow_fingerprint()
    _prepare_invoice_fingerprint()
    _prepare_perf_indexes()

    try:
        from core.backup_manager import start_backup_scheduler
        start_backup_scheduler()
    except Exception as e:
        print(f"[自动备份] 启动跳过: {e}")

    # 外部请求统一经本机 Nginx 反向代理转发，默认只监听回环地址，避免局域网绕过 Nginx 直连 5000 端口。
    # 如确需改监听地址，通过环境变量 HOST 覆盖。
    host = os.environ.get('HOST', '127.0.0.1')
    port = 5000

    try:
        from waitress import serve
    except ImportError:
        raise SystemExit('缺少生产服务器依赖 waitress，请先执行: pip install -r requirements.txt')

    print(f"[启动] waitress 监听 http://{host}:{port} (threads=8, debug=False)")
    serve(app, host=host, port=port, threads=8)
