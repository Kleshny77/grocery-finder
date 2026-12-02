const table = document.querySelector('table[data-report]');
const message = document.querySelector('#choice-status');
const boxes = [...table.querySelectorAll('input[data-key]')];
const choices = new Map();
const saving = new Set();
async function load() {
    const response = await fetch('/api/wishlist/reports/' + encodeURIComponent(table.dataset.report) + '/choices', {cache: 'no-store'});
    if (!response.ok) throw Error();
    const data = await response.json();
    for (const box of boxes) {
        const row = data[box.dataset.key];
        if (!row) throw Error();
        if (saving.has(box.dataset.key) || (choices.get(box.dataset.key)?.version ?? -1) > row.version) continue;
        choices.set(box.dataset.key, row);
        box.checked = row.disposition === 'wishlist';
        box.disabled = false;
    }
}
function count() {
    message.textContent = 'В желаемом из этой подборки: ' + boxes.filter(box => choices.get(box.dataset.key)?.disposition === 'wishlist').length;
}
table.addEventListener('change', async event => {
    const box = event.target;
    if (!box.matches('input[data-key]')) return;
    const key = box.dataset.key;
    saving.add(key);
    box.disabled = true;
    try {
        const response = await fetch('/api/wishlist/choice', {
            method: 'PATCH', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({key, report_id:table.dataset.report, disposition: box.checked ? 'wishlist' : 'archive', version: choices.get(key).version})
        });
        if (!response.ok) throw Error();
        choices.set(key, await response.json());
        box.disabled = false;
        count();
    } catch {
        box.checked = choices.get(key).disposition === 'wishlist';
        message.textContent = 'Сохранение не подтверждено. Обнови страницу, чтобы увидеть сохранённые отметки.';
    } finally { saving.delete(key); }
});
try { await load(); count(); }
catch { message.textContent = 'Не удалось загрузить отметки. Обнови страницу.'; }

async function syncChoices() { if (!document.hidden) { try { await load(); count(); } catch {} } }
window.addEventListener('focus', syncChoices);
setInterval(syncChoices, 30000);
