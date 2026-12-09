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
  let quoteVersion = 0;
  let quoteTimer, quoteController, autoTimer, lastSaved='', autoBlocked=false, paymentOpen=false;
  const quoteStatus = $('#quoteStatus');
  const modeButtons = $$('[data-order-mode]', root);
  const requiresDiningTable = () => root.dataset.usesTables === 'true' && state.mode === 'Dine in';
  const orderModeAvailable = () => modeButtons.some(button => button.dataset.orderMode === state.mode);

  const nodes = {
    cart: $('#cartList'), subtotal: $('#cartSubtotal'), tax: $('#cartTax'), discount: $('#cartDiscount'),
    total: $('#cartTotal'), checkout: $('#checkoutButton'), mobileCount: $('#mobileCartCount'),
    mobileTotal: $('#mobileCartTotal'), checkoutAmount: $('#checkoutAmount'), received: $('#amountReceived'),
    checkoutModal: $('#checkoutModal'), orderPanel: $('#posOrderPanel'), customer: $('#posCustomer'), deliveryWrap: $('#deliveryAddressWrap'), deliveryAddress: $('#deliveryAddress'), orderNote: $('#posOrderNote'), noteEditor: $('#orderNoteEditor'), coupon: $('#posCoupon'), transactions: $('#posTransactions tbody'), cashChange: $('#cashChange'), cashChangeValue: $('#cashChangeValue'), table: $('#posTable')
  };

  const getTotals = () => {
    return { ...(state.quote || { subtotal: 0, discount: 0, tax: 0, total: 0 }), qty: [...cart.values()].reduce((sum, item) => sum + item.qty, 0) };
  };

  function refreshQuote() {
    const version = ++quoteVersion;
    clearTimeout(quoteTimer);
    quoteController?.abort();
    state.quote = null;
    $('#smartOffer').hidden=true;
    $('#appliedOffer').hidden=true;
    clearTimeout(autoTimer);
    const modeAvailable = orderModeAvailable();
    quoteStatus.textContent = modeAvailable ? '' : 'The saved order type is disabled. Choose an available order type to continue.';
    render();
    if (!modeAvailable) return;
    const started = performance.now();
    if (cart.size) quoteTimer = setTimeout(() => fetchQuote(version, started), 120);
    else if(state.draftId) { $('#draftStatus').textContent='Previous saved order kept in Saved orders.'; }
  }
  function measureBilling(name, start) {
    performance.clearMeasures(name);
    performance.measure(name, { start, end: performance.now() });
  }
  async function fetchQuote(version, started) {
    quoteController = new AbortController();
    state.quote = null;
    nodes.checkout.disabled = true;
    if (!cart.size) { render(); return; }
    try {
      const response = await fetch($('.pos-page').dataset.quoteUrl, {
        method: 'POST', signal: quoteController.signal, headers: { 'Content-Type': 'application/json', 'X-CSRFToken': $('[name=csrfmiddlewaretoken]').value },
        body: JSON.stringify({ items: [...cart.entries()].map(([id, item]) => ({ id, quantity: item.qty })), code: state.couponCode, customer: state.customer?.phone || "", outlet_id: root.dataset.outletId, mode: state.mode, id: state.draftId })
      });
      const result = await response.json();
      if (version !== quoteVersion) return;
      if (!response.ok || !result.ok) throw new Error(result.error || 'Unable to calculate the bill.');
      state.quote = result;
      for (const line of result.lines || []) {
        const item = cart.get(String(line.item_id));
        if (item) item.price = Number(line.unit_price);
      }
      if (quoteStatus) quoteStatus.textContent = result.stock_error || result.invoice_error || '';
      const offer=result.recommendation;
      $('#smartOffer').hidden=!offer;
      $('#smartOfferText').textContent=offer?`Save ${money(Number(offer.savings))} · ${offer.name}`:'';
      scheduleAutoSave();
      $('#taxMode').textContent = result.inclusive ? '(included)' : '';
      $('#couponHint').textContent = state.couponCode ? 'Coupon applied to this preview.' : 'Enter a private coupon code if provided.';
      render();
      measureBilling('versabill.cart_quote', started);
    } catch (error) {
      if (version !== quoteVersion || error.name === 'AbortError') return;
      if (quoteStatus) quoteStatus.textContent = error.message;
      $('#couponHint').textContent = error.message || 'Unable to calculate the bill.';
      render();
    }
  }

  const render = () => {
    if (!nodes.cart) return;
    const focus = document.activeElement;
    const focusedRow = focus?.closest('[data-cart-id]');
    const control = focus?.matches('.pos-qty-input') ? '.pos-qty-input' :
      focus?.matches('[data-qty-change="-1"]') ? '[data-qty-change="-1"]' :
      focus?.matches('[data-qty-change="1"]') ? '[data-qty-change="1"]' : null;
    if (!cart.size) {
      nodes.cart.innerHTML = '<div class="empty-cart"><span><i class="bi bi-basket2"></i></span><b>Your bill is empty</b><small>Tap an item to add it to the bill.</small></div>';
    } else {
      nodes.cart.innerHTML = [...cart.entries()].map(([id, item]) => `
        <article class="cart-item" data-cart-id="${id}">
          ${item.image && /^https?:\/\//i.test(item.image) ? `<img src="${escapeHtml(item.image)}" alt="" loading="lazy">` : '<span class="pos-cart-placeholder"><i class="bi bi-box-seam"></i></span>'}
          <div class="cart-item-copy"><b>${escapeHtml(item.name)}</b><small>${money(item.price)} each</small>
            <div class="qty-control"><button type="button" data-qty-change="-1" aria-label="Decrease quantity">−</button><input class="pos-qty-input" aria-label="Quantity for ${escapeHtml(item.name)}" type="number" min="${['unit','piece'].includes(item.unit)?1:0.001}" max="10000" step="${['unit','piece'].includes(item.unit)?1:0.001}" value="${item.qty}"><button type="button" data-qty-change="1" aria-label="Increase quantity">+</button></div>
          </div>
          <div class="cart-item-price"><b>${money(item.price * item.qty)}</b><button type="button" data-cart-remove aria-label="Remove item"><i class="bi bi-trash3"></i></button></div>
        </article>`).join('');
    }
    if (control && focusedRow && !nodes.cart.contains(focus)) {
      const nextRow = Array.from(nodes.cart.children).find(row => row.dataset.cartId === focusedRow.dataset.cartId);
      const nextControl = nextRow?.querySelector(control);
      if (nextControl && control === '.pos-qty-input') nextControl.value = focus.value;
      nextControl?.focus({preventScroll: true});
    }
    const totals = getTotals();
    const appliedOffer = $('#appliedOffer');
    appliedOffer.hidden = !(state.quote && state.couponCode && Number(totals.discount) > 0);
    $('#appliedOfferText').textContent = appliedOffer.hidden ? '' : `${state.couponCode} · Save ${money(Number(totals.discount))}`;
    const pending = cart.size && !state.quote;
    $('#billTaxRow').hidden = !state.quote || (Number(totals.tax) === 0 && state.quote.billing_mode !== 'gst');
    $('#billDiscountRow').hidden = !state.quote || Number(totals.discount) === 0;
    $('#billPackagingRow').hidden = !state.quote || Number(totals.packaging || 0) === 0;
    nodes.subtotal.textContent = pending ? '—' : money(totals.subtotal);
    nodes.tax.textContent = pending ? '—' : money(totals.tax);
    $('#cartPackaging').textContent = pending ? '—' : money(totals.packaging || 0);
    nodes.discount.textContent = pending ? '—' : `−${money(totals.discount)}`;
    nodes.total.textContent = pending ? '—' : money(totals.total);
    nodes.mobileCount.textContent = `${cart.size} ${cart.size === 1 ? 'item' : 'items'}`;
    $('#billItemCount').textContent = nodes.mobileCount.textContent;
    const billLocked = saving || Boolean(pendingPayment);
    $('[data-pos-hold]').disabled = !cart.size || !state.quote || billLocked;
    $('[data-demo-action="clear-cart"]').disabled = !cart.size || billLocked;
    for (const card of $$('#productGrid [data-pos-add]')) updateProductQuantity(card);
    nodes.mobileTotal.textContent = pending ? '—' : money(totals.total);
    nodes.checkout.disabled = !pendingPayment && (totals.qty === 0 || saving || pending || autoBlocked);
    nodes.checkout.innerHTML = pendingPayment ? 'Resume payment <i class="bi bi-arrow-right" aria-hidden="true"></i>' :
      !orderModeAvailable() ? 'Select an order type' :
      pending ? 'Calculating total…' :
      totals.qty ? 'Take payment <i class="bi bi-arrow-right" aria-hidden="true"></i>' : 'Add items to continue';
    nodes.mobileCount?.setAttribute('aria-live', 'polite');
  };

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
  const productStatus = $('#productStatus'), productCount = $('#productCount');
  const productMap = new Map();
  let category = 'all', page = 1, layout = root.dataset.defaultLayout || 'grid';
  let searchVersion = 0, searchTimer, searchController, scanBusy = false, identifierMode = false, editId = null;
  let productSearchKey = null;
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
    badge.hidden = !quantity;
    badge.textContent = quantity ? `${quantity} in bill` : '';
    card.classList.toggle('in-bill', Boolean(quantity));
  }
  function productCard(product) {
    const card = document.createElement('button');
    card.type = 'button'; card.className = 'product-card';
    card.dataset.posAdd = ''; card.dataset.id = product.id;
    Object.assign(card.dataset, {name:product.name, category:product.category, categoryName:product.category_name, price:product.price, image:product.image, unit:product.unit,tracked:String(product.tracked),stock:product.stock??''});
    const imgWrap = document.createElement('span'); imgWrap.className = 'product-image';
    const fallback = document.createElement('i'); fallback.className = 'bi bi-box-seam pos-image-fallback';
    imgWrap.append(fallback);
    if (product.image) {
      try { const url = new URL(product.image); if (url.protocol === 'https:' || url.protocol === 'http:') {
        const img = document.createElement('img'); img.alt = ''; img.loading = 'lazy';
        img.addEventListener('error', () => img.remove(), {once:true}); img.src = url.href; imgWrap.append(img);
      }} catch {}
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
    searchController?.abort(); searchController = new AbortController();
    more.hidden = true;
    grid.setAttribute('aria-busy', 'true');
    if (!append) grid.inert = true;
    if (!grid.childElementCount) productStatus.textContent = 'Loading items…';
    const nextPage=append?page+1:1;
    try {
      const url = new URL(root.dataset.productsUrl, location.href);
      url.search = new URLSearchParams({outlet_id:root.dataset.outletId,q:search.value.trim(),category,page:String(nextPage)});
      const response=await fetch(url,{signal:searchController.signal,headers:{Accept:'application/json'}});
      const data=await response.json(); if(version!==searchVersion)return;
      if(!response.ok||!data.ok)throw new Error(data.error||'Unable to load products.');
      const cards = document.createDocumentFragment();
      if (!append) productMap.clear();
      for(const product of data.items){ if(productMap.has(product.id))continue; productMap.set(product.id,product);const item=cart.get(product.id);if(item){item.tracked=product.tracked;item.stock=product.stock===null?0:Number(product.stock);}cards.append(productCard(product)); }
      if (append) grid.append(cards);
      else grid.replaceChildren(cards);
      page=data.page; more.hidden=!data.has_next;
      productStatus.textContent = data.count ? '' : 'No items found. Try another search or category.';
      productCount.textContent=`${data.count} ${data.count === 1 ? 'item' : 'items'}`;
    } catch (error) {
      if (version !== searchVersion || error.name === 'AbortError') return;
      productSearchKey = null;
      if (!append) { grid.replaceChildren(); productMap.clear(); }
      productStatus.textContent = error.message;
      if (append) more.hidden = false;
    } finally {
      if (version === searchVersion) {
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
    productCount.textContent = '';
    productStatus.textContent = grid.childElementCount ? '' : 'Searching…';
    searchTimer = setTimeout(() => loadProducts(false, version), 250);
  }
  search.addEventListener('input',()=>scheduleSearch(false));
  more.addEventListener('click',()=>loadProducts(true));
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
    if(scanBusy)return;scanBusy=true;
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
    }}finally{scanBusy=false;}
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
      item.qty=next;
      if (item.qty <= 0) cart.delete(row.dataset.cartId);
      refreshQuote();
      return;
    }
    if (event.target.closest('[data-cart-remove]')) {
      cart.delete(row.dataset.cartId);
      refreshQuote();
    }
  });

  nodes.cart?.addEventListener('change',event=>{
    if(!event.target.matches('.pos-qty-input'))return;
    const id=event.target.closest('[data-cart-id]').dataset.cartId,item=cart.get(id), value=Number(event.target.value);
    if(!item)return;
    if(!Number.isFinite(value)||value<=0||value>10000||Math.abs(value*1000-Math.round(value*1000))>1e-7||(['unit','piece'].includes(item.unit)&&!Number.isInteger(value))){notify('Enter a valid quantity for this item.');event.target.value=item.qty;return;}
    if(item.tracked&&value>Number(item.stock)&&value>item.qty){notify('Not enough stock available.');event.target.value=item.qty;return;}
    item.qty=value;refreshQuote();
  });
  // Dine-in, takeaway and delivery context.
  const tableRow = $('#posTableRow');
  const tableStatus = $('#posTableStatus');
  const refreshTables = $('#posRefreshTables');
  let tableRequest = 0;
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
      const options = tables.map(table => {
        const occupied = table.status === 'occupied' && table.order_id !== state.draftId;
        const label = `${table.floor} · ${table.name}${occupied ? ' (occupied)' : ''}`;
        const option = new Option(label, String(table.id));
        option.disabled = occupied;
        return option;
      });
      const available = options.some(option => !option.disabled);
      nodes.table.replaceChildren(new Option('Select a table', ''), ...options);
      state.tableId = options.some(option => !option.disabled && option.value === preferred) ? preferred : '';
      nodes.table.value = state.tableId;
      nodes.table.disabled = !available;
      if (!tables.length) tableStatus.textContent = 'No active tables at this outlet. Add a table in Tables.';
      else if (!available) tableStatus.textContent = 'All tables are occupied. Refresh to check again.';
      else if (preferred && !state.tableId) tableStatus.textContent = 'That table is unavailable. Select another table.';
      else tableStatus.textContent = '';
      if (state.tableId !== preferred) refreshQuote();
      else if (state.tableId) scheduleAutoSave();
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
  nodes.table?.addEventListener('change', () => {
    state.tableId = nodes.table.value;
    refreshQuote();
  });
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

  modeButtons.forEach(button => button.addEventListener('click', () => setOrderMode(button.dataset.orderMode)));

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
  document.addEventListener('keydown', event => { if (event.key === 'Escape' && !$('dialog[open], .modal.show')) closeMobileCart(); });

  // Clear order (the shared app.js leaves this action to the POS module).
  document.addEventListener('click', event => {
    const clear = event.target.closest('[data-demo-action="clear-cart"]');
    if (!clear) return;
    if (!cart.size) return window.VersaBill?.toast('Your ticket is already empty.', 'warning');
    if (saving || pendingPayment || !window.confirm('Clear current screen? Previously saved orders remain recoverable.')) return;
    resetTicket();
    window.VersaBill?.toast('Current ticket cleared.', 'warning');
  });

  // Customer lookup, kitchen notes and coupon entry.
  $('[data-demo-action=customer]')?.addEventListener('click', () => {
    openCustomer();
  });
  $('[data-demo-action=order-note]')?.addEventListener('click', () => {
    if (nodes.noteEditor) {
      nodes.noteEditor.hidden = !nodes.noteEditor.hidden;
      if (!nodes.noteEditor.hidden) nodes.orderNote?.focus();
    }
  });
  nodes.orderNote?.addEventListener('input', () => { state.orderNote = nodes.orderNote.value; scheduleAutoSave(); });
  nodes.deliveryAddress?.addEventListener('input',scheduleAutoSave);
  $('#smartApply').onclick=()=>{const offer=state.quote?.recommendation;if(!offer)return;state.couponCode=offer.code;nodes.coupon.value=offer.code;refreshQuote();};
  $('#applyCoupon')?.addEventListener('click', () => { state.couponCode = (nodes.coupon?.value || '').trim().toUpperCase(); refreshQuote(); });
  $('#appliedOfferRemove').addEventListener('click', () => $('#removeCoupon').click());
  $('#removeCoupon')?.addEventListener('click',()=>{state.couponCode='';nodes.coupon.value='';$('#couponHint').textContent='Coupon removed.';refreshQuote();});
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
      return {response, data:await response.json()};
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

  function scheduleAutoSave(){
    clearTimeout(autoTimer);
    if(saving||!cart.size||!state.quote||paymentOpen||pendingPayment||autoBlocked)return;
    if(lastSaved===draftSignature())return;
    $('#draftStatus').textContent='Saving soon…';
    autoTimer=setTimeout(()=>saveTicket('draft',true),1200);
  }
  async function saveTicket(status,automatic=false){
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
    automaticSaveInFlight=automatic;
    // A manual hold owns the cart until it finishes. During autosave only
    // cart edits can continue; checkout, clear, and hold still wait.
    root.inert=!automatic;
    render();
    state.draftId ||= newId();
    const payload=draftPayload(status);
    const signature=draftSignature(payload);
    const epoch=ticketEpoch;
    $('#draftStatus').textContent='Saving…';
    try{
      const result=await request(root.dataset.saveDraftUrl,payload);
      if(epoch!==ticketEpoch || state.draftId!==payload.id)return;
      if(result.id!==payload.id || !result.version)throw new Error('The draft response could not be verified.');
      state.draftVersion=result.version;lastSaved=signature;
      $('#shortOrder').textContent=result.order_number;
      $('#draftStatus').textContent='Saved';
      if(status==='held'){resetTicket();notify('Order held.','success');}
    }catch(e){
      if(epoch!==ticketEpoch || state.draftId!==payload.id)return;
      autoBlocked=true;
      failedDraft={id:payload.id,version:payload.version};
      $('#draftStatus').textContent='Save not confirmed. Recover the latest saved draft before continuing.';
      recoverCurrentDraft.hidden=false;
      notify(e.message);
    }finally{
      saving=false;
      automaticSaveInFlight=false;
      root.inert=false;
      render();
      if(automatic) scheduleAutoSave();
    }
  }
  $$('[data-pos-hold]').forEach(b=>b.addEventListener('click',()=>saveTicket('held')));
  function applyRecoveredDraft(t) {
    resetTicket();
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
    for(const i of t.items)cart.set(i.id,{...i,price:Number(i.price),qty:Number(i.qty)});
    const mode={walk_in:'Walk-in',dine_in:'Dine in',takeaway:'Takeaway',delivery:'Delivery'}[t.mode];
    setOrderMode(mode);
    lastSaved=draftSignature();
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
      if(!window.confirm('Replace unsaved edits with the latest saved version?'))return;
      applyRecoveredDraft(order);
      $('#draftStatus').textContent='Latest saved draft recovered.';
    }catch(error){
      if(!stillCurrent())return;
      if(error.status===404 && !failed.version) {
        // Reuse the ID. If the original request still commits first, the
        // create/version check prevents this tab from overwriting it.
        autoBlocked=false;
        failedDraft=null;
        recoverCurrentDraft.hidden=true;
        scheduleAutoSave();
      }else notify(error.message);
    }finally{
      recoverCurrentDraft.disabled=false;
    }
  });

  async function listDrafts(){const host=$('#draftResults');host.textContent='Loading…';try{const data=await request(root.dataset.draftsUrl);host.replaceChildren();for(const o of data.orders){const row=document.createElement('div');row.className='pos-recovery-row';const label=document.createElement('span');label.textContent=`${o.order_number} · ${o.business_date||"Previous sale"} · ${o.customer} · ${o.currency} ${o.total}`;const b=document.createElement('button');b.type='button';b.className='btn btn-primary-soft';b.textContent='Recover';b.onclick=async()=>{if(cart.size)return notify('Save and hold or clear the current ticket first.');b.disabled=true;const epoch=ticketEpoch;try{const r=await request(root.dataset.recoverUrl,null,{id:o.id});const t=r.order;if(cart.size||epoch!==ticketEpoch||t.id!==o.id)return;applyRecoveredDraft(t);draftDialog.close();}catch(e){notify(e.message);}finally{b.disabled=false;}};const cancel=document.createElement('button');cancel.type='button';cancel.className='btn btn-light-soft';cancel.textContent='Cancel order';cancel.onclick=async()=>{if(!confirm('Cancel this saved order?'))return;cancel.disabled=true;try{await request(root.dataset.cancelDraftUrl,{id:o.id,version:o.version});await listDrafts();}catch(e){notify(e.message);cancel.disabled=false;}};row.append(label,b,cancel);host.append(row);}if(!data.orders.length)host.textContent='No saved orders.';}catch(e){host.textContent=e.message;}}
  $('#resumeTicket').onclick=()=>{draftDialog.showModal();listDrafts();};
  function resetTicket() {
    clearTimeout(autoTimer);lastSaved='';autoBlocked=false;failedDraft=null;recoverCurrentDraft.hidden=true;$('#shortOrder').textContent='New';$('#draftStatus').textContent='';
    scanQueue.length=0; ticketEpoch++;
    cart.clear(); state.couponCode=''; state.orderNote='';state.customer=null;state.draftId=null;state.draftVersion='';state.tableId='';
    [nodes.customer,nodes.coupon,nodes.orderNote,nodes.deliveryAddress,nodes.table].forEach(n=>{if(n)n.value='';});
    setOrderMode('Walk-in');
  }

  // Counter checkout: keep the exact submitted payload for safe retry after an uncertain response.
  const checkout = nodes.checkoutModal;
  const payRows = $('#paymentRows'), payStatus = $('#paymentStatus'), complete = $('#completePayment');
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
    $('#splitToggle').disabled=!!pendingPayment||submitting||due===0||!availablePayButtons.length;
    $('#extraMethods').disabled=!!pendingPayment||submitting;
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
    const issue = pendingPayment ? '' : checkoutIssue();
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
    complete.textContent = submitting ? 'Recording…' : pendingPayment ? 'Retry same checkout' : completeLabel;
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
    if(button.hasAttribute('data-pay-unavailable')||pendingPayment||submitting||(splitMode&&rows.length>=10)||due===0)return;
    if(!splitMode)rows=[];
    const remaining=Math.max(0,due-totalsForPayments().paid);
    const value=decimal(remaining);
    rows.push({method_id:button.dataset.payId,name:button.dataset.payMethod,category:button.dataset.payCategory,manualUpi:button.dataset.manualUpi === 'true',amount:value,received:value,reference:''});
    renderPayments();
  }
  payButtons.forEach(b=>b.addEventListener('click',()=>addPayment(b)));
  $('#localSupplyConfirmed').addEventListener('change',updatePayments);
  function showCheckout() {
    if (checkout.open) return;
    paymentOpen = true;
    clearTimeout(autoTimer);
    closeMobileCart();
    checkout.showModal();
  }
  function closeCheckout() {
    if (!pendingPayment && !submitting) checkout.close();
  }
  for (const button of $$('[data-close-checkout]', checkout)) button.addEventListener('click', closeCheckout);
  checkout.addEventListener('cancel', event => { if (pendingPayment || submitting) event.preventDefault(); });
  checkout.addEventListener('close', () => { paymentOpen = false; scheduleAutoSave(); });
  function openCheckout(){
    if (pendingPayment) { showCheckout(); return; }
    if (saving || !cart.size || !state.quote) return notify('Wait for the current bill to finish calculating.');
    const issue = checkoutIssue();
    $('#localSupplyWrap').hidden = state.quote.billing_mode !== 'gst' || !!issue;
    due = cents(state.quote.total);
    if (!issue) state.draftId ||= newId();
    splitMode = false;
    showOther = !payButtons.some(button => button.dataset.payCategory in priority);
    nodes.checkoutAmount.textContent = Number.isSafeInteger(due) ? money(due / 100) : '—';
    rows = [];
    $('#localSupplyConfirmed').checked = false;
    payStatus.textContent = issue;
    if (!issue && due > 0 && availablePayButtons.length) addPayment(availablePayButtons[0]);
    else renderPayments();
    showCheckout();
  }
  nodes.checkout.addEventListener('click',openCheckout);
  function clearPending(){
    sessionStorage.removeItem(storageKey);
    pendingPayment=null;
    referenceCorrection=false;
    terminalCheckout=false;
    recordedSaleLink.hidden=true;
    acknowledgeCheckout.hidden=true;
  }
  acknowledgeCheckout.addEventListener('click',()=>{
    if(!terminalCheckout || !window.confirm('Has the payment been reconciled? Close this checkout only after reviewing the money received.'))return;
    clearPending();
    resetTicket();
    closeCheckout();
  });
  function restorePendingCart(record){
    if(cart.size||!record.cart)return;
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
    $('#saleSuccessText').textContent=`Order ${result.order_number} · Total ${money(Number(result.total))} · Change ${money(Number(result.change))}`;
    closeCheckout();
    $('#posSaleSuccess').showModal();
    window.mintyPosPrinting?.afterCheckout(result);
    notify('Sale recorded successfully.','success');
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
    payStatus.textContent='Checking the original checkout. Do not collect again.';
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
      if(checkoutIssue()||!totalsForPayments().valid||(state.quote.billing_mode==='gst'&&!$('#localSupplyConfirmed').checked))return;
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
      payStatus.textContent='Recording sale. Do not collect the payment again.';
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
  $('#completedSales').onclick=async()=>{const dialog=$('#posCompletedDialog'),host=$('#completedResults');dialog.showModal();host.textContent='Loading…';try{const data=await request(root.dataset.completedUrl);host.replaceChildren();for(const order of data.orders){const row=document.createElement('div');row.className='pos-recovery-row';const label=document.createElement('span');label.textContent=`${order.order_number} · ${order.currency} ${order.total} · ${new Date(order.completed_at).toLocaleString()} · ${order.payments.map(p=>`${p.method} ${p.amount}`).join(', ')} · Change ${order.change}`;const link=document.createElement('a');link.href=order.receipt_url;link.target='_blank';link.rel='noopener';link.className='btn btn-light-soft';link.textContent=order.invoice_number||'Legacy receipt';row.append(label,link);window.mintyPosPrinting?.addCompletedSaleAction(order, row);host.append(row);}if(!data.orders.length)host.textContent='No completed sales.';}catch(e){host.textContent=e.message;}};

  // A modal can be opened from the clear / customer / hold note controls. The demo app
  // keeps these as informative prompts rather than silently pretending to save data.
  window.matchMedia('(max-width: 900px)').addEventListener('change', e=>{if(!e.matches)closeMobileCart();});
  document.addEventListener('visibilitychange',()=>{if(!document.hidden&&!paymentOpen&&!saving)loadProducts();});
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
