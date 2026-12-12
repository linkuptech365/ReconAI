/**
 * 通用卡片合并功能 - 支持左右两侧卡片分别合并
 * 功能：
 * 1. 左侧卡片（发票）可以和左侧卡片合并
 * 2. 右侧卡片（银行）可以和右侧卡片合并
 * 3. 合并后的卡片左侧的仍然在左侧，右侧的仍然在右侧
 * 4. 如果合并后的卡片公司名称一致，就显示一个公司名称
 * 5. 如果不一致要分开显示
 * 
 * 注意：这是一个独立的功能，不依赖模块系统，不影响现有功能
 */

// 全局变量
let mergedCards = {
    left: {},  // 左侧合并卡片 key: 合并卡片ID, value: {cards: [], totalAmount: 0, originalCards: [], companyNames: Set}
    right: {}  // 右侧合并卡片 key: 合并卡片ID, value: {cards: [], totalAmount: 0, originalCards: [], companyNames: Set}
};

let mergeCheckInterval = null; // 磁吸检测定时器
let selectedCards = new Set(); // 选择的卡片（用于手动合并）

/**
 * 初始化通用卡片合并功能
 */
function initCardMergeUniversal() {
    console.log('初始化通用卡片合并功能（新版本：勾选框+合并按钮）...');
    
    // 清理之前的合并状态
    mergedCards = { left: {}, right: {} };
    selectedCards.clear();
    
    // 注意：不添加合并控制面板（根据用户要求）
    // addUniversalMergeControls();
    
    // 添加合并按钮到画布右上方
    addMergeButtonToCanvas();
    
    // 绑定事件监听器
    bindUniversalMergeEvents();
    
    // 增强现有的事件处理，使其支持卡片合并
    enhanceUniversalEventHandlers();
    
    // 为所有现有的卡片添加勾选框选择功能（替代右键选择）
    addCheckboxToAllCards();
    
    // 启动磁吸检测（只检测跨侧卡片合并，不检测同侧合并）
    startUniversalMergeCheck();
    
    // 添加调试信息
    console.log('✅ 通用卡片合并功能已初始化（新版本）');
    console.log('   - 控制面板已禁用（根据用户要求）');
    console.log('   - 合并按钮已添加到画布右上方');
    console.log('   - 事件监听器已绑定');
    console.log('   - 现有事件处理已增强');
    console.log('   - 现有卡片勾选框选择功能已添加');
    console.log('   - 磁吸检测已启动（只检测跨侧卡片合并）');
    console.log('   - 使用方法: 1) 勾选多张同侧卡片，点击"合并选中卡片"按钮 2) 或通过磁吸自动合并跨侧卡片');
    console.log('   - 合并原则: 左侧卡片与右侧卡片合并（跨侧合并）');
    console.log('   - 金额汇总，公司名不一致分开显示');
    
    // 合并记录恢复由 loadData 完成后统一触发 restoreMergedCardsFromDB()
}

/**
 * 从数据库恢复合并卡片
 */
async function restoreMergedCardsFromDB() {
    const mode = window.currentTargetTable || 'in_invoice';
    try {
        const res = await fetch(`/api/get_card_merges?mode=${mode}`);
        const result = await res.json();
        if (!result.success || !result.merges || result.merges.length === 0) {
            return;
        }
        
        let restoredCount = 0;
        
        result.merges.forEach(merge => {
            // 防止重复恢复：如果该 merge_id 的合并卡片已在 DOM 中，跳过
            const existing = document.querySelector(`.merged-card[data-id="${merge.merge_id}"]`);
            if (existing) return;
            
            // 如果内存中已有该合并记录，也跳过
            if (mergedCards[merge.side] && mergedCards[merge.side][merge.merge_id]) return;
            
            const cardIds = merge.card_ids.split(',').map(id => id.trim()).filter(id => id);
            if (cardIds.length < 2) return;
            
            // 查找对应的原始卡片 DOM（未隐藏且未被其他合并占用的）
            const originalCards = [];
            let totalAmount = 0;
            const companyNames = new Set();
            
            cardIds.forEach(cardId => {
                const card = document.querySelector(`[data-id="${cardId}"]`);
                if (card && card.style.display !== 'none' && !card.dataset.mergedInto && !card.classList.contains('merged-card')) {
                    originalCards.push(card);
                    totalAmount += parseFloat(card.dataset.amount || 0);
                    const name = card.dataset.name || '未知公司';
                    if (name !== '未知公司') companyNames.add(name);
                }
            });
            
            if (originalCards.length < 2) return;
            
            // 用数据库中的公司名作为备选
            if (companyNames.size === 0 && merge.company_names) {
                merge.company_names.split(',').forEach(n => {
                    if (n.trim()) companyNames.add(n.trim());
                });
            }
            
            // 使用第一张原始卡片的位置
            const firstCard = originalCards[0];
            const posX = firstCard.offsetLeft || 100;
            const posY = firstCard.offsetTop || 100;
            
            // 创建合并卡片
            createUniversalMergedCard(
                merge.merge_id, originalCards, totalAmount, companyNames, merge.side, posX, posY
            );
            
            // 隐藏原始卡片
            originalCards.forEach(card => {
                if (!card.dataset.originalDisplay) {
                    card.dataset.originalDisplay = card.style.display || '';
                }
                card.style.display = 'none';
                card.dataset.mergedInto = merge.merge_id;
            });
            
            // 存储到内存
            const isBankCard = merge.side === 'right';
            mergedCards[merge.side][merge.merge_id] = {
                cards: cardIds,
                originalCards: originalCards,
                totalAmount: totalAmount,
                companyNames: Array.from(companyNames),
                side: merge.side,
                cardType: isBankCard ? 'bank' : 'inv'
            };
            
            restoredCount++;
        });
        
        if (restoredCount > 0) {
            if (typeof triggerCardAutoArrange === 'function') {
                triggerCardAutoArrange();
            }
        }
        
    } catch (e) {
        console.error('恢复合并记录失败:', e);
    }
}

/**
 * 增强现有的事件处理，使其支持通用卡片合并
 */
function enhanceUniversalEventHandlers() {
    console.log('增强现有事件处理以支持通用卡片合并...');
    
    // 保存原始的事件处理函数
    const originalOnMouseMove = document.onmousemove;
    const originalOnMouseUp = document.onmouseup;
    
    // 增强 document.onmousemove（保留原始逻辑，磁吸检测由模板处理）
    document.onmousemove = function(e) {
        if (originalOnMouseMove) {
            originalOnMouseMove.call(this, e);
        }
    };
    
    // 不覆盖 document.onmouseup -- 跨侧磁吸关联完全由模板原始 onmouseup 处理
    // 同侧合并只通过勾选+合并按钮触发，不自动扫描重叠
    
    // 点击空白区域清除卡片选中状态
    const canvas = document.getElementById('canvas');
    if (canvas) {
        canvas.addEventListener('click', function(e) {
            // 只在直接点击 canvas 空白时触发，点击卡片/按钮不触发
            if (e.target === canvas || e.target.tagName === 'svg') {
                if (selectedCards.size > 0) {
                    clearUniversalSelection();
                    updateMergeButtonText();
                }
            }
        });
    }
    
    console.log('✅ 现有事件处理已增强以支持通用卡片合并');
}



/**
 * 合并同侧卡片
 */
function mergeSameSideCards(cardIds) {
    if (cardIds.length < 2) {
        console.warn('需要至少2张卡片进行合并');
        return;
    }
    
    // 获取第一张卡片以确定侧边
    const firstCard = document.querySelector(`.card[data-id="${cardIds[0]}"]`);
    if (!firstCard) {
        console.error('未找到卡片:', cardIds[0]);
        return;
    }
    
    const isBankCard = firstCard.classList.contains('bank-card');
    const side = isBankCard ? 'right' : 'left';
    const cardType = isBankCard ? 'bank' : 'inv';
    
    console.log(`合并${side}侧卡片:`, cardIds);
    
    // 收集原始卡片数据
    const originalCards = [];
    let totalAmount = 0;
    const companyNames = new Set();
    
    cardIds.forEach(cardId => {
        const card = document.querySelector(`.card[data-id="${cardId}"]`);
        if (card) {
            originalCards.push(card);
            totalAmount += parseFloat(card.dataset.amount || 0);
            
            // 获取公司名称
            const companyName = card.dataset.name || '未知公司';
            companyNames.add(companyName);
        }
    });
    
    if (originalCards.length < 2) {
        console.warn('有效卡片数量不足，无法合并');
        return;
    }
    
    // 生成合并ID
    const mergeId = `${side}_merge_${Date.now()}_${Math.random().toString(36).substr(2, 9)}`;
    
    // 计算位置 - 确保与同侧卡片对齐
    let avgX = 0, avgY = 0;
    let minX = Infinity, maxX = -Infinity;
    
    originalCards.forEach(card => {
        const x = card.offsetLeft;
        const y = card.offsetTop;
        avgX += x;
        avgY += y;
        
        if (x < minX) minX = x;
        if (x > maxX) maxX = x;
    });
    
    avgX = Math.round(avgX / originalCards.length);
    avgY = Math.round(avgY / originalCards.length);
    
    // 根据侧边调整位置，确保对齐
    if (side === 'left') {
        // 左侧卡片：确定属于左侧区域（x < 400）
        if (avgX > 400) avgX = 100;
        // 确保与左侧其他卡片对齐
        const leftCards = document.querySelectorAll('.inv-card:not(.merged-card)');
        if (leftCards.length > 0) {
            // 取第一个左侧卡片的位置作为参考
            const firstLeftCard = leftCards[0];
            avgX = Math.max(50, firstLeftCard.offsetLeft);
        } else {
            avgX = Math.max(50, minX);
        }
    } else {
        // 右侧卡片：确保在右侧区域（x > 400）
        if (avgX < 400) avgX = 500;
        // 确保与右侧其他卡片对齐
        const rightCards = document.querySelectorAll('.bank-card:not(.merged-card)');
        if (rightCards.length > 0) {
            // 取第一个右侧卡片的位置作为参考
            const firstRightCard = rightCards[0];
            avgX = Math.min(800, firstRightCard.offsetLeft);
        } else {
            avgX = Math.min(800, maxX);
        }
    }
    
    // 确保y坐标在合理范围内
    avgY = Math.max(50, Math.min(600, avgY));
    
    // 创建合并卡片
    const mergedCard = createUniversalMergedCard(mergeId, originalCards, totalAmount, companyNames, side, avgX, avgY);
    
    // 隐藏原始卡片并标记，保存原始display值
    originalCards.forEach(card => {
        // 保存原始display值
        if (!card.dataset.originalDisplay) {
            card.dataset.originalDisplay = card.style.display || '';
        }
        card.style.display = 'none';
        card.dataset.mergedInto = mergeId;
    });
    
    // 存储合并信息
    mergedCards[side][mergeId] = {
        cards: cardIds,
        originalCards: originalCards,
        totalAmount: totalAmount,
        companyNames: Array.from(companyNames),
        side: side,
        cardType: cardType,
        x: avgX,
        y: avgY,
        // 保存原始卡片的display值
        originalDisplays: originalCards.map(card => card.style.display || '')
    };
    
    console.log(`${side}侧卡片合并完成: ${cardIds.length}张卡片`);
    
    // 持久化到数据库
    const sourceTable = isBankCard ? 'bank_flow' : (window.currentTargetTable || 'in_invoice');
    fetch('/api/save_card_merge', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            merge_id: mergeId,
            side: side,
            card_ids: cardIds.join(','),
            source_table: sourceTable,
            total_amount: totalAmount,
            company_names: Array.from(companyNames).join(',')
        })
    }).then(r => r.json()).then(res => {
        if (res.success) console.log('合并记录已持久化:', mergeId);
        else console.error('合并记录持久化失败:', res);
    }).catch(e => console.error('合并记录持久化异常:', e));
    
    return mergeId;
}

/**
 * 合并跨侧卡片（左侧与右侧）
 */
function mergeCrossSideCards(cardIds) {
    if (cardIds.length < 2) {
        console.warn('需要至少2张卡片进行合并');
        return;
    }
    
    // 获取卡片元素
    const cards = [];
    let hasLeftCard = false;
    let hasRightCard = false;
    
    cardIds.forEach(cardId => {
        const card = document.querySelector(`[data-id="${cardId}"]`);
        if (card) {
            cards.push(card);
            if (card.classList.contains('inv-card')) {
                hasLeftCard = true;
            }
            if (card.classList.contains('bank-card')) {
                hasRightCard = true;
            }
        }
    });
    
    // 验证是否包含左右两侧卡片
    if (!hasLeftCard || !hasRightCard) {
        console.warn('跨侧合并需要至少一张左侧卡片和一张右侧卡片');
        return;
    }
    
    console.log(`合并跨侧卡片:`, cardIds);
    
    // 收集原始卡片数据
    const originalCards = [];
    let totalAmount = 0;
    const companyNames = new Set();
    
    cards.forEach(card => {
        originalCards.push(card);
        
        // 获取金额
        const amount = parseFloat(card.dataset.amount || 0);
        totalAmount += amount;
        
        // 获取公司名
        const name = card.dataset.name || '未知公司';
        companyNames.add(name);
    });
    
    // 计算平均位置（左侧卡片和右侧卡片的中间位置）
    let totalX = 0;
    let totalY = 0;
    cards.forEach(card => {
        totalX += card.offsetLeft;
        totalY += card.offsetTop;
    });
    
    const avgX = Math.round(totalX / cards.length);
    const avgY = Math.round(totalY / cards.length);
    
    // 生成合并ID
    const mergeId = `cross-merge-${Date.now()}-${Math.random().toString(36).substr(2, 9)}`;
    
    // 创建合并卡片（跨侧合并，我们将其放在中间位置）
    const side = 'cross'; // 跨侧合并
    createUniversalMergedCard(mergeId, originalCards, totalAmount, companyNames, side, avgX, avgY);
    
    // 隐藏原始卡片并标记为已合并
    cards.forEach(card => {
        // 保存原始display值
        if (!card.dataset.originalDisplay) {
            card.dataset.originalDisplay = card.style.display || '';
        }
        card.style.display = 'none';
        card.dataset.mergedInto = mergeId;
    });
    
    // 存储合并信息（存储在cross侧）
    if (!mergedCards.cross) {
        mergedCards.cross = {};
    }
    mergedCards.cross[mergeId] = {
        cards: cardIds,
        originalCards: originalCards,
        totalAmount: totalAmount,
        companyNames: Array.from(companyNames),
        side: 'cross',
        cardType: 'cross',
        x: avgX,
        y: avgY,
        // 保存原始卡片的display值
        originalDisplays: originalCards.map(card => card.style.display || '')
    };
    
    console.log(`✅ 跨侧卡片合并完成: ${cardIds.length}张卡片（${hasLeftCard ? '左' : ''}${hasRightCard ? '右' : ''}），总金额 ¥${totalAmount.toFixed(2)}，公司: ${Array.from(companyNames).join(', ')}`);
    
    // 注意：不更新控制面板（根据用户要求）
    // updateUniversalMergeControls();
    
    return mergeId;
}

/**
 * 创建通用合并卡片
 */
function createUniversalMergedCard(id, originalCards, totalAmount, companyNames, side, x, y) {
    const isRightSide = side === 'right';
    const cardType = isRightSide ? 'bank' : 'inv';
    const sideName = isRightSide ? '右侧' : '左侧';
    const sideClass = isRightSide ? 'right-merged' : 'left-merged';
    
    const div = document.createElement('div');
    div.className = `card merged-card universal-merged ${sideClass} ${cardType}-card`;
    div.style.left = x + 'px';
    div.style.top = y + 'px';
    div.dataset.id = id;
    div.dataset.type = cardType; // 'bank' 或 'inv'，用于磁吸检测
    div.dataset.side = side;
    div.dataset.originalCards = originalCards.map(c => c.dataset.id).join(',');
    div.dataset.totalAmount = totalAmount.toFixed(2);
    
    // 提取公司名称用于顶部显示
    const nameArr = Array.from(companyNames).filter(n => n && n !== '未知公司' && n !== '未知单位');
    let companyTitle = '';
    if (nameArr.length === 1) {
        companyTitle = nameArr[0];
    } else if (nameArr.length > 1) {
        companyTitle = nameArr.join(' / ');
    } else {
        companyTitle = '未知单位';
    }
    
    // 添加公司名称到 dataset，供磁吸关联使用
    div.dataset.name = companyTitle;
    
    // 构建卡片内容 - 顶部显示公司名称
    const contentHTML = `
        <div class="merged-header">
            <div style="display:flex; justify-content:space-between; align-items:center;">
                <div style="font-weight:bold; color:white; font-size:13px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; max-width:180px;" title="${companyTitle}">
                    ${companyTitle}
                </div>
                <div class="card-count-badge">
                    ${originalCards.length}张
                </div>
            </div>
        </div>
        
        <div style="padding:15px;">
            <div class="total-amount">
                ¥${totalAmount.toFixed(2)}
            </div>
            
            <div class="card-list" style="max-height:120px; overflow-y:auto; margin-top:10px;">
                ${originalCards.map(card => `
                    <div class="card-item" style="padding:5px 0; border-bottom:1px solid #f0f0f0; font-size:11px;">
                        <div style="display:flex; justify-content:space-between;">
                            <span>${card.dataset.name || '未知'}</span>
                            <span style="font-weight:bold; color:#333;">¥${parseFloat(card.dataset.amount || 0).toFixed(2)}</span>
                        </div>
                    </div>
                `).join('')}
            </div>
            
            <div style="display:flex; justify-content:space-between; margin-top:15px;">
                <button class="unbind-btn" data-merge-id="${id}" style="padding:5px 10px; background:#dc3545; color:white; border:none; border-radius:4px; cursor:pointer; font-size:11px;">
                    解除绑定
                </button>
                <button class="move-btn" style="padding:5px 10px; background:#6c757d; color:white; border:none; border-radius:4px; cursor:pointer; font-size:11px;">
                    移动
                </button>
            </div>
        </div>
    `;
    
    div.innerHTML = contentHTML;
    
    // 添加解除绑定按钮的事件监听器
    const unbindBtn = div.querySelector('.unbind-btn');
    if (unbindBtn) {
        unbindBtn.addEventListener('click', function(e) {
            e.stopPropagation();
            unbindUniversalMerge(id);
        });
    }
    
    // 添加拖拽功能（使用原有的通用拖拽）
    makeUniversalDraggable(div);
    
    // 双击查看详情
    div.addEventListener('dblclick', function() {
        const companyList = Array.from(companyNames).join('\n');
        alert(`合并卡片详情:\n公司: ${companyTitle}\n包含 ${originalCards.length} 张卡片\n总金额: ¥${totalAmount.toFixed(2)}\n\n卡片ID: ${originalCards.map(c => c.dataset.id).join(', ')}`);
    });
    
    document.getElementById('canvas').appendChild(div);
    return div;
}

/**
 * 处理合并卡片的磁吸关联
 */
async function handleMergedCardSnapping(draggedCard, targetCard) {
    // 移除磁吸效果
    document.querySelectorAll('.snapping').forEach(c => c.classList.remove('snapping'));
    
    // 获取双方卡片的信息
    const draggedIsMerged = draggedCard.classList.contains('merged-card');
    const targetIsMerged = targetCard.classList.contains('merged-card');
    
    // 获取银行侧和发票侧
    const draggedIsBankCard = draggedCard.classList.contains('bank-card') || draggedCard.dataset.type === 'bank';
    const targetIsBankCard = targetCard.classList.contains('bank-card') || targetCard.dataset.type === 'bank';
    
    // 必须是跨侧磁吸（左右关联）
    if (draggedIsBankCard === targetIsBankCard) {
        return;
    }
    
    const bankCard = draggedIsBankCard ? draggedCard : targetCard;
    const invCard = draggedIsBankCard ? targetCard : draggedCard;
    
    // 获取金额（合并卡片用 totalAmount，单张卡片用 amount）
    const bankAmt = parseFloat(bankCard.dataset.totalAmount || bankCard.dataset.amount || 0).toFixed(2);
    const invAmt = parseFloat(invCard.dataset.totalAmount || invCard.dataset.amount || 0).toFixed(2);
    
    const bankName = bankCard.dataset.name || bankCard.querySelector('.company-title')?.textContent || '未知单位';
    const invName = invCard.dataset.name || invCard.querySelector('.company-title')?.textContent || '未知单位';
    
    // 获取 ID（合并卡片需要获取所有子 ID，单张卡片直接用 dataset.id）
    const bankIds = bankCard.classList.contains('merged-card') 
        ? getMergedCardIds(bankCard) 
        : [bankCard.dataset.id];
    const invIds = invCard.classList.contains('merged-card') 
        ? getMergedCardIds(invCard) 
        : [invCard.dataset.id];
    
    if (bankIds.length === 0 || invIds.length === 0) {
        alert('错误：无法获取卡片 ID');
        return;
    }
    
    const confirmMsg = `确定永久关联吗？\n\n银行流水: ${bankName}\n金额: ¥${bankAmt}\n包含 ${bankIds.length} 张卡片\n\n发票: ${invName}\n金额: ¥${invAmt}\n包含 ${invIds.length} 张卡片\n\n关联后将保存至工单，刷新不丢失。`;
    
    if (!confirm(confirmMsg)) {
        return;
    }
    
    try {
        const invoiceType = (typeof currentTargetTable !== 'undefined' && currentTargetTable === 'in_invoice') ? 'in' : 'out';
        const res = await fetch('/api/save_match', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ 
                bank_ids: bankIds, 
                inv_ids: invIds,
                invoice_type: invoiceType
            })
        });
        const result = await res.json();
        if (result.success) {
            // 刷新页面重新加载数据
            if (typeof loadData === 'function' && typeof currentTargetTable !== 'undefined') {
                loadData(currentTargetTable);
            } else {
                location.reload();
            }
        } else {
            alert('关联失败: ' + (result.message || '未知错误'));
        }
    } catch (e) {
        alert('关联请求异常: ' + e.message);
    }
}

/**
 * 获取合并卡片包含的所有原始卡片 ID
 */
function getMergedCardIds(mergedCard) {
    // 优先从 DOM 的 dataset.originalCards 获取（创建合并卡片时已设置）
    if (mergedCard.dataset.originalCards) {
        const ids = mergedCard.dataset.originalCards.split(',').map(id => id.trim()).filter(id => id);
        if (ids.length > 0) {
            return ids;
        }
    }
    
    // 备用：从内存中查找
    const mergeId = mergedCard.dataset.id;
    let side = null;
    if (mergedCards.left && mergedCards.left[mergeId]) {
        side = 'left';
    } else if (mergedCards.right && mergedCards.right[mergeId]) {
        side = 'right';
    }
    
    if (side && mergedCards[side][mergeId] && mergedCards[side][mergeId].cards) {
        return mergedCards[side][mergeId].cards;
    }
    
    return [];
}

/**
 * 使元素可拖拽（通用版 - 自包含拖拽，不依赖模板的全局事件）
 */
function makeUniversalDraggable(element) {
    element.style.cursor = 'move';
    
    let isDragging = false;
    let dragOffsetX = 0, dragOffsetY = 0;
    
    function onMouseMove(e) {
        if (!isDragging) return;
        element.style.left = (e.clientX - dragOffsetX) + 'px';
        element.style.top  = (e.clientY - dragOffsetY) + 'px';
        
        // 合并卡片的磁吸感应（与对侧卡片磁吸）
        const SNAP_THRESHOLD = 120;
        const isBankCard = element.classList.contains('bank-card') || element.dataset.type === 'bank';
        const targetSelector = isBankCard ? '.inv-card, .merged-card.inv-card' : '.bank-card, .merged-card.bank-card';
        const targets = document.querySelectorAll(targetSelector);
        
        targets.forEach(t => {
            if (t === element) return;
            const dist = Math.sqrt(
                Math.pow(element.offsetLeft - t.offsetLeft, 2) + 
                Math.pow(element.offsetTop - t.offsetTop, 2)
            );
            if (dist < SNAP_THRESHOLD) {
                t.classList.add('snapping');
            } else {
                t.classList.remove('snapping');
            }
        });
    }
    
    function onMouseUp() {
        if (!isDragging) return;
        isDragging = false;
        element.style.cursor = 'move';
        document.removeEventListener('mousemove', onMouseMove);
        document.removeEventListener('mouseup', onMouseUp);
        
        // 检查磁吸关联（合并卡片与对侧卡片）
        const snappingTarget = document.querySelector('.snapping');
        if (snappingTarget) {
            handleMergedCardSnapping(element, snappingTarget);
        }
        
        element.style.zIndex = 10;
    }
    
    element.addEventListener('mousedown', function(e) {
        // 不拦截按钮点击
        if (e.target.closest('.unbind-btn') || e.target.closest('.move-btn')) return;
        
        isDragging = true;
        element.style.zIndex = 1001;
        element.style.cursor = 'grabbing';
        dragOffsetX = e.clientX - element.offsetLeft;
        dragOffsetY = e.clientY - element.offsetTop;
        
        document.addEventListener('mousemove', onMouseMove);
        document.addEventListener('mouseup', onMouseUp);
        
        e.stopPropagation();
        e.preventDefault();
    });
    
    // 右键选择功能
    element.addEventListener('contextmenu', function(e) {
        e.preventDefault();
        toggleUniversalCardSelection(element);
        return false;
    });
}

/**
 * 切换卡片选择状态（通用版）
 */
function toggleUniversalCardSelection(card) {
    if (card.classList.contains('selected-for-merge')) {
        card.classList.remove('selected-for-merge');
        selectedCards.delete(card.dataset.id);
        console.log(`取消选择卡片: ${card.dataset.id}`);
    } else {
        card.classList.add('selected-for-merge');
        selectedCards.add(card.dataset.id);
        console.log(`选择卡片: ${card.dataset.id}`);
    }
    
    // 注意：不更新控制面板（根据用户要求）
    // updateUniversalMergeControls();
}

/**
 * 解除通用合并
 */
function unbindUniversalMerge(mergeId) {
    if (!confirm('确定要解除这个合并吗？原始卡片将恢复显示。')) {
        return;
    }
    
    console.log(`尝试解除合并: ${mergeId}`);
    
    // 查找合并卡片属于哪一侧
    let side = null;
    if (mergedCards.left[mergeId]) {
        side = 'left';
    } else if (mergedCards.right[mergeId]) {
        side = 'right';
    }
    
    if (!side) {
        console.error('未找到合并卡片:', mergeId);
        alert('错误：未找到要解除的合并卡片');
        return;
    }
    
    const mergeInfo = mergedCards[side][mergeId];
    console.log(`找到${side}侧合并信息，包含${mergeInfo.originalCards.length}张原始卡片`);
    
    // 恢复原始卡片 - 使用更可靠的方式
    console.log(`尝试恢复 ${mergeInfo.cards.length} 张原始卡片:`, mergeInfo.cards);
    
    mergeInfo.cards.forEach(cardId => {
        // 通过ID重新查找卡片元素
        const card = document.querySelector(`.card[data-id="${cardId}"]`);
        if (card) {
            // 恢复原始显示方式（使用保存的display值）
            const originalDisplay = card.dataset.originalDisplay || '';
            card.style.display = originalDisplay;
            
            // 清理标记
            if (card.dataset.mergedInto) {
                delete card.dataset.mergedInto;
            }
            if (card.dataset.originalDisplay) {
                delete card.dataset.originalDisplay;
            }
            
            console.log(`✅ 恢复卡片: ${cardId}, display: ${originalDisplay}`);
        } else {
            console.warn(`⚠️ 未找到卡片元素: ${cardId}`);
            
            // 尝试其他选择器
            const altCard = document.querySelector(`[data-id="${cardId}"]`);
            if (altCard) {
                console.log(`使用备用选择器找到卡片: ${cardId}`);
                const originalDisplay = altCard.dataset.originalDisplay || '';
                altCard.style.display = originalDisplay;
                
                if (altCard.dataset.mergedInto) {
                    delete altCard.dataset.mergedInto;
                }
                if (altCard.dataset.originalDisplay) {
                    delete altCard.dataset.originalDisplay;
                }
            }
        }
    });
    
    // 移除合并卡片 - 使用更可靠的选择器
    const mergedCard = document.querySelector(`.card[data-id="${mergeId}"]`);
    if (mergedCard) {
        console.log(`找到合并卡片，正在移除: ${mergeId}`);
        mergedCard.remove();
    } else {
        // 尝试其他选择器
        const altSelector = `.merged-card[data-id="${mergeId}"], .universal-merged[data-id="${mergeId}"]`;
        const altCard = document.querySelector(altSelector);
        if (altCard) {
            console.log(`使用备用选择器找到合并卡片，正在移除: ${mergeId}`);
            altCard.remove();
        } else {
            console.warn(`未找到合并卡片元素: ${mergeId}`);
        }
    }
    
    // 从存储中移除
    delete mergedCards[side][mergeId];
    
    // 从数据库中删除持久化记录
    fetch(`/api/delete_card_merge/${encodeURIComponent(mergeId)}`, {
        method: 'DELETE'
    }).then(r => r.json()).then(res => {
        if (res.success) console.log('合并记录已从数据库删除:', mergeId);
        else console.error('合并记录删除失败:', res);
    }).catch(e => console.error('合并记录删除异常:', e));
    
    console.log(`已解除${side === 'right' ? '右侧' : '左侧'}合并: ${mergeId}`);
    
    // 注意：不更新控制面板（根据用户要求）
    // updateUniversalMergeControls();
    
    // 触发卡片重新排列（如果存在）
    if (typeof triggerCardAutoArrangeIfExists === 'function') {
        triggerCardAutoArrangeIfExists();
    }
}

/**
 * 为所有现有的卡片添加右键选择功能
 */
function addRightClickToAllCards() {
    const bankCards = document.querySelectorAll('.bank-card:not(.merged-card)');
    const invCards = document.querySelectorAll('.inv-card:not(.merged-card)');
    
    console.log(`为 ${bankCards.length + invCards.length} 张卡片添加右键选择功能...`);
    
    let addedCount = 0;
    
    // 为右侧卡片添加
    bankCards.forEach(card => {
        if (!card.dataset.rightClickAdded) {
            card.addEventListener('contextmenu', function(e) {
                e.preventDefault();
                toggleUniversalCardSelection(card);
                return false;
            });
            
            card.style.cursor = 'move';
            card.dataset.rightClickAdded = 'true';
            addedCount++;
        }
    });
    
    // 为左侧卡片添加
    invCards.forEach(card => {
        if (!card.dataset.rightClickAdded) {
            card.addEventListener('contextmenu', function(e) {
                e.preventDefault();
                toggleUniversalCardSelection(card);
                return false;
            });
            
            card.style.cursor = 'move';
            card.dataset.rightClickAdded = 'true';
            addedCount++;
        }
    });
    
    console.log(`✅ 已为 ${addedCount} 张卡片添加右键选择功能`);
}

/**
 * 添加通用合并控制面板
 */
function addUniversalMergeControls() {
    // 移除现有的控制面板（如果存在）
    const existingControls = document.getElementById('universal-merge-controls');
    if (existingControls) {
        existingControls.remove();
    }
    
    const controlsHTML = `
        <div id="universal-merge-controls" style="position:fixed; bottom:20px; right:20px; background:white; padding:15px; border-radius:10px; box-shadow:0 4px 20px rgba(0,0,0,0.15); z-index:10000; min-width:300px;">
            <div style="font-weight:bold; margin-bottom:10px; color:#333; border-bottom:1px solid #eee; padding-bottom:5px;">
                🧲 通用卡片合并控制面板
            </div>
            
            <div style="margin-bottom:10px; font-size:12px; color:#666;">
                <div>已选择: <span id="selected-count">0</span> 张卡片</div>
                <div>左侧合并: <span id="left-merge-count">0</span> 组</div>
                <div>右侧合并: <span id="right-merge-count">0</span> 组</div>
            </div>
            
            <div style="display:flex; gap:8px; margin-bottom:10px;">
                <button id="merge-selected-btn" style="flex:1; padding:8px 12px; background:#007bff; color:white; border:none; border-radius:5px; cursor:pointer; font-size:12px;" disabled>
                    合并选中卡片 (Ctrl+M)
                </button>
                <button id="clear-selection-btn" style="padding:8px 12px; background:#6c757d; color:white; border:none; border-radius:5px; cursor:pointer; font-size:12px;">
                    取消选择 (Esc)
                </button>
            </div>
            
            <div style="font-size:11px; color:#999; border-top:1px solid #eee; padding-top:10px;">
                <div>📌 使用说明:</div>
                <div>1. 右键点击卡片选择/取消选择</div>
                <div>2. 按Ctrl+M合并选中的同侧卡片</div>
                <div>3. 拖拽卡片靠近同侧卡片自动磁吸合并</div>
                <div>4. 点击"解除绑定"按钮拆分合并卡片</div>
            </div>
        </div>
    `;
    
    document.body.insertAdjacentHTML('beforeend', controlsHTML);
    
    // 绑定控制面板事件
    bindUniversalControlEvents();
    
    console.log('✅ 通用合并控制面板已添加');
}

/**
 * 绑定通用控制面板事件
 */
function bindUniversalControlEvents() {
    document.getElementById('merge-selected-btn').addEventListener('click', function() {
        mergeSelectedCards();
    });
    
    document.getElementById('clear-selection-btn').addEventListener('click', function() {
        clearUniversalSelection();
    });
}

/**
 * 更新通用合并控制面板
 */
function updateUniversalMergeControls() {
    const selectedCount = selectedCards.size;
    const leftMergeCount = Object.keys(mergedCards.left).length;
    const rightMergeCount = Object.keys(mergedCards.right).length;
    
    document.getElementById('selected-count').textContent = selectedCount;
    document.getElementById('left-merge-count').textContent = leftMergeCount;
    document.getElementById('right-merge-count').textContent = rightMergeCount;
    
    const mergeBtn = document.getElementById('merge-selected-btn');
    mergeBtn.disabled = selectedCount < 2;
    
    console.log(`控制面板更新: 选择${selectedCount}张, 左侧合并${leftMergeCount}组, 右侧合并${rightMergeCount}组`);
}

/**
 * 合并选中的卡片
 */
function mergeSelectedCards() {
    if (selectedCards.size < 2) {
        alert('请至少选择2张卡片进行合并');
        return;
    }
    
    // 获取选中的卡片
    const selectedCardElements = [];
    selectedCards.forEach(cardId => {
        // 修复选择器：卡片有 .bank-card 或 .inv-card 类，以及 data-id 属性
        const card = document.querySelector(`[data-id="${cardId}"]`);
        if (card) {
            selectedCardElements.push(card);
        }
    });
    
    if (selectedCardElements.length < 2) {
        alert('有效卡片数量不足，无法合并');
        return;
    }
    
    // 检查是否同侧
    const firstCardType = selectedCardElements[0].classList.contains('bank-card') ? 'bank' : 'inv';
    const allSameSide = selectedCardElements.every(card =>
        (firstCardType === 'bank' && card.classList.contains('bank-card')) ||
        (firstCardType === 'inv' && card.classList.contains('inv-card'))
    );
    
    if (!allSameSide) {
        alert('只能合并同侧卡片（左侧卡片与左侧卡片合并，右侧卡片与右侧卡片合并）');
        return;
    }
    
    // 合并同侧卡片
    const cardIds = Array.from(selectedCards);
    mergeSameSideCards(cardIds);
    
    // 清除选择
    clearUniversalSelection();
    
    // 更新合并按钮文本
    updateMergeButtonText();
}

/**
 * 清除通用选择
 */
function clearUniversalSelection() {
    selectedCards.forEach(cardId => {
        const card = document.querySelector(`.card[data-id="${cardId}"]`);
        if (card) {
            card.classList.remove('selected-for-merge');
        }
    });
    
    selectedCards.clear();
    // 注意：不更新控制面板（根据用户要求）
    // updateUniversalMergeControls();
    
    console.log('✅ 已清除所有卡片选择');
}

/**
 * 绑定通用合并事件
 */
function bindUniversalMergeEvents() {
    // 键盘事件
    document.addEventListener('keydown', function(e) {
        if (e.ctrlKey && e.key === 'm') {
            e.preventDefault();
            mergeSelectedCards();
        }
        
        if (e.key === 'Escape') {
            clearUniversalSelection();
        }
    });
    
    console.log('✅ 通用合并事件已绑定');
}

/**
 * 添加合并按钮到画布右上方
 */
function addMergeButtonToCanvas() {
    // 查找画布元素
    const canvas = document.getElementById('canvas');
    if (!canvas) {
        console.warn('⚠️ 未找到画布元素 (#canvas)，无法添加合并按钮');
        return;
    }
    
    // 检查是否已存在合并按钮
    if (document.getElementById('universal-merge-button')) {
        console.log('✅ 合并按钮已存在，跳过添加');
        return;
    }
    
    // 创建合并按钮
    const mergeButton = document.createElement('button');
    mergeButton.id = 'universal-merge-button';
    mergeButton.className = 'universal-merge-button';
    mergeButton.innerHTML = '合并选中卡片 (0)';
    mergeButton.title = '合并选中的同侧卡片 (Ctrl+M)';
    
    // 设置按钮样式
    mergeButton.style.cssText = `
        position: absolute;
        top: 10px;
        right: 10px;
        z-index: 1000;
        background: linear-gradient(135deg, #4CAF50, #2E7D32);
        color: white;
        border: none;
        border-radius: 20px;
        padding: 10px 20px;
        font-size: 14px;
        font-weight: bold;
        cursor: pointer;
        box-shadow: 0 4px 12px rgba(76, 175, 80, 0.3);
        transition: all 0.3s ease;
        display: flex;
        align-items: center;
        gap: 8px;
    `;
    
    // 添加悬停效果
    mergeButton.onmouseenter = function() {
        this.style.transform = 'translateY(-2px)';
        this.style.boxShadow = '0 6px 16px rgba(76, 175, 80, 0.4)';
    };
    
    mergeButton.onmouseleave = function() {
        this.style.transform = 'translateY(0)';
        this.style.boxShadow = '0 4px 12px rgba(76, 175, 80, 0.3)';
    };
    
    // 添加点击事件
    mergeButton.onclick = function() {
        mergeSelectedCards();
    };
    
    // 将按钮添加到画布
    canvas.appendChild(mergeButton);
    
    console.log('✅ 合并按钮已添加到画布右上方');
    
    // 定期更新按钮文本
    setInterval(updateMergeButtonText, 1000);
}

/**
 * 更新合并按钮文本
 */
function updateMergeButtonText() {
    const mergeButton = document.getElementById('universal-merge-button');
    if (!mergeButton) return;
    
    const selectedCount = selectedCards.size;
    // 通过 DOM classList 判断左右侧，而非 ID 前缀（ID 是纯数字 rowid）
    let leftSelected = 0, rightSelected = 0;
    selectedCards.forEach(cardId => {
        const card = document.querySelector(`[data-id="${cardId}"]`);
        if (card) {
            if (card.classList.contains('inv-card')) leftSelected++;
            else if (card.classList.contains('bank-card')) rightSelected++;
        }
    });
    
    if (selectedCount === 0) {
        mergeButton.innerHTML = '合并选中卡片 (0)';
        mergeButton.style.background = 'linear-gradient(135deg, #9E9E9E, #757575)';
        mergeButton.title = '请先勾选要合并的卡片';
    } else if (leftSelected > 0 && rightSelected > 0) {
        mergeButton.innerHTML = `⚠️ 不能跨侧合并 (${selectedCount})`;
        mergeButton.style.background = 'linear-gradient(135deg, #FF9800, #F57C00)';
        mergeButton.title = '左侧和右侧卡片不能合并，请选择同侧卡片';
    } else {
        mergeButton.innerHTML = `合并选中卡片 (${selectedCount})`;
        mergeButton.style.background = 'linear-gradient(135deg, #4CAF50, #2E7D32)';
        mergeButton.title = `点击合并 ${selectedCount} 张${leftSelected > 0 ? '左侧' : '右侧'}卡片 (Ctrl+M)`;
    }
}

/**
 * 为所有卡片添加勾选框选择功能
 */
function addCheckboxToAllCards() {
    // 为现有卡片添加勾选框
    addCheckboxesToExistingCards();
    
    // 监听新卡片添加事件
    const observer = new MutationObserver(function(mutations) {
        mutations.forEach(function(mutation) {
            if (mutation.addedNodes.length) {
                addCheckboxesToExistingCards();
            }
        });
    });
    
    // 开始观察画布变化
    const canvas = document.getElementById('canvas');
    if (canvas) {
        observer.observe(canvas, { childList: true, subtree: true });
    }
    
    console.log('✅ 卡片勾选框选择功能已添加');
}

/**
 * 为现有卡片添加勾选框
 */
function addCheckboxesToExistingCards() {
    // 查找所有卡片（排除已合并的卡片）
    const cards = document.querySelectorAll('.bank-card:not(.merged-card), .inv-card:not(.merged-card)');
    
    cards.forEach(card => {
        // 检查是否已添加勾选框
        if (card.querySelector('.merge-checkbox')) {
            return;
        }
        
        // 获取卡片ID
        const cardId = card.getAttribute('data-id');
        if (!cardId) return;
        
        // 创建勾选框容器
        const checkboxContainer = document.createElement('div');
        checkboxContainer.className = 'merge-checkbox-container';
        checkboxContainer.style.cssText = `
            position: absolute;
            top: 5px;
            left: 5px;
            z-index: 10;
            width: 20px;
            height: 20px;
            display: flex;
            align-items: center;
            justify-content: center;
        `;
        
        // 创建勾选框
        const checkbox = document.createElement('input');
        checkbox.type = 'checkbox';
        checkbox.className = 'merge-checkbox';
        checkbox.dataset.cardId = cardId;
        checkbox.style.cssText = `
            width: 18px;
            height: 18px;
            cursor: pointer;
            accent-color: #4CAF50;
        `;
        
        // 设置勾选框状态
        checkbox.checked = selectedCards.has(cardId);
        
        // 添加勾选框事件
        checkbox.addEventListener('change', function() {
            const cardId = this.dataset.cardId;
            const cardElement = document.querySelector(`[data-id="${cardId}"]`);
            
            if (this.checked) {
                // 选中卡片
                selectedCards.add(cardId);
                if (cardElement) {
                    cardElement.classList.add('selected-for-merge');
                    cardElement.style.boxShadow = '0 0 0 3px #4CAF50';
                }
            } else {
                // 取消选中
                selectedCards.delete(cardId);
                if (cardElement) {
                    cardElement.classList.remove('selected-for-merge');
                    cardElement.style.boxShadow = '';
                }
            }
            
            console.log(`📌 卡片选择更新: ${cardId} ${this.checked ? '选中' : '取消'}, 当前选中 ${selectedCards.size} 张`);
            
            // 更新合并按钮文本
            updateMergeButtonText();
        });
        
        // 将勾选框添加到容器
        checkboxContainer.appendChild(checkbox);
        
        // 将容器添加到卡片
        card.appendChild(checkboxContainer);
        
        // 添加卡片点击事件（点击卡片主体也触发勾选框）
        // 用 mousedown/mouseup 位移判断区分点击和拖拽，避免拖拽时误触勾选
        let _mdX = 0, _mdY = 0, _mdTime = 0;
        card.addEventListener('mousedown', function(e) {
            _mdX = e.clientX; _mdY = e.clientY; _mdTime = Date.now();
        });
        card.addEventListener('click', function(e) {
            // 如果点击的是勾选框本身，不重复触发
            if (e.target.closest('.merge-checkbox-container')) {
                return;
            }
            // 拖拽判定：鼠标移动超过 8px 或按住超过 300ms 视为拖拽，不切换勾选
            const dist = Math.sqrt(Math.pow(e.clientX - _mdX, 2) + Math.pow(e.clientY - _mdY, 2));
            const elapsed = Date.now() - _mdTime;
            if (dist > 8 || elapsed > 300) {
                return;
            }
            
            const checkbox = this.querySelector('.merge-checkbox');
            if (checkbox) {
                checkbox.checked = !checkbox.checked;
                checkbox.dispatchEvent(new Event('change'));
            }
        });
    });
}

/**
 * 启动通用磁吸检测
 */
function startUniversalMergeCheck() {
    if (mergeCheckInterval) clearInterval(mergeCheckInterval);
    mergeCheckInterval = setInterval(checkCrossSideOverlap, 500); // 每500ms检查一次跨侧重叠
    console.log('✅ 跨侧磁吸检测已启动');
}

/**
 * 停止通用磁吸检测
 */
function stopUniversalMergeCheck() {
    if (mergeCheckInterval) {
        clearInterval(mergeCheckInterval);
        mergeCheckInterval = null;
        console.log('✅ 通用磁吸检测已停止');
    }
}

/**
 * 重置通用卡片合并功能
 */
function resetUniversalCardMerge() {
    // 解除所有合并
    Object.keys(mergedCards.left).forEach(mergeId => {
        unbindUniversalMerge(mergeId);
    });
    Object.keys(mergedCards.right).forEach(mergeId => {
        unbindUniversalMerge(mergeId);
    });
    
    // 清除选择
    clearUniversalSelection();
    
    // 停止检测
    stopUniversalMergeCheck();
    
    // 移除控制面板
    const controls = document.getElementById('universal-merge-controls');
    if (controls) {
        controls.remove();
    }
    
    console.log('✅ 通用卡片合并功能已重置');
}

// 导出到全局作用域
window.CardMergeUniversal = {
    init: initCardMergeUniversal,
    mergeSelected: mergeSelectedCards,
    clearSelection: clearUniversalSelection,
    reset: resetUniversalCardMerge,
    getMergedCards: () => mergedCards,
    getSelectedCards: () => Array.from(selectedCards)
};

console.log('✅ 通用卡片合并模块已加载');
