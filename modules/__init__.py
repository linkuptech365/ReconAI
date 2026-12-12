"""
模块化功能系统
将不同功能拆分为独立模块，可以随时启用或禁用
"""

import importlib
import os
from typing import Dict, List, Any

class ModuleManager:
    """模块管理器"""
    
    def __init__(self):
        self.modules: Dict[str, Any] = {}
        self.enabled_modules: List[str] = []
        
    def register_module(self, name: str, module_class):
        """注册模块"""
        self.modules[name] = module_class
        
    def enable_module(self, name: str):
        """启用模块"""
        if name in self.modules and name not in self.enabled_modules:
            self.enabled_modules.append(name)
            
    def disable_module(self, name: str):
        """禁用模块"""
        if name in self.enabled_modules:
            self.enabled_modules.remove(name)
            
    def is_enabled(self, name: str) -> bool:
        """检查模块是否启用"""
        return name in self.enabled_modules
        
    def get_enabled_modules(self) -> List[str]:
        """获取所有启用的模块"""
        return self.enabled_modules.copy()
        
    def load_module_config(self, config_path: str = None):
        """从配置文件加载模块配置"""
        # 默认配置：启用所有模块
        default_config = {
            'enabled_modules': [
                'base',
                'mode_separation',
                'no_reconciliation',
                'multi_card',
                'enhanced_cards',
                'card_merge'
            ]
        }
        
        # 这里可以添加从文件加载配置的逻辑
        # 暂时使用默认配置
        for module_name in default_config['enabled_modules']:
            self.enable_module(module_name)
            
    def initialize_modules(self, app=None, api_bp=None):
        """初始化所有启用的模块"""
        initialized = []
        
        for module_name in self.enabled_modules:
            if module_name in self.modules:
                try:
                    module = self.modules[module_name]()
                    if hasattr(module, 'initialize'):
                        module.initialize(app=app, api_bp=api_bp)
                    initialized.append(module_name)
                    print(f"[OK] 模块 '{module_name}' 已初始化")
                except Exception as e:
                    print(f"[ERROR] 模块 '{module_name}' 初始化失败: {e}")
                    
        return initialized

# 创建全局模块管理器实例
module_manager = ModuleManager()

# 注册所有可用模块
from .base import BaseModule
from .mode_separation import ModeSeparationModule
from .no_reconciliation import NoReconciliationModule
from .multi_card import MultiCardModule
from .enhanced_cards import EnhancedCardsModule
from .card_merge import CardMergeModule

module_manager.register_module('base', BaseModule)
module_manager.register_module('mode_separation', ModeSeparationModule)
module_manager.register_module('no_reconciliation', NoReconciliationModule)
module_manager.register_module('multi_card', MultiCardModule)
module_manager.register_module('enhanced_cards', EnhancedCardsModule)
module_manager.register_module('card_merge', CardMergeModule)

# 默认启用所有模块
module_manager.load_module_config()