/* Minty POS — catalogue, cart, order mode and atomic counter checkout. */
(() => {
  'use strict';
  const root = document.querySelector('.pos-page');
  if (!root || root.dataset.initialized) return;
  root.dataset.initialized = 'true';

  const $ = (selector, scope = document) => scope.querySelector(selector);
  const $$ = (selector, scope = document) => [...scope.querySelectorAll(selector)];
  const currencyFormatter = new Intl.NumberFormat('en-IN', { style: 'currency', currency: root.dataset.currency || 'INR' });
  const money = value => currencyFormatter.format(value);
  const escapeHtml = value => String(value).replace(/[&<>"']/g, char => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[char]));
  const cart = new Map();
  const state = { mode: 'Walk-in', customer: null, draftId: null, draftVersion: "", orderNote: '', couponCode: '', quote: null, tableId: '' };
  let offersAvailable = root.dataset.hasOffers === 'true';
  const QUOTE_DELAY = 90;
  const AUTOSAVE_DELAY = 650;
  let quoteVersion = 0;
  let quotePending = false;
  let preserveRecoveredBill = false;
  let quoteTimer, quoteController, autoTimer, lastSaved='', autoBlocked=false, paymentOpen=false;
  const quoteStatus = $('#quoteStatus');
  const retryQuote = $('#retryQuote');
  const draftStatus = $('#draftStatus');
  const draftIndicator = $('#draftIndicator');
  const draftIndicatorIcon = draftIndicator.querySelector('i');
  const draftIndicatorText = $('#draftIndicatorText');
  const billOptions = $('#billOptions');
  const billOptionsButton = $('#openBillOptions');
  const holdButton = $('[data-pos-hold]');
  const kitchenButton = $('#sendKitchen');
  let sendingKitchen = false;
  let hasSentItems = false;
  const couponForm = $('#billCouponForm');
  const billOffer = $('#billOffer');
  const billOfferDetail = $('#billOfferDetail');
  let billOptionsTrigger;
  const couponHint = $('#couponHint');
  const removeCoupon = $('#removeCoupon');
  const motion = window.matchMedia('(prefers-reduced-motion: reduce)');
  const mobileCounter = window.matchMedia('(max-width: 900px)');
  const setText = (node, text) => { if (node.textContent !== text) node.textContent = text; };
  const modeButtons = $$('[data-order-mode]', root);
  const requiresDiningTable = () => root.dataset.usesTables === 'true' && state.mode === 'Dine in';
  const orderModeAvailable = () => modeButtons.some(button => button.dataset.orderMode === state.mode);

  const nodes = {
    cart: $('#cartList'), subtotal: $('#cartSubtotal'), tax: $('#cartTax'), discount: $('#cartDiscount'),
    total: $('#cartTotal'), totalAnnouncement: $('#cartTotalAnnouncement'), checkout: $('#checkoutButton'),
    mobileCount: $('#mobileCartCount'),
    mobileTotal: $('#mobileCartTotal'), checkoutAmount: $('#checkoutAmount'), received: $('#amountReceived'),
    checkoutModal: $('#checkoutModal'), orderPanel: $('#posOrderPanel'), customer: $('#posCustomer'), deliveryWrap: $('#deliveryAddressWrap'), deliveryAddress: $('#deliveryAddress'), orderNote: $('#posOrderNote'), coupon: $('#posCoupon'), transactions: $('#posTransactions tbody'), cashChange: $('#cashChange'), cashChangeValue: $('#cashChangeValue'), table: $('#posTable')
  };

  function refreshQuote() {
    const version = ++quoteVersion;
    clearTimeout(quoteTimer);
    quoteController?.abort();
    state.quote = null;
    clearTimeout(autoTimer);
    const modeAvailable = orderModeAvailable();
    quotePending = modeAvailable && cart.size > 0;
    if (cart.size && !autoBlocked) setDraftIndicator('pending');
    setText(quoteStatus, modeAvailable ? '' : 'The saved order type is disabled. Choose an available order type to continue.');
    render();
    if (!modeAvailable) return;
    const started = performance.now();
    if (cart.size) quoteTimer = setTimeout(() => fetchQuote(version, started), QUOTE_DELAY);
  }
  function measureBilling(name, start) {
    performance.clearMeasures(name);
    performance.measure(name, { start, end: performance.now() });
  }
  async function fetchQuote(version, started) {
    const controller = new AbortController();
    quoteController = controller;
    const timeout = setTimeout(() => controller.abort(), 10000);
    try {
      const response = await fetch(root.dataset.quoteUrl, {
        method: 'POST', signal: controller.signal, headers: { 'Content-Type': 'application/json', 'X-CSRFToken': $('[name=csrfmiddlewaretoken]').value },
        body: JSON.stringify({ items: [...cart.entries()].map(([id, item]) => ({ id, quantity: item.qty })), code: state.couponCode, customer: state.customer?.phone || "", outlet_id: root.dataset.outletId, mode: state.mode, id: state.draftId, compact: true })
      });
      const result = await response.json();
      if (version !== quoteVersion) return;
      if (result.plan_lock) document.dispatchEvent(new CustomEvent('minty:plan-lock', {detail:result}));
      if (!response.ok || !result.ok) throw new Error(result.error || 'Unable to calculate the bill.');
      quotePending = false;
      offersAvailable = result.offers !== false;
      state.quote = result;
      for (const line of result.lines || []) {
        const item = cart.get(String(line.item_id));
        if (item) item.price = Number(line.unit_price);
      }
      setText(quoteStatus, result.stock_error || result.invoice_error || '');
      scheduleAutoSave();
      setText(couponHint, state.couponCode ? 'Coupon applied.' : '');
      render();
      measureBilling('versabill.cart_quote', started);
    } catch (error) {
      if (version !== quoteVersion) return;
      quotePending = false;
      const message = error.name === 'AbortError'
        ? 'Total unavailable. Retry to continue.'
        : error.message || 'Unable to calculate the bill.';
      setText(quoteStatus, message);
      if (state.couponCode && billOptions.open) setText(couponHint, message);
      render();
    } finally {
      clearTimeout(timeout);
    }
  }

  const confirmDialog = $('#posConfirmDialog');
  function ask(title, message, acceptLabel) {
    if (confirmDialog.open) return Promise.resolve(false);
    $('#posConfirmTitle').textContent = title;
    $('#posConfirmMessage').textContent = message;
    $('#posConfirmAccept').textContent = acceptLabel;
    confirmDialog.returnValue = '';
    confirmDialog.showModal();
    return new Promise(resolve => confirmDialog.addEventListener('close',
      () => resolve(confirmDialog.returnValue === 'confirm'), {once:true}));
  }

  const emptyCart = nodes.cart.querySelector('.empty-cart');
  const cartRows = new Map();
  let lastTotal = null;

  function renderCart() {
    for (const [id, view] of cartRows) {
      if (!cart.has(id)) {
        view.row.remove();
        cartRows.delete(id);
        const card = productCards.get(id);
        if (card) updateProductQuantity(card);
      }
    }
    emptyCart.hidden = cart.size > 0;
    let previous = emptyCart;
    let hasUnsent = false;
    for (const [id, item] of cart) {
      if (item.qty > (item.sent || 0)) hasUnsent = true;
      let view = cartRows.get(id);
      if (!view) {
        const row = document.createElement('article');
        row.className = 'cart-item';
        row.dataset.cartId = id;
        const whole = ['unit', 'piece'].includes(item.unit);
        row.innerHTML = `
          ${item.image && /^https?:\/\//i.test(item.image) ? `<img src="${escapeHtml(item.image)}" alt="" loading="lazy">` : '<span class="pos-cart-placeholder"><i class="bi bi-box-seam"></i></span>'}
          <div class="cart-item-copy"><div class="cart-item-details"><b>${escapeHtml(item.name)}</b><small></small></div>
            <div class="qty-control"><button type="button" data-qty-change="-1" aria-label="Decrease quantity">−</button><input class="pos-qty-input" aria-label="Quantity for ${escapeHtml(item.name)}" type="number" min="${whole ? 1 : 0.001}" max="10000" step="${whole ? 1 : 0.001}"><button type="button" data-qty-change="1" aria-label="Increase quantity">+</button></div>
          </div>
          <div class="cart-item-price"><b></b><button type="button" data-cart-remove aria-label="Remove item"><i class="bi bi-trash3"></i></button></div>`;
        view = { row, unitPrice: $('.cart-item-copy small', row), amount: $('.cart-item-price b', row),
          input: $('.pos-qty-input', row), quantity: null, price: null };
        if (item.sent) {
          view.input.min = String(item.sent);
          view.decrease = $('[data-qty-change="-1"]', row);
          $('[data-cart-remove]', row).disabled = true;
        }
        cartRows.set(id, view);
      }
      if (previous.nextElementSibling !== view.row) previous.after(view.row);
      previous = view.row;
      const quantityChanged = view.quantity !== item.qty;
      if (quantityChanged) {
        view.input.value = item.qty;
        if (view.decrease) view.decrease.disabled = item.qty <= item.sent;
        const card = productCards.get(id);
        if (card) updateProductQuantity(card);
      }
      if (view.price !== item.price) {
        const sent = item.sent ? ` · ${item.sent} sent to kitchen` : '';
        setText(view.unitPrice, `${money(item.price)} each${sent}`);
      }
      if (quantityChanged || view.price !== item.price) {
        setText(view.amount, money(item.price * item.qty));
        view.price = item.price;
        view.quantity = item.qty;
      }
    }
    return hasUnsent;
  }

  function rollAmount(node, amount, previous, distance) {
    const previousDigits = (previous.match(/[0-9]/g) || []).reverse();
    let place = 0;
    const changedDigits = [];
    const fragment = document.createDocumentFragment();
    for (const character of [...amount].reverse()) {
      if (/[0-9]/.test(character)) {
        const digit = document.createElement('bdi');
        digit.className = 'pos-total-digit';
        digit.textContent = character;
        if (character !== (previousDigits[place] ?? '0')) changedDigits.push(digit);
        place++;
        fragment.prepend(digit);
      } else {
        fragment.prepend(character);
      }
    }
    node.replaceChildren(fragment);
    changedDigits.forEach((digit, index) => digit.animate([
      { transform: `translateY(${distance}em)`, opacity: .35 },
      { transform: 'translateY(0)', opacity: 1 }
    ], { duration: 180, delay: Math.min(index, 7) * 30, easing: 'cubic-bezier(.2,.75,.3,1)', fill: 'backwards' }));
  }

  function renderTotal(value) {
    if (!Number.isFinite(value) || value === lastTotal) return;
    const amount = money(value);
    const previous = nodes.total.textContent;
    const animate = lastTotal !== null && amount !== previous && !motion.matches && nodes.total.animate;
    const showMobileTotal = mobileCounter.matches && !nodes.orderPanel.classList.contains('mobile-open');
    for (const target of [nodes.total, nodes.mobileTotal]) {
      if (animate && (target === nodes.mobileTotal) === showMobileTotal) {
        rollAmount(target, amount, previous, value > lastTotal ? .46 : -.46);
      } else {
        setText(target, amount);
      }
    }
    setText(nodes.totalAnnouncement, amount);
    lastTotal = value;
  }

  function renderBillOffer(totals) {
    // Offers only exist while a coupon can be redeemed; an already applied
    // code stays visible so the cashier can remove it.
    const hideOffers = !offersAvailable && !state.couponCode;
    if (billOffer.hidden !== hideOffers) billOffer.hidden = hideOffers;
    if (couponForm.hidden !== hideOffers) couponForm.hidden = hideOffers;
    // Keep the current offer in place during a reprice, but wait for a fresh
    // quote before allowing its action again.
    if (quotePending) {
      if (billOffer.dataset.action !== 'code') billOffer.setAttribute('aria-disabled', 'true');
      return;
    }
    const recommendation = totals?.recommendation;
    const discount = Number(totals?.discount || 0);
    const applied = state.couponCode && discount > 0;
    const action = applied ? 'remove' : recommendation ? 'apply' : 'code';
    const savings = money(applied ? discount : Number(recommendation?.discount || 0));
    const detail = applied ? `Remove · ${savings} off` : recommendation ? `Apply · ${savings} off` : 'Promo code';
    const label = applied ? `Remove coupon ${state.couponCode}, discount ${savings}`
      : recommendation ? `Apply best available offer ${recommendation.name}, discount ${savings}` : 'Enter a promo code';
    if (billOffer.dataset.action !== action) {
      billOffer.dataset.action = action;
      if (action === 'code') billOffer.setAttribute('aria-haspopup', 'dialog');
      else billOffer.removeAttribute('aria-haspopup');
    }
    if (billOffer.title !== label) {
      billOffer.title = label;
      billOffer.setAttribute('aria-label', label);
    }
    billOffer.removeAttribute('aria-disabled');
    setText(billOfferDetail, detail);
  }

  function renderBreakdown(breakdown) {
    $('#billTaxRow').hidden = !breakdown || (Number(breakdown.tax) === 0 && breakdown.billing_mode !== 'gst');
    $('#billDiscountRow').hidden = !breakdown || Number(breakdown.discount) === 0;
    $('#billPackagingRow').hidden = !breakdown || Number(breakdown.packaging || 0) === 0;
    setText(nodes.subtotal, breakdown ? money(breakdown.subtotal) : cart.size ? '—' : money(0));
    if (breakdown) {
      const discounted = Number(breakdown.discount) > 0 && breakdown.billing_mode === 'gst';
      const basis = discounted && breakdown.taxable_value != null ? 'on ' + money(breakdown.taxable_value) : '';
      setText($('#taxMode'), [breakdown.inclusive ? '(included)' : '', basis].filter(Boolean).join(' '));
      setText(nodes.tax, money(breakdown.tax));
      setText($('#cartPackaging'), money(breakdown.packaging || 0));
      setText(nodes.discount, `−${money(breakdown.discount)}`);
    }
  }

  function setDisabled(button, disabled) {
    if (button.disabled !== disabled) button.disabled = disabled;
  }

  function render() {
    const hasUnsent = renderCart();
    const totals = state.quote;
    renderBillOffer(totals);
    // Preserve the row positions during a reprice, never a previous tax amount.
    if (quotePending) {
      for (const field of [nodes.subtotal, nodes.tax, nodes.discount, $('#cartPackaging')]) setText(field, '—');
      setText($('#taxMode'), '');
    } else {
      renderBreakdown(totals);
    }

    renderTotal(pendingPayment ? due / 100 : totals ? Number(totals.total) : (cart.size ? null : 0));
    const count = `${cart.size} ${cart.size === 1 ? 'item' : 'items'}`;
    setText(nodes.mobileCount, count);
    setText($('#billItemCount'), count);
    const billLocked = saving || Boolean(pendingPayment);
    $('#applyCoupon').disabled = !cart.size || quotePending || Boolean(pendingPayment);
    removeCoupon.hidden = !state.couponCode;
    removeCoupon.disabled = Boolean(pendingPayment);
    nodes.coupon.disabled = Boolean(pendingPayment);
    nodes.orderNote.readOnly = Boolean(pendingPayment);
    setDisabled(holdButton, !cart.size || !totals || billLocked || autoBlocked);
    if (kitchenButton) {
      const missingTable = requiresDiningTable() && (nodes.table.disabled || !state.tableId);
      const blocked = !hasUnsent || !totals || !!totals.stock_error || missingTable ||
        autoBlocked || !!pendingPayment || sendingKitchen || (saving && !automaticSaveInFlight);
      setDisabled(kitchenButton, blocked);
      // Keep the last settled appearance while the server reprices the cart.
      if (!quotePending) kitchenButton.classList.toggle('is-ready', !blocked);
      setText(kitchenButton, sendingKitchen ? 'Sending…' : !hasSentItems ? 'Send to kitchen' :
        hasUnsent ? 'Send additions' : 'Sent to kitchen');
    }
    $('[data-demo-action="clear-cart"]').disabled = !cart.size || billLocked;

    const canRetryQuote = cart.size > 0 && !totals && !quotePending && orderModeAvailable() && !autoBlocked && !saving && !pendingPayment;
    const issue = !pendingPayment && totals ? checkoutIssue() : '';
    const canOpenPayment = Boolean(totals && cart.size && (!saving || automaticSaveInFlight) && !issue && !pendingPayment);
    setDisabled(nodes.checkout, !(pendingPayment || canOpenPayment));
    retryQuote.hidden = !canRetryQuote;
    if (!quotePending) setText($('#billActionStatus'), !pendingPayment && totals && issue && !quoteStatus.textContent ? issue : '');
  }

  const addItem = card => {
    const id = card.dataset.id;
    if (!cart.has(id) && cart.size >= 200) return window.VersaBill?.toast('Maximum 200 cart lines.', 'warning');
    const existing = cart.get(id);
    const available=card.dataset.tracked==='true'?Number(card.dataset.stock||0):Infinity;
    const step= ['unit','piece'].includes(card.dataset.unit)?1:Math.min(1,available);
    if(available<=0 || (existing?.qty||0)+step>available)return notify('Not enough stock available.');
    if (existing) { if (existing.qty >= 10000) return; existing.qty = Math.min(10000, Math.round((existing.qty + step)*1000)/1000); }
    else cart.set(id, {
      name: card.dataset.name,
      category: card.dataset.category || '',
      price: Number(card.dataset.price || 0),
      image: card.dataset.image || '',
      unit: card.dataset.unit || 'unit', qty: step, tracked:card.dataset.tracked==='true', stock:available===Infinity?null:available
    });
    refreshQuote();
    card.classList.add('just-added');
    window.setTimeout(() => card.classList.remove('just-added'), 450);

  };

  // Server-side catalogue, 48 products per page; search requests are cancellable.
  const grid = $('#productGrid'), search = $('#productSearch'), more = $('#loadMoreProducts');
  const productStatus = $('#productStatus'), productCount = $('#productCount'), retryProducts = $('#retryProducts');
  const productMap = new Map();
  const productCards = new Map();
  let category = 'all', page = 1, layout = root.dataset.defaultLayout || 'grid';
  let searchVersion = 0, searchTimer, searchController, scanBusy = false, identifierMode = false, editId = null;
  let productSearchKey = null, catalogueLoadedAt = 0;
  let initialProducts = JSON.parse($('#posInitialProducts')?.textContent || 'null');
  const currentProductSearchKey = () => JSON.stringify([category, search.value.trim()]);
  const identifierForm = $('#identifierForm');
  const notify = (message, tone='warning') => window.VersaBill?.toast(message, tone);
  function setLayout(value) {
    layout = value === 'list' ? 'list' : 'grid';
    grid.classList.toggle('pos-list-view', layout === 'list');
    $('#layoutToggle').setAttribute('aria-pressed', String(layout === 'list'));
    $('#layoutToggle').innerHTML = layout === 'list' ? '<i class="bi bi-grid" aria-hidden="true"></i><span class="pos-view-label">Grid</span>' :
      '<i class="bi bi-list-ul" aria-hidden="true"></i><span class="pos-view-label">List</span>';
    $('#layoutToggle').title = layout === 'list' ? 'Switch to grid view' : 'Switch to list view';
    $('#layoutToggle').setAttribute('aria-label', layout === 'list' ? 'Switch to grid view' : 'Switch to list view');
  }
  function updateProductQuantity(card) {
    const quantity = cart.get(card.dataset.id)?.qty || 0;
    const badge = $('.pos-product-quantity', card);
    if (badge.hidden === !quantity && badge.textContent === (quantity ? `${quantity} in bill` : '')) return;
    badge.hidden = !quantity;
    setText(badge, quantity ? `${quantity} in bill` : '');
    card.classList.toggle('in-bill', Boolean(quantity));
  }
  function productCard(product, priority = false) {
    const card = document.createElement('button');
    card.type = 'button'; card.className = 'product-card';
    card.dataset.posAdd = ''; card.dataset.id = product.id;
    Object.assign(card.dataset, {name:product.name, category:product.category, categoryName:product.category_name, price:product.price, image:product.image, unit:product.unit,tracked:String(product.tracked),stock:product.stock??''});
    const imgWrap = document.createElement('span'); imgWrap.className = 'product-image';
    const fallback = document.createElement('i'); fallback.className = 'bi bi-box-seam pos-image-fallback';
    imgWrap.append(fallback);
    if (product.image) {
      try {
        const url = new URL(product.image);
        if (url.protocol === 'https:' || url.protocol === 'http:') {
          const img = document.createElement('img');
          img.alt = '';
          img.decoding = 'async';
          img.loading = priority ? 'eager' : 'lazy';
          img.fetchPriority = priority ? 'auto' : 'low';
          img.addEventListener('load', () => img.classList.add('is-loaded'), {once:true});
          img.addEventListener('error', () => img.remove(), {once:true});
          img.src = url.href;
          imgWrap.append(img);
        }
      } catch { /* Keep the placeholder for an invalid image URL. */ }
    }
    const badge = document.createElement('span');
    badge.className = 'pos-product-quantity';
    imgWrap.append(badge);
    const add = document.createElement('span'); add.className = 'product-add'; add.textContent = '+'; add.setAttribute('aria-hidden', 'true');
    const info = document.createElement('span'); info.className = 'product-info';
    for (const [tag, value] of [['b',product.name],['small', product.tracked?(product.stock===null?'Stock not configured':Number(product.stock)<=0?'Out of stock':`${Number(product.stock)} ${product.unit} ${product.low_stock?'left · Low stock':'available'}`):product.category_name],['strong',money(product.price)+' / '+product.unit]]) {
      const el=document.createElement(tag); el.textContent=value; info.append(el);
    }
    if(product.tracked){card.classList.add(Number(product.stock||0)<=0?'stock-out':product.low_stock?'stock-low':'stock-ok');card.disabled=Number(product.stock||0)<=0;}
    card.append(imgWrap, info, add); updateProductQuantity(card); return card;
  }
  async function loadProducts(append=false, version=++searchVersion) {
    if (version !== searchVersion) return;
    clearTimeout(searchTimer);
    productSearchKey = currentProductSearchKey();
    searchController?.abort();
    const controller = new AbortController();
    searchController = controller;
    const timeout = setTimeout(() => controller.abort(), 10000);
    more.hidden = !append;
    more.disabled = append;
    if (append) setText(more, 'Loading…');
    retryProducts.hidden = true;
    grid.setAttribute('aria-busy', 'true');
    if (!append) grid.inert = true;
    setText(productCount, append ? 'Loading more…' : 'Loading items…');
    setText(productStatus, '');
    const nextPage = append ? page + 1 : 1;
    try {
      let data = initialProducts;
      initialProducts = null;
      const embedded = Boolean(data);
      if (!embedded) {
        const url = new URL(root.dataset.productsUrl, location.href);
        url.search = new URLSearchParams({outlet_id:root.dataset.outletId,q:search.value.trim(),category,page:String(nextPage)});
        const response=await fetch(url,{signal:controller.signal,headers:{Accept:'application/json'}});
        data=await response.json(); if(version!==searchVersion)return;
        if(!response.ok||!data.ok)throw new Error(data.error||'Unable to load products.');
      }
      const cards = document.createDocumentFragment();
      if (!append) { productMap.clear(); productCards.clear(); }
      for (const product of data.items) {
        if (productMap.has(product.id)) continue;
        productMap.set(product.id, product);
        const item = cart.get(product.id);
        if (item) {
          item.tracked = product.tracked;
          item.stock = product.stock === null ? 0 : Number(product.stock);
        }
        const card = productCard(product, !append && productCards.size < 4);
        productCards.set(product.id, card);
        cards.append(card);
      }
      if (append) grid.append(cards);
      else {
        grid.replaceChildren(cards);
        if (!embedded && !motion.matches && grid.childElementCount) {
          grid.animate?.([{opacity: .83}, {opacity: 1}], {duration: 150, easing: 'ease-out'});
        }
      }
      catalogueLoadedAt = Date.now();
      page=data.page; more.hidden=!data.has_next;
      setText(more, 'Load more items');
      productStatus.textContent = data.count ? '' : 'No items found. Try another search or category.';
      productCount.textContent=`${data.count} ${data.count === 1 ? 'item' : 'items'}`;
    } catch (error) {
      if (version !== searchVersion) return;
      productSearchKey = null;
      if (!append) { grid.replaceChildren(); productMap.clear(); productCards.clear(); }
      retryProducts.hidden = append;
      if (append) {
        more.hidden = false;
        setText(more, 'Retry loading more');
      }
      setText(productCount, append ? '' : 'Items unavailable');
      setText(productStatus, error.name === 'AbortError' ? 'The item list took too long to load.' : 'Could not load items. Try again.');
    } finally {
      clearTimeout(timeout);
      if (version === searchVersion) {
        more.disabled = false;
        grid.inert = false;
        grid.setAttribute('aria-busy', 'false');
      }
    }
  }
  function scheduleSearch(force=true){
    const key = currentProductSearchKey();
    if (!force && key === productSearchKey) return;
    productSearchKey = key;
    const version=++searchVersion; clearTimeout(searchTimer); searchController?.abort();
    grid.inert = true;
    grid.setAttribute('aria-busy', 'true');
    more.hidden = true;
    retryProducts.hidden = true;
    setText(productCount, 'Searching…');
    setText(productStatus, '');
    searchTimer = setTimeout(() => loadProducts(false, version), 250);
  }
  search.addEventListener('input',()=>scheduleSearch(false));
  more.addEventListener('click',()=>loadProducts(true));
  retryProducts.addEventListener('click', () => loadProducts());
  $('#layoutToggle').addEventListener('click',()=>setLayout(layout==='grid'?'list':'grid'));
  $$('[data-product-filter]').forEach(chip=>chip.addEventListener('click',()=>{
    category = chip.dataset.productFilter;
    $('#posItemsTitle').textContent = chip.textContent.trim();
    $$('[data-product-filter]').forEach(c=>{c.classList.toggle('active',c===chip);c.setAttribute('aria-pressed',String(c===chip));}); scheduleSearch();
  }));
  // Keyboard-wedge scanners can send another code while a lookup is running.
  const scanQueue=[]; let ticketEpoch=0;
  function scanCode(){
    const code=search.value.trim(); if(!code)return;
    if(scanQueue.length>=50){notify('Scan queue full. Wait for pending scans.');return;}
    scanQueue.push({code, editing:identifierMode, epoch:ticketEpoch}); search.value=''; scheduleSearch();search.focus(); drainScans();
  }
  async function drainScans(){
    if(scanBusy)return;scanBusy=true;render();
    try{while(scanQueue.length){
      const {code,editing,epoch}=scanQueue.shift();
      try{
        const url=new URL(root.dataset.productsUrl,location.href);url.search=new URLSearchParams({outlet_id:root.dataset.outletId,q:code,scan:'1'});
        const response=await fetch(url,{headers:{Accept:'application/json'}});const data=await response.json();
        if(!response.ok||!data.ok)throw new Error(data.error||'Code not found.');
        if(epoch!==ticketEpoch || (saving && !automaticSaveInFlight))continue;
        if(editing!==identifierMode){notify('Editing mode changed; scan again.');continue;}
        if(editing)openIdentifiers(data.items[0]);else addItem(productCard(data.items[0]));
      }catch(error){notify(`${code}: ${error.message}`);}
    }}finally{scanBusy=false; render();}
  }
  search.addEventListener('keydown',event=>{if(event.key==='Enter'){event.preventDefault();scanCode();}});
  $('#scanProduct').addEventListener('click',()=>{if(search.value.trim())scanCode();else{search.focus();notify('Scan a barcode into the search field, or type it and press Enter.');}});
  function openIdentifiers(product){
    if(!identifierForm)return; editId=product.id; $('#identifierName').textContent=product.name;
    identifierForm.elements.sku.value=product.sku; identifierForm.elements.barcode.value=product.barcode;
    $('#identifierStatus').textContent=''; identifierForm.hidden=false; identifierForm.elements.sku.focus();
  }
  grid.addEventListener('click',event=>{const card=event.target.closest('[data-pos-add]');if(!card)return;
    if(identifierMode)openIdentifiers(productMap.get(card.dataset.id));else addItem(card);
  });
  $('#identifierToggle')?.addEventListener('click',()=>{identifierMode=!identifierMode;$('#identifierToggle').setAttribute('aria-pressed',String(identifierMode));$('#identifierToggle').textContent=identifierMode?'Exit identifier editing':'Manage SKU / barcode';if(!identifierMode)identifierForm.hidden=true;else notify('Select an item to edit its identifiers.');});
  $('#identifierCancel')?.addEventListener('click',()=>{identifierForm.hidden=true;editId=null;});
  identifierForm?.addEventListener('submit',async event=>{
    event.preventDefault(); if(!editId)return;
    const submit=identifierForm.querySelector('[type=submit]');submit.disabled=true;
    try{const response=await fetch(root.dataset.identifiersUrl,{method:'POST',headers:{'Content-Type':'application/json','X-CSRFToken':$('[name=csrfmiddlewaretoken]').value,Accept:'application/json'},body:JSON.stringify({id:editId,outlet_id:root.dataset.outletId,sku:identifierForm.elements.sku.value,barcode:identifierForm.elements.barcode.value})});const data=await response.json();if(!response.ok||!data.ok)throw new Error(data.error||'Unable to save identifiers.');identifierForm.hidden=true;editId=null;notify('Identifiers saved.','success');scheduleSearch();}catch(error){$('#identifierStatus').textContent=error.message;}finally{submit.disabled=false;}
  });
  setLayout(layout);loadProducts();

  // Quantity and remove actions are delegated because the cart is redrawn each time.
  nodes.cart?.addEventListener('click', event => {
    const row = event.target.closest('[data-cart-id]');
    if (!row) return;
    const item = cart.get(row.dataset.cartId);
    if (!item) return;
    const qtyButton = event.target.closest('[data-qty-change]');
    if (qtyButton) {
      const next=Math.min(10000, Math.round((item.qty + Number(qtyButton.dataset.qtyChange))*1000)/1000);
      if(item.tracked && next>Number(item.stock) && next>item.qty)return notify('Not enough stock available.');
      if (item.sent && next < item.sent) return notify('Items already sent must stay on this bill.');
      item.qty=next;
      if (item.qty <= 0) removeCartItem(row.dataset.cartId);
      else refreshQuote();
      return;
    }
    if (event.target.closest('[data-cart-remove]')) {
      removeCartItem(row.dataset.cartId);
    }
  });

  nodes.cart?.addEventListener('change',event=>{
    if(!event.target.matches('.pos-qty-input'))return;
    const id=event.target.closest('[data-cart-id]').dataset.cartId,item=cart.get(id), value=Number(event.target.value);
    if(!item)return;
    if (item.sent && value < item.sent) {
      event.target.value = item.qty;
      return notify(`${item.sent} already sent to the kitchen.`);
    }
    if(!Number.isFinite(value)||value<=0||value>10000||Math.abs(value*1000-Math.round(value*1000))>1e-7||(['unit','piece'].includes(item.unit)&&!Number.isInteger(value))){notify('Enter a valid quantity for this item.');event.target.value=item.qty;return;}
    if(item.tracked&&value>Number(item.stock)&&value>item.qty){notify('Not enough stock available.');event.target.value=item.qty;return;}
    item.qty=value;refreshQuote();
  });
  // Dine-in, takeaway and delivery context.
  const tableRow = $('#posTableRow');
  const tableStatus = $('#posTableStatus');
  const tableSelection = $('#posTableSelection');
  const tableDialog = $('#posTableDialog');
  const tableChoices = $('#posTableChoices');
  const refreshTables = $('#posRefreshTables');
  let diningTables = [];
  let tableRequest = 0;
  const canChooseTable = table => table.status !== 'occupied' || table.order_id === state.draftId;

  function displayTableSelection() {
    const selected = diningTables.find(table => String(table.id) === state.tableId);
    setText(tableSelection, selected ? `${selected.name} · ${selected.floor}` : 'Choose a table');
  }

  nodes.table.addEventListener('click', () => {
    if (hasSentItems) return notify('The kitchen already has this table number.');
    const choices = document.createDocumentFragment();
    let firstAvailable;
    let selectedChoice;
    for (const table of diningTables) {
      const available = canChooseTable(table);
      const selected = available && String(table.id) === state.tableId;
      const choice = document.createElement('button');
      choice.type = 'button';
      choice.className = 'btn btn-light-soft pos-table-choice';
      choice.disabled = !available;
      if (selected) choice.dataset.selected = 'true';
      const status = selected ? 'Selected' : available ? 'Available' : 'Occupied';
      choice.innerHTML = `
        <strong>${escapeHtml(table.name)}</strong>
        <small>${escapeHtml(table.floor)} · ${escapeHtml(table.capacity)} ${table.capacity === 1 ? 'seat' : 'seats'}</small>
        <span>${status}</span>`;
      choice.addEventListener('click', () => {
        if (nodes.table.disabled || !canChooseTable(table)) return;
        state.tableId = String(table.id);
        displayTableSelection();
        tableDialog.close();
        scheduleAutoSave();
        render();
      });
      if (available) firstAvailable ||= choice;
      if (selected) selectedChoice = choice;
      choices.append(choice);
    }
    tableChoices.replaceChildren(choices);
    tableDialog.showModal();
    (selectedChoice || firstAvailable)?.focus();
  });
  tableDialog.addEventListener('close', () => nodes.table.focus({preventScroll:true}));

  async function loadTables() {
    const sequence = ++tableRequest;
    const dineIn = requiresDiningTable() && orderModeAvailable();
    tableRow.hidden = !dineIn;
    nodes.table.disabled = true;
    refreshTables.disabled = dineIn;
    if (!dineIn) return;

    tableStatus.textContent = 'Loading dining tables…';
    try {
      const {tables} = await request(tableRow.dataset.pickerUrl);
      if (sequence !== tableRequest) return;
      const preferred = state.tableId;
      diningTables = tables;
      const available = tables.some(canChooseTable);
      state.tableId = tables.some(table => canChooseTable(table) && String(table.id) === preferred) ? preferred : '';
      displayTableSelection();
      nodes.table.disabled = !tables.length;
      if (!tables.length) tableStatus.textContent = 'No active tables at this outlet. Add a table in Tables.';
      else if (!available) tableStatus.textContent = 'All tables are occupied. Refresh to check again.';
      else if (preferred && !state.tableId) tableStatus.textContent = 'That table is unavailable. Select another table.';
      else tableStatus.textContent = '';
      if (state.tableId) scheduleAutoSave();
    } catch (error) {
      if (sequence === tableRequest) {
        tableStatus.textContent = 'Could not load dining tables. Use Refresh to try again.';
      }
    } finally {
      if (sequence === tableRequest) {
        refreshTables.disabled = false;
        render();
      }
    }
  }
  refreshTables.addEventListener('click', loadTables);
  function setOrderMode(mode) {
    state.mode = mode;
    modeButtons.forEach(button => {
      const selected = button.dataset.orderMode === mode;
      button.classList.toggle('active', selected);
      button.setAttribute('aria-pressed', String(selected));
    });
    loadTables();
    nodes.deliveryWrap.hidden = mode !== 'Delivery' || !orderModeAvailable();
    refreshQuote();
  }

  modeButtons.forEach(button => button.addEventListener('click', () => {
    if (button.dataset.orderMode === state.mode) return;
    if (hasSentItems && (requiresDiningTable() || button.dataset.orderMode === 'Dine in')) {
      return notify('The kitchen already has this order. Keep its original table.');
    }
    setOrderMode(button.dataset.orderMode);
  }));

  // Open the mobile cart as a bottom sheet. Clicking its backdrop closes it.
  const sheetScrim = document.createElement('button');
  sheetScrim.type = 'button';
  sheetScrim.className = 'cart-sheet-scrim';
  sheetScrim.setAttribute('aria-label', 'Close order panel');
  sheetScrim.hidden = true;
  document.body.appendChild(sheetScrim);
  const panelHead = $('.order-panel-head', nodes.orderPanel);
  if (panelHead && !$('.mobile-cart-dismiss', panelHead)) {
    const dismiss = document.createElement('button');
    dismiss.type = 'button';
    dismiss.className = 'icon-btn small mobile-cart-dismiss';
    dismiss.setAttribute('aria-label', 'Close order panel');
    dismiss.innerHTML = '<i class="bi bi-x-lg"></i>';
    panelHead.appendChild(dismiss);
    dismiss.addEventListener('click', closeMobileCart);
  }
  function openMobileCart() {
    nodes.orderPanel?.classList.add('mobile-open');
    $('.pos-catalog').inert = true;
    $('.pos-heading').inert = true;
    $('.mobile-cart-bar').inert = true;
    document.body.classList.add('cart-sheet-open');
    sheetScrim.hidden = false;
    $('#mobileCartOpen')?.setAttribute('aria-expanded', 'true');
    $('.mobile-cart-dismiss', nodes.orderPanel)?.focus({preventScroll:true});
  }
  function closeMobileCart() {
    const wasOpen = nodes.orderPanel?.classList.contains('mobile-open');
    nodes.orderPanel?.classList.remove('mobile-open');
    $('.pos-catalog').inert = false;
    $('.pos-heading').inert = false;
    $('.mobile-cart-bar').inert = false;
    document.body.classList.remove('cart-sheet-open');
    sheetScrim.hidden = true;
    $('#mobileCartOpen')?.setAttribute('aria-expanded', 'false');
    if (wasOpen && window.matchMedia('(max-width: 900px)').matches) $('#mobileCartOpen')?.focus({preventScroll:true});
  }
  $('#mobileCartOpen')?.addEventListener('click', openMobileCart);
  sheetScrim.addEventListener('click', closeMobileCart);
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || $('dialog[open], .modal.show')) return;
    closeMobileCart();
  });

  // Clear order (the shared app.js leaves this action to the POS module).
  document.addEventListener('click', async event => {
    const clear = event.target.closest('[data-demo-action="clear-cart"]');
    if (!clear) return;
    if (!cart.size) return window.VersaBill?.toast('Your ticket is already empty.', 'warning');
    if (saving || pendingPayment) return;
    const epoch = ticketEpoch;
    clearTimeout(autoTimer);
    const accepted = hasSentItems
      ? await ask('Close this bill?', 'The unpaid order stays in Saved orders. Kitchen tickets will remain active.', 'Close bill')
      : await ask('Clear this bill?', 'All items will be removed from the current bill.', 'Clear bill');
    if (!accepted) return scheduleAutoSave();
    if (epoch !== ticketEpoch || pendingPayment) return;
    if (saving) return notify('The draft is saving. Try clearing again.');
    cart.clear();
    discardEmptyDraft();
  });

  // Customer lookup, kitchen notes and coupon entry.
  $('[data-demo-action=customer]')?.addEventListener('click', () => {
    openCustomer();
  });
  function openBillOptions(trigger) {
    if (pendingPayment) return;
    if (!cart.size) setText(couponHint, 'Add an item before applying a code.');
    else if (!state.couponCode) setText(couponHint, '');
    billOptionsTrigger = trigger;
    billOptions.showModal();
    if (trigger === billOffer) nodes.coupon.focus();
  }
  billOptionsButton.addEventListener('click', () => openBillOptions(billOptionsButton));
  billOptions.addEventListener('close', () => billOptionsTrigger?.focus({preventScroll:true}));
  nodes.orderNote.addEventListener('input', () => { state.orderNote = nodes.orderNote.value; scheduleAutoSave(); });
  nodes.deliveryAddress?.addEventListener('input',scheduleAutoSave);

  billOffer.addEventListener('click', () => {
    if (pendingPayment) return;
    if (billOffer.dataset.action === 'code') return openBillOptions(billOffer);
    if (quotePending || !state.quote) return;
    if (billOffer.dataset.action === 'remove') return clearCoupon();
    const offer = state.quote?.recommendation;
    if (!offer) return;
    state.couponCode = offer.code;
    nodes.coupon.value = offer.code;
    refreshQuote();
  });
  $('#billCouponForm').addEventListener('submit', event => {
    event.preventDefault();
    if (!cart.size || quotePending || pendingPayment) return;
    const code = nodes.coupon.value.trim().toUpperCase();
    if (!code) {
      setText(couponHint, 'Enter a promo code.');
      nodes.coupon.focus();
      return;
    }
    state.couponCode = code;
    setText(couponHint, 'Checking code…');
    refreshQuote();
  });
  function clearCoupon() {
    if (pendingPayment) return;
    state.couponCode = '';
    nodes.coupon.value = '';
    setText(couponHint, 'Coupon removed.');
    if (billOptions.open) nodes.coupon.focus();
    refreshQuote();
  }
  removeCoupon.addEventListener('click', clearCoupon);
  nodes.customer?.addEventListener('input', () => { if (state.couponCode) refreshQuote(); });

  // Register activity search.
  $('#transactionsSearch')?.addEventListener('input', event => {
    const query = event.target.value.trim().toLocaleLowerCase();
    $$('#posTransactions tr').forEach(row => {
      row.hidden = !row.textContent.toLocaleLowerCase().includes(query);
    });
  });

  // Persistent drafts: explicit save, optimistic version checks and recovery.
  const customerDialog = $('#posCustomerDialog'), draftDialog = $('#posDraftDialog');
  let saving = false, automaticSaveInFlight = false, lookupVersion = 0, lookupTimer;
  async function fetchJSON(url, options) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 15000);
    try {
      const response = await fetch(url, {...options, signal:controller.signal, cache:'no-store'});
      const data = await response.json();
      if (data.plan_lock) document.dispatchEvent(new CustomEvent('minty:plan-lock', {detail:data}));
      return {response, data};
    } finally {
      clearTimeout(timer);
    }
  }
  const request = async (url, payload=null, params={}) => {
    const options = {headers:{Accept:'application/json'}};
    if(payload!==null){options.method='POST';options.headers['Content-Type']='application/json';options.headers['X-CSRFToken']=$('[name=csrfmiddlewaretoken]').value;options.body=JSON.stringify({...payload,outlet_id:root.dataset.outletId});}
    else {const u=new URL(url,location.href);u.search=new URLSearchParams({...params,outlet_id:root.dataset.outletId});url=u.href;}
    const {response,data}=await fetchJSON(url,options);
    if(!response.ok||!data.ok) {
      const error=new Error(data.error||'Request failed.');
      error.status=response.status;
      throw error;
    }
    return data;
  };
  function selectCustomer(customer){state.customer=customer;nodes.customer.value=customer?`${customer.name || 'Customer'} · ${customer.phone}`:'';refreshQuote();}
  function openCustomer(){if(saving && !automaticSaveInFlight)return;customerDialog.showModal();$('#customerLookup').focus();}
  nodes.customer.addEventListener('click',openCustomer);
  $$('[data-close-dialog]').forEach(b=>b.addEventListener('click',()=>b.closest('dialog').close()));
  $('#customerLookup').addEventListener('input',()=>{clearTimeout(lookupTimer);const v=++lookupVersion;lookupTimer=setTimeout(async()=>{try{const data=await request(root.dataset.customersUrl,null,{q:$('#customerLookup').value.trim()});if(v!==lookupVersion)return;const host=$('#customerResults');host.replaceChildren();for(const c of data.customers){const b=document.createElement('button');b.type='button';b.className='btn btn-light-soft';b.textContent=`${c.name||'Customer'} · ${c.phone}`;b.onclick=()=>{selectCustomer(c);customerDialog.close();};host.append(b);}if(!data.customers.length)host.textContent='No matching customers.';}catch(e){if(v===lookupVersion)$('#customerResults').textContent=e.message;}},250);});
  $('#quickCustomerForm').addEventListener('submit',async e=>{e.preventDefault();const b=e.target.querySelector('[type=submit]');b.disabled=true;try{const data=await request(root.dataset.createCustomerUrl,{name:$('#quickName').value,phone:$('#quickPhone').value});selectCustomer(data.customer);e.target.reset();customerDialog.close();notify(data.created?'Customer created.':'Existing customer selected.','success');}catch(e){$('#customerMessage').textContent=e.message;}finally{b.disabled=false;}});
  $('#walkInCustomer').onclick=()=>{selectCustomer(null);customerDialog.close();};
  function newId(){if(globalThis.crypto?.randomUUID)return crypto.randomUUID();const bytes=crypto.getRandomValues(new Uint8Array(16));bytes[6]=(bytes[6]&15)|64;bytes[8]=(bytes[8]&63)|128;const h=Array.from(bytes,b=>b.toString(16).padStart(2,'0')).join('');return `${h.slice(0,8)}-${h.slice(8,12)}-${h.slice(12,16)}-${h.slice(16,20)}-${h.slice(20)}`;}
  function draftPayload(status='draft') {
    return {id:state.draftId,version:state.draftVersion,status,items:[...cart].map(([id,item])=>({id,quantity:item.qty})),customer_id:state.customer?.id||'',code:state.couponCode,mode:state.mode,note:state.orderNote,address:state.mode === 'Delivery' ? nodes.deliveryAddress.value : '',table_id:requiresDiningTable() ? state.tableId : null};
  }
  function draftSignature(payload=draftPayload()){
    const {id,version,status,...fields}=payload;
    // The draft endpoint strips surrounding whitespace from text inputs.
    const strip = value => value.replace(/^[ \t\r\n]+|[ \t\r\n]+$/g, '');
    fields.note=strip(fields.note);
    fields.address=strip(fields.address);
    return JSON.stringify(fields);
  }
  const recoverCurrentDraft = $('#recoverCurrentDraft');
  let failedDraft = null;

  function setDraftIndicator(status) {
    if (draftIndicator.dataset.state === status) return;
    const label = {idle: 'New bill', pending: 'Draft awaiting auto-save', saved: 'Draft saved', attention: 'Draft needs attention'}[status];
    const icon = {idle: 'cloud', pending: 'cloud', saved: 'cloud-check', attention: 'exclamation-circle'}[status];
    draftIndicator.dataset.state = status;
    draftIndicator.title = label;
    draftIndicatorIcon.className = `bi bi-${icon}`;
    setText(draftIndicatorText, label);
  }

  function scheduleAutoSave(){
    clearTimeout(autoTimer);
    if(saving||!cart.size||!state.quote||paymentOpen||pendingPayment||autoBlocked)return;
    if (requiresDiningTable() && (nodes.table.disabled || !state.tableId)) return;
    if(lastSaved===draftSignature()){
      setDraftIndicator('saved');
      return;
    }
    setDraftIndicator('pending');
    autoTimer = setTimeout(() => saveTicket(preserveRecoveredBill ? 'held' : 'draft', true), AUTOSAVE_DELAY);
  }
  async function saveTicket(status, automatic = false, sendKitchen = false) {
    clearTimeout(autoTimer);
    if(saving||paymentOpen||pendingPayment||submitting||autoBlocked)return;
    if(scanBusy||scanQueue.length){if(automatic)scheduleAutoSave();else notify('Wait for barcode scans to finish.');return;}
    if(!cart.size)return;
    if(requiresDiningTable() && (nodes.table.disabled || !state.tableId)) {
      if (!automatic) notify('Select a dining table.');
      return;
    }
    if(!state.quote){if(!automatic)notify('Wait for the bill to be ready.');return;}
    if(automatic&&lastSaved===draftSignature())return;
    saving=true;
    sendingKitchen = sendKitchen;
    automaticSaveInFlight=automatic;
    // A manual hold owns the cart until it finishes. During autosave only
    // cart edits can continue; checkout, clear, and hold still wait.
    root.inert=!automatic;
    render();
    state.draftId ||= newId();
    const payload=draftPayload(status);
    const signature=draftSignature(payload);
    // A send is an explicit action, never part of the autosave signature.
    if (sendKitchen) payload.send_kot = true;
    const epoch=ticketEpoch;
    try{
      const result=await request(root.dataset.saveDraftUrl,payload);
      if(epoch!==ticketEpoch || state.draftId!==payload.id)return;
      if(result.id!==payload.id || !result.version)throw new Error('The draft response could not be verified.');
      state.draftVersion=result.version;lastSaved=signature;
      $('#shortOrder').textContent=result.order_number;
      setDraftIndicator(cart.size && draftSignature() === signature ? 'saved' : 'pending');
      if (result.kot_url) void window.mintyPosPrinting?.printKitchen(result);
      if (status === 'held' && !automatic) {
        resetTicket();
        closeMobileCart();
        const outcome = result.kot_id ? 'sent to kitchen' : 'already sent';
        notify(sendKitchen ? `${result.order_number} ${outcome}. Collect payment from Saved orders.` : 'Order held.', 'success');
      }
    }catch(e){
      if(epoch!==ticketEpoch || state.draftId!==payload.id)return;
      if (sendKitchen && e.status === 400) {
        notify(e.message);
        return;
      }
      autoBlocked=true;
      failedDraft={id:payload.id,version:payload.version};
      setDraftIndicator('attention');
      setText(draftStatus, sendKitchen
        ? 'Kitchen send unconfirmed. Recover the saved order before trying again.'
        : 'Auto-save could not be confirmed. Recover the latest draft to continue.');
      recoverCurrentDraft.hidden=false;
      notify(e.message);
    }finally{
      const sendNext = automatic && sendingKitchen && !autoBlocked && epoch === ticketEpoch;
      saving=false;
      sendingKitchen=false;
      automaticSaveInFlight=false;
      root.inert=false;
      if (sendNext) {
        // Use the version returned by the in-flight autosave, never race it.
        void saveTicket('held', false, true);
      }
      render();
      if (automatic && !cart.size && !autoBlocked) discardEmptyDraft();
      if (automatic && checkout.open) openCheckout();
      if (automatic) scheduleAutoSave();
    }
  }
  holdButton.addEventListener('click', () => saveTicket('held'));
  kitchenButton?.addEventListener('click', () => {
    if (kitchenButton.disabled || pendingPayment || paymentOpen || sendingKitchen) return;
    if (automaticSaveInFlight) {
      sendingKitchen = true;
      root.inert = true;
      render();
    } else {
      void saveTicket('held', false, true);
    }
  });
  function applyRecoveredDraft(t) {
    resetTicket();
    preserveRecoveredBill = t.status !== 'draft';
    state.draftId=t.id;
    state.draftVersion=t.version;
    state.tableId=String(t.table_id || '');
    state.customer=t.customer;
    nodes.customer.value=t.customer?`${t.customer.name||'Customer'} · ${t.customer.phone}`:'';
    state.couponCode=t.code;
    nodes.coupon.value=t.code;
    state.orderNote=t.note;
    nodes.orderNote.value=t.note;
    nodes.deliveryAddress.value=t.address;
    for (const i of t.items) {
      const sent = Number(i.sent || 0);
      if (sent) hasSentItems = true;
      cart.set(i.id, {...i, price:Number(i.price), qty:Number(i.qty), sent});
    }
    const mode={walk_in:'Walk-in',dine_in:'Dine in',takeaway:'Takeaway',delivery:'Delivery'}[t.mode];
    setOrderMode(mode);
    lastSaved=draftSignature();
    setDraftIndicator('saved');
    if(t.customer_unavailable)notify('Saved customer is inactive. Select another customer.');
    if(t.items.some(i=>!i.available))notify('Some saved items are unavailable. Remove them before saving.');
  }

  recoverCurrentDraft.addEventListener('click',async()=>{
    const failed=failedDraft;
    if(!failed || saving)return;
    const epoch=ticketEpoch;
    const localSignature=draftSignature();
    const stillCurrent=()=>epoch===ticketEpoch && failedDraft===failed;
    recoverCurrentDraft.disabled=true;
    try{
      const {order}=await request(root.dataset.recoverUrl,null,{id:failed.id});
      if(!stillCurrent() || order.id!==failed.id)return;
      if(draftSignature()!==localSignature){
        notify('The local draft changed. Check the latest saved draft again.');
        return;
      }
      if(!await ask('Load the saved version?','Your unsaved edits will be replaced.','Replace edits'))return;
      if(!stillCurrent() || draftSignature()!==localSignature)return;
      applyRecoveredDraft(order);
    }catch(error){
      if(!stillCurrent())return;
      if(error.status===404 && !failed.version) {
        // Reuse the ID. If the original request still commits first, the
        // create/version check prevents this tab from overwriting it.
        autoBlocked=false;
        failedDraft=null;
        recoverCurrentDraft.hidden=true;
        setText(draftStatus, '');
        setDraftIndicator('pending');
        scheduleAutoSave();
      }else notify(error.message);
    }finally{
      recoverCurrentDraft.disabled=false;
    }
  });

  function draftActions(order, actions, reload) {
    const open = document.createElement('button');
    open.type = 'button';
    open.className = 'btn btn-primary-soft';
    open.textContent = 'Open bill';
    open.onclick = async () => {
      if (cart.size) return notify('Hold or clear the current bill first.');
      if (draftDialog.inert || saving || pendingPayment) return;
      const epoch = ticketEpoch;
      draftDialog.inert = true;
      try {
        const result = await request(root.dataset.recoverUrl, null, {id: order.id});
        if (!draftDialog.open || cart.size || epoch !== ticketEpoch || result.order.id !== order.id) return;
        applyRecoveredDraft(result.order);
        draftDialog.close();
        if (mobileCounter.matches) openMobileCart();
      } catch (error) { notify(error.message); }
      finally { draftDialog.inert = false; }
    };
    actions.append(open);
    if (!order.sent_to_kitchen) {
      const cancel = document.createElement('button');
      cancel.type = 'button';
      cancel.className = 'btn btn-light-soft';
      cancel.textContent = 'Cancel order';
      cancel.onclick = async () => {
        if (!await ask('Cancel this saved order?', `Order ${order.order_number} will be cancelled.`, 'Cancel order')) return;
        cancel.disabled = true;
        try {
          await request(root.dataset.cancelDraftUrl, {id:order.id, version:order.version});
          await reload();
        } catch (error) { notify(error.message); cancel.disabled = false; }
      };
      actions.prepend(cancel);
    }
  }

  function receiptActions(order, actions) {
    const link = document.createElement('a');
    const url = new URL(order.receipt_url, location.href);
    if (url.origin !== location.origin) throw new Error('Receipt unavailable.');
    link.href = url.href;
    link.target = '_blank';
    link.rel = 'noopener';
    link.className = 'btn btn-primary-soft';
    link.textContent = 'View receipt';
    actions.append(link);
    window.mintyPosPrinting?.addCompletedSaleAction(order, actions);
  }

  const modes = {walk_in:'Walk-in', dine_in:'Dine in', takeaway:'Takeaway', delivery:'Delivery'};
  const historyRow = $('#posHistoryRow').content.firstElementChild;
  let historyDate;
  function billRow(order, paid, reload) {
    const row = historyRow.cloneNode(true);
    const format = value => order.currency === root.dataset.currency ? money(value) : `${order.currency} ${value}`;
    const badge = $('.badge-soft', row);
    badge.classList.add(paid ? 'success' : 'warning');
    badge.textContent = paid ? 'Paid' : order.sent_to_kitchen ? 'Sent to kitchen' : 'Unpaid';
    $('[data-number]', row).textContent = order.order_number;
    $('[data-price]', row).textContent = format(order.total);
    const detail = $('[data-detail]', row);
    const actions = $('.pos-history-actions', row);
    if (paid) {
      const payments = order.payments.map(p => `${p.method} ${format(p.amount)}`);
      detail.textContent = [order.invoice_number || 'Legacy receipt', ...payments,
        Number(order.change) > 0 && `Change ${format(order.change)}`].filter(Boolean).join(' · ');
      receiptActions(order, actions);
    } else {
      detail.textContent = [order.table, modes[order.mode], order.customer !== 'Walk-in' && order.customer,
        order.sent_to_kitchen && 'Unpaid'].filter(Boolean).join(' · ');
      draftActions(order, actions, reload);
    }
    const time = $('time', row);
    time.dateTime = paid ? order.completed_at : order.version;
    historyDate ||= new Intl.DateTimeFormat('en-IN', {dateStyle:'medium', timeStyle:'short'});
    time.textContent = historyDate.format(new Date(time.dateTime));
    return row;
  }

  function setupHistory(dialog, trigger, url, paid) {
    const search = $('input', dialog);
    const host = $('[role=list]', dialog);
    const message = $('[data-message]', dialog);
    const count = $('[data-count]', dialog);
    let entries = [];
    let revision = 0;
    function filter() {
      const query = search.value.trim().toLowerCase();
      let visible = 0;
      for (const {row, text} of entries) {
        const hidden = !text.includes(query);
        if (row.hidden !== hidden) row.hidden = hidden;
        if (!hidden) visible++;
      }
      setText(count, query ? `${visible} / ${entries.length}` : String(entries.length));
      message.hidden = visible > 0;
      if (!visible) message.textContent = entries.length ? 'No matches. Try a different search.'
        : paid ? 'No completed sales yet.' : 'No saved orders yet.';
    }
    async function load() {
      if (!dialog.open) return;
      const current = ++revision;
      host.replaceChildren();
      entries = [];
      count.textContent = '';
      search.disabled = true;
      message.hidden = false;
      message.textContent = paid ? 'Loading sales…' : 'Loading orders…';
      try {
        const {orders} = await request(url);
        if (!dialog.open || current !== revision) return;
        entries = orders.map(order => {
          const row = billRow(order, paid, load);
          const text = [order.order_number, order.total, $('[data-detail]', row).textContent,
            $('.badge-soft', row).textContent, $('time', row).textContent].join(' ').toLowerCase();
          return {row, text};
        });
        host.replaceChildren(...entries.map(entry => entry.row));
        search.disabled = !entries.length;
        filter();
      } catch (error) {
        if (current === revision) message.textContent = error.message;
      }
    }
    search.addEventListener('input', filter);
    trigger.addEventListener('click', () => {
      search.value = '';
      dialog.showModal();
      load();
    });
  }
  setupHistory(draftDialog, $('#resumeTicket'), root.dataset.draftsUrl, false);
  setupHistory($('#posCompletedDialog'), $('#completedSales'), root.dataset.completedUrl, true);

  function removeCartItem(id) {
    cart.delete(id);
    if (cart.size || saving || autoBlocked) refreshQuote();
    else discardEmptyDraft();
  }

  function discardEmptyDraft() {
    if (cart.size || saving || pendingPayment) return;
    const draft = {id: state.draftId, version: state.draftVersion};
    const retained = preserveRecoveredBill || autoBlocked;
    resetTicket();
    if (!draft.id) return;
    if (retained || !draft.version) {
      notify('Previous bill is in Saved orders.', 'info');
      return;
    }
    // Drop only the known version of this cashier’s empty draft. A conflict or
    // kitchen order stays recoverable, and the next bill can start immediately.
    request(root.dataset.cancelDraftUrl, {...draft, empty_bill: true}).catch(error => {
      notify(`${error.message} Check Saved orders for the previous draft.`);
    });
  }

  function resetTicket() {
    preserveRecoveredBill = false;
    hasSentItems = false;
    if (billOptions.open) billOptions.close();
    setText(couponHint, '');
    clearTimeout(autoTimer);lastSaved='';autoBlocked=false;failedDraft=null;recoverCurrentDraft.hidden=true;$('#shortOrder').textContent='New';
    setText(draftStatus, '');
    setDraftIndicator('idle');
    scanQueue.length=0; ticketEpoch++;
    cart.clear(); state.couponCode=''; state.orderNote='';state.customer=null;state.draftId=null;state.draftVersion='';state.tableId='';
    [nodes.customer,nodes.coupon,nodes.orderNote,nodes.deliveryAddress].forEach(n=>{if(n)n.value='';});
    displayTableSelection();
    setOrderMode('Walk-in');
  }

  // Counter checkout: keep the exact submitted payload for safe retry after an uncertain response.
  const checkout = nodes.checkoutModal;
  const payRows = $('#paymentRows'), payStatus = $('#paymentStatus'), complete = $('#completePayment');
  const paymentProgress = $('#paymentProgress');
  const checkoutTitle = $('#checkoutModalTitle');
  const checkoutForm = $$('[data-checkout-form]', checkout);
  const saleSuccess = $('#posSaleSuccess');
  const saleSuccessMark = $('#saleSuccessMark');
  const saleSuccessOrder = $('#saleSuccessOrder');
  const saleSuccessFooter = $('#saleSuccessFooter');
  const saleConfetti = $('#saleConfetti');
  const soundToggle = $('#saleSoundToggle');
  const recordedSaleLink = $('#recordedSaleLink'), acknowledgeCheckout = $('#acknowledgeCheckout');
  let terminalCheckout = false;
  const storageKey = `versabill:checkout:${root.dataset.organisationId}:${root.dataset.outletId}:${root.dataset.cashierId}`;
  let pendingPayment = null, submitting = false, referenceCorrection = false, rows = [], due = 0;
  const cents = value => {
    const s = String(value);
    if (!/^[0-9]{1,13}(?:\.[0-9]{1,2})?$/.test(s)) return NaN;
    const [a,b=''] = s.split('.');
    const n = Number(a)*100 + Number(b.padEnd(2,'0'));
    return Number.isSafeInteger(n) ? n : NaN;
  };
  const decimal = n => `${Math.floor(n/100)}.${String(n%100).padStart(2,'0')}`;
  const priority={cash:0,upi:1,card:2};
  const payButtons = $$('[data-pay-id]').sort((a,b)=>(priority[a.dataset.payCategory]??3)-(priority[b.dataset.payCategory]??3));
  const availablePayButtons = payButtons.filter(button => !button.hasAttribute('data-pay-unavailable'));
  let splitMode=false, showOther=false;
  payButtons.forEach(b=>$('#paymentMethods').append(b));
  function paymentVisibility(){
    for(const b of payButtons){b.hidden=!showOther&&!(b.dataset.payCategory in priority);const selected=rows.some(r=>r.method_id===b.dataset.payId);b.classList.toggle('active',selected);b.setAttribute('aria-pressed',String(selected));}
    $('#extraMethods').hidden=!payButtons.some(b=>!(b.dataset.payCategory in priority));
    $('#extraMethods').textContent=showOther?'Fewer methods':'Other payment methods';
    $('#splitToggle').textContent=splitMode?'Use one payment':'Split payment';
    $('#splitToggle').disabled=saving||!!pendingPayment||submitting||due===0||!availablePayButtons.length;
    $('#extraMethods').disabled=saving||!!pendingPayment||submitting;
  }
  $('#extraMethods').onclick=()=>{showOther=!showOther;paymentVisibility();};
  $('#splitToggle').onclick=()=>{if(pendingPayment||submitting)return;splitMode=!splitMode;if(!splitMode){const b=availablePayButtons.find(b=>b.dataset.payId===rows[0]?.method_id)||availablePayButtons[0];rows=[];if(b)addPayment(b);}renderPayments();};
  function totalsForPayments(){
    let paid=0, change=0, valid=true;
    for(const r of rows){const a=cents(r.amount), rec=r.category==='cash'?cents(r.received):a;
      if(!Number.isSafeInteger(a)||a<=0||!Number.isSafeInteger(rec)||rec<a){valid=false;continue;}
      if(r.category !== 'cash' && !r.manualUpi && !/^[A-Za-z0-9._:-]{1,150}$/.test(r.reference.trim()))valid=false;
      paid+=a;change+=rec-a;
    }
    return {paid,change,valid:valid&&Number.isSafeInteger(paid)&&Number.isSafeInteger(change)&&paid===due&&(due===0?!rows.length:rows.length>0)};
  }
  function checkoutIssue() {
    if (autoBlocked) return 'The draft save could not be confirmed. Check Saved orders before collecting payment.';
    if (scanBusy || scanQueue.length) return 'Wait for the barcode scans to finish.';
    if (!state.quote) return quoteStatus.textContent || 'Wait for the bill to finish calculating.';
    if (state.quote.stock_error || state.quote.invoice_error) return state.quote.stock_error || state.quote.invoice_error;
    if (requiresDiningTable() && (nodes.table.disabled || !state.tableId)) return 'Select a dining table before taking payment.';
    if (state.quote.billing_mode === 'gst' && state.quote.mode === 'delivery') return 'GST delivery checkout is unavailable.';
    if (!Number.isSafeInteger(cents(state.quote.total))) return 'Bill amount exceeds the supported range.';
    if (cents(state.quote.total) > 0 && !availablePayButtons.length) return 'No payment method is available for this sale.';
    return '';
  }
  function updatePayments(){
    const t=totalsForPayments();
    const issue = pendingPayment ? '' : saving ? 'Saving the draft…' : checkoutIssue();
    const hasCash = rows.some(r => r.category === 'cash');
    const external = rows.some(r => r.category !== 'cash' && !r.manualUpi);
    const manualUpi = rows.some(r => r.manualUpi);
    const orderReference = $('#paymentOrderReference');
    orderReference.hidden = !external;
    orderReference.textContent = external ? `Checkout reference ${pendingPayment?.payload.id || state.draftId}` : '';
    $('#paymentRemainingRow').hidden = !splitMode;
    $('#cashChangeRow').hidden = !hasCash || !t.change;
    $('#paymentRemaining').textContent=money((due-t.paid)/100);
    $('#cashChangeValue').textContent=money(t.change/100);
    complete.disabled = submitting || terminalCheckout || (referenceCorrection && !t.valid)
      || (!pendingPayment && (issue || !t.valid
        || (state.quote?.billing_mode === 'gst' && !$('#localSupplyConfirmed').checked)));
    const completeLabel = manualUpi && !external
      ? (hasCash ? 'Cash and UPI received · Finish sale' : 'UPI received · Finish sale')
      : hasCash
      ? (external ? 'Confirm cash and verify payment' : 'Cash received · Finish sale')
      : (external ? 'Verify payment and complete sale' : 'Complete sale');
    setText(complete, submitting ? 'Recording sale…' : pendingPayment ? 'Retry same checkout' : saving ? 'Saving draft…' : completeLabel);
    setText(paymentProgress, submitting ? 'Recording or checking the sale. Do not collect payment again.' : '');
    payButtons.forEach(b=>b.disabled=!!issue||b.hasAttribute('data-pay-unavailable')||!!pendingPayment||submitting||(splitMode&&rows.length>=10)||due===0);
    paymentVisibility();
    updateUpiQrCodes(t.paid, issue);
    for (const control of payRows.querySelectorAll('input,button')) {
      control.disabled = submitting || (!!pendingPayment && !(referenceCorrection && control.dataset.paymentField === 'reference'));
    }
    $('.pos-payment-summary').hidden = !splitMode && (!hasCash || !t.change);
    for (const button of $$('[data-close-checkout]', checkout)) button.disabled = !!pendingPayment || submitting;
  }
  function upiQrUrl(methodId, amount) {
    const url = new URL(root.dataset.upiQrUrl, window.location.href);
    url.searchParams.set('method', methodId);
    url.searchParams.set('amount', decimal(amount));
    url.searchParams.set('order_id', state.draftId);
    url.searchParams.set('outlet_id', root.dataset.outletId);
    return url;
  }

  function updateUpiQrCodes(totalPaid, issue) {
    for (const [index, row] of rows.entries()) {
      const container = payRows.children[index]?.querySelector('[data-upi-qr]');
      if (!container) continue;

      const { method_id: methodId, amount } = row;
      const button = payButtons.find(item => item.dataset.payId === methodId);
      const image = container.querySelector('img');
      const status = container.querySelector('[role="status"]');
      const value = cents(amount);
      const currency = root.dataset.currency || 'INR';
      const ready = !issue && !pendingPayment && !submitting && currency === 'INR'
        && button?.dataset.upiQrReady === 'true' && Number.isSafeInteger(value)
        && value > 0 && value <= due && totalPaid <= due;

      if (!ready) {
        image.hidden = true;
        image.onload = null;
        image.onerror = null;
        image.removeAttribute('src');
        status.textContent = pendingPayment || submitting ? ''
          : currency !== 'INR' ? 'UPI QR is available for INR bills.'
          : button?.dataset.upiQrReady !== 'true' ? 'Add a UPI ID in Payment types to show a QR.'
          : 'Enter a valid UPI amount to show the QR.';
        continue;
      }

      const url = upiQrUrl(methodId, value);
      if (image.getAttribute('src') === url.href) continue;

      image.hidden = true;
      status.textContent = 'Loading UPI QR…';
      image.onload = () => {
        image.hidden = false;
        status.textContent = `Scan to pay ${money(value / 100)}`;
      };
      image.onerror = () => {
        image.hidden = true;
        status.textContent = 'Unable to load the UPI QR. Reopen Take payment to retry.';
      };
      image.src = url.href;
    }
  }

  function renderPayments(){
    payRows.replaceChildren();
    rows.forEach((r,i)=>{
      const row=document.createElement('div');row.className='pos-payment-row';
      const heading=document.createElement('strong');heading.textContent=r.name;row.append(heading);
      const remove=document.createElement('button');remove.type='button';remove.className='btn btn-light-soft';remove.textContent='Remove';remove.onclick=()=>{rows.splice(i,1);renderPayments();};if(splitMode)row.append(remove);
      function field(label,key,type='text'){
        const wrap=document.createElement('label');wrap.textContent=label;
        const input=document.createElement('input');input.className='form-control';input.type=type;input.value=r[key];
        if(type==='number'){input.min='0';input.step='0.01';input.inputMode='decimal';}else input.maxLength=150;
        input.dataset.paymentField=key;
        input.addEventListener('input',()=>{
          if(key==='amount'&&r.category==='cash'&&cents(r.received)===cents(r.amount)){
            r.received=input.value;const tender=row.querySelector('[data-payment-field=received]');if(tender)tender.value=r.received;
          }
          r[key]=input.value;updatePayments();
        });wrap.append(input);row.append(wrap);
      }
      if(splitMode)field('Payment amount','amount','number');
      if(r.category==='cash'){
        row.classList.add('pos-payment-cash');
        field('Cash received','received','number');
        if(!splitMode){const exact=document.createElement('button');exact.type='button';exact.className='btn btn-light-soft';exact.textContent='Exact cash';exact.onclick=()=>{r.received=r.amount;renderPayments();};row.append(exact);}
      }else if (!r.manualUpi) field('Provider payment reference','reference');
      if (r.category === 'upi') {
        const qr = document.createElement('div');
        qr.dataset.upiQr = '';
        qr.className = 'w-100 text-center';
        qr.style.gridColumn = '1 / -1';
        const image = document.createElement('img');
        image.hidden = true;
        image.width = 200;
        image.height = 200;
        image.className = 'img-fluid';
        image.alt = 'Scan with a UPI app';
        const status = document.createElement('p');
        status.className = 'mb-0 mt-1';
        status.setAttribute('role', 'status');
        qr.append(image, status);
        if (r.manualUpi) {
          const help = document.createElement('p');
          help.className = 'small mb-0';
          help.textContent = 'Check your UPI or bank app before confirming.';
          qr.append(help);
        }
        row.append(qr);
      }
      payRows.append(row);
    });updatePayments();
  }
  function addPayment(button){
    if(saving||button.hasAttribute('data-pay-unavailable')||pendingPayment||submitting||(splitMode&&rows.length>=10)||due===0)return;
    if(!splitMode)rows=[];
    const remaining=Math.max(0,due-totalsForPayments().paid);
    const value=decimal(remaining);
    rows.push({method_id:button.dataset.payId,name:button.dataset.payMethod,category:button.dataset.payCategory,manualUpi:button.dataset.manualUpi === 'true',amount:value,received:value,reference:''});
    renderPayments();
  }
  payButtons.forEach(b=>b.addEventListener('click',()=>addPayment(b)));
  $('#localSupplyConfirmed').addEventListener('change',updatePayments);
  /* Sale-complete feedback: a synthesized chime (no audio files) and a small confetti burst. */
  const saleSound = (() => {
    const key = 'versabill:pos-sale-sound';
    const AudioCtor = window.AudioContext || window.webkitAudioContext;
    let audio = null, enabled = true;
    try { enabled = localStorage.getItem(key) !== 'off'; } catch {}
    const context = () => {
      if (!AudioCtor) return null;
      try { audio ||= new AudioCtor(); } catch { return null; }
      return audio;
    };
    // Browsers only start audio after a click or tap, so warm it up on the way to "Complete sale".
    const unlock = () => {
      const c = context();
      if (c && c.state === 'suspended') c.resume().catch(() => {});
    };
    const tone = (c, out, type, freq, at, length, peak) => {
      const osc = c.createOscillator(), gain = c.createGain();
      osc.type = type;
      osc.frequency.setValueAtTime(freq, at);
      gain.gain.setValueAtTime(.0001, at);
      gain.gain.exponentialRampToValueAtTime(peak, at + .012);
      gain.gain.exponentialRampToValueAtTime(.0001, at + length);
      osc.connect(gain).connect(out);
      osc.start(at);
      osc.stop(at + length + .05);
    };
    const schedule = c => {
      const out = c.createGain();
      out.gain.value = .55;
      out.connect(c.destination);
      const t = c.currentTime + .02;
      // Soft thump for body, then a bright coin clink.
      tone(c, out, 'sine', 196, t, .22, .35);
      const length = Math.floor(c.sampleRate * .06);
      const buffer = c.createBuffer(1, length, c.sampleRate), data = buffer.getChannelData(0);
      for (let i = 0; i < length; i += 1) data[i] = (Math.random() * 2 - 1) * (1 - i / length);
      const clink = c.createBufferSource(), clinkFilter = c.createBiquadFilter(), clinkGain = c.createGain();
      clink.buffer = buffer;
      clinkFilter.type = 'highpass';
      clinkFilter.frequency.value = 5200;
      clinkGain.gain.value = .22;
      clink.connect(clinkFilter).connect(clinkGain).connect(out);
      clink.start(t);
      // Rising C-major arpeggio (C5 E5 G5 C6) that rings out on the last note.
      [523.25, 659.25, 783.99, 1046.5].forEach((freq, i) => {
        const at = t + .04 + i * .085, last = i === 3;
        const ring = last ? 1.1 : .5;
        tone(c, out, 'sine', freq, at, ring, last ? .42 : .3);
        tone(c, out, 'triangle', freq * 2, at, ring * .7, .08);
        if (last) tone(c, out, 'sine', freq * 1.5, at + .01, .8, .08);
      });
    };
    return {
      unlock,
      play() {
        if (!enabled) return;
        const c = context();
        if (!c) return;
        if (c.state === 'running') schedule(c);
        else c.resume().then(() => schedule(c)).catch(() => {});
      },
      get enabled() { return enabled; },
      set enabled(value) {
        enabled = Boolean(value);
        try { localStorage.setItem(key, enabled ? 'on' : 'off'); } catch {}
      },
    };
  })();
  document.addEventListener('pointerdown', saleSound.unlock, { once: true, capture: true });
  complete.addEventListener('click', saleSound.unlock);
  function renderSoundToggle() {
    const on = saleSound.enabled;
    soundToggle.setAttribute('aria-pressed', String(on));
    soundToggle.setAttribute('aria-label', on ? 'Sale sound on' : 'Sale sound off');
    soundToggle.title = on ? 'Sale sound on' : 'Sale sound off';
    soundToggle.firstElementChild.className = on ? 'bi bi-volume-up-fill' : 'bi bi-volume-mute-fill';
  }
  soundToggle.addEventListener('click', () => {
    saleSound.enabled = !saleSound.enabled;
    renderSoundToggle();
    if (saleSound.enabled) { saleSound.unlock(); saleSound.play(); }
  });
  renderSoundToggle();
  function burstConfetti() {
    saleConfetti.replaceChildren();
    if (motion.matches) return;
    const colors = ['#d9f477', '#ffffff', '#e7eee8', '#9bd7a8', '#f3c969'];
    const pieces = [];
    for (let i = 0; i < 26; i += 1) {
      const angle = (Math.PI * 2 * i) / 26 + Math.random() * .5;
      const distance = 70 + Math.random() * 90;
      const piece = document.createElement('i');
      const wide = Math.random() > .5;
      piece.style.cssText = `--dx:${Math.round(Math.cos(angle) * distance * 1.5)}px;--dy:${Math.round(Math.sin(angle) * distance * .8 - 24)}px;` +
        `--r:${Math.round((Math.random() - .5) * 720)}deg;--w:${wide ? 9 : 6}px;--h:${wide ? 5 : 9}px;` +
        `--c:${colors[i % colors.length]};--t:${(.95 + Math.random() * .5).toFixed(2)}s;--d:${(.12 + Math.random() * .12).toFixed(2)}s`;
      pieces.push(piece);
    }
    saleConfetti.append(...pieces);
    setTimeout(() => saleConfetti.replaceChildren(), 1900);
  }
  function showCheckout() {
    if (checkout.open) return;
    showCheckoutResult(false);
    paymentOpen = true;
    clearTimeout(autoTimer);
    closeMobileCart();
    checkout.showModal();
  }
  function showCheckoutResult(success) {
    checkoutForm.forEach(section => { section.hidden = success; });
    saleSuccess.hidden = !success;
    soundToggle.hidden = !success;
    saleSuccessFooter.hidden = !success;
    checkout.classList.toggle('is-sale-recorded', success);
    setText(checkoutTitle, success ? 'Sale recorded' : 'Take payment');
    if (success) checkoutTitle.focus({preventScroll:true});
  }
  function closeCheckout() {
    if (!pendingPayment && !submitting) checkout.close();
  }
  for (const button of $$('[data-close-checkout]', checkout)) button.addEventListener('click', closeCheckout);
  checkout.addEventListener('cancel', event => { if (pendingPayment || submitting) event.preventDefault(); });
  checkout.addEventListener('close', () => { paymentOpen = false; scheduleAutoSave(); });
  function openCheckout(){
    if (pendingPayment) { showCheckout(); return; }
    if (!cart.size || !state.quote || (saving && !automaticSaveInFlight)) {
      return notify('Wait for the current bill to be ready.');
    }
    const issue = saving ? 'Saving the draft. Wait before collecting payment.' : checkoutIssue();
    $('#localSupplyWrap').hidden = state.quote.billing_mode !== 'gst' || !!issue;
    due = cents(state.quote.total);
    if (!issue) state.draftId ||= newId();
    splitMode = false;
    showOther = !payButtons.some(button => button.dataset.payCategory in priority);
    nodes.checkoutAmount.textContent = Number.isSafeInteger(due) ? money(due / 100) : '—';
    rows = [];
    $('#localSupplyConfirmed').checked = false;
    payStatus.textContent = saving ? '' : issue;
    if (!issue && due > 0 && availablePayButtons.length) addPayment(availablePayButtons[0]);
    else renderPayments();
    showCheckout();
  }
  nodes.checkout.addEventListener('click', openCheckout);
  retryQuote.addEventListener('click', refreshQuote);
  function clearPending(){
    sessionStorage.removeItem(storageKey);
    pendingPayment=null;
    referenceCorrection=false;
    terminalCheckout=false;
    recordedSaleLink.hidden=true;
    acknowledgeCheckout.hidden=true;
  }
  acknowledgeCheckout.addEventListener('click',async()=>{
    if(!terminalCheckout || !await ask('Has the payment been reconciled?','Close this checkout only after reviewing the money received.','Yes, close it'))return;
    if(!terminalCheckout)return;
    clearPending();
    resetTicket();
    closeCheckout();
  });
  function restorePendingCart(record){
    if(cart.size||!record.cart)return;
    hasSentItems = record.cart.some(([, item]) => item.sent > 0);
    const p=record.payload;for(const [id,item] of record.cart)cart.set(id,item);
    state.draftId=p.id;state.draftVersion=p.version;state.tableId=String(p.table_id || '');state.customer=record.customer||null;
    nodes.customer.value=state.customer?`${state.customer.name||'Customer'} · ${state.customer.phone}`:'';
    state.couponCode=p.code;nodes.coupon.value=p.code;state.orderNote=p.note;nodes.orderNote.value=p.note;nodes.deliveryAddress.value=p.address;
    setOrderMode(p.mode);
  }
  function checkoutRequest(url, payload) {
    return fetchJSON(url,{method:'POST',headers:{Accept:'application/json',
      'Content-Type':'application/json','X-CSRFToken':$('[name=csrfmiddlewaretoken]').value},
      body:JSON.stringify(payload)});
  }
  function finishCheckout(result, started) {
    measureBilling('versabill.checkout', started);
    clearPending();
    submitting=false;
    updatePayments();
    resetTicket();
    loadProducts();
    $('#saleReceiptLink').href=result.receipt_url;
    setText(saleSuccessOrder, `Order ${result.order_number}`);
    setText($('#saleSuccessTotal'), money(Number(result.total)));
    setText($('#saleSuccessChange'), money(Number(result.change)));
    showCheckoutResult(true);
    saleSound.play();
    burstConfetti();
    window.mintyPosPrinting?.afterCheckout(result);
  }
  function reviewCheckout(result) {
    terminalCheckout=true;
    referenceCorrection=false;
    payStatus.textContent=result.error;
    if(result.receipt_url){
      recordedSaleLink.href=result.receipt_url;
      recordedSaleLink.hidden=false;
    }
    acknowledgeCheckout.hidden=false;
  }
  async function reconcilePendingCheckout(started) {
    const payload=pendingPayment.payload;
    const {response,data}=await checkoutRequest(root.dataset.checkoutStatusUrl,payload);
    if(data.id!==payload.id)throw new Error(data.error||'The checkout status could not be verified.');
    if(response.ok && data.ok && data.invoice_number && data.receipt_url){
      finishCheckout(data,started);
      return true;
    }
    if(response.status===409 && (data.already_completed || data.closed_order)){
      reviewCheckout(data);
      return true;
    }
    if(response.ok && data.state==='unconfirmed')return false;
    throw new Error(data.error||'The checkout status could not be verified.');
  }
  async function checkRecoveredPayment() {
    if(submitting || !pendingPayment)return;
    submitting=true;
    updatePayments();
    try{
      if(!await reconcilePendingCheckout(performance.now())){
        payStatus.textContent='Sale not yet confirmed. Retry this same checkout without collecting again.';
      }
    }catch(error){
      payStatus.textContent=`${error.message} Check or retry this same checkout. Do not collect again.`;
    }finally{
      submitting=false;
      updatePayments();
    }
  }

  async function submitCheckout(){
    if(submitting || terminalCheckout)return;
    const retrying=Boolean(pendingPayment);
    if(!pendingPayment){
      if(saving||checkoutIssue()||!totalsForPayments().valid||(state.quote.billing_mode==='gst'&&!$('#localSupplyConfirmed').checked))return;
      state.draftId ||= newId();
      const payload={id:state.draftId,version:state.draftVersion,outlet_id:root.dataset.outletId,mode:state.mode,
        customer_id:state.customer?.id||'',code:state.couponCode,note:state.orderNote,address:state.mode === 'Delivery' ? nodes.deliveryAddress.value : '',
        table_id:requiresDiningTable() ? state.tableId : null,
        items:[...cart].map(([id,item])=>({id,quantity:item.qty})),quote_fingerprint:state.quote.quote_fingerprint,confirmed:rows.some(row => row.category === 'cash'),local_supply_confirmed:$('#localSupplyConfirmed').checked,
        payments:rows.map(r=>({method_id:r.method_id,category:r.category,name:r.name,amount:decimal(cents(r.amount)),received:r.category==='cash'?decimal(cents(r.received)):'',reference:r.reference,...(r.manualUpi ? {upi_received:true} : {})}))};
      const record={payload,due,rows,cart:[...cart],customer:state.customer};
      try{sessionStorage.setItem(storageKey,JSON.stringify(record));}catch(e){payStatus.textContent='Cannot store a safe retry record. Enable browser session storage before checkout.';return;}
      pendingPayment=record;
    }
    if(referenceCorrection && !totalsForPayments().valid)return;
    const checkoutStarted=performance.now();
    submitting=true;
    setText(payStatus, '');
    updatePayments();
    let sent=false;
    try{
      if(retrying && await reconcilePendingCheckout(checkoutStarted))return;
      if(referenceCorrection){
        const payments=pendingPayment.payload.payments.map((payment,index)=>({
          ...payment,reference:rows[index].reference.trim(),
        }));
        const corrected={...pendingPayment,payload:{...pendingPayment.payload,payments}};
        sessionStorage.setItem(storageKey,JSON.stringify(corrected));
        pendingPayment=corrected;
        referenceCorrection=false;
      }
      const payload=pendingPayment.payload;
      sent=true;
      const {response,data:result}=await checkoutRequest(root.dataset.checkoutUrl,payload);
      if(response.ok && result.ok){
        if(result.id!==payload.id || !result.invoice_number || !result.receipt_url)throw new Error('The sale response could not be verified.');
        finishCheckout(result,checkoutStarted);
        return;
      }
      if(result.already_completed || result.closed_order){
        reviewCheckout(result);
        return;
      }
      if (result.payment_pending === true) {
        referenceCorrection = true;
        payStatus.textContent = 'Waiting for provider settlement. Check the payment reference and retry this checkout.';
        return;
      }
      if((response.status===400&&result.ok===false)||result.safe_to_edit===true){
        restorePendingCart(pendingPayment);clearPending();submitting=false;updatePayments();closeCheckout();refreshQuote();
        notify(`${result.error} No new sale was recorded. Review the order and any money already received.`);return;
      }
      throw new Error(result.error||'Checkout response could not be verified.');
    }catch(error){
      if(sent){
        try{if(await reconcilePendingCheckout(checkoutStarted))return;}catch{}
      }
      payStatus.textContent=`${error.message} Check or retry this same checkout. Do not collect again.`;
    }
    finally{submitting=false;updatePayments();}
  }
  complete.addEventListener('click',submitCheckout);
  // A reload in the same tab restores the exact pending request, not a new sale.
  try{
    const stored=sessionStorage.getItem(storageKey);
    if(stored){pendingPayment=JSON.parse(stored);due=pendingPayment.due;rows=pendingPayment.rows;splitMode=rows.length>1;showOther=true;
      nodes.checkoutAmount.textContent=money(due/100);renderPayments();
      showCheckout();
      checkRecoveredPayment();}
  }catch(e){notify('Unable to read the pending checkout record. Check completed sales before collecting again.');}

  // A modal can be opened from the clear / customer / hold note controls. The demo app
  // keeps these as informative prompts rather than silently pretending to save data.
  mobileCounter.addEventListener('change', e=>{if(!e.matches)closeMobileCart();});
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && !saving && !$('dialog[open]') && !grid.inert &&
        retryProducts.hidden && Date.now() - catalogueLoadedAt >= 30000) loadProducts();
  });
  window.addEventListener('beforeunload',event=>{if(cart.size||pendingPayment){event.preventDefault();event.returnValue='';}});
  const openedTable = new URLSearchParams(location.search).get('table');
  if (!pendingPayment && openedTable && root.dataset.usesTables === 'true' &&
      modeButtons.some(button => button.dataset.orderMode === 'Dine in')) {
    state.tableId = openedTable;
    setOrderMode('Dine in');
  }
  render();
  updatePayments();
})();
