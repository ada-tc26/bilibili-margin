if (window.top === window) {
  chrome.runtime.sendMessage({ margin: 'safari-update-visit' }).catch(() => {});
}
