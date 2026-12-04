// Potwierdzenie przed wysłaniem formularza: <button data-confirm="Na pewno?">.
// Zamiast onclick="return confirm(...)" w HTML – CSP (script-src 'self') blokuje skrypty wbudowane w stronę.
document.addEventListener("click", function (event) {
  var button = event.target.closest("[data-confirm]");
  if (button && !window.confirm(button.dataset.confirm)) event.preventDefault();
});
