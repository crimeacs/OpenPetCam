// The calculator runs locally. A blank camera price is unknown, not a free camera.
const costs = document.querySelector('.costs');
const total = costs.querySelector('output');
const dollars = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' });

function updateCost() {
  const inputs = [...costs.querySelectorAll('input')];
  for (const input of inputs) {
    input.setAttribute('aria-invalid', String(!input.validity.valid));
  }
  if (inputs.some(input => !input.validity.valid)) {
    total.textContent = 'Enter a positive amount or zero, with up to two decimal places.';
    return;
  }
  if (inputs.some(input => input.value === '')) {
    total.textContent = 'Enter both prices. Use zero for anything you already have at no extra cost.';
    return;
  }
  const [camera, hosting] = inputs.map(input => Math.round(Number(input.value) * 100));
  const estimate = months => dollars.format((camera + months * hosting) / 100);
  total.textContent = estimate(12) + ' for the first year and ' + estimate(36) + ' for three years, including the camera.';
}

costs.addEventListener('submit', event => event.preventDefault());
costs.addEventListener('input', updateCost);
costs.hidden = false;
updateCost();
