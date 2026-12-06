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
    let pending = null;
    let busy = false;
    let mode = '';
    let manage = false;
    let canReplace = false;
    let previousModal = null;
    let opener = null;

    function csrfToken() {
        const cookie = document.cookie.split('; ').find(value => value.startsWith('csrftoken='));
        return cookie ? decodeURIComponent(cookie.slice('csrftoken='.length)) :
            form.elements.csrfmiddlewaretoken.value;
    }

    async function call(action, value = '') {
        const response = await fetch(dialog.dataset.url, {
            method: 'POST',
            credentials: 'same-origin',
            headers: {
                'Accept': 'application/json',
                'Content-Type': 'application/json',
                'X-CSRFToken': csrfToken(),
            },
            body: JSON.stringify({action, code: value}),
        });
        const result = await response.json().catch(() => ({}));
        if (!response.ok || !result.ok) {
            throw new Error(result.error || 'Verification could not be completed. Refresh and try again.');
        }
        return result;
    }

    function showError(message = '') {
        errorBox.textContent = message;
        errorBox.hidden = !message;
    }

    function setBusy(value) {
        busy = value;
        submit.disabled = value;
        replace.disabled = value;
        cancel.disabled = value;
    }

    function showMode(next) {
        mode = next;
        showError();
        code.value = '';
        const entering = next === 'verify' || next === 'setup';
        code.required = entering;
        code.inputMode = next === 'setup' ? 'numeric' : 'text';
        input.hidden = !entering;
        setup.hidden = next !== 'setup';
        recovery.hidden = next !== 'recovery';
        submit.hidden = !entering && next !== 'recovery';
        replace.hidden = next !== 'manage' || !canReplace;
        cancel.hidden = next === 'recovery';
        cancel.textContent = next === 'manage' || next === 'error' ? 'Close' : 'Cancel';
        label.textContent = next === 'setup' ? 'Six-digit authenticator code' : 'Authenticator or recovery code';
        submit.textContent = next === 'recovery' ? 'I saved my codes' :
            next === 'setup' ? 'Finish setup' : 'Verify';
        if (entering) code.focus();
    }

    async function prepare() {
        setBusy(true);
        try {
            const result = await call('prepare');
            title.textContent = 'Set up your authenticator';
            help.textContent = 'Scan this QR code with your authenticator app, then enter the code it shows.';
            qr.src = result.qr;
            secret.textContent = result.secret;
            showMode('setup');
        } catch (error) {
            showMode('error');
            showError(error.message);
        } finally {
            setBusy(false);
        }
    }

    function showManage() {
        title.textContent = 'Authenticator';
        help.textContent = canReplace
            ? 'Your authenticator is active.'
            : 'Your authenticator is active. To replace it, sign in with an email code and verify with your current authenticator or a recovery code.';
        showMode('manage');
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
        title.textContent = 'Verify to continue';
        help.textContent = 'Checking verification…';
        showMode('loading');
        dialog.showModal();
        setBusy(true);
        try {
            const status = knownStatus || await call('status');
            canReplace = status.can_replace;
            if (!status.enrolled) {
                await prepare();
            } else if (manage && status.verified) {
                showManage();
            } else if (status.verified) {
                dialog.close('verified');
            } else {
                help.textContent = 'Enter the current code from your authenticator app or use a saved recovery code.';
                showMode('verify');
            }
        } catch (error) {
            help.textContent = '';
            showMode('error');
            showError(error.message);
        } finally {
            setBusy(false);
            if (mode === 'verify' || mode === 'setup') code.focus();
        }
        return completed;
    }

    dialog.addEventListener('close', () => {
        const resolve = pending;
        pending = null;
        qr.removeAttribute('src');
        secret.textContent = '';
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
    replace.addEventListener('click', prepare);
    form.addEventListener('submit', async event => {
        event.preventDefault();
        if (busy) return;
        if (mode === 'recovery') {
            dialog.close('verified');
            return;
        }
        setBusy(true);
        try {
            const result = await call(mode === 'setup' ? 'confirm' : 'verify', code.value.trim());
            if (result.recovery_codes) {
                qr.removeAttribute('src');
                secret.textContent = '';
                title.textContent = 'Save your recovery codes';
                help.textContent = 'Store these codes somewhere safe. Each code works once if you lose access to your authenticator.';
                recoveryList.replaceChildren(...result.recovery_codes.map(value => {
                    const item = document.createElement('li');
                    item.textContent = value;
                    return item;
                }));
                showMode('recovery');
                submit.focus();
            } else if (manage) {
                showManage();
            } else {
                dialog.close('verified');
            }
        } catch (error) {
            showError(error.message);
            code.select();
        } finally {
            setBusy(false);
        }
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
