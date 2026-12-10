(() => {
  const hosts = new Set(['www.bilibili.com', 'search.bilibili.com', 'space.bilibili.com',
    't.bilibili.com', 'message.bilibili.com', 'live.bilibili.com']);
  async function notify() {
    const state = await chrome.storage.local.get('margin:settings');
    if (state['margin:settings']?.enabled === false) return;
    await browser.runtime.sendNativeMessage('local.margin.safari', { action: 'visit' });
  }

  chrome.runtime.onMessage.addListener((message, sender, reply) => {
    if (message?.margin !== 'safari-update-visit' || sender.id !== chrome.runtime.id ||
        sender.frameId !== 0 || !sender.tab || !sender.url) return;
    const url = new URL(sender.url);
    if (url.protocol !== 'https:' || url.port || !hosts.has(url.hostname)) return;
    void notify().then(() => reply(), () => reply());
    return true;
  });
})();
