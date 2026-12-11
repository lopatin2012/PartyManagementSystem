// Проверка номера УИП в ГИС МТ.
// Используется на главной странице и на странице поиска, когда номер
// не найден в локальной базе.

const UIP_NUMBER_RE = /^[0-9]{14}[0-9]{6}[A-Za-z0-9/.,\-]{1,12}$/;

function setCzCheckResult(element, message, kind) {
    if (!element) return;
    element.className = 'cz-check-result' + (kind ? ' ' + kind : '');
    element.textContent = message;
}

async function postUipNumberCheck(number, url, csrf) {
    const response = await fetch(url, {
        method: 'POST',
        headers: {
            'X-CSRFToken': csrf,
            'Content-Type': 'application/json'
        },
        body: JSON.stringify({ number: number })
    });

    if (response.status === 403) {
        return { error: 'Недостаточно прав для проверки в ЧЗ.' };
    }
    if (response.status === 401) {
        return { error: 'Сессия истекла, обновите страницу.' };
    }

    let result;
    try {
        result = await response.json();
    } catch (parseError) {
        return { error: `Ошибка сервера (${response.status}).` };
    }

    if (!response.ok || result.is_error) {
        return { error: result.message || `Ошибка: ${response.status}` };
    }
    return { result: result };
}

function showCzCheckResult(element, outcome) {
    if (outcome.error) {
        setCzCheckResult(element, outcome.error, 'error');
        return;
    }
    if (outcome.result.found) {
        setCzCheckResult(
            element,
            '✓ УИП найден в ГИС МТ: партия выпущена.',
            'success'
        );
    } else {
        setCzCheckResult(
            element,
            'УИП не найден среди выпущенных партий ГИС МТ.',
            'warning'
        );
    }
}

async function checkUipNumberInCz(btn) {
    if (btn.disabled) return;

    const number = btn.dataset.number;
    const url = btn.dataset.url;
    const csrf = btn.dataset.csrf;
    const resultEl = document.querySelector('.cz-check-result');
    if (!number || !url || !resultEl) return;

    btn.disabled = true;
    btn.classList.add('loading');
    setCzCheckResult(resultEl, 'Проверяем в ГИС МТ…', '');

    try {
        showCzCheckResult(
            resultEl,
            await postUipNumberCheck(number, url, csrf)
        );
    } catch (error) {
        setCzCheckResult(resultEl, 'Ошибка соединения с сервером.', 'error');
        console.error('Check UIP number in CZ error:', error);
    } finally {
        btn.disabled = false;
        btn.classList.remove('loading');
    }
}

async function checkUipNumberFromMain(btn) {
    if (btn.disabled) return;

    const input = document.getElementById('mainSearchInput');
    const resultEl = document.getElementById('mainCzCheckResult');
    const number = (input ? input.value : '').trim();
    const url = btn.dataset.url;
    const csrf = btn.dataset.csrf;

    if (!number || !UIP_NUMBER_RE.test(number) || number.length < 21 || number.length > 32) {
        setCzCheckResult(
            resultEl,
            'Введите номер УИП: 14 цифр GTIN, 6 цифр даты и серия.',
            'error'
        );
        if (input) input.focus();
        return;
    }

    btn.disabled = true;
    btn.classList.add('loading');
    setCzCheckResult(resultEl, 'Проверяем в ГИС МТ…', '');

    try {
        showCzCheckResult(
            resultEl,
            await postUipNumberCheck(number, url, csrf)
        );
    } catch (error) {
        setCzCheckResult(resultEl, 'Ошибка соединения с сервером.', 'error');
        console.error('Check UIP number from main page error:', error);
    } finally {
        btn.disabled = false;
        btn.classList.remove('loading');
    }
}
