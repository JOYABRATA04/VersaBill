/* Public pages only. The demo has no device, API or workspace access. */
(() => {
  'use strict';

  // Don't hold navigation or input for the intro. CSS also dismisses it if JS fails.
  const intro = document.querySelector('.bill-intro');
  if (intro) {
    const dismiss = () => {
      intro.remove();
      document.removeEventListener('pointerdown', dismiss);
      document.removeEventListener('keydown', dismiss);
    };
    if (location.hash || matchMedia('(prefers-reduced-motion: reduce)').matches) dismiss();
    else {
      document.addEventListener('pointerdown', dismiss);
      document.addEventListener('keydown', dismiss);
      intro.addEventListener('animationend', event => {
        if (event.animationName === 'intro-out') dismiss();
      });
      window.addEventListener('pagehide', dismiss, { once: true });
    }
  }

  const toggle = document.querySelector('.mobile-toggle');
  const navigation = toggle.closest('nav');
  const setOpen = (open) => {
    toggle.setAttribute('aria-expanded', String(open));
    toggle.setAttribute('aria-label', open ? 'Close menu' : 'Open menu');
  };
  toggle.addEventListener('click', () => setOpen(toggle.getAttribute('aria-expanded') !== 'true'));
  document.addEventListener('click', event => {
    if (toggle.getAttribute('aria-expanded') === 'true' && !toggle.contains(event.target)) setOpen(false);
  });
  navigation.addEventListener('focusout', event => {
    if (!navigation.contains(event.relatedTarget)) setOpen(false);
  });
  navigation.addEventListener('keydown', event => {
    if (event.key === 'Escape' && toggle.getAttribute('aria-expanded') === 'true') {
      setOpen(false);
      toggle.focus();
    }
  });

  matchMedia('(max-width: 58rem)').addEventListener('change', () => setOpen(false));

  // The top marker stays at the document origin, independent of the sticky header.
  const backTop = document.querySelector('.back-to-top');
  if ('IntersectionObserver' in window) {
    const topMarker = document.getElementById('top');
    const topObserver = new IntersectionObserver(([entry]) => {
      backTop.classList.toggle('visible', !entry.isIntersecting);
    }, { rootMargin: '400px 0px 0px' });
    // Dock the control beside the mobile menu, clear of the demo and form controls.
    const compact = matchMedia('(min-width: 22rem) and (max-width: 58rem) and (min-height: 25rem)');
    const footer = backTop.parentElement;
    const placeTopLink = () => {
      if (compact.matches) navigation.before(backTop);
      else footer.append(backTop);
    };
    backTop.classList.add('floating');
    placeTopLink();
    compact.addEventListener('change', placeTopLink);
    topObserver.observe(topMarker);
  }

  // Local examples only. Keep the first receipt available without scripting.
  function cycleReceipts(printer) {
    // Fixed line breaks keep long names readable without measuring SVG text on each cycle.
    const examples = [
      ['Copper Kettle', 'Brews', 'coffee-mark', 'Cash', ['Cappuccino', 2, 120], ['Croissant', 1, 100]],
      ['Velvet Crumb', 'Roastery', 'crumb', 'UPI', ['Latte', 1, 140], ['Brownie', 1, 80]],
      ['Saffron & Slate', 'Kitchen', 'tiffin', 'Card', ['Veg biryani', 2, 180], ['Raita', 2, 30]],
      ['Noodle & Ember', 'Street Bowl', 'bowl-mark', 'Cash', ['Noodles', 1, 170], ['Iced tea', 1, 70]],
      ['Loom & Ledger', 'Goods', 'bag-mark', 'UPI', ['Tote bag', 1, 295], ['Notebook', 2, 100]],
      ['Mintleaf', 'Pantry & Mart', 'basket-mark', 'UPI', ['Rice 5 kg', 1, 460], ['Milk 1 L', 5, 60]],
    ];
    const paper = printer.querySelector('.paper-feed');
    const [title, subtitle] = paper.querySelectorAll('[data-shop-name] tspan');
    const items = paper.querySelectorAll('[data-item]');
    const amounts = paper.querySelectorAll('[data-amount]');
    let index = 0;

    // The existing feed cycle resets behind the cutter. No second clock or polling.
    paper.addEventListener('animationiteration', event => {
      if (event.animationName !== 'feed') return;
      index = (index + 1) % examples.length;
      const [first, second, mark, method, ...lines] = examples[index];
      paper.querySelector('[data-shop-mark]').setAttribute('href', '#' + mark);
      title.textContent = first;
      subtitle.textContent = second;
      let total = 0;
      lines.forEach(([name, quantity, unitRupees], row) => {
        const amount = quantity * unitRupees;
        items[row].textContent = quantity + ' ' + name;
        amounts[row].textContent = amount.toFixed(2);
        total += amount;
      });
      const formatted = '₹' + total.toFixed(2);
      paper.querySelector('[data-bill-number]').textContent = 'Bill No. N2627-' + String(42 + index).padStart(4, '0');
      paper.querySelector('[data-total]').textContent = formatted;
      paper.querySelector('[data-method]').textContent = 'PAID · ' + method.toUpperCase();
      printer.querySelector('.sale small').textContent = formatted + ' · ' + method;
      printer.querySelector('.printer-scene').setAttribute('aria-label',
        `Sample ${first} ${second} receipt. ${items[0].textContent}, ${items[1].textContent}. ${formatted} paid by ${method}.`);
    });
  }

  const motion = matchMedia('(prefers-reduced-motion: no-preference) and (min-width: 17.01rem)');
  const canObserve = 'IntersectionObserver' in window;
  const printer = document.querySelector('.printer-wrap');
  if (printer && canObserve) {
    cycleReceipts(printer);
    const control = printer.querySelector('.motion');
    const syncMotion = () => {
      control.hidden = !motion.matches;
      printer.classList.toggle('animate', motion.matches);
    };
    syncMotion();
    motion.addEventListener('change', syncMotion);
    control.addEventListener('click', () => {
      const paused = printer.classList.toggle('paused');
      control.setAttribute('aria-label', paused ? 'Resume printer animation' : 'Pause printer animation');
    });
  }

  // Keep the reset boundary beyond the entrance transform so slow scrolling
  // cannot repeatedly cancel and restart a reveal at the viewport edge.
  if (canObserve) {
    const reveals = new IntersectionObserver(entries => {
      for (const { target, isIntersecting } of entries) {
        if (target === printer) printer.classList.toggle('offscreen', !isIntersecting);
        else if (isIntersecting) target.classList.add('running');
      }
    });
    const reset = new IntersectionObserver(entries => {
      for (const { target, isIntersecting } of entries) {
        if (!isIntersecting) target.classList.remove('running');
      }
    }, { rootMargin: '64px 0px' });
    if (printer) reveals.observe(printer);
    const targets = document.querySelectorAll(
      '.cards .panel, .queue, .plans .panel, .shift, .closing, .trial-list li, ' +
      '.contact-tip, .branch-note, [data-reveal], .footer-grid, .dashboard'
    );
    const watch = () => targets.forEach(target => {
      if (motion.matches) {
        reveals.observe(target);
        reset.observe(target);
      } else {
        reset.unobserve(target);
        reveals.unobserve(target);
        target.classList.remove('running');
      }
    });
    watch();
    motion.addEventListener('change', watch);
  }

  // Keep both sample tickets on screen so the visitor can follow the handoff.
  const shift = document.querySelector('.shift');
  if (shift) {
    const next = shift.querySelector('button');
    const scenes = [...shift.querySelectorAll('[data-scene]')];
    const states = shift.querySelectorAll('.ticket-state');
    let current = 0;
    next.hidden = false;
    next.addEventListener('click', () => {
      scenes[current].hidden = true;
      current = (current + 1) % scenes.length;
      const scene = scenes[current];
      shift.dataset.phase = String(current);
      states[0].textContent = scene.dataset.first;
      states[1].textContent = scene.dataset.second;
      scene.hidden = false;
      next.querySelector('span').textContent = scene.dataset.scene;
    });
  }

  // Each progress segment doubles as a clock. Pausing CSS also stops advancement.
  function playback(root, viewport, label, render) {
    const tools = root.querySelector('.playback');
    const button = tools.querySelector('button');
    const track = tools.querySelector('.play-track');
    const segments = [...track.children];
    const count = tools.querySelector('.step-count');
    let index = 0;
    let manual = false;
    let frozen = false;
    let started = false;
    let onScreen = false;

    function sync() {
      const enabled = motion.matches && canObserve;
      tools.hidden = !enabled;
      root.classList.toggle('playing', enabled && !manual);
      root.classList.toggle('sequenced', enabled && started && (!manual || frozen));
      root.classList.toggle('frozen', frozen);
      root.classList.toggle('sleeping', !onScreen || document.hidden);
      button.setAttribute('aria-label', (manual ? 'Play ' : 'Pause ') + label);
    }

    function show(position) {
      index = position;
      segments.forEach((segment, i) => {
        segment.classList.toggle('complete', i < index);
        segment.classList.toggle('current', i === index);
      });
      count.textContent = (index + 1) + ' / ' + segments.length;
      render(index);
    }

    button.addEventListener('click', () => {
      manual = !manual;
      frozen = manual;
      sync();
    });
    track.addEventListener('animationend', event => {
      if (event.animationName === 'advance' && event.target === segments[index] && !manual) {
        show((index + 1) % segments.length);
      }
    });
    if (canObserve) {
      // A short landscape viewport may never contain half the entire panel.
      const observer = new IntersectionObserver(entries => {
        const entry = entries[entries.length - 1];
        const available = entry.rootBounds?.height || window.innerHeight;
        onScreen = entry.isIntersecting &&
          entry.intersectionRect.height >= Math.min(entry.boundingClientRect.height, available) * .5;
        if (entry.isIntersecting) started = true;
        sync();
      }, { rootMargin: '-48px 0px 0px', threshold: [0, .1, .2, .3, .4, .5, .6] });
      observer.observe(viewport);
    }
    motion.addEventListener('change', sync);
    document.addEventListener('visibilitychange', sync);
    show(0);
    sync();
    return position => {
      manual = true;
      frozen = false;
      sync();
      if (position !== undefined && position !== index) show(position);
    };
  }

  const day = document.querySelector('.day-story');
  if (day) {
    const notes = day.querySelectorAll('article');
    const controls = [...notes].map(note => {
      const time = note.querySelector('time');
      const button = document.createElement('button');
      button.type = 'button';
      button.setAttribute('aria-label', 'Show ' + time.textContent + ' · ' + note.querySelector('h3').textContent);
      time.replaceWith(button);
      button.append(time);
      return button;
    });
    const choose = playback(day, day.querySelector('.day-art'), 'café story', index => {
      day.dataset.period = String(index);
      notes.forEach((note, i) => {
        note.classList.toggle('current', i === index);
        controls[i].setAttribute('aria-pressed', String(i === index));
      });
    });
    controls.forEach((button, i) => button.addEventListener('click', () => choose(i)));
  }

  // No focus or scroll changes on autoplay. A visitor can take over at any step.
  const tour = document.querySelector('#product-tour');
  if (tour) {
    const demo = tour.querySelector('.demo-window');
    const steps = [...tour.querySelectorAll('.steps a')];
    const screens = [...demo.querySelectorAll('.screen')];
    const pause = playback(demo, demo, 'billing demo', index => {
      steps.forEach((step, i) => {
        if (i === index) step.setAttribute('aria-current', 'step');
        else step.removeAttribute('aria-current');
        screens[i].hidden = i !== index;
      });
    });
    demo.classList.add('ready');
    const select = (hash, focus) => {
      const index = screens.findIndex(screen => '#' + screen.id === hash);
      if (index < 0) return false;
      pause(index);
      if (focus) {
        const heading = screens[index].querySelector('h3');
        heading.tabIndex = -1;
        heading.focus({ preventScroll: true });
        demo.scrollIntoView({ block: 'nearest' });
      }
      return true;
    };
    if (select(location.hash, false)) demo.scrollIntoView({ block: 'nearest', behavior: 'instant' });
    tour.addEventListener('focusin', event => {
      if (event.target.closest('.screen, .steps')) pause();
    });
    document.querySelector('main').addEventListener('click', event => {
      const link = event.target.closest('a[href^="#"]');
      if (!link || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      if (select(link.hash, true)) event.preventDefault();
    });
    window.addEventListener('hashchange', () => select(location.hash, true));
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

})();
