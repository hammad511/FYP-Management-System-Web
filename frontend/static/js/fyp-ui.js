/* fyp-ui.js - Unified interactive shell helpers for all 4 FYP roles */
document.addEventListener('DOMContentLoaded', function () {
    // 1. Mobile sidebar drawer toggle
    const sidebarToggle = document.getElementById('sidebarToggle');
    const sidebarNav = document.getElementById('sidebarNav');
    const sidebarOverlay = document.getElementById('sidebarOverlay');

    if (sidebarToggle && sidebarNav && sidebarOverlay) {
        const closeSidebar = () => {
            sidebarNav.classList.remove('show');
            sidebarOverlay.classList.remove('show');
        };
        sidebarToggle.addEventListener('click', () => {
            sidebarNav.classList.toggle('show');
            sidebarOverlay.classList.toggle('show');
        });
        sidebarOverlay.addEventListener('click', closeSidebar);
        sidebarNav.querySelectorAll('.nav-link').forEach((link) => {
            link.addEventListener('click', () => {
                if (window.innerWidth < 992) closeSidebar();
            });
        });
    }

    // 2. SPA-like section switcher with URL hash & POST-redirect restoration
    const sectionLinks = document.querySelectorAll('.section-link');
    const contentSections = document.querySelectorAll('.content-section');
    const storageKey = 'fypRestoreSection_' + window.location.pathname;

    window.fypSwitchSection = function (targetSection) {
        if (!targetSection || !document.getElementById(targetSection)) return;
        sectionLinks.forEach((l) => l.classList.remove('active'));
        contentSections.forEach((s) => s.classList.remove('active'));

        const sidebarLink = document.querySelector('.sidebar .section-link[data-section="' + targetSection + '"]');
        if (sidebarLink) sidebarLink.classList.add('active');
        document.getElementById(targetSection).classList.add('active');

        if (window.history && typeof window.history.replaceState === 'function') {
            const baseUrl = window.location.pathname + window.location.search;
            const newUrl = targetSection === 'dashboard' ? baseUrl : baseUrl + '#' + targetSection;
            window.history.replaceState(null, '', newUrl);
        }
        window.scrollTo({ top: 0, behavior: 'instant' });
    };

    if (contentSections.length > 0) {
        sectionLinks.forEach((link) => {
            link.addEventListener('click', function (e) {
                const target = this.getAttribute('data-section');
                if (target && document.getElementById(target)) {
                    e.preventDefault();
                    window.fypSwitchSection(target);
                }
            });
        });

        // Remember current section across POST form submissions
        document.querySelectorAll('form').forEach((form) => {
            form.addEventListener('submit', () => {
                const activeSec = document.querySelector('.content-section.active');
                if (activeSec && activeSec.id && activeSec.id !== 'dashboard') {
                    sessionStorage.setItem(storageKey, activeSec.id);
                }
            });
        });

        // Restore section from URL hash or sessionStorage
        const hashSection = (window.location.hash || '').replace('#', '').trim();
        if (hashSection && document.getElementById(hashSection)) {
            window.fypSwitchSection(hashSection);
        } else {
            const saved = sessionStorage.getItem(storageKey);
            if (saved) {
                sessionStorage.removeItem(storageKey);
                if (document.getElementById(saved)) {
                    window.fypSwitchSection(saved);
                }
            }
        }
    }

    // 3. Live Hero Clock
    const dateMain = document.querySelector('.header-date-pill .date-main');
    const dateSub = document.querySelector('.header-date-pill .date-sub');
    if (dateMain && dateSub) {
        const tick = () => {
            const now = new Date();
            dateMain.textContent = now.toLocaleDateString('en-US', { weekday: 'short', month: 'short', day: 'numeric', year: 'numeric' });
            dateSub.textContent = now.toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit', hour12: true });
        };
        tick();
        setInterval(tick, 1000);
    }

    // 4. Password visibility toggle & strength indicator
    document.querySelectorAll('[data-toggle-password]').forEach((btn) => {
        btn.addEventListener('click', () => {
            const input = document.getElementById(btn.getAttribute('data-toggle-password'));
            if (!input) return;
            const icon = btn.querySelector('i');
            const reveal = input.type === 'password';
            input.type = reveal ? 'text' : 'password';
            if (icon) {
                icon.classList.toggle('bi-eye', !reveal);
                icon.classList.toggle('bi-eye-slash', reveal);
            }
        });
    });

    document.querySelectorAll('[data-strength-target]').forEach((input) => {
        const bar = document.getElementById(input.getAttribute('data-strength-target'));
        const label = document.getElementById(input.getAttribute('data-strength-label'));
        if (!bar) return;
        input.addEventListener('input', () => {
            const val = input.value || '';
            let score = 0;
            if (val.length >= 8) score++;
            if (/[A-Z]/.test(val) && /[a-z]/.test(val)) score++;
            if (/\d/.test(val)) score++;
            if (/[^A-Za-z0-9]/.test(val)) score++;
            const levels = [
                { pct: '0%', cls: 'bg-secondary', text: '' },
                { pct: '25%', cls: 'bg-danger', text: 'Weak' },
                { pct: '50%', cls: 'bg-warning', text: 'Fair' },
                { pct: '75%', cls: 'bg-info', text: 'Good' },
                { pct: '100%', cls: 'bg-success', text: 'Strong' }
            ];
            const cfg = val.length === 0 ? levels[0] : levels[score || 1];
            bar.style.width = cfg.pct;
            bar.className = 'progress-bar ' + cfg.cls;
            if (label) label.textContent = cfg.text;
        });
    });
});
