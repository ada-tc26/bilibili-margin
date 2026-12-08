(() => {
  const hosts = new Set(['www.bilibili.com', 'search.bilibili.com', 'space.bilibili.com',
    't.bilibili.com', 'message.bilibili.com', 'live.bilibili.com']);
  const key = 'margin:safari-update-visit';
  let checking = false;

  async function notify() {
    const now = new Date();
    const day = [now.getFullYear(), now.getMonth() + 1, now.getDate()].join('-');
    const state = await chrome.storage.local.get([key, 'margin:settings']);
    if (state[key] === day || state['margin:settings']?.enabled === false) return;
    const response = await browser.runtime.sendNativeMessage('local.margin.safari', { action: 'visit' });
    if (response?.ok) await chrome.storage.local.set({ [key]: day });
  }

  chrome.runtime.onMessage.addListener((message, sender) => {
    if (message?.margin !== 'safari-update-visit' || sender.id !== chrome.runtime.id ||
        sender.frameId !== 0 || !sender.tab || !sender.url || checking) return;
    const url = new URL(sender.url);
    if (url.protocol !== 'https:' || url.port || !hosts.has(url.hostname)) return;
    checking = true;
    void notify().catch(() => {}).finally(() => { checking = false; });
  });
})();
