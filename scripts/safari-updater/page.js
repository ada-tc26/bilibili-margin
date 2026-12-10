if (window.top === window) {
  const visit = () => chrome.runtime.sendMessage({ margin: 'safari-update-visit' }).catch(() => {});
  void visit();
  chrome.storage.onChanged.addListener((changes, area) => {
    const settings = changes['margin:settings'];
    if (area === 'local' && settings?.oldValue?.enabled === false && settings.newValue?.enabled !== false) {
      void visit();
    }
  });
}
