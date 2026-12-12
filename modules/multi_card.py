"""
多卡片关联模块
负责多对多卡片关联功能
"""

class MultiCardModule:
    """多卡片关联模块"""
    
    def __init__(self):
        self.name = "multi_card"
        self.description = "多卡片关联：多对多卡片关联和磁吸功能"
        self.version = "1.0"
        
    def initialize(self, app=None, api_bp=None):
        """初始化模块"""
        print(f"初始化多卡片关联模块: {self.name}")
        
        # 注册API路由（如果需要）
        if api_bp:
            self.register_api_routes(api_bp)
            
        # 注册模板上下文（如果需要）
        if app:
            self.register_template_context(app)
            
    def register_api_routes(self, api_bp):
        """注册API路由"""
        # 多卡片关联功能使用现有的API路由
        pass
        
    def register_template_context(self, app):
        """注册模板上下文"""
        @app.context_processor
        def inject_multi_card_module():
            return {
                'multi_card_module_enabled': True,
                'multi_card_module_name': self.name,
                'multi_card_module_version': self.version
            }
            
    def get_js_code(self) -> str:
        """返回模块的JavaScript代码"""
        js_code = """
    // --- 多卡片关联功能 ---
    
    // 创建卡片关联
    function createAssoc(main, attached) {
        const amount1 = parseFloat(main.dataset.amount);
        const amount2 = parseFloat(attached.dataset.amount);
        const match = Math.abs(amount1 - amount2) < 0.01;
        
        // 检查是否已存在相同关联
        const existing = associations.find(a => 
            a.mainId === main.dataset.id && a.attachedId === attached.dataset.id
        );
        
        if (existing) {
            console.log('关联已存在，跳过创建');
            return false;
        }
        
        const assoc = {
            mainId: main.dataset.id,
            attachedId: attached.dataset.id,
            mainAmount: amount1,
            attachedAmount: amount2,
            status: match ? 'can-persist' : 'temp',
            match: match
        };
        
        associations.push(assoc);
        updateStyles();
        
        if (match) {
            console.log(`✅ 金额匹配: ${main.dataset.name} (¥${amount1}) ↔ ${attached.dataset.name} (¥${amount2})`);
        } else {
            console.log(`⚠️ 金额不匹配: ${main.dataset.name} (¥${amount1}) ↔ ${attached.dataset.name} (¥${amount2})`);
        }
        return true; // 返回true表示创建了新关联
    }
    
    // 更新卡片样式和位置
    function updateStyles() {
        // 首先清除所有样式
        document.querySelectorAll('.card').forEach(card => {
            card.classList.remove('main-card', 'attached-card', 'temporary', 'can-persist');
            card.style.transform = '';
            card.style.zIndex = '10';
            
            // 如果卡片没有被关联，重置位置到原始位置
            const cardId = card.dataset.id;
            const isAssociated = associations.some(a => a.mainId === cardId || a.attachedId === cardId);
            if (!isAssociated) {
                // 重置位置到原始位置（如果已保存）
                if (card.dataset.originalLeft && card.dataset.originalTop) {
                    card.style.left = card.dataset.originalLeft;
                    card.style.top = card.dataset.originalTop;
                }
            }
            
            const btn = card.querySelector('.btn-detach');
            if (btn) btn.style.display = 'none';
            
            // 移除之前添加的剩余金额显示
            const existingRemaining = card.querySelector('.remaining-amount');
            if (existingRemaining) {
                existingRemaining.remove();
            }
            
            // 恢复小卡片的完整显示
            const simplifiedElements = card.querySelectorAll('.simplified');
            simplifiedElements.forEach(el => {
                el.style.display = 'block';
            });
            const amountHighlight = card.querySelector('.amount-highlight');
            if (amountHighlight) {
                amountHighlight.style.fontSize = '16px';
                amountHighlight.style.fontWeight = 'bold';
                amountHighlight.style.color = '#333';
                amountHighlight.style.textAlign = 'left';
                amountHighlight.style.margin = '5px 0';
            }
            const otherInfo = card.querySelector('.other-info');
            if (otherInfo) {
                otherInfo.style.display = 'none';
            }
        });
        
        // 按主卡片分组处理
        const mainCards = {};
        associations.forEach(assoc => {
            if (!mainCards[assoc.mainId]) {
                mainCards[assoc.mainId] = [];
            }
            mainCards[assoc.mainId].push(assoc);
        });
        
        // 处理每个主卡片及其附属卡片
        Object.keys(mainCards).forEach(mainId => {
            const main = document.querySelector(`.card[data-id="${mainId}"]`);
            if (!main) return;
            
            const mainAssocs = mainCards[mainId];
            main.classList.add('main-card');
            
            // 计算主卡片的总金额和已关联金额
            const mainAmount = parseFloat(main.dataset.amount);
            let attachedTotal = 0;
            
            // 处理每个附属卡片
            mainAssocs.forEach((assoc, idx) => {
                const attached = document.querySelector(`.card[data-id="${assoc.attachedId}"]`);
                if (!attached) return;
                
                attached.classList.add('attached-card');
                attached.style.transform = 'scale(0.25)';
                attached.style.zIndex = '5';
                
                // 添加金额到已关联总额
                attachedTotal += parseFloat(attached.dataset.amount);
                
                // 简化小卡片显示
                const simplifiedElements = attached.querySelectorAll('.simplified');
                simplifiedElements.forEach(el => {
                    el.style.display = 'none';
                });
                const amountHighlight = attached.querySelector('.amount-highlight');
                if (amountHighlight) {
                    amountHighlight.style.fontSize = '16px';
                    amountHighlight.style.fontWeight = 'bold';
                    amountHighlight.style.color = '#dc3545';
                    amountHighlight.style.textAlign = 'center';
                    amountHighlight.style.margin = '5px 0';
                }
                const otherInfo = attached.querySelector('.other-info');
                if (otherInfo) {
                    otherInfo.style.display = 'block';
                }
                
                if (assoc.status === 'temp') {
                    main.classList.add('temporary');
                    attached.classList.add('temporary');
                    const btn = attached.querySelector('.btn-detach');
                    if (btn) btn.style.display = 'inline-block';
                } else if (assoc.status === 'can-persist') {
                    main.classList.add('can-persist');
                    attached.classList.add('can-persist');
                    const btn = attached.querySelector('.btn-detach');
                    if (btn) btn.style.display = 'inline-block';
                }
                
                // 定位小卡片 - 围绕主卡片排列，避免遮挡
                const angle = idx * (2 * Math.PI / Math.max(mainAssocs.length, 1));
                const radius = 120; // 增加半径，避免遮挡
                const mainRect = main.getBoundingClientRect();
                const canvasRect = document.getElementById('canvas').getBoundingClientRect();
                
                // 计算相对位置
                const relativeLeft = main.offsetLeft + Math.cos(angle) * radius;
                const relativeTop = main.offsetTop + Math.sin(angle) * radius;
                
                attached.style.left = relativeLeft + 'px';
                attached.style.top = relativeTop + 'px';
                
                // 确保小卡片在画布内
                const attachedWidth = 280 * 0.25; // 原始宽度 * 缩放比例
                const attachedHeight = 120 * 0.25; // 原始高度 * 缩放比例
                
                if (relativeLeft < 0) attached.style.left = '0px';
                if (relativeTop < 0) attached.style.top = '0px';
                if (relativeLeft + attachedWidth > canvasRect.width) {
                    attached.style.left = (canvasRect.width - attachedWidth) + 'px';
                }
                if (relativeTop + attachedHeight > canvasRect.height) {
                    attached.style.top = (canvasRect.height - attachedHeight) + 'px';
                }
            });
            
            // 计算并显示剩余金额
            const remaining = mainAmount - attachedTotal;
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
                main.appendChild(remainingEl);
            }
        });
    }
    
    // 拆解卡片关联
    function detach(cardId) {
        const cardIdStr = cardId.toString();
        const beforeCount = associations.length;
        associations = associations.filter(a => a.mainId !== cardIdStr && a.attachedId !== cardIdStr);
        const afterCount = associations.length;
        console.log(`拆解卡片 ${cardId} 的关联，移除 ${beforeCount - afterCount} 个关联`);
        
        // 重置被分离卡片的位置和样式
        const card = document.querySelector(`.card[data-id="${cardIdStr}"]`);
        if (card) {
            card.style.transform = '';
            card.style.zIndex = '10';
            card.style.left = card.dataset.originalLeft || card.style.left;
            card.style.top = card.dataset.originalTop || card.style.top;
            
            // 恢复完整显示
            const simplifiedElements = card.querySelectorAll('.simplified');
            simplifiedElements.forEach(el => {
                el.style.display = 'block';
            });
            const amountHighlight = card.querySelector('.amount-highlight');
            if (amountHighlight) {
                amountHighlight.style.fontSize = '16px';
                amountHighlight.style.fontWeight = 'bold';
                amountHighlight.style.color = '#333';
                amountHighlight.style.textAlign = 'left';
                amountHighlight.style.margin = '5px 0';
            }
            const otherInfo = card.querySelector('.other-info');
            if (otherInfo) {
                otherInfo.style.display = 'none';
            }
        }
        
        updateStyles();
    }
    
    // 增强的鼠标松开事件处理
    function enhancedMouseUp(e) {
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
            // 确定主卡片和附属卡片（金额大的为主卡片）
            const card1Amount = parseFloat(activeCard.dataset.amount);
            const card2Amount = parseFloat(closest.dataset.amount);
            let mainCard, attachedCard;
            
            if (card1Amount >= card2Amount) {
                mainCard = activeCard;
                attachedCard = closest;
            } else {
                mainCard = closest;
                attachedCard = activeCard;
            }
            
            // 创建关联
            const isNewAssoc = createAssoc(mainCard, attachedCard);
            
            if (isNewAssoc) {
                // 检查金额是否匹配
                const amountMatch = Math.abs(card1Amount - card2Amount) < 0.01;
                
                if (amountMatch) {
                    // 金额匹配，询问是否持久化保存
                    const confirmSave = confirm(`金额匹配成功！\\n${activeCard.dataset.name} (¥${card1Amount.toFixed(2)}) ↔ ${closest.dataset.name} (¥${card2Amount.toFixed(2)})\\n\\n是否保存为永久关联？`);
                    
                    if (confirmSave) {
                        // 调用持久化保存函数
                        saveMatchToDatabase(activeCard.dataset.id, closest.dataset.id);
                    }
                } else {
                    // 金额不匹配，显示临时关联
                    console.log('金额不匹配，创建临时关联');
                }
            }
        }
        
        activeCard = null;
    }
    
    // 保存匹配到数据库
    async function saveMatchToDatabase(bankId, invId) {
        try {
            const response = await fetch('/api/save_match', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({
                    bank_id: bankId,
                    inv_id: invId,
                    invoice_type: currentTargetTable === 'in_invoice' ? 'in' : 'out'
                })
            });
            
            const result = await response.json();
            if (result.success) {
                console.log('✅ 匹配已保存到数据库');
                // 重新加载数据以更新匹配清单
                if (typeof loadData === 'function') {
                    loadData(currentTargetTable);
                }
            } else {
                console.error('保存匹配失败:', result.message);
            }
        } catch (error) {
            console.error('保存匹配请求失败:', error);
        }
    }
    
    // 解绑匹配
    async function unbindMatch(bankId, invId) {
        if(!confirm("确定要解除永久绑定吗？解绑后数据将回到工作台。")) return;
        
        try {
            const response = await fetch('/api/unbind_match', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({ bank_id: bankId, inv_id: invId })
            });
            
            const result = await response.json();
            if (result.success) {
                console.log('✅ 已解除永久绑定');
                // 重新加载数据
                if (typeof loadData === 'function') {
                    loadData(currentTargetTable);
                }
            } else {
                console.error('解绑失败:', result.message);
            }
        } catch (error) {
            console.error('解绑请求失败:', error);
        }
    }
    
    // 初始化多卡片关联功能
    function initMultiCard() {
        // 替换基础的事件处理函数
        if (typeof document.onmouseup !== 'undefined') {
            // 保存原始事件处理函数
            const originalMouseUp = document.onmouseup;
            
            // 创建增强的事件处理函数
            document.onmouseup = function(e) {
                // 先调用原始处理函数
                if (originalMouseUp) {
                    originalMouseUp.call(document, e);
                }
                
                // 然后调用增强处理函数
                enhancedMouseUp(e);
            };
        } else {
            // 如果没有原始处理函数，直接使用增强版本
            document.onmouseup = enhancedMouseUp;
        }
        
        console.log('多卡片关联功能已初始化');
    }
        """
        return js_code
        
    def get_css_code(self) -> str:
        """返回模块的CSS代码"""
        css_code = """
    /* 多卡片关联样式 */
    .main-card {
        box-shadow: 0 0 0 3px rgba(0, 123, 255, 0.3);
        z-index: 15 !important;
    }
    
    .attached-card {
        transform: scale(0.25);
        opacity: 0.9;
        z-index: 5 !important;
        pointer-events: none;
    }
    
    .attached-card .btn-detach {
        pointer-events: auto;
    }
    
    .temporary {
        box-shadow: 0 0 0 3px rgba(255, 193, 7, 0.5);
    }
    
    .can-persist {
        box-shadow: 0 0 0 3px rgba(40, 167, 69, 0.5);
    }
    
    /* 拆解按钮样式 */
    .btn-detach {
        font-size: 9px;
        padding: 2px 5px;
        background: #f8f9fa;
        border: 1px solid #ddd;
        border-radius: 2px;
        cursor: pointer;
        display: none;
        margin-left: 5px;
    }
    
    .btn-detach:hover {
        background: #e9ecef;
        border-color: #ccc;
    }
    
    /* 剩余金额显示 */
    .remaining-amount {
        position: absolute;
        top: -25px;
        left: 50%;
        transform: translateX(-50%);
        background: #ffc107;
        color: #000;
        padding: 3px 8px;
        border-radius: 10px;
        font-size: 12px;
        font-weight: bold;
        box-shadow: 0 2px 5px rgba(0,0,0,0.2);
        z-index: 20;
        white-space: nowrap;
    }
    
    /* 简化显示样式 */
    .amount-highlight {
        margin-top: 5px;
        font-size: 16px;
        font-weight: bold;
        color: #333;
        text-align: left;
    }
    
    .other-info {
        margin-top: 2px;
        font-size: 9px;
        color: #999;
        display: none;
    }
        """
        return css_code
    
    def get_html_code(self) -> str:
        """返回模块的HTML代码"""
        # 多卡片关联功能不需要额外的HTML结构
        return ""
        
    def get_required_globals(self) -> dict:
        """返回模块需要的全局变量"""
        return {
            'variables': {
                'associations': []  # 存储卡片关联关系
            },
            'event_handlers': {
                'DOMContentLoaded': """
        initMultiCard();
                """
            }
        }
