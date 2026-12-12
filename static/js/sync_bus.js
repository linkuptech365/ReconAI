/**
 * 跨标签页数据变更通知（财务对账画布 → 对账记录汇总表）。
 *
 * 主通道：BroadcastChannel('finance_sync')；
 * 兜底：写 localStorage 时间戳触发其他标签页的 storage 事件（旧浏览器 / 隐私模式下
 * BroadcastChannel 不可用时仍能通知）。两条通道同时发送，接收端按消息 id 去重。
 *
 * 用法：
 *   FinanceSync.notifyProjectUpdated(projectId, 'attach');   // 发送方（projectId 可为 null = 影响范围不明）
 *   const off = FinanceSync.onProjectUpdated(msg => { ... }); // 接收方，msg.projectId / msg.reason
 *
 * 发送方自己不会收到自己发出的消息。
 */
(function () {
  'use strict';
  if (window.FinanceSync) return;

  var CHANNEL_NAME = 'finance_sync';
  var STORAGE_KEY = 'finance_sync_ping';
  var clientId = Math.random().toString(36).slice(2) + Date.now().toString(36);

  var channel = null;
  try {
    if ('BroadcastChannel' in window) channel = new BroadcastChannel(CHANNEL_NAME);
  } catch (_) { channel = null; }

  var listeners = [];
  var seenIds = [];

  function remember(id) {
    seenIds.push(id);
    if (seenIds.length > 50) seenIds.shift();
  }

  function dispatch(msg) {
    if (!msg || msg.type !== 'project_updated' || msg.sender === clientId) return;
    if (seenIds.indexOf(msg.id) >= 0) return;
    remember(msg.id);
    listeners.slice().forEach(function (fn) {
      try { fn(msg); } catch (e) { console.error('[FinanceSync] 监听器异常：', e); }
    });
  }

  if (channel) {
    channel.onmessage = function (e) { dispatch(e.data); };
  }

  window.addEventListener('storage', function (e) {
    if (e.key !== STORAGE_KEY || !e.newValue) return;
    try { dispatch(JSON.parse(e.newValue)); } catch (_) { /* 忽略损坏的消息 */ }
  });

  function notifyProjectUpdated(projectId, reason) {
    var pid = Number(projectId);
    var msg = {
      type: 'project_updated',
      id: clientId + ':' + Date.now() + ':' + Math.random().toString(36).slice(2, 8),
      sender: clientId,
      projectId: pid > 0 ? pid : null,
      reason: reason || '',
      ts: Date.now()
    };
    if (channel) {
      try { channel.postMessage(msg); } catch (_) { /* 通道已关闭时依赖 storage 兜底 */ }
    }
    try { window.localStorage.setItem(STORAGE_KEY, JSON.stringify(msg)); } catch (_) { /* 存储不可用则忽略 */ }
  }

  function onProjectUpdated(fn) {
    if (typeof fn !== 'function') return function () {};
    listeners.push(fn);
    return function () {
      var i = listeners.indexOf(fn);
      if (i >= 0) listeners.splice(i, 1);
    };
  }

  window.FinanceSync = {
    notifyProjectUpdated: notifyProjectUpdated,
    onProjectUpdated: onProjectUpdated
  };
})();
