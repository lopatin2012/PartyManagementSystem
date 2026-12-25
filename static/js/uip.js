async function syncParties() {
    const btn = document.getElementById('syncBtn');
    const statusDiv = document.getElementById('syncStatus');

    // Получаем URL и CSRF токен из data-атрибутов кнопки.
    const syncUrl = btn.dataset.url;
    const csrfToken = btn.dataset.csrf;

    // Блокируем кнопку и показываем анимацию.
    btn.disabled = true;
    btn.classList.add('syncing');
    btn.innerHTML = `
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <polyline points="23 4 23 10 17 10"></polyline>
            <polyline points="1 20 1 14 7 14"></polyline>
            <path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"></path>
        </svg>
        Синхронизация...
    `;

    // Скрываем предыдущий статус
    statusDiv.classList.add('hidden');

    try {
        const response = await fetch(syncUrl, {
            method: 'POST',
            headers: {
                'X-CSRFToken': csrfToken,
                'Content-Type': 'application/json'
            }
        });

        const result = await response.json();

        // Показываем результат
        statusDiv.className = 'sync-status ' + (result.is_error ? 'error' : 'success');
        statusDiv.classList.remove('hidden');

        if (result.is_error) {
            statusDiv.textContent =  result.message;
        } else {
            statusDiv.textContent = result.message;

            // Перезагружаем страницу через 2 секунды для отображения новых данных
            if (!result.is_error && (result.created > 0 || result.updated > 0)) {
                setTimeout(() => {
                    window.location.reload();
                }, 2000);
            }
        }

    } catch (error) {
        statusDiv.className = 'sync-status error';
        statusDiv.classList.remove('hidden');
        statusDiv.textContent = 'Ошибка соединения с сервером';
        console.error('Sync error:', error);
    } finally {
        // Разблокируем кнопку
        btn.disabled = false;
        btn.classList.remove('syncing');
        btn.innerHTML = `
            <svg
            width="16"
            height="16"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            stroke-width="2"
            stroke-linecap="round"
            stroke-linejoin="round">
                <polyline points="23 4 23 10 17 10"></polyline>
                <polyline points="1 20 1 14 7 14"></polyline>
                <path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"></path>
            </svg>
            Синхронизировать с ЧЗ
        `;
    }
}

// ==========================================
// ГЕНЕРАЦИЯ УИП
// ==========================================
let availableProducts = [];   // полный список
let filteredProducts = [];    // отфильтрованный список
let selectedSkuId = null;     // сохранённый выбор
let lastQuery = '';           // последний поисковый запрос (для подсветки)
let productsLoading = false;  // идёт загрузка списка продуктов
let productsLoaded = false;   // список уже загружен
const MAX_VISIBLE_PRODUCTS = 50;  // сколько элементов рендерим за раз

// Типы формирования УИП (соответствует TypeFormationUIP в модели).
const TYPE_FORMATION_LABELS = {
    1: 'Обычный',
    2: 'Обычный + партия в начале',
    3: 'Обычный + партия в конце',
    4: 'НатураПРО',
    5: 'НатураПРО (авто)',
    6: 'НатураПРО (01)',
    7: 'НатураПРО (02)'
};

/** Возвращает выбранный продукт из availableProducts (или null). */
function getSelectedProduct() {
    const radio = document.querySelector('input[name="product"]:checked');
    if (!radio) return null;
    const skuId = radio.value;
    return availableProducts.find(p => String(p.sku_id) === String(skuId)) || null;
}

/** Продукт по sku_id (для подсказки). */
function findProduct(skuId) {
    return availableProducts.find(p => String(p.sku_id) === String(skuId)) || null;
}

/**
 * Полная карточка продукта: название, GTIN, артикул, группа, срок годности,
 * тип формирования, все упаковки и заводы.
 */
function buildProductDetailsHtml(product) {
    if (!product) return '';

    const type = product.type_label
        || TYPE_FORMATION_LABELS[product.type_formation_uip]
        || ('Тип ' + product.type_formation_uip);

    const packagings = (product.packagings || []).map(p => {
        const inactive = p.is_active === false ? ' · неактивна' : '';
        return `<span class="sp-chip" title="${escapeHtml(p.level_label)} · ${escapeHtml(p.gtin)}${inactive}">` +
            `${escapeHtml(p.level_label)}: ${escapeHtml(p.gtin)}${inactive}</span>`;
    }).join('');

    const packagingSection = product.is_set ? '' : `
        <div class="sp-section">
            <span class="sp-label">Упаковки</span>
            <div class="sp-chips">${packagings || '<span class="sp-muted">нет</span>'}</div>
        </div>`;

    const factories = (product.factories && product.factories.length)
        ? product.factories.map(f => `<span class="sp-chip">${escapeHtml(f)}</span>`).join('')
        : '<span class="sp-muted">не указаны</span>';

    const shelf = product.shelf_life_in_days != null
        ? `${product.shelf_life_in_days} дн.`
        : '—';

    const gtinLabel = product.is_set ? 'GTIN набора' : 'GTIN';

    return `
        <div class="sp-name">${escapeHtml(product.name)}</div>
        <div class="sp-grid">
            <div class="sp-field">
                <span class="sp-label">${gtinLabel}</span>
                <span class="sp-value mono">${escapeHtml(product.gtin)}</span>
            </div>
            <div class="sp-field">
                <span class="sp-label">Артикул</span>
                <span class="sp-value mono">${escapeHtml(product.article)}</span>
            </div>
            <div class="sp-field">
                <span class="sp-label">Товарная группа</span>
                <span class="sp-value">${escapeHtml(product.group_label || '—')}</span>
            </div>
            <div class="sp-field">
                <span class="sp-label">Срок годности</span>
                <span class="sp-value">${escapeHtml(shelf)}</span>
            </div>
            <div class="sp-field">
                <span class="sp-label">Тип формирования</span>
                <span class="sp-value">${escapeHtml(type)}</span>
            </div>
        </div>
        ${packagingSection}
        <div class="sp-section">
            <span class="sp-label">Заводы</span>
            <div class="sp-chips">${factories}</div>
        </div>
    `;
}

// ==========================================
// Подсказка при наведении на продукт
// ==========================================
let productTooltipEl = null;

function ensureProductTooltip() {
    if (productTooltipEl) return productTooltipEl;
    productTooltipEl = document.createElement('div');
    productTooltipEl.className = 'product-tooltip hidden';
    productTooltipEl.id = 'productTooltip';
    document.body.appendChild(productTooltipEl);
    return productTooltipEl;
}

function showProductTooltip(skuId) {
    const product = findProduct(skuId);
    if (!product) return;

    const type = product.type_label
        || TYPE_FORMATION_LABELS[product.type_formation_uip]
        || ('Тип ' + product.type_formation_uip);

    const tooltip = ensureProductTooltip();
    tooltip.innerHTML =
        `<div class="sp-header"><span>${escapeHtml(product.article)}</span>` +
        `<span class="sp-type">${escapeHtml(type)}</span></div>` +
        buildProductDetailsHtml(product);
    tooltip.classList.remove('hidden');
}

function moveProductTooltip(event) {
    if (!productTooltipEl || productTooltipEl.classList.contains('hidden')) return;

    const margin = 14;
    const rect = productTooltipEl.getBoundingClientRect();
    let x = event.clientX + margin;
    let y = event.clientY + margin;

    if (x + rect.width > window.innerWidth - 8) {
        x = event.clientX - rect.width - margin;
    }
    if (y + rect.height > window.innerHeight - 8) {
        y = event.clientY - rect.height - margin;
    }

    productTooltipEl.style.left = Math.max(8, x) + 'px';
    productTooltipEl.style.top = Math.max(8, y) + 'px';
}

function hideProductTooltip() {
    if (productTooltipEl) {
        productTooltipEl.classList.add('hidden');
    }
}

/** Показывает тип формирования УИП выбранного продукта. */
function updateFormationType() {
    const el = document.getElementById('formationType');
    if (!el) return;
    const product = getSelectedProduct();
    const type = product ? Number(product.type_formation_uip) : 0;
    el.textContent = product
        ? (TYPE_FORMATION_LABELS[type] || ('Тип ' + type))
        : '—';
}

/** Скрывает поле «Производственная партия» для типа «Обычный» (тип 1) и режима «Вручную». */
function updatePartyVisibility() {
    const group = document.getElementById('partyFieldGroup');
    if (!group) return;
    const modeEl = document.querySelector('input[name="genMode"]:checked');
    const mode = modeEl ? modeEl.value : 'local';
    const product = getSelectedProduct();
    const type = product ? Number(product.type_formation_uip) : 0;
    // «Обычный» (тип 1), «НатураПРО (авто)» (тип 5) и ручной режим не
    // используют номер партии — скрываем поле.
    group.style.display =
        (mode !== 'manual' && product && type !== 1 && type !== 5) ? '' : 'none';

    // НатураПРО (тип 4) требует 7 цифр, «НатураПРО (01)/(02)» — от 5 до 8
    // цифр; для обоих типов допустима буква g в конце (маркер Меркурия).
    const input = document.getElementById('party');
    if (input) {
        const isNatura = type === 4;
        const isNaturaVariant = type === 6 || type === 7;
        input.maxLength = isNatura ? 8 : (isNaturaVariant ? 9 : 3);
        input.placeholder = isNatura
            ? '7 цифр (например, 2640501)'
            : (isNaturaVariant
                ? 'от 5 до 8 цифр (например, 25510001g)'
                : '0-999 (необязательно)');
        input.value = normalizePartyInputValue(input.value, type);
        // У «НатураПРО (авто)» партия формируется автоматически.
        if (type === 5) input.value = '';
    }
}

/** Допустимая партия: цифры + необязательная буква g в конце для НатураПРО. */
function normalizePartyInputValue(value, type) {
    const raw = String(value || '');
    const isNatura = type === 4;
    const isNaturaVariant = type === 6 || type === 7;
    const maxDigits = isNatura ? 7 : (isNaturaVariant ? 8 : 3);
    const digits = raw.replace(/\D/g, '');
    const hasMarker = (isNatura || isNaturaVariant) && /g/i.test(raw);
    return digits.slice(0, maxDigits) + (hasMarker ? 'g' : '');
}

function initGenerateModal() {
    updateGenerateButtonState();

    filteredProducts = availableProducts;
    renderProductList();
    updateFormationType();
    updatePartyVisibility();

    const dateInput = document.getElementById('productionDate');
    if (dateInput) {
        dateInput.valueAsDate = new Date();
        dateInput.addEventListener('change', updatePreview);
    }

    // Список продуктов грузим отдельно, чтобы не тормозить саму страницу.
    loadAvailableProducts();
}

/** Загружает продукты для модалки генерации (один раз на страницу). */
async function loadAvailableProducts() {
    if (productsLoaded || productsLoading) return;
    productsLoading = true;

    const list = document.getElementById('productList');
    if (list) {
        list.innerHTML = '<div class="empty-products">Загрузка продуктов…</div>';
    }

    try {
        const response = await fetch('/uip/available-products/', {
            headers: {'Accept': 'application/json'},
        });
        if (!response.ok) throw new Error('HTTP ' + response.status);
        const data = await response.json();
        availableProducts = data.products || [];
        filteredProducts = availableProducts;
        productsLoaded = true;
    } catch (e) {
        productsLoading = false;
        if (list) {
            list.innerHTML = '<div class="empty-products">Не удалось загрузить продукты</div>';
        }
        return;
    }

    productsLoading = false;
    renderProductList();
}

/** Фильтрация по артикулу, названию и GTIN. */
function filterProducts(query) {
    lastQuery = query.trim();
    const q = lastQuery.toLowerCase();

    if (!q) {
        filteredProducts = availableProducts;
    } else {
        filteredProducts = availableProducts.filter(p =>
            p.article.toLowerCase().includes(q) ||
            p.name.toLowerCase().includes(q) ||
            String(p.gtin || '').toLowerCase().includes(q)
        );
    }
    renderProductList();
}

/** Рендерим только первые MAX_VISIBLE_PRODUCTS совпадений. */
function renderProductList() {
    const list = document.getElementById('productList');
    if (!list) return;

    updateProductCount();

    if (!filteredProducts.length) {
        list.innerHTML = '<div class="empty-products">Ничего не найдено</div>';
        hideProductTooltip();
        return;
    }

    const visible = filteredProducts.slice(0, MAX_VISIBLE_PRODUCTS);

    // Сохраняем выбор, если выбранный продукт виден; иначе — первый.
    let checkedIndex = visible.findIndex(p => p.sku_id === selectedSkuId);
    if (checkedIndex === -1) checkedIndex = 0;

    list.innerHTML = visible.map((p, i) => `
        <label class="product-item" data-sku-id="${p.sku_id}">
            <input type="radio" name="product" value="${p.sku_id}"
                   data-gtin="${p.gtin}" data-article="${escapeHtml(p.article)}"
                   data-type="${p.type_formation_uip}"
                   ${i === checkedIndex ? 'checked' : ''} onchange="onProductSelect(this)">
            <div class="product-info">
                <span class="product-name">${highlightMatch(p.name, lastQuery)}</span>
                <span class="product-meta">${p.is_set ? 'GTIN набора' : 'GTIN'}: ${p.gtin} · Арт: ${highlightMatch(p.article, lastQuery)}</span>
                <span class="product-meta">Тип: ${TYPE_FORMATION_LABELS[p.type_formation_uip] || ('Тип ' + p.type_formation_uip)}${p.is_set ? ' · Набор' : ''}</span>
            </div>
        </label>
    `).join('');

    // Подсказка с полной карточкой при наведении.
    hideProductTooltip();
    list.querySelectorAll('.product-item').forEach(item => {
        const skuId = item.dataset.skuId;
        item.addEventListener('mouseenter', () => showProductTooltip(skuId));
        item.addEventListener('mousemove', moveProductTooltip);
        item.addEventListener('mouseleave', hideProductTooltip);
    });

    const checked = list.querySelector('input[type=radio]:checked');
    if (checked) {
        selectedSkuId = checked.value;
        updatePreview();
        updateFormationType();
        updatePartyVisibility();
    }
}

/** Счётчик найденного. */
function updateProductCount() {
    const countEl = document.getElementById('productCount');
    if (!countEl) return;

    const total = availableProducts.length;
    const found = filteredProducts.length;

    if (!lastQuery) {
        countEl.textContent = `Всего продуктов: ${total}`;
    } else if (found > MAX_VISIBLE_PRODUCTS) {
        countEl.textContent = `Найдено: ${found} · показано первых ${MAX_VISIBLE_PRODUCTS}`;
    } else {
        countEl.textContent = `Найдено: ${found} из ${total}`;
    }
}

/** Безопасная подсветка совпадений. */
function highlightMatch(text, query) {
    if (!query) return escapeHtml(text);
    const idx = text.toLowerCase().indexOf(query.toLowerCase());
    if (idx === -1) return escapeHtml(text);

    const before = text.slice(0, idx);
    const match = text.slice(idx, idx + query.length);
    const after = text.slice(idx + query.length);
    return escapeHtml(before) + '<mark>' + escapeHtml(match) + '</mark>' + escapeHtml(after);
}

function onProductSelect(radio) {
    selectedSkuId = radio.value;
    updatePreview();
    updateFormationType();
    updatePartyVisibility();
    updateGenerateButtonState();
}

/** ISO-неделя и день недели (как date.isocalendar() в Python). */
function getISOWeekAndDay(year, month, day) {
    const d = new Date(Date.UTC(year, month - 1, day));
    const dayNum = d.getUTCDay() || 7;
    d.setUTCDate(d.getUTCDate() + 4 - dayNum);
    const yearStart = new Date(Date.UTC(d.getUTCFullYear(), 0, 1));
    const weekNo = Math.ceil((((d - yearStart) / 86400000) + 1) / 7);
    return { week: weekNo, day: dayNum };
}

/**
 * Формирует локальный номер УИП. Зеркально повторяет
 * build_local_party_number() из app_cz/services/party_service.py.
 * type: 1 — Обычный, 2 — партия в начале, 3 — партия в конце, 4 — НатураПРО,
 * 5 — НатураПРО (авто), 6 — НатураПРО (01), 7 — НатураПРО (02).
 */
function buildLocalNumber(gtin, dateStr, article, type, party) {
    // dateStr: YYYY-MM-DD -> ГГММДД
    const [yyyy, mm, dd] = dateStr.split('-');
    const datePart = yyyy.slice(2) + mm + dd;
    const partyPart = (party || '000').padStart(3, '0');
    article = (article || '').slice(0, 5);

    if (type === 2) {
        const base = gtin + datePart + article + partyPart;
        return base.padEnd(32, '0').slice(0, 32);
    }
    if (type === 3) {
        const base = gtin + datePart + article;
        return base.padEnd(29, '0').slice(0, 29) + partyPart;
    }
    if (type === 4) {
        // НатураПРО: GTIN(14) + дата(6) + нули до 24 + «-» + внутренний номер
        // партии (ровно 7 цифр), который вводится в графе «Производственная
        // партия». Зеркально build_local_party_number() (серверная сторона).
        const base = (gtin + datePart).padEnd(24, '0').slice(0, 24);
        const digits = (party || '').match(/\d+/);
        return base + '-' + (digits ? digits[0] : '');
    }
    if (type === 5) {
        // НатураПРО (авто): GTIN(14) + дата(6) + нули до 24 + «-» +
        // ГГ + ISO-неделя(2) + день недели(1) + «00». ГГ — календарный год
        // даты производства (как в дате ГГММДД). Партия за день не
        // передаётся: номер строится только по дате производства.
        const base = (gtin + datePart).padEnd(24, '0').slice(0, 24);
        const iso = getISOWeekAndDay(Number(yyyy), Number(mm), Number(dd));
        const partyPart5 = String(Number(yyyy) % 100).padStart(2, '0') +
            String(iso.week).padStart(2, '0') + String(iso.day) + '00';
        return base + '-' + partyPart5;
    }
    if (type === 6 || type === 7) {
        // НатураПРО (01)/(02): GTIN(14) + дата(6) + нули до 24 + «-» +
        // первые 5 цифр партии + фиксированный суффикс 01/02.
        const base = (gtin + datePart).padEnd(24, '0').slice(0, 24);
        const digits = (party || '').match(/\d+/);
        const partyPart6 = digits ? digits[0].slice(0, 5) : '';
        return base + '-' + partyPart6 + (type === 6 ? '01' : '02');
    }
    // Тип 1 «Обычный» (по умолчанию): партия в номере не участвует.
    const base = gtin + datePart + article;
    return base.padEnd(32, '0').slice(0, 32);
}

/** Разбор номера по частям с подсветкой для конкретного типа формирования. */
function buildPreviewHint(gtin, dateStr, article, type, party, number) {
    const [yyyy, mm, dd] = dateStr.split('-');
    const datePart = yyyy.slice(2) + mm + dd;
    const partyPart = (party || '000').padStart(3, '0');
    article = (article || '').slice(0, 5);

    if (type === 2) {
        const rest = number.slice(gtin.length + datePart.length + article.length + 3);
        return '<span class="part-gtin">' + gtin + '</span>' +
            '<span class="part-date">' + datePart + '</span>' +
            '<span class="part-article">' + article + '</span>' +
            '<span class="part-party">' + partyPart + '</span>' +
            '<span class="part-zeros">' + rest + '</span><br>' +
            '<small>GTIN(14) + дата ГГММДД(6) + артикул(' + article.length + ') + партия(3) + нули до 32</small>';
    }
    if (type === 3) {
        const midZeros = number.slice(
            gtin.length + datePart.length + article.length,
            number.length - 3
        );
        return '<span class="part-gtin">' + gtin + '</span>' +
            '<span class="part-date">' + datePart + '</span>' +
            '<span class="part-article">' + article + '</span>' +
            '<span class="part-zeros">' + midZeros + '</span>' +
            '<span class="part-party">' + partyPart + '</span><br>' +
            '<small>GTIN(14) + дата ГГММДД(6) + артикул(' + article.length + ') + нули до 29 + партия(3)</small>';
    }
    if (type === 4) {
        const zeros = number.slice(gtin.length + datePart.length, 24);
        const digits = (party || '').match(/\d+/);
        const partyPart4 = digits ? digits[0] : '';
        const len = partyPart4.length;
        return '<span class="part-gtin">' + gtin + '</span>' +
            '<span class="part-date">' + datePart + '</span>' +
            '<span class="part-zeros">' + zeros + '</span>' +
            '<span class="part-party">-' + escapeHtml(partyPart4) + '</span><br>' +
            '<small>GTIN(14) + дата ГГММДД(6) + нули до 24 + «-» + внутренний номер партии. ' +
            'Номер партии: <b class="' + (len === 7 ? 'len-ok' : 'len-bad') + '">' + len + '/7</b></small>';
    }
    if (type === 5) {
        const zeros = number.slice(gtin.length + datePart.length, 24);
        const iso = getISOWeekAndDay(Number(yyyy), Number(mm), Number(dd));
        const yearPart = String(Number(yyyy) % 100).padStart(2, '0');
        const partyPart5 = yearPart +
            String(iso.week).padStart(2, '0') + String(iso.day) + '00';
        return '<span class="part-gtin">' + gtin + '</span>' +
            '<span class="part-date">' + datePart + '</span>' +
            '<span class="part-zeros">' + zeros + '</span>' +
            '<span class="part-party">-' + partyPart5 + '</span><br>' +
            '<small>GTIN(14) + дата ГГММДД(6) + нули до 24 + «-» + ' +
            'ГГ(' + yearPart + ') + ISO-неделя(' + iso.week + ') + ' +
            'день недели(' + iso.day + ') + «00». Партия формируется автоматически</small>';
    }
    if (type === 6 || type === 7) {
        const zeros = number.slice(gtin.length + datePart.length, 24);
        const digits = (party || '').match(/\d+/);
        const rawParty = digits ? digits[0] : '';
        const partyPart6 = rawParty.slice(0, 5);
        const suffix = type === 6 ? '01' : '02';
        const len = number.length;
        return '<span class="part-gtin">' + gtin + '</span>' +
            '<span class="part-date">' + datePart + '</span>' +
            '<span class="part-zeros">' + zeros + '</span>' +
            '<span class="part-party">-' + escapeHtml(partyPart6 + suffix) + '</span><br>' +
            '<small>GTIN(14) + дата ГГММДД(6) + нули до 24 + «-» + ' +
            'первые 5 цифр партии + «' + suffix + '». ' +
            'Длина: <b class="' + (len === 32 ? 'len-ok' : 'len-bad') + '">' +
            len + '/32</b></small>';
    }
    // Тип 1 «Обычный».
    const zeros = number.slice(gtin.length + datePart.length + article.length);
    return '<span class="part-gtin">' + gtin + '</span>' +
        '<span class="part-date">' + datePart + '</span>' +
        '<span class="part-article">' + article + '</span>' +
        '<span class="part-zeros">' + zeros + '</span><br>' +
        '<small>GTIN(14) + дата ГГММДД(6) + артикул(' + article.length + ') + нули до 32</small>';
}

function updatePreview() {
    const previewNumber = document.getElementById('previewNumber');
    const previewHint = document.getElementById('previewHint');
    if (!previewNumber) return;

    const mode = document.querySelector('input[name="genMode"]:checked').value;

    updateManualVisibility();

    if (mode === 'cz') {
        previewNumber.textContent = 'Будет получен от Честного Знака';
        previewHint.textContent = 'Формат ЧЗ: GTIN(14) + дата(6) + случайный серийный номер. ' +
            'Примеры: 080051252763252607244PW4fsYzRsV7, 08005125276325260722r43';
        return;
    }

    if (mode === 'manual') {
        const product = getSelectedProduct();
        const dateInput = document.getElementById('productionDate');
        const serialInput = document.getElementById('manualSerial');
        if (!product || !dateInput.value || !serialInput) {
            previewNumber.textContent = '—';
            previewHint.textContent = '';
            return;
        }
        const [yyyy, mm, dd] = dateInput.value.split('-');
        const datePart = yyyy.slice(2) + mm + dd;
        const serial = serialInput.value.trim();
        const number = product.gtin + datePart + serial;

        previewNumber.textContent = number || '—';
        const len = number.length;
        const lenOk = len === 32;
        previewHint.innerHTML =
            '<span class="part-gtin">' + escapeHtml(product.gtin) + '</span>' +
            '<span class="part-date">' + datePart + '</span>' +
            '<span class="part-party">' + escapeHtml(serial) + '</span><br>' +
            '<small>GTIN(14) + дата ГГММДД(6) + серийная часть. ' +
            'Длина: <b class="' + (lenOk ? 'len-ok' : 'len-bad') + '">' + len + '/32</b></small>';
        return;
    }

    // Локальный режим — живой предпросмотр по типу формирования.
    const product = getSelectedProduct();
    const dateInput = document.getElementById('productionDate');
    const partyInput = document.getElementById('party');

    if (!product || !dateInput.value) {
        previewNumber.textContent = '—';
        previewHint.textContent = '';
        return;
    }

    const gtin = product.gtin;
    const article = product.article;
    const type = Number(product.type_formation_uip);
    // Для «Обычного» номер партии не используется.
    const party = type === 1 ? '000' : (partyInput ? partyInput.value.trim() : '');
    const number = buildLocalNumber(gtin, dateInput.value, article, type, party);

    previewNumber.textContent = number;
    previewHint.innerHTML = buildPreviewHint(gtin, dateInput.value, article, type, party, number);
}

/** Показать/скрыть поле ручного ввода номера в зависимости от режима. */
function updateManualVisibility() {
    const group = document.getElementById('manualNumberGroup');
    if (!group) return;
    const mode = document.querySelector('input[name="genMode"]:checked');
    const isManual = mode && mode.value === 'manual';
    group.classList.toggle('hidden', !isManual);
    if (!isManual) {
        const hint = document.getElementById('manualCheckHint');
        if (hint) { hint.textContent = ''; hint.className = 'manual-check-hint'; }
    }
}

/** Полный номер для ручного режима (или null). */
function buildManualNumber() {
    const product = getSelectedProduct();
    const dateInput = document.getElementById('productionDate');
    const serialInput = document.getElementById('manualSerial');
    if (!product || !dateInput.value || !serialInput || !serialInput.value.trim()) return null;
    const [yyyy, mm, dd] = dateInput.value.split('-');
    return product.gtin + yyyy.slice(2) + mm + dd + serialInput.value.trim();
}

let manualCheckTimer = null;

/** Локальная проверка номера (СУП) с debounce; с ЧЗ — только по blur. */
function scheduleManualCheck() {
    if (manualCheckTimer) clearTimeout(manualCheckTimer);
    manualCheckTimer = setTimeout(() => checkManualNumber(false), 400);
}

async function checkManualNumber(withCz) {
    const hint = document.getElementById('manualCheckHint');
    const number = buildManualNumber();
    if (!hint) return;
    if (!number) { hint.textContent = ''; hint.className = 'manual-check-hint'; return; }

    hint.textContent = 'Проверка…';
    hint.className = 'manual-check-hint';

    const url = document.getElementById('generateSubmitBtn').dataset.checkUrl;
    try {
        const params = new URLSearchParams({ number: number });
        if (withCz) params.set('check_cz', '1');
        const response = await fetch(url + '?' + params.toString(), {
            headers: { 'Accept': 'application/json' }
        });
        if (!response.ok) { hint.textContent = ''; return; }
        const data = await response.json();

        const parts = [];
        parts.push(data.in_sup ? 'Найден в СУП' : 'Нет в СУП');
        if (withCz) {
            parts.push(data.in_cz ? 'найден в ЧЗ' : 'нет в ЧЗ');
        }
        hint.textContent = parts.join(', ');
        const exists = data.in_sup || (withCz && data.in_cz);
        hint.className = 'manual-check-hint ' + (exists ? 'check-bad' : 'check-ok');
    } catch (e) {
        hint.textContent = '';
    }
}

function openGenerateModal() {
    document.getElementById('generateModal').classList.remove('hidden');
    document.getElementById('generateStatus').classList.add('hidden');

    // Сброс поиска при открытии (выбор продукта сохраняется через selectedSkuId).
    const searchInput = document.getElementById('productSearch');
    if (searchInput) searchInput.value = '';
    if (!productsLoaded) {
        loadAvailableProducts();
    } else {
        filterProducts('');
    }
    updateGenerateButtonState();
    updatePreview();
    updateFormationType();
    updatePartyVisibility();
}

function closeGenerateModal() {
    hideProductTooltip();
    document.getElementById('generateModal').classList.add('hidden');
}

function updateGenerateButtonState() {
    const btn = document.getElementById('generateSubmitBtn');
    if (!btn) return;
    const radio = document.querySelector('input[name="product"]:checked');
    btn.disabled = !radio;
    btn.title = radio ? '' : 'Сначала выберите продукт';
}

function validatePartyInput(input) {
    const product = getSelectedProduct();
    const type = product ? Number(product.type_formation_uip) : 0;
    input.value = normalizePartyInputValue(input.value, type);
}

async function submitGenerate() {
    const btn = document.getElementById('generateSubmitBtn');
    const statusDiv = document.getElementById('generateStatus');
    const radio = document.querySelector('input[name="product"]:checked');
    const dateInput = document.getElementById('productionDate');
    const mode = document.querySelector('input[name="genMode"]:checked').value;
    const partyInput = document.getElementById('party');

    // 1. Проверка выбора продукта.
    if (!radio) {
        showGenerateStatus('Выберите продукт', true);
        return;
    }

    // 2. Проверка даты производства.
    if (!dateInput.value) {
        showGenerateStatus('Укажите дату производства', true);
        return;
    }

    // 3. Параметры: номер партии (local/cz) или серийная часть (manual).
    let partyValue = null;
    let manualSerial = null;
    if (mode === 'manual') {
        const serialInput = document.getElementById('manualSerial');
        manualSerial = serialInput ? serialInput.value.trim() : '';
        if (!/^[A-Za-z0-9/.,\-]{1,12}$/.test(manualSerial)) {
            showGenerateStatus('Серийная часть: 1-12 символов (цифры, латиница, / . , -)', true);
            if (serialInput) serialInput.focus();
            return;
        }
        const number = buildManualNumber();
        if (!number || number.length !== 32) {
            showGenerateStatus('Номер УИП должен быть длиной 32 символа', true);
            return;
        }
    } else {
        const product = getSelectedProduct();
        const type = product ? Number(product.type_formation_uip) : 0;
        const partyRaw = partyInput ? partyInput.value.trim() : '';
        if (type === 5) {
            // НатураПРО (авто): партия формируется автоматически из даты.
            partyValue = null;
        } else if (type === 6 || type === 7) {
            // НатураПРО (01)/(02): 5–8 цифр партии + необязательный маркер g,
            // в УИП идут первые 5 цифр, суффикс 01/02 добавит сервер.
            if (!/^\d{5,8}g?$/i.test(partyRaw)) {
                showGenerateStatus(
                    'Для «НатураПРО (01)/(02)» номер партии должен состоять из 5–8 цифр (допускается буква g в конце)',
                    true,
                );
                if (partyInput) partyInput.focus();
                return;
            }
            partyValue = partyRaw;
        } else if (type === 4) {
            // НатураПРО: внутренний номер партии вводится вручную и должен
            // состоять ровно из 7 цифр (допускается буква g в конце).
            if (!/^\d{7}g?$/i.test(partyRaw)) {
                showGenerateStatus(
                    'Для «НатураПРО» номер партии должен состоять ровно из 7 цифр (допускается буква g в конце)',
                    true,
                );
                if (partyInput) partyInput.focus();
                return;
            }
            partyValue = partyRaw;
        } else if (partyRaw !== '') {
            const partyNum = parseInt(partyRaw, 10);
            if (isNaN(partyNum) || partyNum < 0 || partyNum > 999) {
                showGenerateStatus('Партия должна быть числом от 0 до 999', true);
                partyInput.focus();
                return;
            }
            // Дополняем нулями слева: "5" → "005", "42" → "042".
            partyValue = partyRaw.padStart(3, '0');
        }
    }

    btn.disabled = true;
    btn.textContent = 'Генерация...';
    statusDiv.classList.add('hidden');

    const payload = {
        product_sku_id: radio.value,
        production_date: dateInput.value,
        mode: mode
    };
    if (mode === 'manual') {
        payload.party_number = manualSerial;
    } else {
        payload.party = partyValue;
    }

    try {
        const response = await fetch(btn.dataset.url, {
            method: 'POST',
            headers: {
                'X-CSRFToken': btn.dataset.csrf,
                'Content-Type': 'application/json'
            },
            body: JSON.stringify(payload)
        });

        const result = await response.json();
        showGenerateStatus(result.message, result.is_error);

        if (!result.is_error) {
            setTimeout(() => window.location.reload(), 1800);
        }
    } catch (error) {
        showGenerateStatus('Ошибка соединения с сервером', true);
        console.error('Generate error:', error);
    } finally {
        btn.disabled = false;
        btn.textContent = 'Сгенерировать';
    }
}

function showGenerateStatus(message, isError) {
    const statusDiv = document.getElementById('generateStatus');
    statusDiv.className = 'sync-status ' + (isError ? 'error' : 'success');
    statusDiv.classList.remove('hidden');
    statusDiv.textContent = message;
}

function escapeHtml(str) {
    const div = document.createElement('div');
    div.textContent = str;
    return div.innerHTML;
}

// Резервирование УИП в ЧЗ, если он в статусе Черновик.
async function reserveDraftUip(btn) {
    if (btn.disabled) return;

    const uipId = btn.dataset.uipId;
    const uipNumber = btn.dataset.uipNumber;
    const url = btn.dataset.url;
    const csrf = btn.dataset.csrf;

    // Подтверждение.
    if (!confirm(`Зарезервировать УИП ${uipNumber} в Честном Знаке?`)) {
        return;
    }

    const cell = btn.closest('td');

    // Убираем предыдущий статус, блокируем кнопку, показываем спиннер.
    const oldStatus = cell.querySelector('.row-status');
    if (oldStatus) oldStatus.remove();

    btn.disabled = true;
    btn.classList.add('loading');

    try {
        const response = await fetch(url, {
            method: 'POST',
            headers: {
                'X-CSRFToken': csrf,
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({ uip_id: uipId })
        });

        // === Проверка HTTP-статуса ===
        if (response.status === 403) {
            showError(btn, cell, 'Недостаточно прав для этой операции');
            return;
        }

        if (response.status === 401) {
            showError(btn, cell, 'Сессия истекла, обновите страницу');
            return;
        }

        // Пытаемся распарсить JSON.
        let result;
        try {
            result = await response.json();
        } catch (parseError) {
            // Сервер вернул не-JSON (например, HTML-страницу ошибки).
            showError(btn, cell, `Ошибка сервера (${response.status})`);
            console.error('Non-JSON response:', parseError);
            return;
        }

        // === Проверка флага ошибки в JSON ===
        if (!response.ok || result.is_error) {
            const message = result.message
                || result.message_error
                || `Ошибка: ${response.status} ${response.statusText}`;
            showError(btn, cell, message);
            return;
        }

        // === Успех ===
        cell.innerHTML = '<span class="row-status success">✓ Зарезервирован</span>';
        setTimeout(() => window.location.reload(), 1200);

    } catch (error) {
        showError(btn, cell, 'Ошибка соединения с сервером');
        console.error('Reserve draft error:', error);
    }
}

// Отправка отчёта о нанесении по УИП (ручная регистрация).
async function reportUip(btn) {
    if (btn.disabled) return;

    const uipId = btn.dataset.uipId;
    const uipNumber = btn.dataset.uipNumber;
    const url = btn.dataset.url;
    const csrf = btn.dataset.csrf;

    if (!confirm(`Отправить отчёт о нанесении по УИП ${uipNumber} в Честный Знак?`)) {
        return;
    }

    const cell = btn.closest('td');
    const oldStatus = cell.querySelector('.row-status');
    if (oldStatus) oldStatus.remove();

    btn.disabled = true;
    btn.classList.add('loading');

    try {
        const response = await fetch(url, {
            method: 'POST',
            headers: {
                'X-CSRFToken': csrf,
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({ uip_id: uipId })
        });

        if (response.status === 403) {
            showReportError(btn, cell, 'Недостаточно прав для этой операции');
            return;
        }
        if (response.status === 401) {
            showReportError(btn, cell, 'Сессия истекла, обновите страницу');
            return;
        }

        let result;
        try {
            result = await response.json();
        } catch (parseError) {
            showReportError(btn, cell, `Ошибка сервера (${response.status})`);
            return;
        }

        if (!response.ok || result.is_error) {
            const message = result.message || result.message_error
                || `Ошибка: ${response.status} ${response.statusText}`;
            showReportError(btn, cell, message);
            return;
        }

        cell.innerHTML = '<span class="row-status success">✓ Зарегистрирован</span>';
        setTimeout(() => window.location.reload(), 1200);

    } catch (error) {
        showReportError(btn, cell, 'Ошибка соединения с сервером');
        console.error('Report UIP error:', error);
    }
}

// Показать ошибку рядом с кнопкой отчёта и вернуть её в исходное состояние.
function showReportError(btn, cell, message) {
    btn.disabled = false;
    btn.classList.remove('loading');

    const oldStatus = cell.querySelector('.row-status');
    if (oldStatus) oldStatus.remove();

    const errSpan = document.createElement('span');
    errSpan.className = 'row-status error';
    errSpan.textContent = message;
    errSpan.title = message;
    cell.appendChild(errSpan);
}

// Показать ошибку рядом с кнопкой и вернуть её в исходное состояние.
function showError(btn, cell, message) {
    btn.disabled = false;
    btn.classList.remove('loading');

    const oldStatus = cell.querySelector('.row-status');
    if (oldStatus) oldStatus.remove();

    const errSpan = document.createElement('span');
    errSpan.className = 'row-status error';
    errSpan.textContent = message;
    errSpan.title = message;
    cell.appendChild(errSpan);
}

// Проверка УИП в ЧЗ по номеру (без резервирования).
// Найден среди выпущенных — зарегистрирован; иначе смотрим резерв ЧЗ.
async function checkUipInCz(btn) {
    if (btn.disabled) return;

    const uipId = btn.dataset.uipId;
    const uipNumber = btn.dataset.uipNumber;
    const url = btn.dataset.url;
    const csrf = btn.dataset.csrf;

    if (!confirm(`Проверить УИП ${uipNumber} в Честном Знаке?`)) {
        return;
    }

    const cell = btn.closest('td');
    const oldStatus = cell.querySelector('.row-status');
    if (oldStatus) oldStatus.remove();

    btn.disabled = true;
    btn.classList.add('loading');

    try {
        const response = await fetch(url, {
            method: 'POST',
            headers: {
                'X-CSRFToken': csrf,
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({ uip_id: uipId })
        });

        if (response.status === 403) {
            showError(btn, cell, 'Недостаточно прав для этой операции');
            return;
        }
        if (response.status === 401) {
            showError(btn, cell, 'Сессия истекла, обновите страницу');
            return;
        }

        let result;
        try {
            result = await response.json();
        } catch (parseError) {
            showError(btn, cell, `Ошибка сервера (${response.status})`);
            return;
        }

        if (!response.ok || result.is_error) {
            const message = result.message || result.message_error
                || `Ошибка: ${response.status}`;
            showError(btn, cell, message);
            return;
        }

        if (result.result === 'reserved') {
            // Номер числится в резерве ЧЗ.
            cell.innerHTML = '<span class="row-status success">✓ В резерве ЧЗ</span>';
            setTimeout(() => window.location.reload(), 1200);
            return;
        }

        if (result.result === 'registered') {
            // Партия найдена среди выпущенных — регистрация подтверждена.
            cell.innerHTML = '<span class="row-status success">✓ Зарегистрирован</span>';
            setTimeout(() => window.location.reload(), 1200);
            return;
        }

        if (result.result === 'deleted') {
            // Партия не найдена, 30 дней резерва истекли — УИП удалён.
            cell.innerHTML = '<span class="row-status success">✓ Удалён (резерв сгорел)</span>';
            setTimeout(() => window.location.reload(), 1200);
            return;
        }

        // result === 'desync': регистрация не подтверждена, УИП в рассинхроне.
        const span = document.createElement('span');
        span.className = 'row-status warning';
        span.textContent = 'Остаётся в рассинхроне';
        span.title = result.message || '';
        cell.innerHTML = '';
        cell.appendChild(span);

    } catch (error) {
        showError(btn, cell, 'Ошибка соединения с сервером');
        console.error('Check UIP in CZ error:', error);
    }
}

// ==========================================
// ФИЛЬТРЫ ТАБЛИЦЫ УИП
// ==========================================

/** Закрыть все открытые панели фильтров. */
function closeAllFilterPanels() {
    document.querySelectorAll('.th-filter').forEach(p => {
        p.classList.add('hidden');
        const parentTh = p.closest('th');
        if (parentTh) parentTh.classList.remove('open');
    });
}

/** Раскрыть/скрыть панель фильтра в заголовке колонки. */
function toggleFilter(col) {
    const panel = document.getElementById('thf-' + col);
    if (!panel) return;

    const th = panel.closest('th');
    const isVisible = !panel.classList.contains('hidden');

    closeAllFilterPanels();

    if (!isVisible) {
        // Убираем скрытие — панель отображается поверх таблицы.
        panel.classList.remove('hidden');
        if (th) th.classList.add('open');
        const firstInput = panel.querySelector('input, select');
        if (firstInput) firstInput.focus();
    }
}

/** Применить фильтры (отправить форму). */
function applyFilters() {
    document.getElementById('uipFilterForm').submit();
}

/** Фильтр по заводу: меняет query-параметр factory, сбрасывая страницу. */
function applyFactoryFilter(value) {
    const url = new URL(window.location.href);
    if (value) {
        url.searchParams.set('factory', value);
    } else {
        url.searchParams.delete('factory');
    }
    url.searchParams.delete('page');
    window.location.href = url.toString();
}

/** Сбросить все фильтры — переход на чистый URL. */
function resetFilters() {
    window.location.href = window.location.pathname;
}

// Закрытие панелей фильтров по клику вне таблицы.
document.addEventListener('click', function (event) {
    if (!event.target.closest('.uip-table')) {
        closeAllFilterPanels();
    }
});
// Инициализация при загрузке страницы.
document.addEventListener('DOMContentLoaded', initGenerateModal);
