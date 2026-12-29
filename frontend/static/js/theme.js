// Apply the theme on pages that don't load general.js
(() => {
	const data = JSON.parse(localStorage.getItem('inkwell')) || {};
	if (data.theme === 'dark')
		document.querySelector(':root').classList.add('dark-mode');
})();
