"""
卡片合并模块
负责左右两侧卡片的合并和拆分功能
可以将多张卡片合并成一张卡片，显示合计金额，视觉效果明显
"""

class CardMergeModule:
    """卡片合并模块"""
    
    def __init__(self):
        self.name = "card_merge"
        self.description = "卡片合并：左右两侧卡片合并、拆分、金额合计显示"
        self.version = "1.0"
        
    def initialize(self, app=None, api_bp=None):
        """初始化模块"""
        print(f"初始化卡片合并模块: {self.name}")
        
        # 注册API路由（如果需要）
        if api_bp:
            self.register_api_routes(api_bp)
            
        # 注册模板上下文（如果需要）
        if app:
            self.register_template_context(app)
            
    def register_api_routes(self, api_bp):
        """注册API路由"""
        # 卡片合并功能使用现有的API路由
        pass
        
    def register_template_context(self, app):
        """注册模板上下文"""
        @app.context_processor
        def inject_card_merge_module():
            return {
                'card_merge_module_enabled': True,
                'card_merge_module_name': self.name,
                'card_merge_module_version': self.version
            }
            
    def get_js_code(self) -> str:
        """返回模块的JavaScript代码"""
        js_code = """
    // --- 卡片合并功能 ---
    
    // 全局变量
    let mergedCards = {
        left: {},  // 左侧合并的卡片组 key: 合并卡片ID, value: {cards: [], totalAmount: 0}
        right: {}  // 右侧合并的卡片组
    };
    
    // 合并卡片
    function mergeCards(cardIds, side) {
        console.log(`合并卡片: ${cardIds.join(', ')} 在 ${side} 侧`);
        
        if (cardIds.length < 2) {
            console.log('至少需要2张卡片才能合并');
            return null;
        }
        
        // 获取所有卡片元素
        const cards = cardIds.map(id => document.querySelector(`.card[data-id="${id}"]`)).filter(c => c);
        
        if (cards.length < 2) {
            console.log('无法找到所有卡片');
            return null;
        }
        
        // 计算总金额
        const totalAmount = cards.reduce((sum, card) => sum + parseFloat(card.dataset.amount), 0);
        
        // 创建合并卡片ID
        const mergeId = `merged_${side}_${Date.now()}`;
        
        // 获取第一张卡片的位置作为合并卡片的位置
        const firstCard = cards[0];
        const x = firstCard.offsetLeft;
        const y = firstCard.offsetTop;
        
        // 创建合并卡片
        const mergedCard = createMergedCard(mergeId, cards, totalAmount, side, x, y);
        
        // 隐藏原始卡片
        cards.forEach(card => {
            card.style.display = 'none';
            card.dataset.mergedInto = mergeId;
        });
        
        // 保存合并信息
        mergedCards[side][mergeId] = {
            cards: cardIds,
            totalAmount: totalAmount,
            mergedCard: mergedCard,
            originalCards: cards
        };
        
        // 添加到画布
        const canvas = document.getElementById('canvas');
        if (canvas) {
            canvas.appendChild(mergedCard);
        }
        
        console.log(`合并成功: ${cards.length}张卡片合并为1张，总金额: ¥${totalAmount.toFixed(2)}`);
        return mergeId;
    }
    
    // 创建合并卡片
    function createMergedCard(id, originalCards, totalAmount, side, x, y) {
        const div = document.createElement('div');
        div.className = `card merged-card ${side}-merged`;
        div.id = id;
        div.style.left = x + 'px';
        div.style.top = y + 'px';
        div.dataset.id = id;
        div.dataset.type = 'merged';
        div.dataset.side = side;
        div.dataset.originalCount = originalCards.length;
        div.dataset.totalAmount = totalAmount.toFixed(2);
        
        // 构建卡片内容
        let cardContent = `
            <div class="merged-header" style="background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); color: white; padding: 10px; margin: -15px -15px 10px -15px; border-radius: 12px 12px 0 0; display: flex; justify-content: space-between; align-items: center;">
                <div style="font-weight: bold; font-size: 14px;">
                    <span style="background: white; color: #667eea; padding: 2px 8px; border-radius: 10px; margin-right: 8px;">${originalCards.length}张</span>
                    合并卡片
                </div>
                <button class="btn-split" onclick="splitMergedCard('${id}')" style="background: rgba(255,255,255,0.2); border: 1px solid rgba(255,255,255,0.3); color: white; padding: 3px 10px; border-radius: 15px; font-size: 12px; cursor: pointer;">拆分</button>
            </div>
            <div style="padding: 5px 0;">
        `;
        
        // 添加每张卡片的信息
        originalCards.forEach((card, index) => {
            const name = card.dataset.name || '未知单位';
            const amount = parseFloat(card.dataset.amount).toFixed(2);
            const type = card.classList.contains('inv-card') ? '发票' : '银行';
            
            cardContent += `
                <div style="display: flex; justify-content: space-between; align-items: center; padding: 3px 0; border-bottom: 1px dashed #eee; font-size: 12px;">
                    <div style="display: flex; align-items: center;">
                        <div style="width: 20px; height: 20px; background: ${index % 2 === 0 ? '#4CAF50' : '#2196F3'}; color: white; border-radius: 50%; display: flex; align-items: center; justify-content: center; font-size: 10px; margin-right: 8px;">${index + 1}</div>
                        <div style="max-width: 150px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;" title="${name}">${name}</div>
                    </div>
                    <div style="font-weight: bold; color: #333;">¥${amount}</div>
                </div>
            `;
        });
        
        // 添加合计金额
        cardContent += `
            </div>
            <div style="margin-top: 10px; padding-top: 10px; border-top: 2px solid #667eea;">
                <div style="display: flex; justify-content: space-between; align-items: center;">
                    <div style="font-weight: bold; color: #333;">合计金额:</div>
                    <div style="font-weight: bold; font-size: 18px; color: #dc3545;">¥${totalAmount.toFixed(2)}</div>
                </div>
                <div style="font-size: 11px; color: #666; margin-top: 5px; text-align: center;">
                    ${side === 'left' ? '左侧发票卡片' : '右侧银行卡片'} · ${originalCards.length}张合并
                </div>
            </div>
        `;
        
        div.innerHTML = cardContent;
        
        // 添加拖拽事件
        div.onmousedown = (e) => {
            activeCard = div;
            offsetX = e.clientX - div.offsetLeft;
            offsetY = e.clientY - div.offsetTop;
            div.style.zIndex = 1000;
        };
        
        return div;
    }
    
    // 拆分合并卡片
    function splitMergedCard(mergeId) {
        console.log(`拆分合并卡片: ${mergeId}`);
        
        // 查找合并卡片属于哪一侧
        let side = null;
        let mergeInfo = null;
        
        if (mergedCards.left[mergeId]) {
            side = 'left';
            mergeInfo = mergedCards.left[mergeId];
        } else if (mergedCards.right[mergeId]) {
            side = 'right';
            mergeInfo = mergedCards.right[mergeId];
        }
        
        if (!mergeInfo) {
            console.log('未找到合并卡片信息');
            return false;
        }
        
        // 显示原始卡片
        mergeInfo.originalCards.forEach(card => {
            card.style.display = 'block';
            delete card.dataset.mergedInto;
            
            // 稍微偏移位置，避免完全重叠
            const index = mergeInfo.originalCards.indexOf(card);
            card.style.left = (card.offsetLeft + index * 20) + 'px';
            card.style.top = (card.offsetTop + index * 20) + 'px';
        });
        
        // 移除合并卡片
        const mergedCard = document.getElementById(mergeId);
        if (mergedCard) {
            mergedCard.remove();
        }
        
        // 从合并记录中移除
        delete mergedCards[side][mergeId];
        
        console.log(`拆分成功: 恢复了${mergeInfo.originalCards.length}张卡片`);
        return true;
    }
    
    // 选择卡片进行合并
    function selectCardForMerge(cardId) {
        const card = document.querySelector(`.card[data-id="${cardId}"]`);
        if (!card) return;
        
        // 切换选择状态
        if (card.classList.contains('selected-for-merge')) {
            card.classList.remove('selected-for-merge');
            console.log(`取消选择卡片: ${cardId}`);
        } else {
            card.classList.add('selected-for-merge');
            console.log(`选择卡片: ${cardId}`);
        }
        
        // 检查是否有足够的选择进行合并
        const selectedCards = document.querySelectorAll('.selected-for-merge');
        if (selectedCards.length >= 2) {
            // 显示合并按钮
            showMergeButton(selectedCards);
        } else {
            // 隐藏合并按钮
            hideMergeButton();
        }
    }
    
    // 显示合并按钮
    function showMergeButton(selectedCards) {
        // 检查是否在同一侧
        const sides = Array.from(selectedCards).map(card => 
            card.classList.contains('inv-card') ? 'left' : 'right'
        );
        
        const allSameSide = sides.every(side => side === sides[0]);
        
        if (!allSameSide) {
            console.log('不能合并不同侧的卡片');
            return;
        }
        
        const side = sides[0];
        
        // 创建或更新合并按钮
        let mergeBtn = document.getElementById('merge-button');
        if (!mergeBtn) {
            mergeBtn = document.createElement('button');
            mergeBtn.id = 'merge-button';
            mergeBtn.innerHTML = `合并${selectedCards.length}张${side === 'left' ? '发票' : '银行'}卡片`;
            mergeBtn.style.position = 'fixed';
            mergeBtn.style.bottom = '20px';
            mergeBtn.style.right = '20px';
            mergeBtn.style.zIndex = '10000';
            mergeBtn.style.padding = '10px 20px';
            mergeBtn.style.background = 'linear-gradient(135deg, #667eea 0%, #764ba2 100%)';
            mergeBtn.style.color = 'white';
            mergeBtn.style.border = 'none';
            mergeBtn.style.borderRadius = '25px';
            mergeBtn.style.fontWeight = 'bold';
            mergeBtn.style.cursor = 'pointer';
            mergeBtn.style.boxShadow = '0 4px 15px rgba(102, 126, 234, 0.4)';
            
            mergeBtn.onclick = () => {
                const selectedIds = Array.from(selectedCards).map(card => card.dataset.id);
                mergeCards(selectedIds, side);
                
                // 清除选择状态
                selectedCards.forEach(card => card.classList.remove('selected-for-merge'));
                hideMergeButton();
            };
            
            document.body.appendChild(mergeBtn);
        } else {
            mergeBtn.innerHTML = `合并${selectedCards.length}张${side === 'left' ? '发票' : '银行'}卡片`;
        }
    }
    
    // 隐藏合并按钮
    function hideMergeButton() {
        const mergeBtn = document.getElementById('merge-button');
        if (mergeBtn) {
            mergeBtn.remove();
        }
    }
    
    // 初始化卡片合并功能
    function initCardMerge() {
        console.log('🎯 初始化卡片合并功能 - 开始');
        console.log('  功能说明: 右键点击卡片选择，Ctrl+M合并，拖动卡片重叠自动合并');
        
        // 显示帮助提示
        const helpDiv = document.getElementById('merge-help');
        if (helpDiv) {
            helpDiv.style.display = 'block';
            console.log('  ✅ 显示帮助提示');
        } else {
            console.log('  ⚠️ 未找到帮助提示元素');
        }
        
        // 为所有卡片添加右键菜单用于合并选择
        document.addEventListener('contextmenu', function(e) {
            const card = e.target.closest('.card');
            if (card && !card.classList.contains('merged-card')) {
                e.preventDefault();
                selectCardForMerge(card.dataset.id);
            }
        });
        
        // 添加键盘快捷键
        document.addEventListener('keydown', function(e) {
            // Ctrl+M 合并选中的卡片
            if (e.ctrlKey && e.key === 'm') {
                const selectedCards = document.querySelectorAll('.selected-for-merge');
                if (selectedCards.length >= 2) {
                    const sides = Array.from(selectedCards).map(card =>
                        card.classList.contains('inv-card') ? 'left' : 'right'
                    );
                    const allSameSide = sides.every(side => side === sides[0]);
                    
                    if (allSameSide) {
                        const selectedIds = Array.from(selectedCards).map(card => card.dataset.id);
                        mergeCards(selectedIds, sides[0]);
                        
                        // 清除选择状态
                        selectedCards.forEach(card => card.classList.remove('selected-for-merge'));
                        hideMergeButton();
                    } else {
                        alert('只能合并同侧的卡片！左侧卡片只能与左侧卡片合并，右侧卡片只能与右侧卡片合并。');
                    }
                } else {
                    alert('请至少选择2张卡片进行合并！');
                }
            }
            
            // Esc 取消选择
            if (e.key === 'Escape') {
                document.querySelectorAll('.selected-for-merge').forEach(card => {
                    card.classList.remove('selected-for-merge');
                });
                hideMergeButton();
            }
        });
        
        // 为控制面板按钮添加事件
        const mergeBtn = document.getElementById('btn-merge-selected');
        if (mergeBtn) {
            mergeBtn.addEventListener('click', function() {
                const selectedCards = document.querySelectorAll('.selected-for-merge');
                if (selectedCards.length >= 2) {
                    const sides = Array.from(selectedCards).map(card =>
                        card.classList.contains('inv-card') ? 'left' : 'right'
                    );
                    const allSameSide = sides.every(side => side === sides[0]);
                    
                    if (allSameSide) {
                        const selectedIds = Array.from(selectedCards).map(card => card.dataset.id);
                        mergeCards(selectedIds, sides[0]);
                        
                        // 清除选择状态
                        selectedCards.forEach(card => card.classList.remove('selected-for-merge'));
                        hideMergeButton();
                    } else {
                        alert('只能合并同侧的卡片！左侧卡片只能与左侧卡片合并，右侧卡片只能与右侧卡片合并。');
                    }
                } else {
                    alert('请至少选择2张卡片进行合并！');
                }
            });
        }
        
        const clearBtn = document.getElementById('btn-clear-selection');
        if (clearBtn) {
            clearBtn.addEventListener('click', function() {
                document.querySelectorAll('.selected-for-merge').forEach(card => {
                    card.classList.remove('selected-for-merge');
                });
                hideMergeButton();
            });
        }
        
        // 更新状态显示
        function updateMergeStatus(message) {
            const statusEl = document.getElementById('merge-status');
            if (statusEl) {
                statusEl.textContent = message;
                console.log('状态更新: ' + message);
            }
        }
        
        const hideHelpBtn = document.getElementById('btn-hide-help');
        if (hideHelpBtn) {
            hideHelpBtn.addEventListener('click', function() {
                const helpDiv = document.getElementById('merge-help');
                if (helpDiv) {
                    helpDiv.style.display = 'none';
                    updateMergeStatus('帮助已隐藏');
                }
            });
        }
        
        // 测试按钮
        const testBtn = document.getElementById('btn-test-merge');
        if (testBtn) {
            testBtn.addEventListener('click', function() {
                console.log('🎯 测试卡片合并功能');
                updateMergeStatus('测试中...');
                
                // 检查卡片数量
                const cards = document.querySelectorAll('.card');
                console.log(`找到 ${cards.length} 张卡片`);
                
                if (cards.length >= 2) {
                    // 尝试选择前两张同侧卡片
                    const card1 = cards[0];
                    const card2 = cards[1];
                    
                    // 检查是否在同一侧
                    const side1 = card1.classList.contains('inv-card') ? 'left' : 'right';
                    const side2 = card2.classList.contains('inv-card') ? 'left' : 'right';
                    
                    if (side1 === side2) {
                        console.log(`测试: 选择 ${card1.dataset.id} 和 ${card2.dataset.id} (${side1}侧)`);
                        updateMergeStatus(`测试: 选择2张${side1 === 'left' ? '发票' : '银行'}卡片`);
                        
                        // 模拟选择
                        card1.classList.add('selected-for-merge');
                        card2.classList.add('selected-for-merge');
                        
                        // 显示合并按钮
                        const selectedCards = document.querySelectorAll('.selected-for-merge');
                        showMergeButton(selectedCards);
                        
                        // 3秒后自动清除
                        setTimeout(() => {
                            card1.classList.remove('selected-for-merge');
                            card2.classList.remove('selected-for-merge');
                            hideMergeButton();
                            updateMergeStatus('测试完成，选择已清除');
                        }, 3000);
                    } else {
                        console.log('测试: 卡片在不同侧，无法合并');
                        updateMergeStatus('测试失败: 卡片在不同侧');
                    }
                } else {
                    console.log('测试: 卡片不足，请先加载数据');
                    updateMergeStatus('测试失败: 卡片不足');
                }
            });
        }
        
        // 刷新按钮
        const refreshBtn = document.getElementById('btn-refresh-merge');
        if (refreshBtn) {
            refreshBtn.addEventListener('click', function() {
                console.log('🔄 刷新卡片合并功能');
                updateMergeStatus('重新初始化...');
                
                // 停止现有的检测
                stopMergeCheck();
                
                // 重新初始化
                setTimeout(() => {
                    initCardMerge();
                    startMergeCheck();
                    updateMergeStatus('已重新初始化');
                }, 100);
            });
        }
        
        updateMergeStatus('已初始化 - 右键点击卡片选择，Ctrl+M合并');
        console.log('✅ 卡片合并功能已完全初始化：右键点击卡片选择，Ctrl+M合并，Esc取消选择');
    }
    
    // 磁吸自动合并功能
    function checkCardOverlapForMerge() {
        // 获取所有非合并卡片
        const cards = document.querySelectorAll('.card:not(.merged-card)');
        
        if (cards.length < 2) {
            return; // 卡片不足，不检查
        }
        
        let foundOverlap = false;
        
        for (let i = 0; i < cards.length; i++) {
            for (let j = i + 1; j < cards.length; j++) {
                const card1 = cards[i];
                const card2 = cards[j];
                
                // 检查是否在同一侧
                const side1 = card1.classList.contains('inv-card') ? 'left' : 'right';
                const side2 = card2.classList.contains('inv-card') ? 'left' : 'right';
                
                if (side1 !== side2) {
                    continue; // 不同侧，不合并
                }
                
                // 检查是否已经被选择或正在合并
                if (card1.classList.contains('selected-for-merge') ||
                    card2.classList.contains('selected-for-merge') ||
                    card1.dataset.mergedInto || card2.dataset.mergedInto ||
                    card1.classList.contains('snapping-merge') || card2.classList.contains('snapping-merge')) {
                    continue;
                }
                
                // 计算重叠区域
                const rect1 = card1.getBoundingClientRect();
                const rect2 = card2.getBoundingClientRect();
                
                // 计算重叠面积
                const overlapX = Math.max(0, Math.min(rect1.right, rect2.right) - Math.max(rect1.left, rect2.left));
                const overlapY = Math.max(0, Math.min(rect1.bottom, rect2.bottom) - Math.max(rect1.top, rect2.top));
                const overlapArea = overlapX * overlapY;
                
                const card1Area = rect1.width * rect1.height;
                const card2Area = rect2.width * rect2.height;
                const minArea = Math.min(card1Area, card2Area);
                
                // 如果重叠面积超过卡片面积的20%，则触发磁吸效果
                const overlapRatio = overlapArea / minArea;
                if (overlapRatio > 0.2) {
                    // 添加磁吸高亮效果
                    card1.classList.add('snapping-merge');
                    card2.classList.add('snapping-merge');
                    
                    console.log(`磁吸检测: ${card1.dataset.id} 和 ${card2.dataset.id} 重叠 ${(overlapRatio*100).toFixed(1)}%`);
                    
                    // 延迟自动合并
                    setTimeout(() => {
                        if (card1.classList.contains('snapping-merge') &&
                            card2.classList.contains('snapping-merge')) {
                            console.log(`✅ 磁吸自动合并: ${card1.dataset.id} 和 ${card2.dataset.id}`);
                            updateMergeStatus(`磁吸合并: ${side1 === 'left' ? '发票' : '银行'}卡片`);
                            mergeCards([card1.dataset.id, card2.dataset.id], side1);
                        }
                    }, 800);
                    
                    foundOverlap = true;
                    return; // 一次只处理一对卡片
                } else {
                    // 移除磁吸效果（如果之前有）
                    if (card1.classList.contains('snapping-merge') || card2.classList.contains('snapping-merge')) {
                        card1.classList.remove('snapping-merge');
                        card2.classList.remove('snapping-merge');
                    }
                }
            }
        }
        
        if (!foundOverlap) {
            // 如果没有找到重叠，确保所有卡片都没有磁吸效果
            cards.forEach(card => {
                if (card.classList.contains('snapping-merge')) {
                    card.classList.remove('snapping-merge');
                }
            });
        }
    }
    
    // 定期检查卡片重叠
    let mergeCheckInterval = null;
    function startMergeCheck() {
        if (mergeCheckInterval) clearInterval(mergeCheckInterval);
        mergeCheckInterval = setInterval(checkCardOverlapForMerge, 300);
    }
    
    function stopMergeCheck() {
        if (mergeCheckInterval) {
            clearInterval(mergeCheckInterval);
            mergeCheckInterval = null;
        }
    }
    
    // 页面加载完成后初始化
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', function() {
            initCardMerge();
            // 延迟启动磁吸检测，确保卡片已加载
            setTimeout(startMergeCheck, 1000);
        });
    } else {
        initCardMerge();
        setTimeout(startMergeCheck, 1000);
    }
        """
        return js_code
    
    def get_css_code(self) -> str:
        """返回模块的CSS代码"""
        css_code = """/* 卡片合并功能CSS样式 */
.merged-card {
    border: 3px solid transparent;
    background: linear-gradient(white, white) padding-box,
                linear-gradient(135deg, #667eea 0%, #764ba2 100%) border-box;
    box-shadow: 0 8px 25px rgba(102, 126, 234, 0.3);
    z-index: 50;
    min-height: 180px;
    width: 320px;
    animation: pulse-merge 2s infinite;
}

.left-merged {
    border-left-width: 8px;
    border-left-color: #28a745;
}

.right-merged {
    border-left-width: 8px;
    border-left-color: #007bff;
}

.selected-for-merge {
    box-shadow: 0 0 0 3px #ffc107 !important;
    animation: pulse-select 1.5s infinite;
    transform: scale(1.05);
    z-index: 100;
}

@keyframes pulse-merge {
    0% { box-shadow: 0 8px 25px rgba(102, 126, 234, 0.3); }
    50% { box-shadow: 0 8px 30px rgba(102, 126, 234, 0.5); }
    100% { box-shadow: 0 8px 25px rgba(102, 126, 234, 0.3); }
}

@keyframes pulse-select {
    0% { box-shadow: 0 0 0 3px rgba(255, 193, 7, 0.7); }
    50% { box-shadow: 0 0 0 6px rgba(255, 193, 7, 0.9); }
    100% { box-shadow: 0 0 0 3px rgba(255, 193, 7, 0.7); }
}

.merged-header {
    font-weight: bold;
    margin-bottom: 10px;
}

.btn-split {
    transition: all 0.3s ease;
}

.btn-split:hover {
    background: rgba(255, 255, 255, 0.3) !important;
    transform: scale(1.05);
}

/* 合并卡片中的小卡片样式 */
.merged-card .card-item {
    padding: 5px 0;
    border-bottom: 1px dashed #eee;
}

.merged-card .card-item:last-child {
    border-bottom: none;
}

/* 工具提示 */
.merge-tooltip {
    position: absolute;
    background: #333;
    color: white;
    padding: 5px 10px;
    border-radius: 5px;
    font-size: 12px;
    z-index: 1000;
    white-space: nowrap;
    pointer-events: none;
}

/* 磁吸合并效果 */
.snapping-merge {
    border: 3px solid #ff6b6b !important;
    box-shadow: 0 0 25px rgba(255, 107, 107, 0.7) !important;
    transform: scale(1.05);
    z-index: 500;
    animation: pulse-snap-merge 0.8s infinite;
}

@keyframes pulse-snap-merge {
    0% {
        border-color: #ff6b6b;
        box-shadow: 0 0 15px rgba(255, 107, 107, 0.7);
    }
    50% {
        border-color: #ff8e8e;
        box-shadow: 0 0 30px rgba(255, 107, 107, 0.9);
    }
    100% {
        border-color: #ff6b6b;
        box-shadow: 0 0 15px rgba(255, 107, 107, 0.7);
    }
}

/* 磁吸合并提示文本 */
.merge-hint {
    position: absolute;
    top: -30px;
    left: 50%;
    transform: translateX(-50%);
    background: #ff6b6b;
    color: white;
    padding: 3px 10px;
    border-radius: 15px;
    font-size: 11px;
    font-weight: bold;
    white-space: nowrap;
    z-index: 1000;
    animation: fadeInOut 0.8s infinite;
}

@keyframes fadeInOut {
    0%, 100% { opacity: 0.7; }
    50% { opacity: 1; }
}
        """
        return css_code
    
    def get_html_code(self) -> str:
        """返回模块的HTML代码"""
        html_code = """
<!-- 卡片合并功能HTML -->
<div id="card-merge-controls" style="position: fixed; bottom: 70px; right: 20px; z-index: 9999; background: white; padding: 15px; border-radius: 10px; box-shadow: 0 4px 15px rgba(0,0,0,0.1); display: none;">
    <div style="font-weight: bold; margin-bottom: 10px; color: #333;">卡片合并控制</div>
    <div style="font-size: 12px; color: #666; margin-bottom: 15px;">
        右键点击卡片选择，选择2张以上同侧卡片后可以合并
    </div>
    <div style="display: flex; gap: 10px;">
        <button id="btn-merge-selected" style="padding: 8px 15px; background: #667eea; color: white; border: none; border-radius: 5px; cursor: pointer; font-size: 12px;">合并选中卡片</button>
        <button id="btn-clear-selection" style="padding: 8px 15px; background: #f8f9fa; color: #666; border: 1px solid #ddd; border-radius: 5px; cursor: pointer; font-size: 12px;">清除选择</button>
    </div>
</div>

<!-- 合并卡片说明提示 -->
<div id="merge-help" style="position: fixed; top: 20px; right: 20px; background: rgba(255, 255, 255, 0.95); padding: 15px; border-radius: 10px; box-shadow: 0 4px 15px rgba(0,0,0,0.1); border-left: 4px solid #667eea; max-width: 320px; z-index: 9998; display: none;">
    <div style="font-weight: bold; margin-bottom: 10px; color: #667eea; display: flex; align-items: center;">
        <span style="margin-right: 8px;">📦</span>
        <span>卡片合并功能</span>
        <button id="btn-test-merge" style="margin-left: auto; padding: 3px 8px; background: #667eea; color: white; border: none; border-radius: 3px; cursor: pointer; font-size: 10px;">测试</button>
    </div>
    <div style="font-size: 12px; color: #555; line-height: 1.5;">
        <div style="margin-bottom: 8px;">• <strong>选择卡片</strong>: 右键点击卡片</div>
        <div style="margin-bottom: 8px;">• <strong>合并卡片</strong>: 选择2张以上同侧卡片后按 Ctrl+M</div>
        <div style="margin-bottom: 8px;">• <strong>磁吸合并</strong>: 拖动同侧卡片重叠自动合并</div>
        <div style="margin-bottom: 8px;">• <strong>拆分卡片</strong>: 点击合并卡片上的"拆分"按钮</div>
        <div style="margin-bottom: 8px;">• <strong>取消选择</strong>: 按 Esc 键</div>
        <div>• <strong>合计金额</strong>: 合并卡片显示所有卡片金额总和</div>
    </div>
    <div style="margin-top: 10px; padding: 8px; background: #f8f9fa; border-radius: 5px; font-size: 11px;">
        <div style="color: #666; margin-bottom: 5px;">状态: <span id="merge-status">等待初始化...</span></div>
        <div style="display: flex; gap: 5px;">
            <button id="btn-hide-help" style="padding: 5px 10px; background: #f8f9fa; color: #666; border: 1px solid #ddd; border-radius: 5px; cursor: pointer; font-size: 11px; flex: 1;">知道了</button>
            <button id="btn-refresh-merge" style="padding: 5px 10px; background: #e9ecef; color: #495057; border: 1px solid #ddd; border-radius: 5px; cursor: pointer; font-size: 11px; flex: 1;">刷新功能</button>
        </div>
    </div>
</div>
        """
        return html_code
    
    def get_required_globals(self) -> dict:
        """返回模块需要的全局变量和事件处理器"""
        return {
            'variables': {
                'mergedCards': {'left': {}, 'right': {}},
                'SNAP_THRESHOLD': 100
            },
            'event_handlers': {
                'initCardMerge': '初始化卡片合并功能',
                'mergeCards': '合并选中的卡片',
                'splitMergedCard': '拆分合并的卡片',
                'selectCardForMerge': '选择卡片用于合并'
            }
        }