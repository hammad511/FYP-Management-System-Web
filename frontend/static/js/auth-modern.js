/* ============================================================
   auth-modern.js  –  Shared logic for Sign In & Sign Up pages
   ============================================================ */

document.addEventListener('DOMContentLoaded', () => {

    /* ── Floating particles ── */
    const particleBox = document.querySelector('.particles');
    if (particleBox) {
        for (let i = 0; i < 30; i++) {
            const s = document.createElement('span');
            s.style.left  = Math.random() * 100 + '%';
            s.style.width = s.style.height = (Math.random() * 5 + 3) + 'px';
            s.style.animationDuration = (Math.random() * 12 + 8) + 's';
            s.style.animationDelay    = (Math.random() * 8) + 's';
            s.style.opacity = Math.random() * 0.4 + 0.1;
            particleBox.appendChild(s);
        }
    }

    /* ── Password visibility toggle ── */
    document.querySelectorAll('.pw-toggle').forEach(btn => {
        btn.addEventListener('click', () => {
            const input = btn.parentElement.querySelector('input');
            const isHidden = input.type === 'password';
            input.type = isHidden ? 'text' : 'password';
            const icon = btn.querySelector('i');
            icon.classList.toggle('bi-eye');
            icon.classList.toggle('bi-eye-slash');
        });
    });

    /* ── Inline field validation ── */
    function showError(field, msg) {
        const wrap = field.closest('.input-wrap');
        const errEl = field.closest('.field')?.querySelector('.field-error');
        if (wrap)  { wrap.classList.add('is-invalid'); wrap.classList.remove('is-valid'); }
        if (errEl) { errEl.textContent = msg; errEl.classList.add('show'); }
    }
    function clearError(field) {
        const wrap = field.closest('.input-wrap');
        const errEl = field.closest('.field')?.querySelector('.field-error');
        if (wrap)  { wrap.classList.remove('is-invalid'); }
        if (errEl) { errEl.classList.remove('show'); }
    }
    function markValid(field) {
        const wrap = field.closest('.input-wrap');
        if (wrap) { wrap.classList.add('is-valid'); wrap.classList.remove('is-invalid'); }
        clearError(field);
    }

    /* Live validation on blur */
    document.querySelectorAll('.auth-form input[required], .auth-form select[required]').forEach(el => {
        el.addEventListener('blur', () => {
            if (!el.value.trim()) {
                showError(el, 'This field is required');
                return;
            }
            /* email regex */
            if (el.type === 'email' && !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(el.value)) {
                showError(el, 'Enter a valid email address');
                return;
            }
            /* min-length password */
            if (el.name === 'password' && el.value.length < 8) {
                showError(el, 'Must be at least 8 characters');
                return;
            }
            /* confirm password match */
            if (el.name === 'confirmPassword') {
                const pw = document.getElementById('password');
                if (pw && el.value !== pw.value) {
                    showError(el, 'Passwords do not match');
                    return;
                }
            }
            markValid(el);
        });
        /* clear red on typing */
        el.addEventListener('input', () => clearError(el));
    });

    /* ── Form submit: full validate + per-tab JSON login (sessionStorage) ── */
    const form = document.querySelector('.auth-form');
    const btn  = form?.querySelector('.btn-auth');

    function showAuthBanner(message, category = 'danger') {
        const container = document.getElementById('authErrorContainer') || form?.parentElement;
        if (!container) return;
        const existing = container.querySelector('.auth-alert.dynamic-auth-alert');
        if (existing) existing.remove();

        const alertEl = document.createElement('div');
        alertEl.className = `auth-alert ${category} dynamic-auth-alert`;
        const iconCls = category === 'success'
            ? 'bi-check-circle-fill'
            : (category === 'danger' ? 'bi-exclamation-triangle-fill' : 'bi-info-circle-fill');
        const icon = document.createElement('i');
        icon.className = `bi ${iconCls}`;
        const span = document.createElement('span');
        span.textContent = message;
        alertEl.appendChild(icon);
        alertEl.appendChild(span);

        if (container.id === 'authErrorContainer') {
            container.innerHTML = '';
            container.appendChild(alertEl);
        } else {
            container.insertBefore(alertEl, form);
        }
    }

    if (form && btn) {
        form.addEventListener('submit', async e => {
            let hasErr = false;

            form.querySelectorAll('input[required]:not([type=hidden]), select[required]').forEach(el => {
                /* skip fields inside hidden role sections */
                if (el.closest('[style*="display: none"]') || el.closest('[style*="display:none"]')) return;

                if (!el.value.trim()) { showError(el, 'This field is required'); hasErr = true; return; }
                if (el.type === 'email' && !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(el.value)) {
                    showError(el, 'Enter a valid email address'); hasErr = true; return;
                }
                if (el.name === 'password' && el.value.length < 8) {
                    showError(el, 'Must be at least 8 characters'); hasErr = true; return;
                }
                if (el.name === 'confirmPassword') {
                    const pw = document.getElementById('password');
                    if (pw && el.value !== pw.value) {
                        showError(el, 'Passwords do not match'); hasErr = true; return;
                    }
                }
            });

            if (hasErr) { e.preventDefault(); return; }

            // Intercept login form to authenticate via JSON and store Bearer token in sessionStorage
            if (form.getAttribute('data-auth-login-form') === '1') {
                e.preventDefault();
                btn.classList.add('loading');
                btn.disabled = true;

                try {
                    const email = (form.querySelector('[name="email"]')?.value || '').trim();
                    const password = form.querySelector('[name="password"]')?.value || '';
                    const role = (form.querySelector('[name="role"]')?.value || '').trim();
                    const rememberMe = Boolean(form.querySelector('[name="rememberMe"]')?.checked);
                    const csrfToken = form.querySelector('input[name="csrf_token"]')?.value
                        || (window.FypAuth ? window.FypAuth.getCsrfToken() : '');
                    const urlParams = new URLSearchParams(window.location.search);
                    const nextParam = urlParams.get('next') || '';

                    const response = await fetch(form.getAttribute('action') || '/login', {
                        method: 'POST',
                        headers: {
                            'Content-Type': 'application/json',
                            'Accept': 'application/json',
                            'X-Requested-With': 'fetch',
                            'X-CSRFToken': csrfToken,
                            'X-Skip-Auth-Clear': '1'
                        },
                        body: JSON.stringify({
                            email,
                            password,
                            role,
                            rememberMe,
                            next: nextParam
                        })
                    });

                    const data = await response.json().catch(() => ({}));
                    if (!response.ok || !data.success || !data.token) {
                        showAuthBanner(data.error || 'Invalid email or password', 'danger');
                        btn.classList.remove('loading');
                        btn.disabled = false;
                        return;
                    }

                    // Store auth token and user strictly in THIS tab's sessionStorage
                    if (window.FypAuth) {
                        window.FypAuth.setSession(data.token, data.user);
                    } else {
                        sessionStorage.setItem('fyp_auth_token', data.token);
                        if (data.user) {
                            sessionStorage.setItem('fyp_auth_user', JSON.stringify(data.user));
                        }
                    }

                    window.location.assign(data.redirect || '/dashboard');
                } catch (err) {
                    console.error('[Auth] Login request failed:', err);
                    showAuthBanner('Unable to sign in right now. Please try again.', 'danger');
                    btn.classList.remove('loading');
                    btn.disabled = false;
                }
                return;
            }

            btn.classList.add('loading');
            setTimeout(() => btn.classList.remove('loading'), 6000);
        });
    }

    /* ── Auto-dismiss flash alerts ── */
    setTimeout(() => {
        document.querySelectorAll('.auth-alert').forEach(el => {
            el.style.transition = 'opacity 0.3s';
            el.style.opacity = '0';
            setTimeout(() => el.remove(), 300);
        });
    }, 5000);

    /* ── Focus icon color boost ── */
    document.querySelectorAll('.input-wrap input, .input-wrap select').forEach(el => {
        el.addEventListener('focus', () => {
            const ic = el.closest('.input-wrap').querySelector('.icon');
            if (ic) ic.style.color = 'var(--primary)';
        });
        el.addEventListener('blur', () => {
            const ic = el.closest('.input-wrap').querySelector('.icon');
            if (ic && !el.value) ic.style.color = '';
        });
    });

});
