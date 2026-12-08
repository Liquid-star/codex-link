'use strict';
document.getElementById('login-form').addEventListener('submit', async event => {
  event.preventDefault();
  const field = document.getElementById('connection-code');
  const error = document.getElementById('login-error');
  const parts = field.value.trim().split('.');
  if (parts.length !== 2) { error.textContent = '请粘贴完整的一次性连接码。'; return; }
  try {
    const response = await fetch('/api/open', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ticket: parts[0], instance: parts[1]}), credentials: 'same-origin'});
    if (!response.ok) { const data = await response.json(); throw Error(data.message || '连接校验失败'); }
    field.value = '';
    location.replace('/');
  } catch (failure) { error.textContent = failure.message || '连接失败，请重新连接'; }
});
