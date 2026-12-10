(() => {
  const reminder = document.getElementById('cycle');
  if (!reminder) return;
  reminder.hidden = true;
  const status = document.createElement('p');
  status.className = 'cycle';
  status.setAttribute('role', 'status');
  reminder.after(status);
  status.textContent = '正在读取 Safari 自动更新状态…';

  const send = message => browser.runtime.sendNativeMessage('local.margin.safari', message);

  function paint(response) {
    if (!response?.ok) throw new Error('Updater unavailable');
    const download = document.getElementById('upd');
    if (download) download.style.display = 'none';
    if (response.pending) {
      status.textContent = 'Safari 自动更新：正在安装新版';
    } else if (response.state === 'error') {
      status.textContent = 'Safari 自动更新：上次更新失败，下次打开 B 站时重试';
    } else if (response.state === 'building') {
      status.textContent = 'Safari 自动更新：正在构建新版';
    } else if (response.state === 'checking') {
      status.textContent = 'Safari 自动更新：正在检查新版';
    } else {
      status.textContent = 'Safari 自动更新：打开 B 站时检查';
    }
  }

  send({ action: 'status' }).then(response => {
    paint(response);
  }).catch(() => {
    status.textContent = 'Safari 自动更新：后台服务未连接';
  });
})();
