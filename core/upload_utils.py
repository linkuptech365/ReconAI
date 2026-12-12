"""
文件上传安全工具模块
提供安全的文件上传处理功能
"""
import os
import uuid
import shutil
from pathlib import Path
from werkzeug.utils import secure_filename
from .error_handling import FileUploadError, ValidationError

class UploadSecurity:
    """文件上传安全处理类"""
    
    # 允许的文件扩展名
    ALLOWED_EXTENSIONS = {'.xlsx', '.xls', '.csv'}
    
    # 最大文件大小 (10MB)
    MAX_FILE_SIZE = 10 * 1024 * 1024
    
    @staticmethod
    def is_allowed_file(filename):
        """检查文件扩展名是否允许"""
        if not filename:
            return False
        file_ext = Path(filename).suffix.lower()
        return file_ext in UploadSecurity.ALLOWED_EXTENSIONS
    
    @staticmethod
    def secure_filename(filename):
        """安全处理文件名，防止路径遍历攻击"""
        # 使用werkzeug的secure_filename
        safe_name = secure_filename(filename)
        if not safe_name or safe_name != filename:
            # 生成一个安全的随机文件名
            file_ext = Path(filename).suffix.lower()
            safe_name = f"{uuid.uuid4().hex}{file_ext}"
        return safe_name
    
    @staticmethod
    def validate_file_size(file):
        """验证文件大小"""
        # 保存文件位置以便获取大小
        file.seek(0, os.SEEK_END)
        file_size = file.tell()
        file.seek(0)  # 重置文件指针
        
        if file_size > UploadSecurity.MAX_FILE_SIZE:
            raise FileUploadError(
                f"文件大小超过限制: {file_size / 1024 / 1024:.2f}MB > {UploadSecurity.MAX_FILE_SIZE / 1024 / 1024}MB"
            )
        return file_size
    
    @staticmethod
    def validate_excel_file(filepath):
        """验证Excel文件是否有效"""
        import pandas as pd
        
        try:
            # 尝试读取文件头信息
            file_ext = Path(filepath).suffix.lower()
            engine = 'openpyxl' if file_ext == '.xlsx' else 'xlrd'
            
            with pd.ExcelFile(filepath, engine=engine) as xl:
                # 检查是否有工作表
                if len(xl.sheet_names) == 0:
                    raise FileUploadError("Excel文件不包含任何工作表")
                
                # 尝试读取第一个工作表的前几行
                try:
                    df = pd.read_excel(xl, sheet_name=0, nrows=5)
                    if df.empty:
                        raise FileUploadError("Excel工作表为空")
                except FileUploadError:
                    raise
                except Exception as e:
                    raise FileUploadError(f"无法读取Excel文件内容: {str(e)}")
                
                return True
        except Exception as e:
            if isinstance(e, FileUploadError):
                raise e
            raise FileUploadError(f"无效的Excel文件: {str(e)}")
    
    @staticmethod
    def create_upload_path(upload_folder, filename):
        """创建安全的文件上传路径"""
        # 确保上传目录存在
        os.makedirs(upload_folder, exist_ok=True)
        
        # 安全处理文件名
        safe_filename = UploadSecurity.secure_filename(filename)
        
        # 创建完整路径
        filepath = os.path.join(upload_folder, safe_filename)
        
        # 防止路径遍历
        upload_folder_abs = os.path.abspath(upload_folder)
        filepath_abs = os.path.abspath(filepath)
        
        if not filepath_abs.startswith(upload_folder_abs):
            raise FileUploadError("非法文件路径")
        
        return filepath, safe_filename
    
    @staticmethod
    def save_uploaded_file(file, upload_folder):
        """安全保存上传的文件"""
        if not file:
            raise ValidationError("未提供文件")
        
        # 验证文件扩展名
        if not UploadSecurity.is_allowed_file(file.filename):
            raise FileUploadError(
                f"不支持的文件格式，请上传以下格式的文件: {', '.join(UploadSecurity.ALLOWED_EXTENSIONS)}"
            )
        
        # 验证文件大小
        UploadSecurity.validate_file_size(file)
        
        # 创建安全的上传路径
        filepath, safe_filename = UploadSecurity.create_upload_path(upload_folder, file.filename)
        
        # 保存文件
        try:
            file.save(filepath)
        except Exception as e:
            raise FileUploadError(f"文件保存失败: {str(e)}")
        
        # 验证文件内容（如果是Excel文件）
        file_ext = Path(filepath).suffix.lower()
        if file_ext in {'.xlsx', '.xls'}:
            UploadSecurity.validate_excel_file(filepath)
        
        return filepath, safe_filename
    
    @staticmethod
    def cleanup_file(filepath):
        """清理临时文件"""
        if filepath and os.path.exists(filepath):
            try:
                os.remove(filepath)
            except:
                pass  # 忽略清理错误
    
    @staticmethod
    def cleanup_folder(folder_path, max_age_hours=24):
        """清理上传文件夹中的旧文件"""
        import time
        
        if not os.path.exists(folder_path):
            return
        
        current_time = time.time()
        max_age_seconds = max_age_hours * 3600
        
        for filename in os.listdir(folder_path):
            filepath = os.path.join(folder_path, filename)
            try:
                if os.path.isfile(filepath):
                    file_age = current_time - os.path.getmtime(filepath)
                    if file_age > max_age_seconds:
                        os.remove(filepath)
            except:
                pass  # 忽略清理错误
