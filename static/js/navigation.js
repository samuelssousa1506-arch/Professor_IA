const menuButton = document.querySelector('.mobile-menu');
const sidebar = document.getElementById('menu-lateral');

if (menuButton && sidebar) {
    const setMenu = (open) => {
        menuButton.setAttribute('aria-expanded', String(open));
        sidebar.classList.toggle('mobile-open', open);
    };

    menuButton.addEventListener('click', () => {
        setMenu(menuButton.getAttribute('aria-expanded') !== 'true');
    });

    document.addEventListener('keydown', (event) => {
        if (event.key === 'Escape' && menuButton.getAttribute('aria-expanded') === 'true') {
            setMenu(false);
            menuButton.focus();
        }
    });
}

const toolsSearch = document.querySelector('.tool-search');
if (toolsSearch) {
    const input = toolsSearch.querySelector('input');
    const cards = [...document.querySelectorAll('.tool-grid .tool-card')];
    const empty = document.querySelector('.tools-empty');
    const normalize = (text) => text.normalize('NFD').replace(/\p{M}/gu, '').toLowerCase().trim();
    const titles = cards.map((card) => normalize(card.querySelector('strong').textContent));
    const filterTools = () => {
        const query = normalize(input.value);
        cards.forEach((card, index) => { card.hidden = !titles[index].includes(query); });
        empty.hidden = cards.some((card) => !card.hidden);
    };

    toolsSearch.hidden = false;
    input.addEventListener('input', filterTools);
    window.addEventListener('pageshow', filterTools);
    filterTools();
}

const generatorTheme = document.querySelector('#generator-theme');
const draftSummary = document.querySelector('.studio-draft-summary');
if (generatorTheme && draftSummary) {
    const themeText = draftSummary.querySelector('span');
    const showTheme = () => {
        const topic = generatorTheme.value.trim();
        draftSummary.hidden = !topic;
        themeText.textContent = topic;
    };
    generatorTheme.addEventListener('input', showTheme);
    window.addEventListener('pageshow', showTheme);
    showTheme();
}
