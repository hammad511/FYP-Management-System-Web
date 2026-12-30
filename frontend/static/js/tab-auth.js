/**
 * tab-auth.js — Per-Tab Isolated Authentication Client
 *
 * Isolates authentication state per browser tab using `sessionStorage` and
 * attaches `Authorization: Bearer <token>` on every same-origin API call,
 * XHR request, form submission, and file download.
 *
 * Never reads or writes authentication tokens in localStorage or cookies.
 */
(function (window, document) {
    'use strict';

    if (window.__fypTabAuthInitialized) {
        return;
    }
    window.__fypTabAuthInitialized = true;

    var TOKEN_KEY = 'fyp_auth_token';
    var USER_KEY = 'fyp_auth_user';
    var PENDING_HTML_KEY = '__fyp_pending_html';
    var PENDING_URL_KEY = '__fyp_pending_url';

    var DOWNLOAD_PATH_PREFIXES = [
        '/download',
        '/admin/export_',
        '/admin/generate_',
        '/admin/backup',
        '/resources/download'
    ];

    function getToken() {
        try {
            return window.sessionStorage.getItem(TOKEN_KEY) || null;
        } catch (e) {
            return null;
        }
    }

    function getUser() {
        try {
            var raw = window.sessionStorage.getItem(USER_KEY);
            return raw ? JSON.parse(raw) : null;
        } catch (e) {
            return null;
        }
    }

    function setSession(token, user) {
        try {
            if (token) {
                window.sessionStorage.setItem(TOKEN_KEY, token);
            }
            if (user) {
                window.sessionStorage.setItem(USER_KEY, JSON.stringify(user));
            }
        } catch (e) {
            console.error('[FypAuth] Failed to persist tab session in sessionStorage:', e);
        }
    }

    function clearSession() {
        try {
            window.sessionStorage.removeItem(TOKEN_KEY);
            window.sessionStorage.removeItem(USER_KEY);
            window.sessionStorage.removeItem(PENDING_HTML_KEY);
            window.sessionStorage.removeItem(PENDING_URL_KEY);
            window.sessionStorage.removeItem('rememberedEmail');
        } catch (e) {
            // Ignore storage errors
        }
    }

    function isAuthenticated() {
        return Boolean(getToken());
    }

    function getCsrfToken() {
        var meta = document.querySelector('meta[name="csrf-token"]');
        if (meta && meta.getAttribute('content')) {
            return meta.getAttribute('content');
        }
        var input = document.querySelector('input[name="csrf_token"]');
        return input ? input.value : '';
    }

    function isSameOrigin(urlStr) {
        if (!urlStr) return true;
        try {
            var parsed = new URL(urlStr, window.location.origin);
            return parsed.origin === window.location.origin;
        } catch (e) {
            return false;
        }
    }

    function isMutatingMethod(method) {
        var m = (method || 'GET').toUpperCase();
        return m === 'POST' || m === 'PUT' || m === 'PATCH' || m === 'DELETE';
    }

    function isDownloadPath(pathname) {
        if (!pathname) return false;
        for (var i = 0; i < DOWNLOAD_PATH_PREFIXES.length; i++) {
            if (pathname.indexOf(DOWNLOAD_PATH_PREFIXES[i]) === 0) {
                return true;
            }
        }
        return false;
    }

    function parseFilenameFromDisposition(disposition, fallbackUrl) {
        if (disposition) {
            var utf8Match = /filename\*=UTF-8''([^;\n]+)/i.exec(disposition);
            if (utf8Match && utf8Match[1]) {
                try {
                    return decodeURIComponent(utf8Match[1].replace(/["']/g, ''));
                } catch (e) {
                    return utf8Match[1].replace(/["']/g, '');
                }
            }
            var asciiMatch = /filename="?([^";\n]+)"?/i.exec(disposition);
            if (asciiMatch && asciiMatch[1]) {
                return asciiMatch[1].trim();
            }
        }
        try {
            var u = new URL(fallbackUrl, window.location.origin);
            var seg = u.pathname.split('/').filter(Boolean).pop();
            return seg || 'download';
        } catch (e) {
            return 'download';
        }
    }

    function triggerBlobDownload(blob, filename) {
        var blobUrl = window.URL.createObjectURL(blob);
        var a = document.createElement('a');
        a.href = blobUrl;
        a.download = filename || 'download';
        a.style.display = 'none';
        document.body.appendChild(a);
        a.click();
        setTimeout(function () {
            window.URL.revokeObjectURL(blobUrl);
            if (a.parentNode) a.parentNode.removeChild(a);
        }, 1500);
    }

    function navigateClean(targetUrlStr) {
        var target = new URL(targetUrlStr, window.location.origin);
        if (
            target.origin === window.location.origin &&
            target.pathname === window.location.pathname &&
            target.search === window.location.search
        ) {
            if (target.hash && target.hash !== window.location.hash) {
                window.history.replaceState(null, '', target.pathname + target.search + target.hash);
            }
            window.location.reload();
            return;
        }
        window.location.assign(target.href);
    }

    function redirectToLogin(nextPath) {
        clearSession();
        var next = nextPath || (window.location.pathname + window.location.search + window.location.hash);
        if (!next || next.indexOf('/login') === 0 || next.indexOf('/logout') === 0) {
            window.location.replace('/login');
            return;
        }
        window.location.replace('/login?next=' + encodeURIComponent(next));
    }

    // ------------------------------------------------------------------
    // 1. Patch global window.fetch to attach Authorization: Bearer <token>
    // ------------------------------------------------------------------
    var nativeFetch = window.fetch ? window.fetch.bind(window) : null;

    if (nativeFetch) {
        window.fetch = function (input, init) {
            var requestUrl = typeof input === 'string'
                ? input
                : (input && input.url ? input.url : '');

            if (!isSameOrigin(requestUrl)) {
                return nativeFetch(input, init);
            }

            var token = getToken();
            var opts = init ? Object.assign({}, init) : {};
            var headers = new Headers(
                opts.headers || (input instanceof Request ? input.headers : undefined)
            );

            if (token && !headers.has('Authorization')) {
                headers.set('Authorization', 'Bearer ' + token);
            }

            var method = (opts.method || (input instanceof Request ? input.method : 'GET') || 'GET').toUpperCase();
            if (isMutatingMethod(method) && !headers.has('X-CSRFToken')) {
                var csrf = getCsrfToken();
                if (csrf) {
                    headers.set('X-CSRFToken', csrf);
                }
            }

            opts.headers = headers;

            var fetchPromise = (input instanceof Request)
                ? nativeFetch(new Request(input, opts))
                : nativeFetch(input, opts);

            return fetchPromise.then(function (response) {
                var skipClear = headers.get('X-Skip-Auth-Clear') === '1';
                var isLoginCall = requestUrl.indexOf('/login') !== -1;
                if (response.status === 401 && token && !skipClear && !isLoginCall) {
                    clearSession();
                }
                return response;
            });
        };
    }

    // ------------------------------------------------------------------
    // 2. Patch XMLHttpRequest for any XHR / axios callers
    // ------------------------------------------------------------------
    if (window.XMLHttpRequest && window.XMLHttpRequest.prototype) {
        var origOpen = window.XMLHttpRequest.prototype.open;
        var origSend = window.XMLHttpRequest.prototype.send;
        var origSetRequestHeader = window.XMLHttpRequest.prototype.setRequestHeader;

        window.XMLHttpRequest.prototype.open = function (method, url) {
            this.__fypMethod = method;
            this.__fypUrl = url;
            this.__fypHeaders = {};
            return origOpen.apply(this, arguments);
        };

        window.XMLHttpRequest.prototype.setRequestHeader = function (name, value) {
            if (!this.__fypHeaders) this.__fypHeaders = {};
            this.__fypHeaders[String(name).toLowerCase()] = true;
            return origSetRequestHeader.apply(this, arguments);
        };

        window.XMLHttpRequest.prototype.send = function () {
            if (this.__fypUrl && isSameOrigin(this.__fypUrl)) {
                var token = getToken();
                if (token && (!this.__fypHeaders || !this.__fypHeaders['authorization'])) {
                    try {
                        origSetRequestHeader.call(this, 'Authorization', 'Bearer ' + token);
                    } catch (e) {}
                }
                if (isMutatingMethod(this.__fypMethod) && (!this.__fypHeaders || !this.__fypHeaders['x-csrftoken'])) {
                    var csrf = getCsrfToken();
                    if (csrf) {
                        try {
                            origSetRequestHeader.call(this, 'X-CSRFToken', csrf);
                        } catch (e) {}
                    }
                }
            }
            return origSend.apply(this, arguments);
        };
    }

    // ------------------------------------------------------------------
    // 3. Per-tab Logout & Authenticated File Downloads
    // ------------------------------------------------------------------
    function logout(redirectUrl) {
        var token = getToken();
        var csrf = getCsrfToken();
        var headers = {
            'Accept': 'application/json',
            'X-Requested-With': 'fetch',
            'X-Skip-Auth-Clear': '1'
        };
        if (token) {
            headers['Authorization'] = 'Bearer ' + token;
        }
        if (csrf) {
            headers['X-CSRFToken'] = csrf;
        }

        // Immediately clear THIS tab's sessionStorage so other tabs remain untouched
        clearSession();

        if (!nativeFetch) {
            window.location.replace(redirectUrl || '/login');
            return Promise.resolve();
        }

        return nativeFetch('/logout', {
            method: 'POST',
            headers: headers,
            keepalive: true
        })
            .catch(function () { return null; })
            .finally(function () {
                window.location.replace(redirectUrl || '/login');
            });
    }

    function download(urlStr) {
        var token = getToken();
        if (!token || !nativeFetch) {
            window.location.assign(urlStr);
            return Promise.resolve();
        }
        return window.fetch(urlStr, {
            method: 'GET',
            headers: {
                'Authorization': 'Bearer ' + token,
                'X-Tab-Auth-Load': '1'
            }
        }).then(function (res) {
            if (res.status === 401) {
                redirectToLogin();
                return;
            }
            if (!res.ok) {
                throw new Error('Download failed with status ' + res.status);
            }
            var disp = res.headers.get('content-disposition') || '';
            var filename = parseFilenameFromDisposition(disp, res.url || urlStr);
            return res.blob().then(function (blob) {
                triggerBlobDownload(blob, filename);
            });
        }).catch(function (err) {
            console.error('[FypAuth] Download failed:', err);
        });
    }

    // ------------------------------------------------------------------
    // 4. Intercept Logout links, Download links, and Authenticated Forms
    // ------------------------------------------------------------------
    document.addEventListener('click', function (e) {
        if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) {
            return;
        }
        var link = e.target && e.target.closest ? e.target.closest('a[href]') : null;
        if (!link) return;

        var rawHref = link.getAttribute('href');
        if (!rawHref || rawHref.charAt(0) === '#' || rawHref.indexOf('javascript:') === 0 || rawHref.indexOf('mailto:') === 0) {
            return;
        }
        if (link.hasAttribute('data-bs-toggle') || link.classList.contains('section-link')) {
            return;
        }
        if (link.target && link.target.toLowerCase() === '_blank') {
            return;
        }
        if (!isSameOrigin(rawHref)) {
            return;
        }

        var parsed;
        try {
            parsed = new URL(rawHref, window.location.origin);
        } catch (err) {
            return;
        }

        // Per-tab logout: revokes ONLY this tab's token and clears ONLY this tab's sessionStorage
        if (parsed.pathname === '/logout') {
            e.preventDefault();
            logout('/login');
            return;
        }

        // Authenticated file downloads stay on page while sending Authorization: Bearer <token>
        if (getToken() && (link.hasAttribute('download') || isDownloadPath(parsed.pathname))) {
            e.preventDefault();
            download(parsed.href);
        }
    }, false);

    document.addEventListener('submit', function (e) {
        if (e.defaultPrevented) {
            return;
        }
        var form = e.target;
        if (!form || form.tagName !== 'FORM') {
            return;
        }
        if (form.getAttribute('data-auth-login-form') === '1' || form.getAttribute('data-no-tab-auth') === '1') {
            return;
        }
        if (form.target && form.target.toLowerCase() === '_blank') {
            return;
        }

        var token = getToken();
        if (!token) {
            // Public/unauthenticated forms (e.g. forgot-password, reset-password) submit normally
            return;
        }

        var actionAttr = form.getAttribute('action') || window.location.href;
        if (!isSameOrigin(actionAttr)) {
            return;
        }

        var actionUrl = new URL(actionAttr, window.location.origin);
        var method = (form.getAttribute('method') || 'GET').toUpperCase();

        // Preserve clicked submit button's name/value (FormData second argument)
        var formData;
        try {
            formData = e.submitter ? new FormData(form, e.submitter) : new FormData(form);
        } catch (err) {
            formData = new FormData(form);
        }

        e.preventDefault();

        if (method === 'GET') {
            var params = new URLSearchParams();
            formData.forEach(function (val, key) {
                if (typeof val === 'string') {
                    params.append(key, val);
                }
            });
            actionUrl.search = params.toString();
            navigateClean(actionUrl.href);
            return;
        }

        var headers = {
            'Authorization': 'Bearer ' + token,
            'X-Tab-Auth-Form': '1'
        };
        var csrf = getCsrfToken();
        if (csrf) {
            headers['X-CSRFToken'] = csrf;
        }

        window.fetch(actionUrl.href, {
            method: method,
            body: formData,
            headers: headers
        }).then(function (res) {
            if (res.status === 401) {
                redirectToLogin();
                return;
            }

            var contentType = (res.headers.get('content-type') || '').toLowerCase();
            var disp = (res.headers.get('content-disposition') || '').toLowerCase();

            if (disp.indexOf('attachment') !== -1 || (contentType && contentType.indexOf('text/html') === -1 && contentType.indexOf('application/json') === -1)) {
                var filename = parseFilenameFromDisposition(res.headers.get('content-disposition'), res.url || actionUrl.href);
                return res.blob().then(function (blob) {
                    triggerBlobDownload(blob, filename);
                });
            }

            if (contentType.indexOf('application/json') !== -1) {
                return res.json().then(function (data) {
                    if (data && data.tab_redirect) {
                        navigateClean(data.tab_redirect);
                    } else if (data && data.redirect) {
                        navigateClean(data.redirect);
                    } else if (data && data.error) {
                        window.alert(data.error);
                    } else {
                        window.location.reload();
                    }
                });
            }

            // Direct HTML response (e.g. inline validation error without redirect)
            return res.text().then(function (html) {
                var dest = new URL(res.url || actionUrl.href, window.location.origin);
                try {
                    window.sessionStorage.setItem(PENDING_URL_KEY, dest.pathname + dest.search);
                    window.sessionStorage.setItem(PENDING_HTML_KEY, html);
                } catch (storageErr) {
                    // Fallback if HTML exceeds sessionStorage quota
                    document.open();
                    document.write(html);
                    document.close();
                    return;
                }
                navigateClean(dest.href);
            });
        }).catch(function (err) {
            console.error('[FypAuth] Form submission failed:', err);
        });
    }, false);

    // ------------------------------------------------------------------
    // 5. Public landing page per-tab UI sync (Sign In vs Go to Dashboard)
    // ------------------------------------------------------------------
    document.addEventListener('DOMContentLoaded', function () {
        if (window.location.pathname === '/' && getToken()) {
            window.fetch('/api/auth/me', {
                method: 'GET',
                headers: { 'Accept': 'application/json' }
            }).then(function (res) {
                if (!res.ok) {
                    clearSession();
                    return;
                }
                return res.json().then(function (data) {
                    if (data && data.authenticated) {
                        if (data.user) {
                            setSession(getToken(), data.user);
                        }
                        document.querySelectorAll('a[href="/login"]').forEach(function (a) {
                            if (a.classList.contains('btn-hero') || a.classList.contains('btn-cta')) {
                                a.setAttribute('href', '/dashboard');
                                if (a.textContent.indexOf('Sign In') !== -1) {
                                    a.innerHTML = '<i class="bi bi-grid-1x2"></i> Go to Dashboard';
                                }
                            }
                        });
                    }
                });
            }).catch(function () {});
        }
    });

    // Expose public per-tab auth helper on window
    window.FypAuth = {
        TOKEN_KEY: TOKEN_KEY,
        USER_KEY: USER_KEY,
        getToken: getToken,
        getUser: getUser,
        setSession: setSession,
        clearSession: clearSession,
        isAuthenticated: isAuthenticated,
        getCsrfToken: getCsrfToken,
        authHeaders: function (extra) {
            var h = Object.assign({}, extra || {});
            var t = getToken();
            if (t) {
                h['Authorization'] = 'Bearer ' + t;
            }
            return h;
        },
        logout: logout,
        download: download,
        navigate: navigateClean,
        redirectToLogin: redirectToLogin
    };
})(window, document);
