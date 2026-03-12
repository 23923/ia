/* ════════════════════════════════════════════════════════════
   Bird Note AI — app.js  (VS Code UI + file creation)
   ════════════════════════════════════════════════════════════ */

/* ─── Global state ──────────────────────────────────────────── */
let collections       = {};
let currentCollection = null;
let editFileName      = null;   // fichier en cours d'édition
let viewFileName      = null;   // fichier en cours de consultation
let renameFileName    = null;   // fichier en cours de renommage

const EDITABLE_EXTS = new Set([
    // Texte / code
    'txt','md','html','htm','csv','json','yaml','yml',
    'xml','py','js','ts','sql','sh','bash','toml','ini','log','cfg','conf',
    // Binaires (contenu texte extrait par Open-WebUI)
    'pdf','docx','xlsx','pptx',
]);
let expandedNodes     = new Set();
let selectedFiles     = new Set();
let currentView       = 'welcome';      // welcome | collection
let currentPanel      = 'explorer';     // explorer | search

/* ─── Init ──────────────────────────────────────────────────── */
document.addEventListener('DOMContentLoaded', () => {
    checkStatus();
    loadCollections();
    const _dropEl = document.getElementById('dropZone');
    if (_dropEl) setupDragDrop();
    const _fileEl = document.getElementById('fileInput');
    if (_fileEl) _fileEl.addEventListener('change', handleFileSelect);
    const _folderEl = document.getElementById('folderInput');
    if (_folderEl) _folderEl.addEventListener('change', handleFolderSelect);
});

/* ─── Helpers ───────────────────────────────────────────────── */
function escHtml(str) {
    return String(str)
        .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
        .replace(/"/g,'&quot;').replace(/'/g,'&#39;');
}

function encodePath(path) {
    return path.split('/').map(encodeURIComponent).join('/');
}

/* ─── API helper ─────────────────────────────────────────────── */
async function api(method, path, body = null) {
    const opts = { method, headers: {} };
    if (body && !(body instanceof FormData)) {
        opts.headers['Content-Type'] = 'application/json';
        opts.body = JSON.stringify(body);
    } else if (body) {
        opts.body = body;
    }
    const resp = await fetch(path, opts);
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || `Erreur ${resp.status}`);
    return data;
}

/* ─── Status ────────────────────────────────────────────────── */
async function checkStatus() {
    try {
        await api('GET', '/api/status');
        document.getElementById('statusDot').className  = 'status-dot ok';
        document.getElementById('statusText').textContent = 'Connecté';
    } catch {
        document.getElementById('statusDot').className  = 'status-dot err';
        document.getElementById('statusText').textContent = 'Déconnecté';
    }
}

/* ══════════════════════════════════════════════════════════════
   LAYOUT / NAVIGATION
   ══════════════════════════════════════════════════════════════ */

/** Switch sidebar panel (explorer / search) */
function setPanel(name) {
    currentPanel = name;
    document.querySelectorAll('.nav-item').forEach(el => el.classList.remove('active'));
    const btn = document.getElementById('nav-' + name);
    if (btn) btn.classList.add('active');
    document.querySelectorAll('.sidebar-panel').forEach(p => { p.classList.remove('active'); p.style.display = ''; });
    const panel = document.getElementById('panel-' + name);
    if (panel) { panel.classList.add('active'); }
}

/** Collapse / expand a sidebar section */
function toggleSection(secId) {
    const body = document.getElementById(secId);
    const chev = document.getElementById('chev-' + secId);
    if (!body) return;
    const collapsed = body.style.display === 'none';
    body.style.display = collapsed ? 'block' : 'none';
    if (chev) chev.classList.toggle('collapsed', !collapsed);
}

/** Switch main editor view */
function showView(name) {
    document.querySelectorAll('.view-panel').forEach(el => {
        el.classList.toggle('active', false);
        el.style.display = 'none';
    });
    const el = document.getElementById('view-' + name);
    if (el) { el.classList.add('active'); el.style.display = 'block'; }
    currentView = name;
}

function closeCollectionTab() {
    currentCollection = null;
    const badge = document.getElementById('topbarColBadge');
    if (badge) badge.style.display = 'none';
    showView('welcome');
}

/** Switch import tab in collection view */
function switchImportTab(name) {
    document.querySelectorAll('.import-tab').forEach(b => b.classList.toggle('active', b.dataset.itab === name));
    document.querySelectorAll('.import-pane').forEach(p => {
        p.style.display = p.id === 'itab-' + name ? 'block' : 'none';
    });
}

/** Show rename modal for a collection */
function showRenameColModal(event, path) {
    event.stopPropagation();
    const leaf = path.split('/').pop();
    document.getElementById('renameColOldPath').textContent = path;
    document.getElementById('renameColNewName').value = leaf;
    // store path for submit
    document.getElementById('renameColModal').dataset.path = path;
    const modal = new bootstrap.Modal(document.getElementById('renameColModal'));
    modal.show();
    setTimeout(() => {
        const inp = document.getElementById('renameColNewName');
        inp.focus();
        inp.select();
    }, 400);
}

async function doRenameCollection() {
    const modal = document.getElementById('renameColModal');
    const path  = modal.dataset.path;
    const newName = document.getElementById('renameColNewName').value.trim();
    if (!newName) return toast('Erreur', 'Nom requis', 'warning');

    showLoading('Renommage…');
    try {
        const data = await api('PATCH', `/api/collections/${encodePath(path)}/rename`, { new_name: newName });
        bootstrap.Modal.getInstance(modal).hide();
        // Update currentCollection if renamed
        if (currentCollection === path) {
            currentCollection = data.new_path;
        } else if (currentCollection && currentCollection.startsWith(path + '/')) {
            currentCollection = data.new_path + currentCollection.slice(path.length);
        }
        await loadCollections();
        if (currentCollection) selectCollection(currentCollection);
        toast('Succès', `Collection renommée en « ${newName} »`, 'success');
    } catch (e) { toast('Erreur', e.message, 'danger'); }
    hideLoading();
}

/* ══════════════════════════════════════════════════════════════
   COLLECTIONS
   ══════════════════════════════════════════════════════════════ */

async function loadCollections() {
    try {
        collections = await api('GET', '/api/collections');
        renderCollections();
        // Update welcome stats
        const totalFiles = Object.values(collections).reduce((s, c) => s + Object.keys(c.files || {}).length, 0);
        const ws = document.getElementById('welcomeStats');
        if (ws) ws.innerHTML = `
            <div class="wstat"><div class="wstat-num">${Object.keys(collections).length}</div><div class="wstat-label">Collections</div></div>
            <div class="wstat"><div class="wstat-num">${totalFiles}</div><div class="wstat-label">Documents</div></div>`;
    } catch (e) {
        toast('Erreur de chargement', e.message, 'danger');
    }
}

function renderCollections() {
    const list = document.getElementById('collectionsList');
    list.innerHTML = '';
    if (Object.keys(collections).length === 0) {
        list.innerHTML = '<div style="padding:8px 12px;font-size:12px;color:#858585">Aucune collection</div>';
        return;
    }
    const tree = buildTree(collections);
    list.appendChild(renderTreeLevel(tree, 0));
}

function buildTree(cols) {
    const root = {};
    Object.keys(cols).sort().forEach(path => {
        const parts = path.split('/');
        let node = root;
        parts.forEach((part, i) => {
            const fullPath = parts.slice(0, i + 1).join('/');
            if (!node[part]) node[part] = { _path: fullPath, _info: null, _children: {} };
            if (i === parts.length - 1) node[part]._info = cols[path];
            node = node[part]._children;
        });
    });
    return root;
}

function renderTreeLevel(node, depth) {
    const frag = document.createDocumentFragment();
    Object.entries(node)
        .sort(([a],[b]) => a === 'Général' ? -1 : b === 'Général' ? 1 : a.localeCompare(b))
        .forEach(([label, data]) => frag.appendChild(renderTreeNode(label, data, depth)));
    return frag;
}

function renderTreeNode(label, data, depth) {
    const path       = data._path;
    const info       = data._info;
    const hasKids    = Object.keys(data._children).length > 0;
    const isExpanded = expandedNodes.has(path);
    const isActive   = currentCollection === path;
    const count      = info ? Object.keys(info.files || {}).length : null;

    const wrapper = document.createElement('div');

    const row = document.createElement('div');
    row.className = 'tree-item' + (isActive ? ' active' : '');
    row.style.setProperty('--depth', depth);
    row.innerHTML = `
        <span class="tree-toggle ${hasKids ? '' : 'invisible'}" onclick="toggleExpand(event,'${escHtml(path)}')">
            <i class="bi bi-chevron-${isExpanded ? 'down' : 'right'}" style="font-size:9px"></i>
        </span>
        <span class="tree-label" onclick="selectCollection('${escHtml(path)}')">
            <i class="bi bi-folder${isActive||isExpanded?'2-open':'2'} me-1" style="font-size:12px"></i>${escHtml(label)}
        </span>
        ${count !== null ? `<span class="badge">${count}</span>` : ''}
        <span class="tree-rename-btn" onclick="showRenameColModal(event,'${escHtml(path)}')" title="Renommer">
            <i class="bi bi-pencil" style="font-size:10px"></i>
        </span>`;
    wrapper.appendChild(row);

    if (hasKids && isExpanded) {
        const childDiv = document.createElement('div');
        childDiv.appendChild(renderTreeLevel(data._children, depth + 1));
        wrapper.appendChild(childDiv);
    }
    return wrapper;
}

function toggleExpand(event, path) {
    event.stopPropagation();
    if (expandedNodes.has(path)) expandedNodes.delete(path);
    else expandedNodes.add(path);
    renderCollections();
}

function selectCollection(path) {
    currentCollection = path;
    const parts = path.split('/');
    for (let i = 1; i < parts.length; i++) expandedNodes.add(parts.slice(0, i).join('/'));

    renderCollections();

    showView('collection');

    // Topbar badge
    const badge = document.getElementById('topbarColBadge');
    const badgeName = document.getElementById('topbarColName');
    if (badge) badge.style.display = 'flex';
    if (badgeName) badgeName.textContent = parts[parts.length - 1];

    // Breadcrumb
    document.getElementById('colTitle').textContent = parts[parts.length - 1];
    document.getElementById('colDesc').textContent  = (collections[path] || {}).description || '';

    const breadcrumb = document.getElementById('colBreadcrumb');
    if (parts.length > 1) {
        breadcrumb.innerHTML = parts.map((p, i) => {
            const partial = parts.slice(0, i + 1).join('/');
            return i < parts.length - 1
                ? `<span class="bc-link" onclick="selectCollection('${escHtml(partial)}')">${escHtml(p)}</span>`
                : `<span class="bc-current">${escHtml(p)}</span>`;
        }).join('<span class="bc-sep"> › </span>');
        breadcrumb.style.display = 'block';
    } else {
        breadcrumb.style.display = 'none';
    }

    loadDriveLink(path);
    renderFiles();
}

function showNewCollectionModal(parentPath = '') {
    document.getElementById('newColName').value   = '';
    document.getElementById('newColDesc').value   = '';
    document.getElementById('newColParent').value = parentPath;
    document.getElementById('newColModalLabel').innerHTML =
        `<i class="bi bi-folder-plus me-2"></i>${parentPath ? `Sous-dossier dans « ${parentPath} »` : 'Nouvelle collection'}`;
    new bootstrap.Modal(document.getElementById('newColModal')).show();
    setTimeout(() => document.getElementById('newColName').focus(), 400);
}

async function createCollection() {
    const name   = document.getElementById('newColName').value.trim();
    const desc   = document.getElementById('newColDesc').value.trim();
    const parent = document.getElementById('newColParent').value.trim();
    if (!name) return toast('Erreur', 'Le nom est requis', 'warning');

    const displayPath = parent ? `${parent}/${name}` : name;
    showLoading('Création...');
    try {
        await api('POST', '/api/collections', { name, description: desc, parent: parent || undefined });
        bootstrap.Modal.getInstance(document.getElementById('newColModal')).hide();
        await loadCollections();
        selectCollection(displayPath);
        toast('Succès', `Collection « ${displayPath} » créée`, 'success');
    } catch (e) { toast('Erreur', e.message, 'danger'); }
    hideLoading();
}

async function deleteCurrentCollection() {
    if (!currentCollection) return;
    const hasChildren = Object.keys(collections).some(
        k => k !== currentCollection && k.startsWith(currentCollection + '/'));
    const msg = hasChildren
        ? `Supprimer « ${currentCollection} » et tous ses sous-dossiers ?`
        : `Supprimer la collection « ${currentCollection} » et tous ses fichiers ?`;
    if (!confirm(msg)) return;

    showLoading('Suppression...');
    try {
        await api('DELETE', `/api/collections/${encodePath(currentCollection)}`);
        currentCollection = null;
        await loadCollections();
        closeCollectionTab();
        toast('Succès', 'Collection supprimée', 'success');
    } catch (e) { toast('Erreur', e.message, 'danger'); }
    hideLoading();
}

/* ══════════════════════════════════════════════════════════════
   FILES — RENDER
   ══════════════════════════════════════════════════════════════ */

function renderFiles() {
    if (!currentCollection || !collections[currentCollection]) return;

    const files   = collections[currentCollection].files || {};
    const entries = Object.entries(files);
    const listEl  = document.getElementById('filesList');
    const emptyEl = document.getElementById('filesEmpty');
    const countEl = document.getElementById('fileCount');
    const selBar  = document.getElementById('selectionBar');

    selectedFiles.clear();
    updateSelectionUI();
    countEl.textContent = entries.length;

    if (entries.length === 0) {
        listEl.innerHTML = '';
        emptyEl.style.display = 'block';
        if (selBar) selBar.style.display = 'none';
        return;
    }

    emptyEl.style.display = 'none';
    if (selBar) selBar.style.display = 'flex';
    const allChk = document.getElementById('selectAllChk');
    if (allChk) allChk.checked = false;

    listEl.innerHTML = entries.map(([name, info]) => {
        const ext       = name.split('.').pop().toLowerCase();
        const iconClass = getFileIconClass(ext, info.type);
        const icon      = getFileIcon(ext, info.type);
        const meta = info.type === 'url'
            ? `<a href="${escHtml(info.source_url||'')}" target="_blank" class="text-muted">${escHtml(info.source_url||'')}</a>`
            : info.type === 'drive'
            ? `<span><i class="bi bi-cloud-fill me-1"></i>Google Drive</span>`
            : `<span>${ext.toUpperCase()}</span>`;
        const safeVal    = escHtml(name);
        const isEditable = EDITABLE_EXTS.has(ext);
        return `
        <div class="file-card" id="fc-${safeVal.replace(/[^a-z0-9]/gi,'_')}">
            <input class="form-check-input file-chk" type="checkbox"
                   value="${safeVal}" onchange="onFileCheck('${safeVal}',this.checked)"
                   onclick="event.stopPropagation()">
            <div class="file-icon ${iconClass}"><i class="bi ${icon}"></i></div>
            <div class="file-info">
                <div class="file-name">${safeVal}</div>
                <div class="file-meta">${meta}</div>
            </div>
            <button class="btn-file-view" onclick="openViewFile('${safeVal}')" title="Consulter">
                <i class="bi bi-eye"></i>
            </button>
            <button class="btn-file-rename" onclick="openRenameFile('${safeVal}')" title="Renommer">
                <i class="bi bi-input-cursor-text"></i>
            </button>
            ${isEditable ? `<button class="btn-file-edit" onclick="openEditFile('${safeVal}')" title="Modifier">
                <i class="bi bi-pencil"></i>
            </button>` : ''}
            <button class="btn-file-delete" onclick="deleteFile('${safeVal}')" title="Supprimer">
                <i class="bi bi-trash3"></i>
            </button>
        </div>`;
    }).join('');
}

function onFileCheck(name, checked) {
    if (checked) selectedFiles.add(name);
    else         selectedFiles.delete(name);
    updateSelectionUI();
}

function toggleSelectAll(checked) {
    selectedFiles.clear();
    document.querySelectorAll('.file-chk').forEach(chk => {
        chk.checked = checked;
        if (checked) selectedFiles.add(chk.value);
    });
    updateSelectionUI();
}

function updateSelectionUI() {
    const n   = selectedFiles.size;
    const btn = document.getElementById('btnDeleteSelected');
    const cnt = document.getElementById('selectedCount');
    if (btn) btn.style.display = n > 0 ? 'inline-flex' : 'none';
    if (cnt) cnt.textContent = n;
    const allChk = document.getElementById('selectAllChk');
    const total  = document.querySelectorAll('.file-chk').length;
    if (allChk) {
        allChk.checked       = total > 0 && n === total;
        allChk.indeterminate = n > 0 && n < total;
    }
    document.querySelectorAll('.file-chk').forEach(chk => {
        const card = chk.closest('.file-card');
        if (card) card.classList.toggle('file-card-selected', chk.checked);
    });
}

function getFileIcon(ext, type) {
    if (type === 'url')   return 'bi-globe2';
    if (type === 'drive') return 'bi-cloud-fill';
    return {
        pdf:'bi-file-earmark-pdf', docx:'bi-file-earmark-word', txt:'bi-file-earmark-text',
        md:'bi-file-earmark-code', html:'bi-filetype-html', htm:'bi-filetype-html',
        csv:'bi-file-earmark-spreadsheet', xlsx:'bi-file-earmark-excel', pptx:'bi-file-earmark-ppt',
        py:'bi-filetype-py', js:'bi-filetype-js', ts:'bi-filetype-tsx', json:'bi-filetype-json',
        xml:'bi-filetype-xml', sql:'bi-database', sh:'bi-terminal', yaml:'bi-file-earmark-code',
        toml:'bi-file-earmark-code', log:'bi-journal-text', ini:'bi-gear',
    }[ext] || 'bi-file-earmark';
}

function getFileIconClass(ext, type) {
    if (type === 'url')   return 'url';
    if (type === 'drive') return 'drive';
    return {
        pdf:'pdf', docx:'doc', doc:'doc', txt:'txt', md:'md', html:'html', htm:'html',
        csv:'csv', xlsx:'csv', py:'py', js:'js', ts:'js',
    }[ext] || 'txt';
}

/* ══════════════════════════════════════════════════════════════
   SEARCH
   ══════════════════════════════════════════════════════════════ */

function doSearch(query) {
    const results = document.getElementById('searchResults');
    if (!query.trim()) { results.innerHTML = ''; return; }
    const q   = query.toLowerCase();
    const hits = [];
    Object.entries(collections).forEach(([colPath, info]) => {
        Object.keys(info.files || {}).forEach(fname => {
            if (fname.toLowerCase().includes(q) || colPath.toLowerCase().includes(q)) {
                hits.push({ colPath, fname });
            }
        });
    });
    if (hits.length === 0) {
        results.innerHTML = '<div style="padding:8px 12px;font-size:12px;color:#858585">Aucun résultat</div>';
        return;
    }
    results.innerHTML = hits.slice(0, 50).map(h => `
        <div class="sr-item" onclick="selectCollection('${escHtml(h.colPath)}')">
            <i class="bi ${getFileIcon(h.fname.split('.').pop(),'')}"></i>
            <div>
                <div class="sr-fname">${escHtml(h.fname)}</div>
                <div class="sr-col">${escHtml(h.colPath)}</div>
            </div>
        </div>`).join('');
}

/* ══════════════════════════════════════════════════════════════
   UPLOAD / URL / DRIVE
   ══════════════════════════════════════════════════════════════ */

function setupDragDrop() {
    const zone = document.getElementById('dropZone');
    ['dragenter','dragover'].forEach(e =>
        zone.addEventListener(e, ev => { ev.preventDefault(); zone.classList.add('dragover'); }));
    ['dragleave','drop'].forEach(e =>
        zone.addEventListener(e, ev => { ev.preventDefault(); zone.classList.remove('dragover'); }));
    zone.addEventListener('drop', ev => {
        if (ev.dataTransfer.files.length) uploadFiles(ev.dataTransfer.files);
    });
}

function handleFileSelect(ev) {
    if (ev.target.files.length) uploadFiles(ev.target.files);
    ev.target.value = '';
}

function handleFolderSelect(ev) {
    if (ev.target.files.length) {
        const supported = ['.pdf','.docx','.txt','.md','.xlsx','.csv','.pptx','.html','.htm'];
        const files = Array.from(ev.target.files).filter(f => {
            const name = f.name.toLowerCase();
            if (name.startsWith('.')) return false;
            return supported.some(ext => name.endsWith(ext));
        });
        if (!files.length) toast('Attention', 'Aucun fichier supporté dans ce dossier', 'warning');
        else uploadFiles(files);
    }
    ev.target.value = '';
}

async function uploadFiles(fileList) {
    if (!currentCollection) return toast('Erreur', 'Sélectionnez une collection', 'warning');
    const form = new FormData();
    for (const f of fileList) form.append('files', f);

    showLoading(`Upload de ${fileList.length} fichier(s)...`);
    try {
        const data = await api('POST', `/api/collections/${encodePath(currentCollection)}/files`, form);
        await loadCollections();
        renderFiles();
        const ok   = data.results.filter(r => r.ok).length;
        const fail = data.results.filter(r => !r.ok);
        if (ok > 0) toast('Succès', `${ok} fichier(s) ajouté(s)`, 'success');
        for (const f of fail) toast('Erreur', `${f.name} : ${f.error}`, 'danger');
    } catch (e) { toast('Erreur', e.message, 'danger'); }
    hideLoading();
}

async function addUrl() {
    const input = document.getElementById('url-input');
    const url   = input.value.trim();
    if (!url) return toast('Erreur', 'Collez une URL', 'warning');
    if (!url.startsWith('http')) return toast('Erreur', 'URL invalide (doit commencer par http://)', 'warning');
    if (!currentCollection) return toast('Erreur', 'Sélectionnez une collection', 'warning');

    const btn = document.getElementById('btn-add-url');
    if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spinner-border spinner-border-sm"></span>'; }
    showLoading(`Extraction de ${url}...`);
    try {
        const data = await api('POST', `/api/collections/${encodePath(currentCollection)}/url`, { url });
        await loadCollections();
        renderFiles();
        input.value = '';
        toast('Succès', `Page « ${data.filename || url} » ajoutée`, 'success');
    } catch (e) { toast('Erreur URL', e.message, 'danger'); }
    if (btn) { btn.disabled = false; btn.innerHTML = '<i class="bi bi-plus-lg me-1"></i>Importer'; }
    hideLoading();
}

async function importDrive() {
    const input = document.getElementById('drive-input');
    const url   = input.value.trim();
    if (!url)  return toast('Erreur', 'URL Google Drive requise', 'warning');
    if (!currentCollection) return toast('Erreur', 'Sélectionnez une collection', 'warning');

    showLoading('Téléchargement depuis Google Drive...');
    try {
        const data = await api('POST', `/api/collections/${encodePath(currentCollection)}/drive`, { url });
        await loadCollections();
        renderFiles();
        input.value = '';
        const ok   = data.results.filter(r => r.ok).length;
        const fail = data.results.filter(r => !r.ok);
        if (ok > 0) toast('Succès', `${ok} fichier(s) importé(s)`, 'success');
        for (const f of fail) toast('Erreur Drive', `${f.name} : ${f.error}`, 'danger');
    } catch (e) { toast('Erreur Drive', e.message, 'danger'); }
    hideLoading();
}

/* ══════════════════════════════════════════════════════════════
   DRIVE LINK MANAGEMENT
   ══════════════════════════════════════════════════════════════ */

async function loadDriveLink(collection) {
    const input     = document.getElementById('drive-link-input');
    const statusRow = document.getElementById('drive-sync-status');
    const statusTxt = document.getElementById('drive-status-text');
    if (!input || !statusRow) return;
    try {
        const data = await api('GET', `/api/collections/${encodePath(collection)}/drive-link`);
        input.value = data.drive_url || '';
        if (data.drive_url) {
            statusRow.style.display = 'flex';
            if (data.last_sync) {
                const d = new Date(data.last_sync * 1000);
                statusTxt.textContent = `Dernière sync : ${d.toLocaleDateString('fr-FR')} ${d.toLocaleTimeString('fr-FR')}`;
            } else {
                statusTxt.textContent = 'En attente de première synchronisation';
            }
        } else {
            statusRow.style.display = 'none';
        }
    } catch (_) { /* collection non chargée */ }
}

async function saveDriveLink() {
    if (!currentCollection) return toast('Erreur', 'Sélectionnez une collection', 'warning');
    const input = document.getElementById('drive-link-input');
    const url   = input ? input.value.trim() : '';
    if (!url) return toast('Erreur', 'Entrez le lien Google Drive', 'warning');
    if (!url.includes('drive.google.com')) return toast('Erreur', 'URL Google Drive invalide', 'warning');
    const btn = document.getElementById('btn-save-drive-link');
    if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>...'; }
    showLoading('Enregistrement du lien Drive...');
    try {
        await api('POST', `/api/collections/${encodePath(currentCollection)}/drive-link`, { drive_url: url });
        const statusRow = document.getElementById('drive-sync-status');
        const statusTxt = document.getElementById('drive-status-text');
        if (statusRow) statusRow.style.display = 'flex';
        if (statusTxt) statusTxt.textContent = 'Lien enregistré — prochaine sync automatique dans ≤ 20 min';
        toast('Succès', 'Lien Drive enregistré', 'success');
    } catch (e) { toast('Erreur', e.message, 'danger'); }
    if (btn) { btn.disabled = false; btn.innerHTML = '<i class="bi bi-floppy me-1"></i>Enregistrer'; }
    hideLoading();
}

async function triggerDriveSync() {
    if (!currentCollection) return;
    const btn = document.getElementById('btn-sync-now');
    if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>Sync...'; }
    showLoading('Synchronisation depuis Google Drive...');
    try {
        const data = await api('POST', `/api/collections/${encodePath(currentCollection)}/drive-sync`);
        await loadCollections();
        renderFiles();
        const added   = (data.results || []).filter(r => r.ok && (r.status === 'uploaded' || r.status === 'updated')).length;
        const deleted = data.deleted || 0;
        const fail    = (data.results || []).filter(r => !r.ok);
        if (added > 0)   toast('Drive Sync', `${added} fichier(s) ajouté(s) / mis à jour`, 'success');
        if (deleted > 0) toast('Drive Sync', `${deleted} fichier(s) supprimé(s) (retirés du Drive, du backend et d\'Open-WebUI)`, 'warning');
        if (!added && !deleted && !fail.length) toast('Drive Sync', 'Tout est déjà à jour', 'info');
        for (const f of fail) toast('Erreur Drive', `${f.name} : ${f.error}`, 'danger');
        const statusTxt = document.getElementById('drive-status-text');
        if (statusTxt) {
            const now = new Date();
            let summary = `Dernière sync : ${now.toLocaleDateString('fr-FR')} ${now.toLocaleTimeString('fr-FR')}`;
            if (added > 0 || deleted > 0) {
                const parts = [];
                if (added > 0)   parts.push(`${added} ajouté(s)`);
                if (deleted > 0) parts.push(`${deleted} supprimé(s)`);
                summary += ` — ${parts.join(', ')}`;
            }
            statusTxt.textContent = summary;
        }
    } catch (e) { toast('Erreur Drive', e.message, 'danger'); }
    if (btn) { btn.disabled = false; btn.innerHTML = '<i class="bi bi-arrow-repeat me-1"></i>Synchroniser maintenant'; }
    hideLoading();
}

async function clearDriveLink() {
    if (!currentCollection) return;
    if (!confirm('Supprimer le lien Drive de cette collection ?')) return;
    showLoading('Suppression du lien...');
    try {
        await api('POST', `/api/collections/${encodePath(currentCollection)}/drive-link`, { drive_url: '' });
        const input     = document.getElementById('drive-link-input');
        const statusRow = document.getElementById('drive-sync-status');
        if (input)     input.value = '';
        if (statusRow) statusRow.style.display = 'none';
        toast('Succès', 'Lien Drive supprimé', 'success');
    } catch (e) { toast('Erreur', e.message, 'danger'); }
    hideLoading();
}

/* ══════════════════════════════════════════════════════════════
   VIEW FILE CONTENT
   ══════════════════════════════════════════════════════════════ */

async function openViewFile(filename) {
    if (!currentCollection) return;
    viewFileName = filename;

    document.getElementById('viewFileModalLabel').textContent = filename;
    document.getElementById('viewFileModalSub').textContent   = currentCollection;
    document.getElementById('viewFileLoading').style.display  = 'block';
    document.getElementById('viewFileContent').style.display  = 'none';
    document.getElementById('viewFileContent').textContent    = '';

    const modal = new bootstrap.Modal(document.getElementById('viewFileModal'));
    modal.show();

    try {
        const data = await api('GET',
            `/api/collections/${encodePath(currentCollection)}/files/${encodeURIComponent(filename)}/content`);
        document.getElementById('viewFileContent').textContent    = data.content || '(fichier vide)';
        document.getElementById('viewFileLoading').style.display  = 'none';
        document.getElementById('viewFileContent').style.display  = 'block';
    } catch (e) {
        toast('Erreur', e.message, 'danger');
        bootstrap.Modal.getInstance(document.getElementById('viewFileModal')).hide();
    }
}

function switchToEditFromView() {
    bootstrap.Modal.getInstance(document.getElementById('viewFileModal')).hide();
    setTimeout(() => openEditFile(viewFileName), 300);
}

/* ══════════════════════════════════════════════════════════════
   RENAME FILE
   ══════════════════════════════════════════════════════════════ */

function openRenameFile(filename) {
    if (!currentCollection) return;
    renameFileName = filename;
    document.getElementById('renameFileOldName').textContent = filename;
    document.getElementById('renameFileNewName').value = filename;
    const modal = new bootstrap.Modal(document.getElementById('renameFileModal'));
    modal.show();
    setTimeout(() => {
        const inp = document.getElementById('renameFileNewName');
        inp.focus();
        // Sélectionner uniquement le nom sans l'extension
        const dot = filename.lastIndexOf('.');
        inp.setSelectionRange(0, dot > 0 ? dot : filename.length);
    }, 400);
}

async function doRenameFile() {
    if (!renameFileName || !currentCollection) return;
    const newName = document.getElementById('renameFileNewName').value.trim();
    if (!newName) return toast('Erreur', 'Nom requis', 'warning');
    if (newName === renameFileName) {
        bootstrap.Modal.getInstance(document.getElementById('renameFileModal')).hide();
        return;
    }

    showLoading(`Renommage de ${renameFileName}…`);
    try {
        await api('PATCH',
            `/api/collections/${encodePath(currentCollection)}/files/${encodeURIComponent(renameFileName)}/rename`,
            { new_name: newName });
        bootstrap.Modal.getInstance(document.getElementById('renameFileModal')).hide();
        await loadCollections();
        renderFiles();
        toast('Succès', `« ${renameFileName} » renommé en « ${newName} »`, 'success');
        renameFileName = null;
    } catch (e) { toast('Erreur', e.message, 'danger'); }
    hideLoading();
}

/* ══════════════════════════════════════════════════════════════
   EDIT FILE CONTENT
   ══════════════════════════════════════════════════════════════ */

async function openEditFile(filename) {
    if (!currentCollection) return;
    editFileName = filename;

    const ext = filename.split('.').pop().toLowerCase();
    const binaryExts = new Set(['pdf','docx','pptx','xlsx']);

    document.getElementById('editFileModalLabel').textContent = `Modifier : ${filename}`;
    document.getElementById('editFileModalSub').textContent   = currentCollection;
    document.getElementById('editFileLoading').style.display  = 'block';
    document.getElementById('editFileContent').style.display  = 'none';
    document.getElementById('editFileContent').value          = '';
    document.getElementById('editFileConvertBanner').style.display = binaryExts.has(ext) ? 'block' : 'none';

    const modal = new bootstrap.Modal(document.getElementById('editFileModal'));
    modal.show();

    try {
        const data = await api('GET',
            `/api/collections/${encodePath(currentCollection)}/files/${encodeURIComponent(filename)}/content`);
        document.getElementById('editFileContent').value         = data.content || '';
        document.getElementById('editFileLoading').style.display = 'none';
        document.getElementById('editFileContent').style.display = 'block';
        document.getElementById('editFileContent').focus();
    } catch (e) {
        toast('Erreur', e.message, 'danger');
        bootstrap.Modal.getInstance(document.getElementById('editFileModal')).hide();
    }
}

async function saveEditFile() {
    if (!editFileName || !currentCollection) return;
    const content = document.getElementById('editFileContent').value;

    showLoading(`Enregistrement de ${editFileName}...`);
    try {
        const data = await api('PUT',
            `/api/collections/${encodePath(currentCollection)}/files/${encodeURIComponent(editFileName)}/content`,
            { content });
        bootstrap.Modal.getInstance(document.getElementById('editFileModal')).hide();
        await loadCollections();
        renderFiles();
        if (data.status === 'no_change') {
            toast('Info', 'Aucune modification détectée', 'info');
        } else if (data.renamed) {
            toast('Succès', `Converti et ré-indexé en « ${data.filename} »`, 'success');
        } else {
            toast('Succès', `« ${editFileName} » mis à jour et ré-indexé`, 'success');
        }
    } catch (e) { toast('Erreur', e.message, 'danger'); }
    hideLoading();
}

/* ══════════════════════════════════════════════════════════════
   DELETE FILES
   ══════════════════════════════════════════════════════════════ */

async function deleteFile(filename) {
    if (!confirm(`Supprimer « ${filename} » ?`)) return;
    showLoading('Suppression...');
    try {
        await api('DELETE', `/api/collections/${encodePath(currentCollection)}/files/${encodeURIComponent(filename)}`);
        await loadCollections();
        renderFiles();
        toast('Succès', `« ${filename} » supprimé`, 'success');
    } catch (e) { toast('Erreur', e.message, 'danger'); }
    hideLoading();
}

async function deleteSelected() {
    const names = [...selectedFiles];
    if (!names.length) return;
    const preview = names.slice(0,5).join('\n') + (names.length > 5 ? `\n... et ${names.length-5} de plus` : '');
    if (!confirm(`Supprimer ${names.length} fichier(s) ?\n\n${preview}`)) return;

    showLoading(`Suppression de ${names.length} fichier(s)...`);
    let ok = 0, errors = [];
    for (const name of names) {
        try {
            await api('DELETE', `/api/collections/${encodePath(currentCollection)}/files/${encodeURIComponent(name)}`);
            ok++;
        } catch (e) { errors.push(name); }
    }
    await loadCollections();
    renderFiles();
    if (ok > 0) toast('Suppression', `${ok} fichier(s) supprimé(s)`, 'success');
    for (const e of errors) toast('Erreur', `Échec pour « ${e} »`, 'danger');
    hideLoading();
}

/* ══════════════════════════════════════════════════════════════
   SYNC / REPAIR
   ══════════════════════════════════════════════════════════════ */

async function syncAll() {
    showLoading('Synchronisation avec Open-WebUI...');
    try {
        const data = await api('POST', '/api/sync');
        const removedCols  = (data.removed_collections || []).length;
        const removedFiles = (data.removed_files || []).length;
        const repaired     = data.repaired || 0;
        const errors       = data.errors   || [];
        if (repaired > 0)     toast('Sync', `${repaired} fichier(s) réparé(s) / re-lié(s)`, 'success');
        if (removedFiles > 0) toast('Sync — Nettoyage', `${removedFiles} fichier(s) supprimé(s) (absents d\'Open-WebUI)`, 'warning');
        if (removedCols > 0)  toast('Sync — Nettoyage', `${removedCols} collection(s) supprimée(s) (absentes d\'Open-WebUI)`, 'warning');
        if (!repaired && !removedFiles && !removedCols && !errors.length)
            toast('Sync', 'Tout est déjà à jour', 'info');
        errors.slice(0, 3).forEach(e => toast('Erreur sync', e, 'danger'));
        await loadCollections();
        if (currentCollection) renderFiles();
    } catch (e) { toast('Erreur sync', e.message, 'danger'); }
    hideLoading();
}

async function repairFiles() {
    showLoading('Réparation en cours...');
    try {
        const data = await api('POST', '/api/repair');
        const fixed   = (data.fixed || []).length;
        const cleaned = (data.cleaned || []).length;
        const errors  = data.errors || [];
        if (fixed + cleaned > 0) {
            toast('Réparation', `${fixed} fichier(s) re-lié(s), ${cleaned} entrée(s) nettoyée(s)`, 'success');
            await loadCollections();
            if (currentCollection) renderFiles();
        } else if (errors.length > 0) {
            errors.slice(0,3).forEach(e => toast('Erreur', e, 'danger'));
        } else {
            toast('Réparation', 'Tout est en ordre', 'success');
        }
    } catch (e) { toast('Erreur', e.message, 'danger'); }
    hideLoading();
}

/* ══════════════════════════════════════════════════════════════
   UI HELPERS
   ══════════════════════════════════════════════════════════════ */

function showLoading(text = 'Traitement...') {
    document.getElementById('loadingText').textContent = text;
    document.getElementById('loading').style.display  = 'flex';
}

function hideLoading() {
    document.getElementById('loading').style.display = 'none';
}

function toast(title, message, type = 'info') {
    const icons = { success: 'bi-check-circle-fill', danger: 'bi-x-circle-fill', warning: 'bi-exclamation-triangle-fill', info: 'bi-info-circle-fill' };
    const id = 'toast-' + Date.now();
    const el = document.createElement('div');
    el.id = id;
    el.className = `pro-toast toast-${type}`;
    el.innerHTML = `
        <div class="toast-icon"><i class="bi ${icons[type] || icons.info}"></i></div>
        <div class="toast-body">
            <div class="toast-title">${escHtml(title)}</div>
            <div class="toast-msg">${escHtml(message)}</div>
        </div>
        <button class="toast-close" onclick="this.parentElement.remove()">&times;</button>`;
    document.getElementById('toasts').appendChild(el);
    setTimeout(() => { el.style.opacity = '0'; el.style.transform = 'translateX(100%)'; setTimeout(() => el.remove(), 300); }, 4500);
}
