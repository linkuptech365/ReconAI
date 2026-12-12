"""
干净发行包构建脚本。

用法:
    python build_release.py              # 生成 dist/finance_web_release_<时间戳>/ 与同名 .zip
    python build_release.py --no-zip     # 只生成目录，不打 zip
    python build_release.py --name acme  # 自定义发行包名称前缀

只读取源码目录，绝不改动 data/、backups/、config.yaml 等本地生产数据。
发行包不含任何数据库文件、备份、上传文件、本地配置和开发调试脚本；
新客户首次启动时会自动在 data/ 下创建全新数据库 finance.db。
"""
import argparse
import fnmatch
import os
import re
import shutil
import sys
import zipfile
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DIST_DIR = os.path.join(BASE_DIR, 'dist')

# 以下目录/文件（相对仓库根目录的路径，/ 分隔）整体不进入发行包
EXCLUDE_PATHS = {
    '.git',
    '.github',
    '.vscode',
    '.idea',
    'dist',
    'backups',
    'uploads',
    'logs',
    'data',            # 含生产库、基线 SQL（带客户户名/账号）、一次性建库脚本；发行包只放空 data/
    'docs',            # 内部设计与版本记录
    'scripts',         # 一次性迁移/排查脚本，运行时不引用
    'finance',
    'config.yaml',     # 本地部署配置，含路径/密钥
    'app.log',
    'package-lock.json',
    'static/verify_all_fixes.html',
}

# 按文件名/目录名匹配（任意层级）
EXCLUDE_NAME_PATTERNS = [
    '__pycache__', '*.pyc', '*.pyo',
    '*.db', '*.db-wal', '*.db-shm', '*.db-journal', '*.sqlite', '*.sqlite3',
    '*.bak', '*.backup', '*.log', '*.tmp', '*.temp',
    '.secret_key', '.env', '.DS_Store', 'Thumbs.db',
    'test_*.py', 'test_*.html',
]

# 仓库根目录下的开发/排查脚本与内部笔记（只匹配根目录）
EXCLUDE_ROOT_PATTERNS = [
    'check_*.py', 'simulate_*.py', 'find_*.py', 'simple_test_reset.py',
    'reset_database.py',   # 会清空数据库，不随包交付
    'fix_db_permission.py',
    '彻底乱套备查.py',
    '*_report.md',
    'GitHub*.md', '拉取GitHub分支指导.md', '数据导入指导.md',
]

# 发行包里必须存在的文件，缺失则中止
REQUIRED_FILES = [
    'app.py', 'config.py', 'config.example.yaml', 'requirements.txt',
    'Dockerfile', 'docker-compose.yml', 'install_service.bat', 'uninstall_service.bat',
    'core/backup_manager.py', 'core/import_profiles.py',
]

# 发行包里严禁出现的文件后缀
FORBIDDEN_SUFFIXES = ('.db', '.sqlite', '.sqlite3', '.db-wal', '.db-shm')

# 扫描发行包里残留的客户特定字样，仅告警，不阻断。
# 字样清单放在本地 config.yaml 的 release.customer_markers（该文件不入库），源码里不写任何客户名。
def _load_customer_markers():
    try:
        from config import get_config
        raw = get_config('release', 'customer_markers', default=[])
    except Exception:
        return []
    return [str(m) for m in raw if str(m).strip()] if isinstance(raw, list) else []


CUSTOMER_MARKERS = _load_customer_markers()
SCAN_SUFFIXES = ('.py', '.html', '.js', '.yaml', '.yml', '.bat', '.txt')


def _is_excluded(rel_path):
    rel = rel_path.replace(os.sep, '/')
    if rel in EXCLUDE_PATHS:
        return True
    parts = rel.split('/')
    if any(p in EXCLUDE_PATHS for p in parts[:1]):
        return True
    name = parts[-1]
    if any(fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(p, pat)
           for pat in EXCLUDE_NAME_PATTERNS for p in parts):
        return True
    if len(parts) == 1 and any(fnmatch.fnmatch(name, pat) for pat in EXCLUDE_ROOT_PATTERNS):
        return True
    return False


def collect_files():
    files = []
    for root, dirs, names in os.walk(BASE_DIR):
        rel_root = os.path.relpath(root, BASE_DIR)
        rel_root = '' if rel_root == '.' else rel_root
        dirs[:] = [d for d in dirs if not _is_excluded(os.path.join(rel_root, d))]
        for name in names:
            rel = os.path.join(rel_root, name)
            if not _is_excluded(rel):
                files.append(rel)
    return sorted(files)


def copy_release(files, target_dir):
    for rel in files:
        dst = os.path.join(target_dir, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(os.path.join(BASE_DIR, rel), dst)
    # 空目录占位：首次启动会在此创建新库、备份和上传目录
    for keep in ('data', 'backups', 'uploads', 'config'):
        os.makedirs(os.path.join(target_dir, keep), exist_ok=True)
        with open(os.path.join(target_dir, keep, '.gitkeep'), 'w', encoding='utf-8'):
            pass


def verify_release(target_dir):
    """返回 (errors, warnings)。errors 非空则发行包不可交付。"""
    errors, warnings = [], []
    for rel in REQUIRED_FILES:
        if not os.path.isfile(os.path.join(target_dir, rel)):
            errors.append(f'缺少必需文件: {rel}')

    marker_re = re.compile('|'.join(re.escape(m) for m in CUSTOMER_MARKERS), re.IGNORECASE)
    hits = {}
    for root, _dirs, names in os.walk(target_dir):
        for name in names:
            path = os.path.join(root, name)
            rel = os.path.relpath(path, target_dir).replace(os.sep, '/')
            if name.lower().endswith(FORBIDDEN_SUFFIXES):
                errors.append(f'发行包含数据库文件: {rel}')
            if name == 'config.yaml':
                errors.append(f'发行包含本地配置: {rel}')
            if name.lower().endswith(SCAN_SUFFIXES):
                try:
                    with open(path, 'r', encoding='utf-8', errors='ignore') as f:
                        count = len(marker_re.findall(f.read()))
                except OSError:
                    continue
                if count:
                    hits[rel] = count
    if hits:
        top = sorted(hits.items(), key=lambda kv: -kv[1])[:15]
        warnings.append('以下文件仍含客户特定字样（多为老业务兼容逻辑/示例配置，请人工确认）:\n'
                        + '\n'.join(f'    {rel}: {n} 处' for rel, n in top))
    return errors, warnings


def make_zip(src_dir, zip_path):
    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
        base = os.path.dirname(src_dir)
        for root, _dirs, names in os.walk(src_dir):
            for name in names:
                full = os.path.join(root, name)
                zf.write(full, os.path.relpath(full, base))


def main():
    parser = argparse.ArgumentParser(description='构建干净发行包')
    parser.add_argument('--name', default='finance_web_release', help='发行包名称前缀')
    parser.add_argument('--no-zip', action='store_true', help='只生成目录，不打 zip')
    args = parser.parse_args()

    stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    release_name = f'{args.name}_{stamp}'
    target_dir = os.path.join(DIST_DIR, release_name)
    if os.path.exists(target_dir):
        print(f'目标目录已存在: {target_dir}')
        return 1

    files = collect_files()
    print(f'收集到 {len(files)} 个文件，开始复制到 {target_dir}')
    copy_release(files, target_dir)

    errors, warnings = verify_release(target_dir)
    for w in warnings:
        print(f'[警告] {w}')
    if errors:
        for e in errors:
            print(f'[错误] {e}')
        shutil.rmtree(target_dir, ignore_errors=True)
        print('发行包校验失败，已清理半成品。')
        return 1

    print(f'[完成] 发行目录: {target_dir}')
    if not args.no_zip:
        zip_path = target_dir + '.zip'
        make_zip(target_dir, zip_path)
        print(f'[完成] 压缩包: {zip_path}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
