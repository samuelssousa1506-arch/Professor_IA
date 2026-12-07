for (const [formId, statusId] of [
    ['submit-correction', 'correction-status'],
    ['request-revision', 'revision-status'],
]) {
    const upload = document.getElementById(formId);
    if (!upload) continue;
    const button = upload.querySelector('button[type=submit]');
    const status = document.getElementById(statusId);
    upload.addEventListener('submit', () => {
        button.disabled = true;
        status.hidden = false;
    });
    window.addEventListener('pageshow', () => {
        button.disabled = false;
        status.hidden = true;
    });
}

for (const review of document.querySelectorAll('[data-review-correction]')) {
    const total = review.querySelector('[data-correction-total]');
    const rows = [...review.querySelectorAll('fieldset')].map((row) => ({
        points: row.querySelector('[data-points]'),
        max: row.querySelector('[data-max]'),
        label: row.querySelector('[data-questao]').textContent,
        feedback: row.querySelector('[data-feedback]').textContent,
    }));
    const number = new Intl.NumberFormat('pt-BR', { maximumFractionDigits: 2 });
    function updateTotal() {
        for (const { points, max } of rows) points.max = max.value;
        if (review.querySelector(':invalid')) {
            total.textContent = 'Aguardando revisão';
            return;
        }
        const points = rows.reduce((sum, row) => sum + row.points.valueAsNumber, 0);
        const possible = rows.reduce((sum, row) => sum + row.max.valueAsNumber, 0);
        total.textContent = number.format(points) + ' / ' + number.format(possible);
    }
    review.querySelector('button[type=submit]').hidden = false;
    review.addEventListener('input', updateTotal);
    updateTotal();
    review.addEventListener('submit', (event) => {
        event.preventDefault();
        const lines = rows.map(({label, points, max, feedback}) =>
            label + ' — ' + number.format(points.valueAsNumber) + ' / ' +
            number.format(max.valueAsNumber) + '\n' + feedback);
        const file = new Blob(['Nota revisada: ' + total.textContent + '\n\n' + lines.join('\n\n')],
            { type: 'text/plain;charset=utf-8' });
        const link = document.createElement('a');
        link.href = URL.createObjectURL(file);
        link.download = 'correcao-' + review.querySelector('h2').textContent.match(/\d+$/)[0] + '.txt';
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    });
}
