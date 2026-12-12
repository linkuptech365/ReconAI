"""
统一错误处理模块
提供标准化的错误响应和日志记录
"""
import logging
import traceback
from functools import wraps
from flask import jsonify, request
import datetime

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('app.log', encoding='utf-8'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

class AppError(Exception):
    """应用基础错误类"""
    def __init__(self, message, status_code=500, error_code=None, details=None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.error_code = error_code
        self.details = details
        self.timestamp = datetime.datetime.now().isoformat()

class ValidationError(AppError):
    """数据验证错误"""
    def __init__(self, message, details=None):
        super().__init__(message, status_code=400, error_code='VALIDATION_ERROR', details=details)

class DatabaseError(AppError):
    """数据库错误"""
    def __init__(self, message, details=None):
        super().__init__(message, status_code=500, error_code='DATABASE_ERROR', details=details)

class FileUploadError(AppError):
    """文件上传错误"""
    def __init__(self, message, details=None):
        super().__init__(message, status_code=400, error_code='FILE_UPLOAD_ERROR', details=details)

class NotFoundError(AppError):
    """资源未找到错误"""
    def __init__(self, message, details=None):
        super().__init__(message, status_code=404, error_code='NOT_FOUND', details=details)

class UnauthorizedError(AppError):
    """未授权错误"""
    def __init__(self, message, details=None):
        super().__init__(message, status_code=401, error_code='UNAUTHORIZED', details=details)

class ForbiddenError(AppError):
    """权限不足错误（已登录但角色/归属/锁定状态不允许该操作）"""
    def __init__(self, message, details=None):
        super().__init__(message, status_code=403, error_code='FORBIDDEN', details=details)

def error_response(error):
    """生成标准错误响应"""
    response = {
        'success': False,
        'error': {
            'message': error.message,
            'code': error.error_code,
            'status': error.status_code,
            'timestamp': error.timestamp
        }
    }
    
    # 仅在调试模式下包含详细信息
    if error.details:
        response['error']['details'] = error.details
    
    return jsonify(response), error.status_code

def handle_exception(e):
    """全局异常处理器"""
    if isinstance(e, AppError):
        # 记录应用错误
        logger.warning(f"应用错误: {e.message} (代码: {e.error_code})")
        return error_response(e)
    
    # 未知异常
    error_traceback = traceback.format_exc()
    logger.error(f"未处理异常: {str(e)}\n{error_traceback}")
    
    # 生产环境中隐藏详细错误信息
    error_message = "服务器内部错误"
    details = str(e) if logger.level <= logging.DEBUG else None
    
    app_error = AppError(
        message=error_message,
        status_code=500,
        error_code='INTERNAL_SERVER_ERROR',
        details=details
    )
    return error_response(app_error)

def api_error_handler(f):
    """API错误处理装饰器"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        try:
            return f(*args, **kwargs)
        except Exception as e:
            return handle_exception(e)
    return decorated_function

def log_request():
    """记录请求信息（用于中间件）"""
    logger.info(f"请求: {request.method} {request.path} - IP: {request.remote_addr}")
    if request.method in ['POST', 'PUT'] and request.content_type == 'application/json':
        try:
            data = request.get_json(silent=True)
            if data:
                # 记录请求数据（排除敏感信息）
                safe_data = {k: ('[FILTERED]' if 'password' in k.lower() or 'token' in k.lower() else v) 
                            for k, v in data.items()}
                logger.debug(f"请求数据: {safe_data}")
        except:
            pass

def log_response(response):
    """记录响应信息（用于中间件）"""
    logger.info(f"响应: {request.method} {request.path} - 状态: {response.status_code}")
    return response

def setup_error_handlers(app):
    """设置Flask应用的错误处理器"""
    
    # 注册全局异常处理器
    @app.errorhandler(AppError)
    def handle_app_error(error):
        return error_response(error)
    
    @app.errorhandler(404)
    def handle_not_found(error):
        return error_response(NotFoundError("请求的资源不存在"))
    
    @app.errorhandler(405)
    def handle_method_not_allowed(error):
        return error_response(AppError("请求方法不允许", status_code=405, error_code='METHOD_NOT_ALLOWED'))
    
    @app.errorhandler(400)
    def handle_bad_request(error):
        return error_response(ValidationError("请求参数错误"))
    
    @app.errorhandler(500)
    def handle_internal_error(error):
        return handle_exception(error)
    
    # 添加请求/响应日志中间件
    @app.before_request
    def before_request():
        log_request()
    
    @app.after_request
    def after_request(response):
        return log_response(response)
    
    logger.info("错误处理器已设置完成")
