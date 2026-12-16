(() => {
    const install = document.getElementById('installApp');
    const instructions = document.getElementById('installHelp');
    const standalone = window.matchMedia('(display-mode: standalone)');
    if (!window.isSecureContext || !('serviceWorker' in navigator)) return;
    navigator.serviceWorker.register(document.currentScript.dataset.worker)
        .catch(() => console.warn('Registrace aplikace ShiftSwap se nezdařila.'));
    if (!install || standalone.matches || navigator.standalone) return;
    instructions.hidden = false;
    window.addEventListener('beforeinstallprompt', event => {
        event.preventDefault();
        install.hidden = false;
        instructions.hidden = true;
        install.onclick = async () => {
            install.hidden = true;
            instructions.hidden = false;
            await event.prompt();
        };
    });
    window.addEventListener('appinstalled', () => {
        install.hidden = instructions.hidden = true;
    });
})();
