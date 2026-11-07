// Kiosk Shop client. Pricing mirrors shop/pricing.py; the server re-prices on checkout.
const TAX_RATE = 0.0825;
const FREE_SHIPPING_THRESHOLD = 75.0;
const SHIPPING_FEE = 6.95;
const DISCOUNTS = { SAVE10: 0.1, KIOSK5: 0.05 };
const CART_KEY = "kiosk-shop-cart-v1";
const CODE_KEY = "kiosk-shop-code-v1";

const state = {
  products: [],
  byId: new Map(),
  cart: new Map(),
  code: null,
  search: "",
  category: "all",
  sort: "featured",
};

const el = (id) => document.getElementById(id);
const money = (value) => new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" }).format(roundMoney(value));

function roundMoney(value) {
  return Math.round((Number(value) + 1e-9) * 100) / 100;
}

function saveCart() {
  const plain = Object.fromEntries(state.cart.entries());
  localStorage.setItem(CART_KEY, JSON.stringify(plain));
  if (state.code) localStorage.setItem(CODE_KEY, state.code);
  else localStorage.removeItem(CODE_KEY);
}

function loadCart() {
  try {
    const raw = JSON.parse(localStorage.getItem(CART_KEY) || "{}");
    for (const [pid, qty] of Object.entries(raw)) {
      if (Number.isInteger(qty) && qty > 0) state.cart.set(pid, Math.min(qty, 99));
    }
    const code = (localStorage.getItem(CODE_KEY) || "").trim().toUpperCase();
    if (DISCOUNTS[code]) state.code = code;
  } catch {
    state.cart.clear();
  }
}

function priceCart() {
  const lines = [];
  let subtotal = 0;
  let itemCount = 0;
  for (const [pid, quantity] of state.cart) {
    const product = state.byId.get(pid);
    if (!product) continue;
    const qty = Math.min(quantity, product.stock, 99);
    if (qty <= 0) continue;
    const lineTotal = roundMoney(product.price * qty);
    subtotal += lineTotal;
    itemCount += qty;
    lines.push({ ...product, quantity: qty, lineTotal });
  }
  subtotal = roundMoney(subtotal);
  const rate = state.code && DISCOUNTS[state.code] ? DISCOUNTS[state.code] : 0;
  const discount = roundMoney(subtotal * rate);
  const discountedSubtotal = roundMoney(subtotal - discount);
  const shipping = lines.length === 0 || discountedSubtotal >= FREE_SHIPPING_THRESHOLD ? 0 : SHIPPING_FEE;
  const tax = roundMoney(discountedSubtotal * TAX_RATE);
  return {
    lines,
    itemCount,
    subtotal,
    discount,
    discountedSubtotal,
    shipping: roundMoney(shipping),
    tax,
    total: roundMoney(discountedSubtotal + shipping + tax),
  };
}

function toast(message) {
  const node = el("toast");
  node.textContent = message;
  node.classList.add("show");
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => node.classList.remove("show"), 2200);
}

function filteredProducts() {
  const needle = state.search.trim().toLowerCase();
  let rows = state.products.filter((p) => {
    if (state.category !== "all" && p.category !== state.category) return false;
    if (!needle) return true;
    return [p.name, p.category, p.description, ...(p.tags || [])].join(" ").toLowerCase().includes(needle);
  });
  if (state.sort === "price-asc") rows.sort((a, b) => a.price - b.price);
  else if (state.sort === "price-desc") rows.sort((a, b) => b.price - a.price);
  else if (state.sort === "rating") rows.sort((a, b) => b.rating - a.rating);
  else rows.sort((a, b) => (b.featured || 0) - (a.featured || 0) || a.name.localeCompare(b.name));
  return rows;
}

function renderCatalog() {
  const grid = el("product-grid");
  const rows = filteredProducts();
  grid.replaceChildren();
  el("empty-state").hidden = rows.length > 0;
  el("result-count").textContent = `${rows.length} of ${state.products.length} products`;

  for (const product of rows) {
    const card = document.createElement("article");
    card.className = "product-card";
    card.dataset.outOfStock = String(product.stock <= 0);
    card.innerHTML = `
      <div class="product-art" aria-hidden="true">${product.image}</div>
      <div class="product-top">
        <h3 class="product-name"></h3>
        <span class="product-price">${money(product.price)}</span>
      </div>
      <div class="product-meta"><span class="cat"></span><span>★ ${product.rating.toFixed(1)}</span></div>
      <div class="chips"></div>
      <p class="product-description"></p>
      <div class="product-meta"><span class="stock"></span><button class="button add" type="button">Add to cart</button></div>
    `;
    card.querySelector(".product-name").textContent = product.name;
    card.querySelector(".cat").textContent = product.category;
    card.querySelector(".product-description").textContent = product.description;
    card.querySelector(".stock").textContent = product.stock > 0 ? `${product.stock} in stock` : "Sold out";
    const chips = card.querySelector(".chips");
    for (const tag of (product.tags || []).slice(0, 3)) {
      const chip = document.createElement("span");
      chip.className = "chip";
      chip.textContent = tag;
      chips.append(chip);
    }
    const add = card.querySelector(".add");
    add.disabled = product.stock <= 0;
    add.addEventListener("click", () => addToCart(product));
    grid.append(card);
  }
}

function renderCategories() {
  const select = el("category");
  const categories = [...new Set(state.products.map((p) => p.category))].sort();
  for (const category of categories) {
    const option = document.createElement("option");
    option.value = category;
    option.textContent = category;
    select.append(option);
  }
}

function addToCart(product) {
  const current = state.cart.get(product.id) || 0;
  if (product.stock <= 0) return toast("That product is sold out.");
  if (current >= product.stock) return toast(`Only ${product.stock} in stock.`);
  state.cart.set(product.id, Math.min(current + 1, product.stock, 99));
  saveCart();
  renderCart();
  toast(`${product.name} added.`);
}

function changeQuantity(pid, delta) {
  const product = state.byId.get(pid);
  if (!product) return;
  const next = Math.min((state.cart.get(pid) || 0) + delta, product.stock, 99);
  if (next <= 0) state.cart.delete(pid);
  else state.cart.set(pid, next);
  saveCart();
  renderCart();
}

function renderCart() {
  const cart = priceCart();
  el("cart-count").textContent = String(cart.itemCount);
  el("cart-empty").hidden = cart.lines.length > 0;
  el("cart-body").hidden = cart.lines.length === 0;

  const list = el("cart-lines");
  list.replaceChildren();
  for (const line of cart.lines) {
    const item = document.createElement("li");
    item.className = "cart-line";
    item.innerHTML = `
      <div><div class="cart-line-name"></div><div class="cart-line-price"></div></div>
      <div class="line-total"></div>
      <div class="quantity">
        <button type="button" class="dec" aria-label="Decrease quantity">−</button>
        <output aria-label="Quantity">${line.quantity}</output>
        <button type="button" class="inc" aria-label="Increase quantity">+</button>
      </div>
      <button type="button" class="remove-line">Remove</button>
    `;
    item.querySelector(".cart-line-name").textContent = `${line.image} ${line.name}`;
    item.querySelector(".cart-line-price").textContent = `${money(line.price)} each`;
    item.querySelector(".line-total").textContent = money(line.lineTotal);
    item.querySelector(".dec").addEventListener("click", () => changeQuantity(line.id, -1));
    item.querySelector(".inc").addEventListener("click", () => changeQuantity(line.id, 1));
    item.querySelector(".remove-line").addEventListener("click", () => {
      state.cart.delete(line.id);
      saveCart();
      renderCart();
    });
    list.append(item);
  }

  el("total-subtotal").textContent = money(cart.subtotal);
  el("total-discount").textContent = "−" + money(cart.discount);
  el("total-shipping").textContent = money(cart.shipping);
  el("total-tax").textContent = money(cart.tax);
  el("total-grand").textContent = money(cart.total);
  el("discount-note").textContent = state.code
    ? `${state.code} applied (${Math.round(DISCOUNTS[state.code] * 100)}% off merchandise).`
    : "Codes: SAVE10 (10%) or KIOSK5 (5%).";
  if (state.code) el("discount-code").value = state.code;
}

function openCart(open) {
  el("cart-panel").classList.toggle("open", open);
  el("cart-panel").setAttribute("aria-hidden", String(!open));
  el("cart-toggle").setAttribute("aria-expanded", String(open));
  el("scrim").hidden = !open;
}

async function submitCheckout(event) {
  event.preventDefault();
  const cart = priceCart();
  const button = el("checkout-button");
  const error = el("checkout-error");
  error.hidden = true;
  if (!cart.lines.length) {
    error.textContent = "Your cart is empty.";
    error.hidden = false;
    return;
  }
  button.disabled = true;
  try {
    const response = await fetch("api/checkout", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        items: cart.lines.map((line) => ({ product_id: line.id, quantity: line.quantity })),
        code: state.code,
        customer: {
          name: el("customer-name").value,
          email: el("customer-email").value,
          address: el("customer-address").value,
        },
      }),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "Checkout failed");
    el("confirmation-id").textContent = data.order_id;
    el("confirmation-total").textContent = `Total charged in demo: ${money(data.total)}`;
    el("confirmation").showModal();
    state.cart.clear();
    state.code = null;
    saveCart();
    el("discount-code").value = "";
    renderCart();
    openCart(false);
  } catch (failure) {
    error.textContent = failure.message;
    error.hidden = false;
  } finally {
    button.disabled = false;
  }
}

function wireEvents() {
  el("search").addEventListener("input", (event) => {
    state.search = event.target.value;
    renderCatalog();
  });
  el("category").addEventListener("change", (event) => {
    state.category = event.target.value;
    renderCatalog();
  });
  el("sort").addEventListener("change", (event) => {
    state.sort = event.target.value;
    renderCatalog();
  });
  el("cart-toggle").addEventListener("click", () => openCart(true));
  el("cart-close").addEventListener("click", () => openCart(false));
  el("scrim").addEventListener("click", () => openCart(false));
  el("discount-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const code = el("discount-code").value.trim().toUpperCase();
    if (!code) {
      state.code = null;
      saveCart();
      renderCart();
      return;
    }
    if (!DISCOUNTS[code]) {
      toast("That code is not valid.");
      return;
    }
    state.code = code;
    saveCart();
    renderCart();
    toast(`${code} applied.`);
  });
  el("checkout-form").addEventListener("submit", submitCheckout);
  el("confirmation-close").addEventListener("click", () => el("confirmation").close());
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") openCart(false);
  });
}

async function boot() {
  try {
    const response = await fetch("api/products");
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    state.products = await response.json();
    state.byId = new Map(state.products.map((p) => [p.id, p]));
    for (const [pid, qty] of [...state.cart]) {
      const product = state.byId.get(pid);
      if (!product) state.cart.delete(pid);
      else state.cart.set(pid, Math.min(qty, product.stock, 99));
    }
    renderCategories();
    renderCatalog();
    renderCart();
  } catch (failure) {
    el("result-count").textContent = `Unable to load catalog: ${failure.message}`;
  }
}

loadCart();
wireEvents();
boot();
