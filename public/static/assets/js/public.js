/* Minty public website interactions
 * No framework dependency beyond Bootstrap's optional accordion/collapse.
 * App URLs are configurable here before connecting the production auth app.
 */
(() => {
  'use strict';

  document.documentElement.classList.add('js-enabled');

  window.VERSABILL_PUBLIC_CONFIG = window.VERSABILL_PUBLIC_CONFIG || {
    loginUrl: '/login/',
    signupUrl: '/login/?mode=signup',
    dashboardUrl: '/dashboard/'
  };
  const config = window.VERSABILL_PUBLIC_CONFIG;

  // Shared app destinations across every public page.
  document.querySelectorAll('[data-app-link="login"]').forEach((link) => { link.href = config.loginUrl; });
  document.querySelectorAll('[data-app-link="signup"]').forEach((link) => { link.href = config.signupUrl; });
  document.querySelectorAll('[data-app-link="dashboard"]').forEach((link) => { link.href = config.dashboardUrl; });

  // Accessible compact navigation. Works with the shared nav wrapper on all pages.
  const mobileToggle = document.querySelector('[data-mobile-toggle]');
  const navLinks = document.querySelector('[data-nav-links]');
  const closeMenu = (returnFocus = false) => {
    if (!mobileToggle || !navLinks) return;
    navLinks.classList.remove('open');
    document.body.classList.remove('menu-open');
    mobileToggle.setAttribute('aria-expanded', 'false');
    mobileToggle.setAttribute('aria-label', 'Open navigation');
    mobileToggle.innerHTML = '<i class="bi bi-list" aria-hidden="true"></i>';
    if (returnFocus) mobileToggle.focus();
  };
  const openMenu = () => {
    if (!mobileToggle || !navLinks) return;
    navLinks.classList.add('open');
    document.body.classList.add('menu-open');
    mobileToggle.setAttribute('aria-expanded', 'true');
    mobileToggle.setAttribute('aria-label', 'Close navigation');
    mobileToggle.innerHTML = '<i class="bi bi-x-lg" aria-hidden="true"></i>';
  };
  if (mobileToggle && navLinks) {
    mobileToggle.addEventListener('click', (event) => {
      event.preventDefault();
      mobileToggle.getAttribute('aria-expanded') === 'true' ? closeMenu() : openMenu();
    });
    navLinks.querySelectorAll('a').forEach((link) => link.addEventListener('click', () => closeMenu()));
    document.addEventListener('click', (event) => {
      if (mobileToggle.getAttribute('aria-expanded') === 'true' &&
          !navLinks.contains(event.target) && !mobileToggle.contains(event.target)) closeMenu();
    });
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && mobileToggle.getAttribute('aria-expanded') === 'true') closeMenu(true);
    });
    window.addEventListener('resize', () => {
      if (window.innerWidth > 980) closeMenu();
    }, { passive: true });
  }

  // Product screen tabs (POS / Orders / Kitchen / Dashboard / Reservations).
  const showcaseTabs = [...document.querySelectorAll('[data-showcase-tab]')];
  const showcasePanels = [...document.querySelectorAll('[data-showcase-panel]')];
  const activateShowcase = (key, moveFocus = false) => {
    showcaseTabs.forEach((tab) => {
      const active = tab.dataset.showcaseTab === key;
      tab.classList.toggle('active', active);
      tab.setAttribute('aria-selected', String(active));
      tab.tabIndex = active ? 0 : -1;
      if (active && moveFocus) tab.focus();
    });
    showcasePanels.forEach((panel) => {
      const active = panel.dataset.showcasePanel === key;
      panel.hidden = !active;
      panel.classList.toggle('active', active);
    });
  };
  showcaseTabs.forEach((tab, index) => {
    tab.addEventListener('click', () => activateShowcase(tab.dataset.showcaseTab));
    tab.addEventListener('keydown', (event) => {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      let next = index;
      if (event.key === 'ArrowRight') next = (index + 1) % showcaseTabs.length;
      if (event.key === 'ArrowLeft') next = (index - 1 + showcaseTabs.length) % showcaseTabs.length;
      if (event.key === 'Home') next = 0;
      if (event.key === 'End') next = showcaseTabs.length - 1;
      activateShowcase(showcaseTabs[next].dataset.showcaseTab, true);
    });
  });
  if (showcaseTabs.length && showcasePanels.length) {
    const selected = showcaseTabs.find((tab) => tab.getAttribute('aria-selected') === 'true') || showcaseTabs[0];
    activateShowcase(selected.dataset.showcaseTab);
  }

  // Reveal content only when JavaScript is available; fallback CSS keeps it visible without JS.
  const revealItems = document.querySelectorAll('.reveal');
  if ('IntersectionObserver' in window && !window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
    const revealObserver = new IntersectionObserver((entries, observer) => {
      entries.forEach((entry) => {
        if (entry.isIntersecting) {
          entry.target.classList.add('is-visible');
          observer.unobserve(entry.target);
        }
      });
    }, { threshold: 0.08, rootMargin: '0px 0px -28px 0px' });
    revealItems.forEach((item) => revealObserver.observe(item));
  } else {
    revealItems.forEach((item) => item.classList.add('is-visible'));
  }

  // Scroll progress and back-to-top controls.
  const progress = document.querySelector('.scroll-progress');
  const backTop = document.querySelector('.back-to-top');
  let scrollQueued = false;
  const updateScrollUI = () => {
    const scrollable = document.documentElement.scrollHeight - window.innerHeight;
    const percent = scrollable > 0 ? (window.scrollY / scrollable) * 100 : 0;
    if (progress) progress.style.width = `${Math.min(100, Math.max(0, percent))}%`;
    if (backTop) {
      const visible = window.scrollY > 420;
      backTop.classList.toggle('show', visible);
      backTop.setAttribute('aria-hidden', String(!visible));
      backTop.tabIndex = visible ? 0 : -1;
    }
    scrollQueued = false;
  };
  window.addEventListener('scroll', () => {
    if (!scrollQueued) {
      scrollQueued = true;
      window.requestAnimationFrame(updateScrollUI);
    }
  }, { passive: true });
  updateScrollUI();
  if (backTop) backTop.addEventListener('click', () => {
    window.scrollTo({ top: 0, behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' });
  });

  // Monthly / yearly plan price toggle.
  const billingButtons = [...document.querySelectorAll('[data-billing-period]')];
  if (billingButtons.length) {
    const priceEls = [...document.querySelectorAll('[data-price-monthly]')];
    const formatter = new Intl.NumberFormat('en-IN', { maximumFractionDigits: 0 });
    const updatePrices = (period) => {
      billingButtons.forEach((button) => {
        const active = button.dataset.billingPeriod === period;
        button.classList.toggle('active', active);
        button.setAttribute('aria-pressed', String(active));
      });
      priceEls.forEach((price) => {
        const value = period === 'yearly' ? price.dataset.priceYearly : price.dataset.priceMonthly;
        if (value !== undefined) price.textContent = formatter.format(Number(value));
      });
      document.querySelectorAll('[data-billing-label]').forEach((label) => {
        label.textContent = period === 'yearly' ? 'effective monthly rate, billed yearly' : 'per month, billed monthly';
      });
      document.querySelectorAll('[data-annual-note]').forEach((note) => {
        note.hidden = period !== 'yearly';
      });
    };
    billingButtons.forEach((button) => button.addEventListener('click', () => updatePrices(button.dataset.billingPeriod)));
    updatePrices('monthly');
  }

  // Keep the server-rendered form as a fallback for browsers without fetch.
  const enquiryForm = document.querySelector('[data-contact-submit]');
  if (enquiryForm && typeof window.fetch === 'function') {
    const button = enquiryForm.querySelector('button[type="submit"]');
    const feedback = enquiryForm.querySelector('[data-contact-feedback]');
    const submissionId = enquiryForm.elements.namedItem('submission_id');
    const retryMessage = 'We could not confirm your submission. Please try again.';
    const showFeedback = (message, error) => {
      feedback.textContent = message;
      feedback.classList.add('show');
      feedback.classList.toggle('text-danger', error);
    };

    enquiryForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (button.disabled) return;
      const contents = new URLSearchParams(new FormData(enquiryForm));
      button.disabled = true;
      showFeedback('Sending your enquiry…', false);

      try {
        const response = await fetch(enquiryForm.action, {
          method: 'POST',
          headers: { Accept: 'application/json' },
          body: contents,
          credentials: 'same-origin',
        });
        if (!response.headers.get('content-type')?.includes('application/json')) {
          showFeedback(response.status === 403 ? 'Reload this page and try again.' : retryMessage, true);
          return;
        }
        const payload = await response.json();
        if (!response.ok) {
          const errors = Object.values(payload.errors || {}).flat();
          showFeedback(errors.join(' ') || retryMessage, true);
          return;
        }
        enquiryForm.reset();
        submissionId.defaultValue = payload.submission_id;
        submissionId.value = payload.submission_id;
        showFeedback(payload.message, false);
      } catch {
        showFeedback(retryMessage, true);
      } finally {
        button.disabled = false;
      }
    });
  }

  // Demo newsletter confirmation.
  document.querySelectorAll('[data-newsletter-form]').forEach((form) => {
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      if (!form.reportValidity()) return;
      const message = form.querySelector('[data-newsletter-message]');
      if (message) message.textContent = 'Thanks for your interest. Connect this form to your mailing list provider before launch.';
      form.reset();
    });
  });

  // Use the correct copyright year on every page.
  document.querySelectorAll('[data-current-year]').forEach((element) => {
    element.textContent = String(new Date().getFullYear());
  });
})();
