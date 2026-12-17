// Mockup only: ?theme=dark|light picks the theme, as the pane or try link asks.
document.documentElement.dataset.theme = new URLSearchParams(location.search).get('theme') === 'dark' ? 'dark' : 'light'
