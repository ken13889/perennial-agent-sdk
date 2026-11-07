// Kiosk Shop client (seed).
// TODO: implement catalog loading, filters/sorting, cart state, pricing mirror,
// discount form, checkout POST, and confirmation UI.

const state = {
  products: [],
  cart: {},
};

function formatMoney(value) {
  return new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" }).format(value);
}

async function loadProducts() {
  const response = await fetch("api/products");
  state.products = await response.json();
  document.getElementById("result-count").textContent = `${state.products.length} products`;
}

loadProducts().catch((error) => {
  document.getElementById("result-count").textContent = `Unable to load catalog: ${error.message}`;
});
