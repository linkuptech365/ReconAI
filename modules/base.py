"""
基础功能模块
包含数据加载、卡片创建、磁吸匹配等核心功能
"""

import os
from flask import Blueprint

class BaseModule:
    """基础功能模块"""
    
    def __init__(self):
        self.name = "base"
        self.description = "基础功能：数据加载、卡片创建、磁吸匹配"
        self.version = "1.0"
        
    def initialize(self, app=None, api_bp=None):
        """初始化模块"""
        print(f"初始化基础功能模块: {self.name}")
        
        # 注册API路由（如果需要）
        if api_bp:
            self.register_api_routes(api_bp)
            
        # 注册模板上下文（如果需要）
        if app:
            self.register_template_context(app)
            
    def register_api_routes(self, api_bp):
        """注册API路由"""
        # 基础功能通常使用现有的API路由
        # 这里可以添加模块特定的API路由
        pass
        
    def register_template_context(self, app):
        """注册模板上下文"""
        # 添加模块配置到模板上下文
        @app.context_processor
        def inject_base_module():
            return {
                'base_module_enabled': True,
                'base_module_name': self.name,
                'base_module_version': self.version
            }
            
    def get_js_code(self) -> str:
        """返回模块的JavaScript代码"""
        js_code = """
    // --- 🏆 基础功能：核心提取引擎 ---
    function getCardIdentity(item, invMode, type) {
        const safeGet = (val) => {
            if (val === null || val === undefined || val === 'nan' || val === 'null' || val === 'None') return null;
            return val;
        };
        
        let name = safeGet(item._company_name);
        let amt = safeGet(item._amount);

        if (!name) {
            const keys = Object.keys(item);
            const kw = (type === 'inv') ? 
                (invMode === 'in_invoice' ? ['销方', '销售方', '供应商', '开票单位'] : ['购方', '购买方', '客户']) :
                ['对方户名', '户名', '单位名称', '结算对象', '摘要'];
            const f = keys.find(k => kw.some(w => k.includes(w)));
            name = f ? item[f] : "未知单位";
        }

        if (!amt) {
            const keys = Object.keys(item);
            const f = keys.find(k => ['金额', '合计', '价税合计', '借方', '贷方', '收'].some(w => k.includes(w)));
            amt = f ? item[f] : 0;
        }

        const finalName = (name || "未知单位").toString().trim();
        const finalAmt = parseFloat((amt || 0).toString().replace(/,/g, '')) || 0;

        return { name: finalName, amount: finalAmt };
    }

    // 基础卡片创建函数
    function createCard(data, type, x, y, invMode) {
        const div = document.createElement('div');
        div.className = `card ${type}-card`;
        div.style.left = x + 'px'; div.style.top = y + 'px';
        // 保存原始位置，用于分离后重置
        div.dataset.originalLeft = x + 'px';
        div.dataset.originalTop = y + 'px';
        div.dataset.id = data.id; div.dataset.type = type;
        const info = getCardIdentity(data, invMode, type);
        div.dataset.amount = info.amount.toFixed(2);
        div.dataset.name = info.name;
        
        // 构建卡片内容
        let cardContent = `
            <div class="simplified" style="font-weight:bold; border-bottom:1px solid #eee; padding-bottom:5px; margin-bottom:5px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;" title="${info.name}">🏢 ${info.name}</div>`;
        
        if (type === 'bank') {
            // 银行卡片：显示日期、摘要、对方户名等
            const date = data.交易时间 || data.日期 || "-";
            const summary = (data.摘要 || data.备注 || "").substring(0, 30);
            const counterparty = data.对方户名 || data.户名 || "-";
            cardContent += `
                <div class="simplified" style="font-size:11px; color:#666; margin-bottom:3px;">📅 ${date}</div>
                <div class="simplified" style="font-size:11px; color:#666; margin-bottom:3px;">📝 ${summary}</div>
                <div class="simplified" style="font-size:11px; color:#666; margin-bottom:3px;">👤 ${counterparty}</div>`;
        } else {
            // 发票卡片：显示发票号、开票日期、税额等
            const invoiceNo = data.发票号码 || data.发票号 || "-";
            const invoiceDate = data.开票日期 || data.日期 || "-";
            const tax = data.税额 || data.税率 || "-";
            cardContent += `
                <div class="simplified" style="font-size:11px; color:#666; margin-bottom:3px;">🧾 ${invoiceNo}</div>
                <div class="simplified" style="font-size:11px; color:#666; margin-bottom:3px;">📅 ${invoiceDate}</div>
                <div class="simplified" style="font-size:11px; color:#666; margin-bottom:3px;">💰 税额: ${tax}</div>`;
        }
        
        // 金额显示
        cardContent += `
            <div class="amount" style="font-weight:bold; font-size:16px; color:#dc3545; margin-top:5px;">¥ ${info.amount.toFixed(2)}</div>`;
        
        div.innerHTML = cardContent;
        return div;
    }

    // 数据加载函数
    function loadData(targetTable) {
        console.log('加载数据:', targetTable);
        // 构建匹配API URL，包含模式参数
        const url = `/api/get_data/${targetTable}`;
        
        fetch(url)
            .then(res => res.json())
            .then(data => {
                console.log('收到数据:', data.length, '条记录');
                drawSuggestions(data, targetTable);
            })
            .catch(err => {
                console.error('加载数据失败:', err);
            });
    }

    // 绘制建议卡片
    function drawSuggestions(data, targetTable) {
        const canvas = document.getElementById('canvas');
        if (!canvas) return;
        
        // 清空现有卡片（除了已匹配的）
        const existingCards = canvas.querySelectorAll('.card');
        existingCards.forEach(card => {
            if (!card.classList.contains('matched')) {
                card.remove();
            }
        });
        
        // 确定模式
        let invMode = 'in_invoice';
        if (targetTable === 'out_invoice') {
            invMode = 'out_invoice';
        }
        
        // 创建新卡片
        data.forEach((item, i) => {
            const x = 50 + (i % 5) * 300;
            const y = 50 + Math.floor(i / 5) * 150;
            const type = targetTable.includes('invoice') ? 'inv' : 'bank';
            const card = createCard(item, type, x, y, invMode);
            canvas.appendChild(card);
            
            // 添加拖拽事件
            card.onmousedown = (e) => {
                activeCard = card;
                offsetX = e.clientX - card.offsetLeft;
                offsetY = e.clientY - card.offsetTop;
                card.style.zIndex = 1000;
            };
        });
    }

    // 磁吸感应逻辑
    document.onmousemove = (e) => {
        if (!activeCard) return;
        activeCard.style.left = (e.clientX - offsetX) + 'px';
        activeCard.style.top = (e.clientY - offsetY) + 'px';
        
        // 磁吸感应逻辑
        const targets = document.querySelectorAll(activeCard.dataset.type === 'bank' ? '.inv-card' : '.bank-card');
        targets.forEach(t => {
            const dist = Math.sqrt(Math.pow(activeCard.offsetLeft - t.offsetLeft, 2) + Math.pow(activeCard.offsetTop - t.offsetTop, 2));
            if (dist < SNAP_THRESHOLD) { t.classList.add('snapping'); }
            else t.classList.remove('snapping');
        });
    };

    document.onmouseup = (e) => {
        if (!activeCard) return;
        activeCard.style.zIndex = 10;
        
        // 磁吸匹配逻辑
        const targets = document.querySelectorAll(activeCard.dataset.type === 'bank' ? '.inv-card' : '.bank-card');
        let closest = null;
        let minDist = SNAP_THRESHOLD;
        
        targets.forEach(t => {
            const dist = Math.sqrt(Math.pow(activeCard.offsetLeft - t.offsetLeft, 2) + Math.pow(activeCard.offsetTop - t.offsetTop, 2));
            if (dist < minDist) {
                minDist = dist;
                closest = t;
            }
        });
        
        if (closest) {
            console.log('磁吸匹配成功');
            // 基础匹配逻辑 - 其他模块可以扩展
        }
        
        activeCard = null;
    };
        """
        return js_code
    
    def get_css_code(self) -> str:
        """返回模块的CSS代码"""
        css_code = """/* 基础功能CSS样式 */
.card {
    position: absolute;
    width: 280px;
    min-height: 120px;
    background: white;
    border: 1px solid #dee2e6;
    border-radius: 12px;
    padding: 15px;
    box-shadow: 0 4px 12px rgba(0,0,0,0.08);
    cursor: move;
    z-index: 10;
    transition: box-shadow 0.2s, transform 0.2s;
    font-family: 'Segoe UI', 'Microsoft YaHei', sans-serif;
    font-size: 13px;
    overflow: hidden;
    user-select: none;
}

.inv-card {
    border-left: 5px solid #28a745;
}

.bank-card {
    border-left: 5px solid #007bff;
}

.card:hover {
    box-shadow: 0 8px 20px rgba(0,0,0,0.12);
    transform: translateY(-2px);
}

.card-header {
    font-weight: bold;
    font-size: 14px;
    margin-bottom: 8px;
    color: #333;
    border-bottom: 1px solid #eee;
    padding-bottom: 5px;
}

.card-content {
    font-size: 12px;
    color: #666;
    line-height: 1.4;
}

.amount {
    font-weight: bold;
    font-size: 16px;
    color: #dc3545;
    margin-top: 5px;
}

.snapping {
    border: 3px solid #198754 !important;
    box-shadow: 0 0 25px rgba(25,135,84,0.5) !important;
    transform: scale(1.05);
    z-index: 500;
}
"""
        return css_code
    
    def get_html_code(self) -> str:
        """返回模块的HTML代码"""
        # 基础功能通常不需要额外的HTML结构
        return ""
    
    def get_required_globals(self) -> dict:
        """返回模块需要的全局变量和事件处理器"""
        return {
            'variables': {
                'SNAP_THRESHOLD': 100,
                'activeCard': None,
                'offsetX': 0,
                'offsetY': 0
            },
            'event_handlers': {}
        }