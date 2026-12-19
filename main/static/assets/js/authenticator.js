(() => {
    const byId = id => document.getElementById(id);
    const dialog = byId('authenticatorDialog');
    if (!dialog) return;

    const form = byId('authenticatorForm');
    const help = byId('authenticatorHelp');
    const title = byId('authenticatorTitle');
    const code = byId('authenticatorCode');
    const input = byId('authenticatorInput');
    const label = form.querySelector('label');
    const errorBox = byId('authenticatorError');
    const setup = byId('authenticatorSetup');
    const qr = byId('authenticatorQr');
    const secret = byId('authenticatorSecret');
    const recovery = byId('authenticatorRecovery');
    const recoveryList = byId('authenticatorRecoveryList');
    const submit = byId('authenticatorSubmit');
    const cancel = byId('authenticatorCancel');
    const replace = byId('authenticatorReplace');
    const resend = byId('authenticatorResend');
    let pending = null;
    let busy = false;
    let mode = '';
    let manage = false;
    let status;
    let previousModal = null;
    let opener = null;

    function csrfToken() {
        const cookie = document.cookie.split('; ').find(value => value.startsWith('csrftoken='));
        return cookie ? decodeURIComponent(cookie.slice('csrftoken='.length)) :
            form.elements.csrfmiddlewaretoken.value;
    }

    async function call(action, value = '') {
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 15000);
        try {
            const response = await fetch(dialog.dataset.url, {
                method: 'POST', credentials: 'same-origin', redirect: 'error',
                signal: controller.signal,
                headers: {
                    'Accept': 'application/json',
                    'Content-Type': 'application/json',
                    'X-CSRFToken': csrfToken(),
                },
                body: JSON.stringify({action, code: value}),
            });
            if (response.status === 401) throw new Error('Your session expired. Sign in again.');
            const result = await response.json();
            if (!response.ok || result?.ok !== true) {
                const error = new Error(result?.error || 'Verification failed. Please try again.');
                error.code = result?.code;
                throw error;
            }
            if (action === 'status' || action === 'verify_email') {
                if (['verified', 'enrolled', 'email_recent'].some(key => typeof result[key] !== 'boolean')) {
                    throw new Error('Unable to check verification. Refresh the page and try again.');
                }
            }
            return result;
        } catch (error) {
            if (controller.signal.aborted) throw new Error('Verification timed out. Please try again.');
            if (error instanceof SyntaxError || error instanceof TypeError) {
                throw new Error('Could not reach verification. Refresh the page and try again.');
            }
            throw error;
        } finally {
            clearTimeout(timeout);
        }
    }

    function showError(message = '') {
        errorBox.textContent = message;
        errorBox.hidden = !message;
    }

    function clearSetup() {
        qr.removeAttribute('src');
        secret.textContent = '';
        setup.querySelector('details').open = false;
    }

    function showMode(next, heading, description, action = '') {
        mode = next;
        title.textContent = heading;
        help.textContent = description;
        help.hidden = !description;
        showError();
        code.value = '';
        const entering = ['verify', 'setup', 'email'].includes(next);
        code.required = entering;
        code.inputMode = next === 'verify' ? 'text' : 'numeric';
        code.maxLength = next === 'verify' ? 24 : 6;
        input.hidden = !entering;
        setup.hidden = next !== 'setup';
        if (setup.hidden) clearSetup();
        recovery.hidden = next !== 'recovery';
        submit.hidden = !action;
        submit.textContent = action;
        replace.hidden = next !== 'manage';
        resend.hidden = next !== 'email';
        cancel.hidden = next === 'recovery';
        cancel.textContent = next === 'manage' || next === 'error' ? 'Close' : 'Cancel';
        label.textContent = next === 'email' ? 'Six-digit email code' :
            next === 'setup' ? 'Six-digit authenticator code' : 'Authenticator or recovery code';
    }

    function requestEmail() {
        if (status?.email_pending) {
            showMode('email', 'Check your email', 'Enter the most recent code sent to your Minty sign-in email.', 'Verify email');
            return;
        }
        showMode('send', 'Verify your email',
            'To continue, send a one-time code to your Minty sign-in email.', 'Send email code');
    }

    function requestAuthenticator() {
        showMode('verify', 'Verify to continue',
            'Enter the current code from your authenticator app or use a saved recovery code.', 'Verify');
    }

    async function run(operation) {
        if (busy) return;
        busy = true;
        form.setAttribute('aria-busy', 'true');
        for (const button of [submit, replace, resend, cancel]) button.disabled = true;
        showError();
        try {
            await operation();
        } catch (error) {
            if (error.code === 'email_required') {
                status.email_pending = false;
                requestEmail();
                showError(error.message);
            } else if (error.code === 'authenticator_required') requestAuthenticator();
            else if (mode === 'loading' || error.code === 'setup_expired') {
                showMode('error', 'Verification incomplete', '', 'Try again');
                showError(error.message);
            } else {
                showError(error.message);
                code.select();
            }
        } finally {
            busy = false;
            form.removeAttribute('aria-busy');
            for (const button of [submit, replace, resend, cancel]) button.disabled = false;
            if (dialog.open) (code.required ? code : !submit.hidden ? submit : cancel).focus();
        }
    }

    async function sendEmail() {
        const previous = mode;
        const button = previous === 'email' ? resend : submit;
        const text = button.textContent;
        button.textContent = 'Sending…';
        let result;
        try {
            result = await call('send_email');
        } finally {
            button.textContent = text;
        }
        showMode('email', 'Check your email',
            'Enter the code sent to ' + result.masked_email + '. It expires in five minutes.', 'Verify email');
    }

    async function prepare() {
        showMode('loading', 'Set up your authenticator', 'Preparing your QR code…');
        const result = await call('prepare');
        if (!result.qr?.startsWith('data:image/png;base64,') || !result.secret) {
            throw new Error('Unable to load the setup key. Try again.');
        }
        showMode('setup', 'Set up your authenticator',
            'Scan this QR code with your authenticator app, then enter the code it shows.', 'Finish setup');
        qr.src = result.qr;
        secret.textContent = result.secret;
    }

    function continueVerification() {
        if (!manage) {
            if (status.verified) return dialog.close('verified');
            return status.enrolled ? requestAuthenticator() : requestEmail();
        }
        if (!status.email_recent) return requestEmail();
        if (status.enrolled && !status.verified) return requestAuthenticator();
        return prepare();
    }

    async function checkStatus(knownStatus) {
        showMode('loading', 'Verify to continue', 'Checking verification…');
        status = knownStatus || await call('status');
        if (manage && status.enrolled) {
            showMode('manage', 'Authenticator', 'Your authenticator is active.');
            return;
        }
        await continueVerification();
    }

    async function open(management, knownStatus = null) {
        if (pending) return false;
        opener = document.activeElement;
        const activeModal = document.querySelector('.modal.show');
        previousModal = activeModal && window.bootstrap?.Modal.getInstance(activeModal);
        manage = management;
        const completed = new Promise(resolve => { pending = resolve; });
        if (previousModal) {
            await new Promise(resolve => {
                activeModal.addEventListener('hidden.bs.modal', resolve, {once: true});
                previousModal.hide();
            });
        }
        dialog.returnValue = '';
        dialog.showModal();
        await run(() => checkStatus(knownStatus));
        return completed;
    }

    dialog.addEventListener('close', () => {
        const resolve = pending;
        pending = null;
        clearSetup();
        recoveryList.replaceChildren();
        code.value = '';
        if (previousModal) previousModal.show();
        else opener?.focus();
        previousModal = null;
        resolve?.(dialog.returnValue === 'verified');
    });
    dialog.addEventListener('cancel', event => {
        if (busy || mode === 'recovery') event.preventDefault();
    });
    cancel.addEventListener('click', () => dialog.close());
    replace.addEventListener('click', () => run(continueVerification));
    resend.addEventListener('click', () => run(sendEmail));
    form.addEventListener('submit', event => {
        event.preventDefault();
        if (busy) return;
        run(async () => {
            if (mode === 'recovery') return dialog.close('verified');
            if (mode === 'error') return checkStatus();
            if (mode === 'send') return sendEmail();
            if (mode === 'email') {
                status = await call('verify_email', code.value.trim());
                return continueVerification();
            }
            if (mode === 'verify') {
                await call('verify', code.value.trim());
                if (manage) return prepare();
                return dialog.close('verified');
            }
            if (mode !== 'setup') return;
            const result = await call('confirm', code.value.trim());
            showMode('recovery', 'Save your recovery codes',
                'Store these codes somewhere safe. Each code works once if you lose access to your authenticator.',
                'I saved my codes');
            recoveryList.replaceChildren(...result.recovery_codes.map(value => {
                const item = document.createElement('li');
                item.textContent = value;
                return item;
            }));
        });
    });

    document.querySelectorAll('[data-authenticator-manage]').forEach(button => {
        button.addEventListener('click', () => open(true));
    });

    window.versabillVerification = {
        async retry(send) {
            const response = await send();
            if (response.status !== 403) return response;
            const result = await response.clone().json().catch(() => ({}));
            if (result.code !== 'verification_required' || !await open(false)) return response;
            return send();
        },
    };

    document.addEventListener('DOMContentLoaded', () => {
        document.querySelectorAll('form[data-authenticator-form]').forEach(protectedForm => {
            let sending = false;
            protectedForm.addEventListener('submit', async event => {
                if (event.defaultPrevented) return;
                event.preventDefault();
                if (sending) return;
                sending = true;
                try {
                    const status = await call('status');
                    if (status.verified || await open(false, status)) {
                        protectedForm.elements.csrfmiddlewaretoken.value = csrfToken();
                        HTMLFormElement.prototype.submit.call(protectedForm);
                    }
                } catch (error) {
                    window.VersaBill.toast(error.message, 'warning');
                } finally {
                    sending = false;
                }
            });
        });
    });
})();
