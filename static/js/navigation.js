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
