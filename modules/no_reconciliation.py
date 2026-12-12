"""
不对账功能模块
负责不对账清单的管理功能
"""

class NoReconciliationModule:
    """不对账功能模块"""
    
    def __init__(self):
        self.name = "no_reconciliation"
        self.description = "不对账功能：不对账清单管理"
        self.version = "1.0"
        
    def initialize(self, app=None, api_bp=None):
        """初始化模块"""
        print(f"初始化不对账功能模块: {self.name}")
        
        # 注册API路由（如果需要）
        if api_bp:
            self.register_api_routes(api_bp)
            
        # 注册模板上下文（如果需要）
        if app:
            self.register_template_context(app)
            
    def register_api_routes(self, api_bp):
        """注册API路由"""
        # 不对账功能使用现有的API路由
        pass
        
    def register_template_context(self, app):
        """注册模板上下文"""
        @app.context_processor
        def inject_no_reconciliation_module():
            return {
                'no_reconciliation_module_enabled': True,
                'no_reconciliation_module_name': self.name,
                'no_reconciliation_module_version': self.version
            }
            
    def get_js_code(self) -> str:
        """返回模块的JavaScript代码"""
        js_code = """
    // --- 不对账功能 ---
    
    // 添加记录到不对账清单
    async function addToNoReconciliation(button, recordType, recordId, sourceTable) {
        // 立即隐藏卡片
        const card = button.closest('.card');
        if (card) {
            card.style.display = 'none';
        }
        
        // 发送API请求
        try {
            const response = await fetch('/api/add_no_reconciliation', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({
                    record_type: recordType,
                    record_id: recordId,
                    source_table: sourceTable,
                    mode: currentTargetTable === 'in_invoice' ? 'in' : 'out'
                })
            });
            
            const result = await response.json();
            if (result.success) {
                console.log(`✅ 已添加到不对账清单: ${recordType} ID ${recordId}`);
                
                // 重新加载不对账清单
                loadNoReconciliationList();
                
                // 触发卡片自动向上排列
                triggerCardAutoArrange();
            } else {
                console.error('添加到不对账清单失败:', result.message);
                // 如果失败，重新显示卡片
                if (card) {
                    card.style.display = 'block';
                }
            }
        } catch (error) {
            console.error('添加到不对账清单请求失败:', error);
            // 如果失败，重新显示卡片
            if (card) {
                card.style.display = 'block';
            }
        }
    }
    
    // 从不对账清单移除记录
    async function removeFromNoReconciliation(recordType, recordId, sourceTable) {
        try {
            const response = await fetch('/api/remove_no_reconciliation', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({
                    record_type: recordType,
                    record_id: recordId,
                    source_table: sourceTable
                })
            });
            
            const result = await response.json();
            if (result.success) {
                console.log(`✅ 已从不对账清单移除: ${recordType} ID ${recordId}`);
                
                // 重新加载不对账清单
                loadNoReconciliationList();
                
                // 重新加载数据，使卡片重新出现
                if (typeof loadData === 'function') {
                    loadData(currentTargetTable);
                }
            } else {
                console.error('从不对账清单移除失败:', result.message);
            }
        } catch (error) {
            console.error('从不对账清单移除请求失败:', error);
        }
    }
    
    // 加载不对账清单
    async function loadNoReconciliationList() {
        const container = document.getElementById('no-reconciliation-list');
        if (!container) return;
        
        try {
            // 根据当前模式获取不对账清单
            const mode = currentTargetTable === 'in_invoice' ? 'in' : 'out';
            const response = await fetch(`/api/get_no_reconciliation_list?mode=${mode}`);
            const result = await response.json();
            
            if (result.success) {
                container.innerHTML = '';
                const records = result.data || [];
                
                if (records.length === 0) {
                    container.innerHTML = '<div style="color: #666; font-style: italic; padding: 20px; text-align: center;">暂无不对账记录</div>';
                    return;
                }
                
                records.forEach(record => {
                    const item = document.createElement('div');
                    item.className = 'no-reconciliation-item';
                    
                    const recordTypeText = record.record_type === 'bank' ? '银行流水' : '发票';
                    const date = record.date || '-';
                    const name = record.name || '未知';
                    const amount = record.amount ? '¥' + parseFloat(record.amount).toFixed(2) : '-';
                    
                    item.innerHTML = `
                        <div style="flex-grow: 1;">
                            <div style="font-weight: bold; color: #1a2a3a; margin-bottom: 5px;">
                                <span style="background: #6c757d; color: white; padding: 2px 6px; border-radius: 3px; font-size: 11px; margin-right: 8px;">${recordTypeText}</span>
                                ${name}
                            </div>
                            <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 5px; font-size: 12px;">
                                <div><span style="color: #666;">日期:</span> ${date}</div>
                                <div><span style="color: #666;">金额:</span> ${amount}</div>
                                <div><span style="color: #666;">详情:</span> ${record.detail || '-'}</div>
                                <div><span style="color: #666;">ID:</span> ${record.record_id}</div>
                            </div>
                        </div>
                        <button class="btn-restore" onclick="removeFromNoReconciliation('${record.record_type}', ${record.record_id}, '${record.source_table}')" style="background: #28a745; color: white; border: none; border-radius: 4px; padding: 4px 8px; cursor: pointer; font-size: 12px;">恢复</button>
                    `;
                    
                    container.appendChild(item);
                });
            }
        } catch (error) {
            console.error('加载不对账清单失败:', error);
            container.innerHTML = '<div style="color: #dc3545; padding: 20px; text-align: center;">加载不对账清单失败</div>';
        }
    }
    
    // 卡片自动向上排列
    function triggerCardAutoArrange() {
        // 延迟执行，确保DOM更新完成
        setTimeout(() => {
            const cards = document.querySelectorAll('.card:not([style*="display: none"])');
            let topPosition = 100;
            
            cards.forEach((card, index) => {
                if (card.style.display !== 'none') {
                    // 银行卡片在左侧，发票卡片在右侧
                    const isBank = card.classList.contains('bank-card');
                    const left = isBank ? 100 : (window.innerWidth - 420);
                    
                    card.style.top = topPosition + 'px';
                    card.style.left = left + 'px';
                    
                    topPosition += 180;
                }
            });
            
            // 更新画布高度
            const canvas = document.getElementById('canvas');
            if (canvas) {
                canvas.style.height = (topPosition + 200) + 'px';
            }
        }, 100);
    }
    
    // 初始化不对账功能
    function initNoReconciliation() {
        // 延迟加载不对账清单，确保DOM已完全加载
        setTimeout(loadNoReconciliationList, 500);
    }
        """
        return js_code
        
    def get_css_code(self) -> str:
        """返回模块的CSS代码"""
        css_code = """
    /* 不对账清单样式 */
    .no-reconciliation-container {
        margin-top: 30px;
        border-top: 2px solid #f0f0f0;
        padding-top: 20px;
    }
    
    .no-reconciliation-header {
        font-size: 16px;
        font-weight: bold;
        color: #333;
        margin-bottom: 15px;
        display: flex;
        justify-content: space-between;
        align-items: center;
    }
    
    .no-reconciliation-list {
        max-height: 400px;
        overflow-y: auto;
        border: 1px solid #dee2e6;
        border-radius: 8px;
        padding: 10px;
        background: #f8f9fa;
    }
    
    .no-reconciliation-item {
        background: white;
        border: 1px solid #dee2e6;
        border-radius: 6px;
        padding: 12px;
        margin-bottom: 10px;
        display: flex;
        justify-content: space-between;
        align-items: flex-start;
    }
    
    .no-reconciliation-item:hover {
        background: #f8f9fa;
    }
    
    .btn-restore {
        background: #28a745;
        color: white;
        border: none;
        border-radius: 4px;
        padding: 4px 8px;
        cursor: pointer;
        font-size: 12px;
    }
    
    .btn-restore:hover {
        background: #218838;
    }
    
    /* 不对账按钮样式 */
    .btn-no-reconciliation {
        font-size: 10px;
        padding: 2px 6px;
        background: #f8f9fa;
        border: 1px solid #ddd;
        border-radius: 3px;
        cursor: pointer;
        color: #666;
    }
    
    .btn-no-reconciliation:hover {
        background: #e9ecef;
        border-color: #ccc;
    }
        """
        return css_code
        
    def get_html_code(self) -> str:
        """返回模块的HTML代码"""
        html_code = """
    <!-- 不对账清单区域 -->
    <div id="no-reconciliation-container" class="no-reconciliation-container">
        <div class="no-reconciliation-header">
            <span>📋 不对账清单</span>
            <span id="no-reconciliation-count" style="font-size: 12px; color: #666;">0 条记录</span>
        </div>
        <div id="no-reconciliation-list" class="no-reconciliation-list">
            <!-- 不对账记录将动态加载到这里 -->
        </div>
    </div>
        """
        return html_code
        
    def get_required_globals(self) -> dict:
        """返回模块需要的全局变量"""
        return {
            'variables': {
                'noReconciliationRecords': []
            },
            'event_handlers': {
                'DOMContentLoaded': """
        initNoReconciliation();
                """
            }
        }