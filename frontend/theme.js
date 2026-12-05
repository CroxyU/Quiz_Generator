// Тема оформления применяется до отрисовки страницы, чтобы не было вспышки светлой темы.
try {
  var theme = localStorage.getItem('shalfey-theme');
  if (theme === 'dark' || theme === 'light') document.documentElement.setAttribute('data-theme', theme);
} catch (e) { /* localStorage недоступен — остаётся системная тема */ }
