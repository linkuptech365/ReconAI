"""
增强卡片功能模块
包含卡片缩小、剩余金额显示等增强功能
"""

class EnhancedCardsModule:
    """增强卡片功能模块"""
    
    def __init__(self):
        self.name = "enhanced_cards"
        self.description = "增强卡片功能：卡片缩小、剩余金额显示等"
        self.version = "1.0"
        
    def initialize(self, app=None, api_bp=None):
        """初始化模块"""
        print(f"初始化增强卡片功能模块: {self.name}")
        
        # 注册API路由（如果需要）
        if api_bp:
            self.register_api_routes(api_bp)
            
        # 注册模板上下文（如果需要）
        if app:
            self.register_template_context(app)
            
    def register_api_routes(self, api_bp):
        """注册API路由"""
        # 增强卡片功能不需要额外的API路由
        pass
        
    def register_template_context(self, app):
        """注册模板上下文"""
        @app.context_processor
        def inject_enhanced_cards_module():
            return {
                'enhanced_cards_module_enabled': True,
                'enhanced_cards_module_name': self.name,
                'enhanced_cards_module_version': self.version
            }
            
    def get_js_code(self) -> str:
        """返回模块的JavaScript代码"""
        js_code = """
    // --- 增强卡片功能 ---
    
    // 增强的卡片创建函数
    function enhancedCreateCard(data, type, x, y, invMode) {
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
        
        // 构建卡片内容 - 添加简化显示所需的类名
        let cardContent = `
            <div class="simplified" style="font-weight:bold; border-bottom:1px solid #eee; padding-bottom:5px; margin-bottom:5px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;" title="${info.name}">🏢 ${info.name}</div>`;
        
        if (type === 'bank') {
            // 银行卡片：显示日期、摘要、对方户名等
            const date = data.交易时间 || data.日期 || "-";
            const summary = (data.摘要 || data.备注 || "").substring(0, 30);
            const counterparty = data.对方户名 || "-";
            
            cardContent += `
                <div class="simplified" style="font-size:11px; color:#666; line-height:1.3; margin-bottom:5px;">
                    <div>📅 ${date}</div>
                    <div>📝 ${summary}</div>
                    <div>👤 ${counterparty}</div>
                </div>`;
        } else {
            // 发票卡片：显示产品名称、规格、数量、单价等
            const productName = data.货物或应税劳务名称 || data.产品名称 || "-";
            const specification = data.规格型号 || "-";
            const quantity = data.数量 || 0;
            const unitPrice = data.单价 || 1.00;
            const invoiceDate = data.开票日期 || data.日期 || "-";
            
            cardContent += `
                <div class="simplified" style="font-size:11px; color:#666; line-height:1.3; margin-bottom:5px;">
                    <div>📅 ${invoiceDate}</div>
                    <div>📦 ${productName}</div>
                    <div>📏 规格: ${specification}</div>
                    <div>🔢 数量: ${quantity} × ¥${parseFloat(unitPrice).toFixed(2)}</div>
                </div>`;
        }
        
        cardContent += `
            <div class="amount-highlight" style="margin-top:5px; font-size:16px; font-weight:bold; color:#333; text-align:left;">¥${div.dataset.amount}</div>
            <div class="other-info" style="margin-top:2px; font-size:9px; color:#999; display:none;">ID: ${data.id}</div>
            <div style="display:flex; justify-content:space-between; align-items:flex-end; margin-top:5px;">
                <div style="font-size:10px; color:#999;">${type === 'bank' ? '银行流水' : '发票'}</div>
            </div>
            <div style="display:flex; justify-content:flex-end; margin-top:5px;">
                <button class="btn-no-reconciliation" onclick="addToNoReconciliation(this, '${type}', ${data.id}, '${type === 'bank' ? 'bank_flow' : invMode}')" style="font-size:10px; padding:2px 6px; background:#f8f9fa; border:1px solid #ddd; border-radius:3px; cursor:pointer; color:#666;">不对账</button>
                <button class="btn-detach" onclick="detach(${data.id})" style="font-size:9px; padding:2px 5px; background:#f8f9fa; border:1px solid #ddd; border-radius:2px; cursor:pointer; display:none; margin-left:5px;">拆解</button>
            </div>`;
        
        div.innerHTML = cardContent;

        div.onmousedown = (e) => {
            // 如果点击的是不对账按钮或拆解按钮，不触发拖拽
            if (e.target.classList.contains('btn-no-reconciliation') || e.target.classList.contains('btn-detach')) {
                return;
            }
            activeCard = div; div.style.zIndex = 1001;
            offsetX = e.clientX - div.offsetLeft; offsetY = e.clientY - div.offsetTop;
        };
        document.getElementById('canvas').appendChild(div);
        return div;
    }
    
    // 计算并显示剩余金额
    function calculateAndShowRemainingAmount(mainCard, attachedCards) {
        const mainAmount = parseFloat(mainCard.dataset.amount);
        let attachedTotal = 0;
        
        attachedCards.forEach(card => {
            attachedTotal += parseFloat(card.dataset.amount);
        });
        
        const remaining = mainAmount - attachedTotal;
        
        // 移除现有的剩余金额显示
        const existingRemaining = mainCard.querySelector('.remaining-amount');
        if (existingRemaining) {
            existingRemaining.remove();
        }
        
        if (remaining > 0) {
            const remainingEl = document.createElement('div');
            remainingEl.className = 'remaining-amount';
            remainingEl.textContent = `还差: ¥${remaining.toFixed(2)}`;
            remainingEl.style.position = 'absolute';
            remainingEl.style.top = '-25px';
            remainingEl.style.left = '50%';
            remainingEl.style.transform = 'translateX(-50%)';
            remainingEl.style.background = '#ffc107';
            remainingEl.style.color = '#000';
            remainingEl.style.padding = '3px 8px';
            remainingEl.style.borderRadius = '10px';
            remainingEl.style.fontSize = '12px';
            remainingEl.style.fontWeight = 'bold';
            remainingEl.style.boxShadow = '0 2px 5px rgba(0,0,0,0.2)';
            remainingEl.style.zIndex = '20';
            remainingEl.style.whiteSpace = 'nowrap';
            mainCard.appendChild(remainingEl);
            
            return remaining;
        }
        
        return 0;
    }
    
    // 简化附属卡片显示
    function simplifyAttachedCard(card) {
        // 隐藏详细信息
        const simplifiedElements = card.querySelectorAll('.simplified');
        simplifiedElements.forEach(el => {
            el.style.display = 'none';
        });
        
        // 高亮显示金额
        const amountHighlight = card.querySelector('.amount-highlight');
        if (amountHighlight) {
            amountHighlight.style.fontSize = '16px';
            amountHighlight.style.fontWeight = 'bold';
            amountHighlight.style.color = '#dc3545';
            amountHighlight.style.textAlign = 'center';
            amountHighlight.style.margin = '5px 0';
        }
        
        // 显示其他信息（ID等）
        const otherInfo = card.querySelector('.other-info');
        if (otherInfo) {
            otherInfo.style.display = 'block';
        }
        
        // 显示拆解按钮
        const btnDetach = card.querySelector('.btn-detach');
        if (btnDetach) {
            btnDetach.style.display = 'inline-block';
        }
    }
    
    // 恢复卡片完整显示
    function restoreCardDisplay(card) {
        // 显示详细信息
        const simplifiedElements = card.querySelectorAll('.simplified');
        simplifiedElements.forEach(el => {
            el.style.display = 'block';
        });
        
        // 恢复金额显示样式
        const amountHighlight = card.querySelector('.amount-highlight');
        if (amountHighlight) {
            amountHighlight.style.fontSize = '16px';
            amountHighlight.style.fontWeight = 'bold';
            amountHighlight.style.color = '#333';
            amountHighlight.style.textAlign = 'left';
            amountHighlight.style.margin = '5px 0';
        }
        
        // 隐藏其他信息
        const otherInfo = card.querySelector('.other-info');
        if (otherInfo) {
            otherInfo.style.display = 'none';
        }
        
        // 隐藏拆解按钮
        const btnDetach = card.querySelector('.btn-detach');
        if (btnDetach) {
            btnDetach.style.display = 'none';
        }
        
        // 移除剩余金额显示
        const existingRemaining = card.querySelector('.remaining-amount');
        if (existingRemaining) {
            existingRemaining.remove();
        }
    }
    
    // 定位附属卡片（围绕主卡片排列）
    function positionAttachedCards(mainCard, attachedCards) {
        const mainRect = mainCard.getBoundingClientRect();
        const canvasRect = document.getElementById('canvas').getBoundingClientRect();
        const radius = 120; // 排列半径
        
        attachedCards.forEach((card, idx) => {
            const angle = idx * (2 * Math.PI / Math.max(attachedCards.length, 1));
            const relativeLeft = mainCard.offsetLeft + Math.cos(angle) * radius;
            const relativeTop = mainCard.offsetTop + Math.sin(angle) * radius;
            
            card.style.left = relativeLeft + 'px';
            card.style.top = relativeTop + 'px';
            
            // 确保小卡片在画布内
            const attachedWidth = 280 * 0.25; // 原始宽度 * 缩放比例
            const attachedHeight = 120 * 0.25; // 原始高度 * 缩放比例
            
            if (relativeLeft < 0) card.style.left = '0px';
            if (relativeTop < 0) card.style.top = '0px';
            if (relativeLeft + attachedWidth > canvasRect.width) {
                card.style.left = (canvasRect.width - attachedWidth) + 'px';
            }
            if (relativeTop + attachedHeight > canvasRect.height) {
                card.style.top = (canvasRect.height - attachedHeight) + 'px';
            }
        });
    }
    
    // 初始化增强卡片功能
    function initEnhancedCards() {
        console.log('增强卡片功能已初始化');
        
        // 替换基础的卡片创建函数
        if (typeof createCard === 'function') {
            // 保存原始函数
            const originalCreateCard = createCard;
            
            // 使用增强版本
            createCard = function(data, type, x, y, invMode) {
                return enhancedCreateCard(data, type, x, y, invMode);
            };
        } else {
            // 如果基础函数不存在，直接使用增强版本
            createCard = enhancedCreateCard;
        }
    }
        """
        return js_code
        
    def get_css_code(self) -> str:
        """返回模块的CSS代码"""
        css_code = """
    /* 增强卡片样式 */
    .card {
        transition: transform 0.3s ease, box-shadow 0.3s ease;
    }
    
    .card.attached-card {
        transform: scale(0.25);
        opacity: 0.9;
        z-index: 5 !important;
        pointer-events: none;
        transition: transform 0.3s ease, left 0.3s ease, top 0.3s ease;
    }
    
    .card.attached-card .btn-detach {
        pointer-events: auto;
    }
    
    .card.main-card {
        box-shadow: 0 0 0 3px rgba(0, 123, 255, 0.3);
        z-index: 15 !important;
    }
    
    /* 简化显示样式 */
    .simplified {
        transition: opacity 0.3s ease;
    }
    
    .card.attached-card .simplified {
        opacity: 0;
        height: 0;
        overflow: hidden;
        margin: 0;
        padding: 0;
    }
    
    .amount-highlight {
        transition: all 0.3s ease;
    }
    
    .card.attached-card .amount-highlight {
        color: #dc3545 !important;
        text-align: center !important;
        font-size: 16px !important;
        font-weight: bold !important;
    }
    
    /* 剩余金额显示 */
    .remaining-amount {
        animation: fadeIn 0.5s ease;
    }
    
    @keyframes fadeIn {
        from { opacity: 0; transform: translateX(-50%) translateY(-10px); }
        to { opacity: 1; transform: translateX(-50%) translateY(0); }
    }
    
    /* 拆解按钮动画 */
    .btn-detach {
        transition: all 0.2s ease;
    }
    
    .btn-detach:hover {
        transform: scale(1.1);
        background: #dc3545;
        color: white;
        border-color: #dc3545;
    }
    
    /* 不对账按钮样式 */
    .btn-no-reconciliation {
        transition: all 0.2s ease;
    }
    
    .btn-no-reconciliation:hover {
        background: #dc3545;
        color: white;
        border-color: #dc3545;
    }
        """
        return css_code
    
    def get_html_code(self) -> str:
        """返回模块的HTML代码"""
        # 增强卡片功能不需要额外的HTML结构
        return ""
        
    def get_required_globals(self) -> dict:
        """返回模块需要的全局变量"""
        return {
            'variables': {
                # 增强卡片功能相关变量
                # 这些变量已经在其他模块中定义
            },
            'event_handlers': {
                'DOMContentLoaded': """
        initEnhancedCards();
                """
            }
        }