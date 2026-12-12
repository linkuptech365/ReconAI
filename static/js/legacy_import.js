(function () {
    var overlay, sourceSel, fileInput, dryRunBox, submitBtn, resultBox;

    function init() {
        overlay = document.getElementById('legacyImportOverlay');
        sourceSel = document.getElementById('legacyImportSource');
        fileInput = document.getElementById('legacyImportFile');
        dryRunBox = document.getElementById('legacyImportDryRun');
        submitBtn = document.getElementById('legacyImportSubmit');
        resultBox = document.getElementById('legacyImportResult');
    }

    function esc(s) {
        return (typeof escapeHtml === 'function') ? escapeHtml(String(s)) : String(s).replace(/[&<>"]/g, function (c) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c];
        });
    }

    function showResult(html, isError) {
        resultBox.className = 'li-result show' + (isError ? ' error' : '');
        resultBox.innerHTML = html;
    }

    window.openLegacyImport = function () {
        if (!overlay) init();
        var entities = window.__ENTITIES__ || [];
        sourceSel.innerHTML = entities.map(function (e) {
            return '<option value="' + esc(e.code) + '">' + esc(e.name || e.code) + '</option>';
        }).join('');
        resultBox.className = 'li-result';
        overlay.classList.add('show');
    };

    window.closeLegacyImport = function () {
        if (overlay) overlay.classList.remove('show');
    };

    window.submitLegacyImport = async function () {
        var file = fileInput.files[0];
        if (!file) { showResult('请先选择 Excel 文件', true); return; }
        var dryRun = dryRunBox.checked;

        var fd = new FormData();
        fd.append('file', file);
        fd.append('source', sourceSel.value);
        fd.append('dry_run', dryRun ? '1' : '0');

        submitBtn.disabled = true;
        showResult(dryRun ? '正在预检...' : '正在导入，请勿关闭页面...', false);
        try {
            var res = await fetch('/api/import/legacy_cost_sheet', { method: 'POST', body: fd, credentials: 'same-origin' });
            var data = await res.json().catch(function () { return {}; });
            if (!res.ok || !data.success) {
                var msg = (data.error && data.error.message) || data.message || ('请求失败（HTTP ' + res.status + '）');
                showResult(esc(msg), true);
                return;
            }
            var html = '<strong>' + (data.dry_run ? '预检完成（未写入）' : '导入完成') + '</strong><br>' +
                '读取项目：' + data.total_read + ' 条<br>' +
                (data.dry_run ? '将导入：' : '成功导入：') + data.imported + ' 条<br>' +
                '跳过（已存在/文件内重复）：' + data.skipped + ' 条（已存在 ' + data.skipped_existing +
                '，重复 ' + data.skipped_duplicate_in_file + '）<br>' +
                '无效行：' + data.invalid + ' 条　合并子产品行：' + data.children_merged + ' 行';
            if (data.invalid_rows && data.invalid_rows.length) {
                html += '<ul>' + data.invalid_rows.map(function (r) {
                    return '<li>第 ' + r.row + ' 行（' + esc(r.external_id) + '）：' + esc(r.reason) + '</li>';
                }).join('') + '</ul>';
            }
            if (data.warnings && data.warnings.length) {
                html += '<br>提示：<ul>' + data.warnings.map(function (w) { return '<li>' + esc(w) + '</li>'; }).join('') + '</ul>';
            }
            showResult(html, false);
            if (!data.dry_run && data.imported > 0 && typeof loadData === 'function') loadData();
        } catch (err) {
            showResult('网络错误：' + esc(err.message || err), true);
        } finally {
            submitBtn.disabled = false;
        }
    };
})();
