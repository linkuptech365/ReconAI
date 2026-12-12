"""
模式分离模块
负责进项/销项模式的分离功能
"""

class ModeSeparationModule:
    """模式分离模块"""
    
    def __init__(self):
        self.name = "mode_separation"
        self.description = "模式分离：进项/销项模式切换和过滤"
        self.version = "1.0"
        
    def initialize(self, app=None, api_bp=None):
        """初始化模块"""
        print(f"初始化模式分离模块: {self.name}")
        
        # 注册API路由（如果需要）
        if api_bp:
            self.register_api_routes(api_bp)
            
        # 注册模板上下文（如果需要）
        if app:
            self.register_template_context(app)
            
    def register_api_routes(self, api_bp):
        """注册API路由"""
        # 模式分离功能使用现有的API路由，但可以添加模块特定的路由
        pass
        
    def register_template_context(self, app):
        """注册模板上下文"""
        @app.context_processor
        def inject_mode_module():
            return {
                'mode_module_enabled': True,
                'mode_module_name': self.name,
                'mode_module_version': self.version
            }
            
    def get_js_code(self) -> str:
        """返回模块的JavaScript代码"""
        js_code = """
    // --- 模式分离功能 ---
    
    // 模式切换函数
    function switchMode(mode) {
        if (mode === 'in') {
            document.getElementById('btn-in').classList.add('active');
            document.getElementById('btn-out').classList.remove('active');
            loadData('in_invoice');
        } else if (mode === 'out') {
            document.getElementById('btn-in').classList.remove('active');
            document.getElementById('btn-out').classList.add('active');
            loadData('out_invoice');
        }
        
        // 更新页面标题
        const modeText = mode === 'in' ? '进项' : '销项';
        document.title = `智能对账系统 - ${modeText}模式`;
        
        console.log(`切换到${modeText}模式`);
    }
    
    // 增强的loadData函数，支持模式过滤
    function enhancedLoadData(targetTable) {
        // 调用基础loadData函数
        if (typeof loadData === 'function') {
            return loadData(targetTable);
        }
        
        // 如果基础函数不存在，使用备用实现
        console.warn('基础loadData函数未找到，使用备用实现');
        return Promise.resolve();
    }
    
    // 模式特定的卡片过滤
    function filterCardsByMode(cards, mode) {
        if (mode === 'in') {
            // 进项模式：过滤出项/支出/借方的银行记录
            return cards.filter(card => {
                const direction = card._direction || '';
                return direction.includes('出') || direction.includes('支') || direction.includes('借');
            });
        } else if (mode === 'out') {
            // 销项模式：过滤入项/收入/贷方的银行记录
            return cards.filter(card => {
                const direction = card._direction || '';
                return direction.includes('入') || direction.includes('收') || direction.includes('贷');
            });
        }
        return cards;
    }
    
    // 初始化模式切换按钮
    function initModeButtons() {
        const btnIn = document.getElementById('btn-in');
        const btnOut = document.getElementById('btn-out');
        
        if (btnIn && btnOut) {
            btnIn.addEventListener('click', () => switchMode('in'));
            btnOut.addEventListener('click', () => switchMode('out'));
            
            // 默认激活进项模式
            btnIn.classList.add('active');
        }
    }
    
    // 页面加载时初始化模式
    function initModeOnLoad() {
        // 检查URL参数
        const urlParams = new URLSearchParams(window.location.search);
        const modeParam = urlParams.get('mode');
        
        if (modeParam === 'out') {
            switchMode('out');
        } else {
            switchMode('in'); // 默认进项模式
        }
    }
        """
        return js_code
        
    def get_css_code(self) -> str:
        """返回模块的CSS代码"""
        css_code = """
    /* 模式切换按钮样式 */
    .mode-switcher {
        display: flex;
        gap: 10px;
        margin-bottom: 20px;
    }
    
    .mode-btn {
        padding: 8px 20px;
        border: 2px solid #007bff;
        background: white;
        color: #007bff;
        border-radius: 6px;
        cursor: pointer;
        font-weight: bold;
        transition: all 0.2s;
    }
    
    .mode-btn:hover {
        background: #f8f9fa;
        transform: translateY(-2px);
    }
    
    .mode-btn.active {
        background: #007bff;
        color: white;
    }
    
    .mode-btn.inactive {
        opacity: 0.7;
    }
    
    /* 模式指示器 */
    .mode-indicator {
        display: inline-block;
        padding: 4px 10px;
        border-radius: 12px;
        font-size: 12px;
        font-weight: bold;
        margin-left: 10px;
    }
    
    .mode-indicator.in {
        background: #28a745;
        color: white;
    }
    
    .mode-indicator.out {
        background: #dc3545;
        color: white;
    }
    
    /* 模式特定的卡片样式 */
    .card.in-mode {
        border-right: 3px solid #28a745;
    }
    
    .card.out-mode {
        border-right: 3px solid #dc3545;
    }
        """
        return css_code
        
    def get_html_code(self) -> str:
        """返回模块的HTML代码"""
        html_code = """
    <!-- 模式切换器 -->
    <div class="mode-switcher">
        <button id="btn-in" class="mode-btn">进项模式</button>
        <button id="btn-out" class="mode-btn">销项模式</button>
    </div>
    
    <!-- 模式指示器（可选） -->
    <div style="margin-bottom: 15px; font-size: 14px; color: #666;">
        当前模式: <span id="current-mode" class="mode-indicator in">进项</span>
    </div>
        """
        return html_code
        
    def get_required_globals(self) -> dict:
        """返回模块需要的全局变量"""
        return {
            'variables': {
                'currentMode': 'in'  # 'in' 或 'out'
            },
            'event_handlers': {
                'DOMContentLoaded': """
        initModeButtons();
        initModeOnLoad();
                """
            }
        }