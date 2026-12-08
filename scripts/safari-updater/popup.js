(() => {
  const reminder = document.getElementById('cycle');
  if (!reminder) return;
  reminder.hidden = true;
  const status = document.createElement('p');
  status.className = 'cycle';
  status.setAttribute('role', 'status');
  reminder.after(status);
  status.textContent = '正在读取 Safari 自动更新状态…';

  const labels = new Map([[5, '5 分钟'], [15, '15 分钟'], [30, '30 分钟'], [60, '1 小时'], [360, '6 小时'], [1440, '24 小时']]);
  const send = message => browser.runtime.sendNativeMessage('local.margin.safari', message);

  function paint(response) {
    if (!response?.ok) throw new Error('Updater unavailable');
    const download = document.getElementById('upd');
    if (download) download.style.display = 'none';
    if (response.pending) {
      status.textContent = 'Safari 自动更新：新版已就绪，退出 Safari 后安装';
    } else if (response.state === 'error') {
      status.textContent = 'Safari 自动更新：上次检查失败，会自动重试';
    } else if (response.state === 'building') {
      status.textContent = 'Safari 自动更新：正在构建新版';
    } else if (response.state === 'checking') {
      status.textContent = 'Safari 自动更新：正在检查新版';
    } else {
      status.textContent = `Safari 自动更新：每 ${labels.get(response.minutes) ?? '15 分钟'}检查一次`;
    }
  }

  send({ action: 'status' }).then(response => {
    paint(response);
    if (!Array.isArray(response.intervals) || !response.intervals.includes(response.minutes)) return;
    const label = document.createElement('label');
    label.className = 'row';
    label.textContent = '更新检查频率';
    const select = document.createElement('select');
    for (const minutes of response.intervals) {
      const option = document.createElement('option');
      option.value = String(minutes);
      option.textContent = labels.get(minutes) || `${minutes} 分钟`;
      select.append(option);
    }
    let saved = String(response.minutes);
    select.value = saved;
    label.append(select);
    status.after(label);
    select.addEventListener('change', async () => {
      select.disabled = true;
      try {
        const result = await send({ action: 'interval', minutes: select.value });
        paint(result);
        saved = String(result.minutes);
      } catch {
        status.textContent = 'Safari 自动更新：频率保存失败，请重试';
      } finally {
        select.value = saved;
        select.disabled = false;
      }
    });
  }).catch(() => {
    status.textContent = 'Safari 自动更新：后台服务未连接';
  });
})();
