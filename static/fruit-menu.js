// Menu „Wybierz owoc” w nagłówku. Wartość opcji to sam slug, a adres zaczyna się od stałej ścieżki,
// więc treść strony nie może przekierować poza serwis ani uruchomić adresu javascript:.
(function () {
  var menu = document.getElementById("fruit-menu");
  if (!menu) return;
  menu.addEventListener("change", function () {
    if (menu.value) location.href = "/owoc/" + encodeURIComponent(menu.value) + "/";
  });
})();
