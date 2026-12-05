const presentation = document.querySelector('.site-presentation');
const motion = window.matchMedia('(prefers-reduced-motion: no-preference)');
const sessionKey = 'professor-ia-presentation';

async function playPresentation() {
    if (!presentation || !motion.matches || document.visibilityState !== 'visible') return;
    try {
        if (sessionStorage.getItem(sessionKey)) return;
    } catch {
        return;
    }

    let interrupted = false;
    function dismiss() {
        interrupted = true;
        presentation.hidden = true;
        controller.abort();
    }

    const controller = new AbortController();
    const options = { signal: controller.signal };
    window.addEventListener('pagehide', dismiss, options);
    window.addEventListener('pointerdown', dismiss, options);
    window.addEventListener('keydown', dismiss, options);
    window.addEventListener('focusin', dismiss, options);
    motion.addEventListener('change', dismiss, options);

    const image = presentation.querySelector('img');
    image.src = image.dataset.src;
    try {
        await image.decode();
        if (interrupted || document.visibilityState !== 'visible' ||
            performance.now() > 1800 || document.activeElement !== document.body) {
            dismiss();
            return;
        }
        sessionStorage.setItem(sessionKey, '1');
    } catch {
        dismiss();
        return;
    }
    presentation.addEventListener('animationend', dismiss, options);
    presentation.hidden = false;
    window.setTimeout(dismiss, 1900);
}

playPresentation();
