/* admin-ui.js - Shared UI helpers for Admin pages */
document.addEventListener('DOMContentLoaded', function () {
    // Mobile sidebar drawer toggle
    const sidebarToggle = document.getElementById('sidebarToggle');
    const sidebarNav = document.getElementById('sidebarNav');
    const sidebarOverlay = document.getElementById('sidebarOverlay');

    if (sidebarToggle && sidebarNav && sidebarOverlay) {
        sidebarToggle.addEventListener('click', function () {
            sidebarNav.classList.toggle('show');
            sidebarOverlay.classList.toggle('show');
        });
        sidebarOverlay.addEventListener('click', function () {
            sidebarNav.classList.remove('show');
            sidebarOverlay.classList.remove('show');
        });
        sidebarNav.querySelectorAll('.nav-link').forEach(function (link) {
            link.addEventListener('click', function () {
                if (window.innerWidth < 992) {
                    sidebarNav.classList.remove('show');
                    sidebarOverlay.classList.remove('show');
                }
            });
        });
    }

    // Password visibility toggle buttons
    document.querySelectorAll('[data-toggle-password]').forEach(function (btn) {
        btn.addEventListener('click', function () {
            const targetId = btn.getAttribute('data-toggle-password');
            const input = document.getElementById(targetId);
            if (!input) return;
            const icon = btn.querySelector('i');
            if (input.type === 'password') {
                input.type = 'text';
                if (icon) {
                    icon.classList.remove('bi-eye');
                    icon.classList.add('bi-eye-slash');
                }
            } else {
                input.type = 'password';
                if (icon) {
                    icon.classList.remove('bi-eye-slash');
                    icon.classList.add('bi-eye');
                }
            }
        });
    });

    // Live password strength indicator
    document.querySelectorAll('[data-strength-target]').forEach(function (input) {
        const barId = input.getAttribute('data-strength-target');
        const labelId = input.getAttribute('data-strength-label');
        const bar = document.getElementById(barId);
        const label = document.getElementById(labelId);
        if (!bar) return;

        input.addEventListener('input', function () {
            const val = input.value || '';
            let score = 0;
            if (val.length >= 8) score++;
            if (/[A-Z]/.test(val) && /[a-z]/.test(val)) score++;
            if (/\d/.test(val)) score++;
            if (/[^A-Za-z0-9]/.test(val)) score++;

            const configs = [
                { pct: '0%', cls: 'bg-secondary', text: '' },
                { pct: '25%', cls: 'bg-danger', text: 'Weak' },
                { pct: '50%', cls: 'bg-warning', text: 'Fair' },
                { pct: '75%', cls: 'bg-info', text: 'Good' },
                { pct: '100%', cls: 'bg-success', text: 'Strong' }
            ];
            const cfg = val.length === 0 ? configs[0] : configs[score || 1];
            bar.style.width = cfg.pct;
            bar.className = 'progress-bar ' + cfg.cls;
            if (label) label.textContent = cfg.text;
        });
    });
});
