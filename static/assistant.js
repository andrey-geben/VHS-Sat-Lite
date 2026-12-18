(function () {
  'use strict';
  const bootNode = document.getElementById('ai-bootstrap');
  if (!bootNode) return;
  const boot = JSON.parse(bootNode.textContent);
  const state = {
    settings: boot.settings, providers: boot.providers, presets: boot.presets,
    audit: boot.audit || [], backups: boot.backups || [], mode: 'local', busy: false,
  };
  const $ = (id) => document.getElementById(id);
  const csrf = document.querySelector('meta[name="csrf-token"]').content;
  const messagesEl = $('ai-messages');
  const form = $('ai-form');
  const input = $('ai-input');
  const sendBtn = $('ai-send');
  const modeLocal = $('ai-mode-local');
  const modeModel = $('ai-mode-model');
  const settingsStatus = $('ai-settings-status');

  async function api(url, options) {
    options = options || {};
    const headers = Object.assign({'Accept': 'application/json'}, options.headers || {});
    if (options.body) headers['Content-Type'] = 'application/json';
    if ((options.method || 'GET') !== 'GET') headers['X-CSRF-Token'] = csrf;
    let response;
    try {
      response = await fetch(url, {method: options.method || 'GET', headers, body: options.body,
        credentials: 'same-origin', cache: 'no-store'});
    } catch (err) {
      throw new Error('Нет связи с сервером VHS-Sat. Он перезапускается или недоступен.');
    }
    let data = {};
    try { data = await response.json(); } catch (_err) { /* non-JSON proxy error */ }
    if (!response.ok) throw new Error(data.error || data.message || ('HTTP ' + response.status));
    return data;
  }

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function labelFor(role) {
    return {assistant: 'AI‑инженер', user: 'Вы', error: 'Ошибка'}[role] || role;
  }

  function appendSteps(bubble, steps) {
    if (!steps || !steps.length) return;
    const details = el('details', 'ai-steps');
    details.open = steps.some(s => !s.ok || (s.changed && s.changed.length) || s.restart_required);
    details.appendChild(el('summary', '', 'Инструменты: ' + steps.length + ' шаг(ов)'));
    const list = el('div', 'ai-steps-list');
    steps.forEach(step => {
      const row = el('div', 'ai-step ' + (step.ok ? 'ok' : 'bad'));
      row.appendChild(el('span', 'ai-step-mark', step.ok ? '✓' : '×'));
      row.appendChild(el('span', 'ai-step-tool', step.tool || 'tool'));
      row.appendChild(el('span', 'ai-step-summary', step.summary || ''));
      list.appendChild(row);
    });
    details.appendChild(list);
    bubble.appendChild(details);
  }

  function appendMeta(bubble, meta) {
    const tags = el('div', 'ai-msg-meta');
    if (meta.mode === 'local') tags.appendChild(el('span', 'ai-tag', 'локальная диагностика · без сети'));
    if (meta.mode === 'model') {
      tags.appendChild(el('span', 'ai-tag ok', 'модель: ' + (meta.model || '—')));
      tags.appendChild(el('span', 'ai-tag', meta.write_tools ? 'доступ к изменениям' : 'только чтение'));
    }
    if (meta.changed && meta.changed.length) tags.appendChild(el('span', 'ai-tag ok', 'изменено файлов: ' + meta.changed.length));
    (meta.backup_ids || []).forEach(id => {
      if (id) tags.appendChild(el('span', 'ai-tag', 'бэкап ' + id));
    });
    if (meta.restart_scheduled) tags.appendChild(el('span', 'ai-tag ok', 'сервис перезапускается'));
    if (tags.children.length) bubble.appendChild(tags);
  }

  function scrollMessages() {
    messagesEl.scrollTop = messagesEl.scrollHeight;
  }

  function addMessage(role, text, meta) {
    meta = meta || {};
    const row = el('div', 'ai-msg ' + role);
    row.appendChild(el('div', 'ai-msg-avatar', role === 'user' ? 'ВЫ' : 'AI'));
    const content = el('div', 'ai-msg-content');
    content.appendChild(el('div', 'ai-msg-label', labelFor(role)));
    const bubble = el('div', 'ai-msg-bubble');
    bubble.appendChild(el('pre', 'ai-msg-body', text || ''));
    if (role === 'assistant' || role === 'error') {
      appendSteps(bubble, meta.steps);
      if (role === 'assistant') appendMeta(bubble, meta);
    }
    content.appendChild(bubble);
    row.appendChild(content);
    messagesEl.appendChild(row);
    scrollMessages();
    return row;
  }

  function addTyping() {
    const row = el('div', 'ai-msg assistant');
    row.id = 'ai-typing';
    row.appendChild(el('div', 'ai-msg-avatar', 'AI'));
    const content = el('div', 'ai-msg-content');
    content.appendChild(el('div', 'ai-msg-label', 'AI‑инженер думает…'));
    const bubble = el('div', 'ai-msg-bubble');
    const dots = el('div', 'ai-typing');
    for (let i = 0; i < 3; i++) dots.appendChild(el('span'));
    bubble.appendChild(dots);
    content.appendChild(bubble);
    row.appendChild(content);
    messagesEl.appendChild(row);
    scrollMessages();
    return row;
  }

  function updateModeUi() {
    const isModel = state.mode === 'model';
    modeLocal.classList.toggle('is-active', !isModel);
    modeModel.classList.toggle('is-active', isModel);
    modeLocal.setAttribute('aria-pressed', String(!isModel));
    modeModel.setAttribute('aria-pressed', String(isModel));
    const hint = state.settings.allow_changes
      ? 'Модель + инструменты: чтение, правки кода/настроек, тесты, откат.'
      : 'Модель + инструменты только для чтения и диагностики.';
    $('ai-composer-hint').textContent = isModel ? hint : 'Локальная диагностика обращается только к этому серверу.';
    $('ai-send-text').textContent = isModel ? 'Выполнить' : 'Спросить';
    input.placeholder = isModel
      ? 'Опишите задачу: проверь логи, исправь ошибку, измени настройку…'
      : 'Например: проверь систему и объясни, почему каналы не запускаются…';
  }

  function updateSettingsUi() {
    const s = state.settings;
    const connected = !!s.configured;
    const changes = !!(s.configured && s.allow_changes);
    modeModel.disabled = !connected;
    $('ai-mode-model-hint').textContent = connected ? s.model : 'подключите модель';
    const hero = $('ai-hero-status');
    hero.classList.toggle('is-model', connected);
    $('ai-hero-status-text').textContent = connected
      ? (changes ? 'Модель · код и настройки' : 'Модель · только чтение')
      : 'Локальный режим без модели';
    const pill = $('ai-settings-state');
    pill.textContent = connected ? (changes ? 'изменения разрешены' : 'только чтение') : 'локально';
    pill.className = 'ai-state-pill ' + (connected ? (changes ? 'on' : 'readonly') : '');
    $('ai-settings-summary').textContent = connected
      ? 'Подключена модель ' + s.model + ' (' + s.provider_label + '). ' +
        (changes ? 'Модель может изменять код и настройки с бэкапом, проверкой и аудитом.'
          : 'Модель работает только для чтения и диагностики. Чтобы разрешить изменения, включите соответствующий пункт ниже.')
      : 'Модель не подключена. Доступны все локальные диагностики — без API-ключа и передачи данных наружу.';
    if (!connected && state.mode === 'model') {
      state.mode = 'local';
    }
    updateModeUi();
  }

  function fillSettingsForm() {
    const s = state.settings;
    $('ai-provider').value = s.provider || 'openai';
    $('ai-base-url').value = s.base_url || '';
    $('ai-model').value = s.model || '';
    $('ai-enabled').checked = !!s.enabled;
    $('ai-allow-changes').checked = !!s.allow_changes;
    $('ai-max-tokens').value = s.max_tokens;
    $('ai-temperature').value = s.temperature;
    $('ai-timeout').value = s.timeout_sec;
    $('ai-max-rounds').value = s.max_tool_rounds;
    $('ai-api-key').value = '';
    $('ai-api-key').placeholder = s.has_api_key ? 'Ключ сохранён. Пусто — не менять' : 'необязателен для локальной модели';
    $('ai-clear-key').checked = false;
    updateProviderHint();
  }

  function updateProviderHint() {
    const provider = $('ai-provider').value;
    const info = state.providers[provider];
    $('ai-provider-hint').textContent = info ? info.hint : '';
  }

  function setSettingsStatus(kind, text) {
    settingsStatus.className = 'ai-settings-status ' + (kind || '');
    settingsStatus.textContent = text || '';
  }

  function settingsBusy(busy) {
    $('ai-save-settings').disabled = busy;
    $('ai-test-provider').disabled = busy;
  }

  async function saveSettings() {
    const keyInput = $('ai-api-key');
    const payload = {
      provider: $('ai-provider').value,
      base_url: $('ai-base-url').value.trim(),
      model: $('ai-model').value.trim(),
      api_key: keyInput.value.trim(),
      clear_api_key: $('ai-clear-key').checked,
      enabled: $('ai-enabled').checked,
      allow_changes: $('ai-allow-changes').checked,
      max_tokens: Number($('ai-max-tokens').value),
      temperature: Number($('ai-temperature').value),
      timeout_sec: Number($('ai-timeout').value),
      max_tool_rounds: Number($('ai-max-rounds').value),
    };
    settingsBusy(true);
    setSettingsStatus('work', 'Сохраняю настройки…');
    try {
      const data = await api('/api/assistant/settings', {method: 'POST', body: JSON.stringify(payload)});
      state.settings = data.settings;
      keyInput.value = '';
      $('ai-clear-key').checked = false;
      $('ai-api-key').placeholder = state.settings.has_api_key ? 'Ключ сохранён. Пусто — не менять' : 'необязателен для локальной модели';
      updateSettingsUi();
      setSettingsStatus('ok', 'Настройки сохранены.');
      return true;
    } catch (err) {
      setSettingsStatus('bad', err.message);
      return false;
    } finally {
      settingsBusy(false);
    }
  }

  function formatTime(iso) {
    try {
      const d = new Date(iso);
      if (isNaN(d.getTime())) return String(iso || '');
      return d.toLocaleString('ru-RU', {day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit'});
    } catch (_err) { return String(iso || ''); }
  }

  function renderHistory() {
    const backupsEl = $('ai-backups-list');
    backupsEl.replaceChildren();
    if (!state.backups.length) {
      backupsEl.appendChild(el('div', 'ai-empty', 'Изменений ещё не было.'));
    }
    state.backups.forEach(item => {
      const row = el('div', 'ai-backup-row');
      const info = el('div', 'ai-backup-info');
      info.appendChild(el('div', 'ai-backup-id', item.id || '—'));
      const files = (item.files || []).map(f => f.path).join(', ');
      info.appendChild(el('div', 'ai-backup-meta',
        formatTime(item.created_at) + ' · ' + (item.actor || '—') + ' · ' + (item.kind || '') + '\n' + files + '\n' + (item.note || '')));
      row.appendChild(info);
      const button = el('button', 'ai-restore-btn', 'Откатить');
      button.type = 'button';
      button.addEventListener('click', () => restoreBackup(item.id, button));
      row.appendChild(button);
      backupsEl.appendChild(row);
    });
    const auditEl = $('ai-audit-list');
    auditEl.replaceChildren();
    if (!state.audit.length) auditEl.appendChild(el('div', 'ai-empty', 'Журнал действий пуст.'));
    state.audit.slice(0, 25).forEach(item => {
      const row = el('div', 'ai-audit-row');
      row.appendChild(el('span', 'ai-audit-when', formatTime(item.ts) + ' · '));
      row.appendChild(el('span', 'ai-audit-summary', (item.actor || '—') + ' · ' + (item.summary || item.action || '')));
      auditEl.appendChild(row);
    });
  }

  async function refreshHistory() {
    try {
      const data = await api('/api/assistant/history');
      state.audit = data.audit || [];
      state.backups = data.backups || [];
      state.settings = data.settings || state.settings;
      updateSettingsUi();
      renderHistory();
    } catch (_err) { /* server may be restarting; caller can retry */ }
  }

  async function restoreBackup(id, button) {
    if (!confirm('Откатить изменения из резервной копии ' + id + '?\nТекущее состояние сначала будет сохранено в новую копию.')) return;
    button.disabled = true;
    try {
      const data = await api('/api/assistant/restore', {method: 'POST', body: JSON.stringify({backup_id: id, reason: 'Откат кнопкой в AI‑панели'})});
      addMessage('assistant', '✓ Откат выполнен.\nВосстановлено из: ' + data.restored_from + '\nСтраховочная копия текущего состояния: ' + data.safety_backup +
        '\nФайлы: ' + (data.files || []).join(', ') + (data.restart_required ? '\n\nДля применения кода/шаблонов перезапустите сервис.' : ''));
      await refreshHistory();
    } catch (err) {
      addMessage('error', 'Не удалось откатить изменения: ' + err.message);
    } finally { button.disabled = false; }
  }

  let restartPolling = false;
  async function pollRestart() {
    if (restartPolling) return;
    restartPolling = true;
    $('ai-restart-status').textContent = 'Перезапуск…';
    const started = Date.now();
    let sawDown = false;
    for (let i = 0; i < 55; i++) {
      await new Promise(resolve => setTimeout(resolve, 1250));
      try {
        const response = await fetch('/api/assistant/history', {credentials: 'same-origin', cache: 'no-store'});
        if (!response.ok) continue;
        const data = await response.json();
        if (data && data.ok && data.alive) {
          // The old process stays alive for a couple of seconds while the
          // response flushes. Do not mistake that for a completed restart.
          if (!sawDown && Date.now() - started < 6500) continue;
          state.audit = data.audit || []; state.backups = data.backups || []; state.settings = data.settings || state.settings;
          updateSettingsUi(); renderHistory();
          $('ai-restart-status').textContent = 'Сервис снова онлайн.';
          addMessage('assistant', '✓ Сервис перезапущен и снова доступен. Новые настройки и код применены.');
          restartPolling = false;
          return;
        }
      } catch (_err) { sawDown = true; /* expected while service is down */ }
    }
    $('ai-restart-status').textContent = 'Не дождались сервиса. Проверьте systemctl status vhs-sat-lite.';
    restartPolling = false;
  }

  async function ask(text) {
    text = String(text || '').trim();
    if (!text || state.busy) return;
    if (state.mode === 'model' && !state.settings.configured) {
      addMessage('error', 'Модель не подключена. Выберите локальную диагностику или настройте провайдера.');
      return;
    }
    state.busy = true;
    addMessage('user', text);
    const typing = addTyping();
    sendBtn.disabled = true;
    try {
      const data = await api('/api/assistant/chat', {method: 'POST', body: JSON.stringify({message: text, mode: state.mode})});
      typing.remove();
      if (data.answer) addMessage('assistant', data.answer, data);
      if (data.ok === false && data.error) addMessage('error', 'Модель сообщила об ошибке: ' + data.error);
      if (data.mode === 'model') await refreshHistory();
      if (data.restart_scheduled) {
        $('ai-restart-status').textContent = 'Перезапуск через пару секунд…';
        pollRestart();
      }
    } catch (err) {
      typing.remove();
      addMessage('error', err.message);
    } finally {
      state.busy = false;
      sendBtn.disabled = false;
      input.focus();
    }
  }

  modeLocal.addEventListener('click', () => { if (!state.busy) { state.mode = 'local'; updateModeUi(); input.focus(); } });
  modeModel.addEventListener('click', () => {
    if (state.busy || !state.settings.configured) return;
    state.mode = 'model'; updateModeUi(); input.focus();
  });
  form.addEventListener('submit', event => { event.preventDefault(); ask(input.value).then(() => { if (!state.busy) input.value = ''; }); });
  input.addEventListener('input', () => { input.style.height = 'auto'; input.style.height = Math.min(input.scrollHeight, 150) + 'px'; });
  input.addEventListener('keydown', event => {
    if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) { event.preventDefault(); form.requestSubmit(); }
  });
  $('ai-quick').addEventListener('click', event => {
    const button = event.target.closest('[data-ai-prompt]');
    if (button) ask(button.dataset.aiPrompt);
  });
  $('ai-provider').addEventListener('change', updateProviderHint);
  $('ai-presets').addEventListener('click', event => {
    const button = event.target.closest('[data-ai-preset]');
    if (!button) return;
    const preset = state.presets.find(p => p.id === button.dataset.aiPreset);
    if (!preset) return;
    $('ai-provider').value = preset.provider;
    if (preset.base_url) $('ai-base-url').value = preset.base_url;
    document.querySelectorAll('#ai-presets .ai-preset').forEach(b => b.classList.toggle('is-picked', b === button));
    updateProviderHint();
  });
  $('ai-settings-form').addEventListener('submit', event => { event.preventDefault(); saveSettings(); });
  $('ai-test-provider').addEventListener('click', async () => {
    if (!(await saveSettings())) return;
    settingsBusy(true);
    setSettingsStatus('work', 'Проверяю связь с моделью… Это может занять до минуты.');
    try {
      const data = await api('/api/assistant/test', {method: 'POST', body: '{}'});
      setSettingsStatus('ok', '✓ ' + data.message + ' Ответ: «' + (data.reply || '') + '» · ' + data.latency_ms + ' мс');
    } catch (err) {
      setSettingsStatus('bad', '✕ ' + err.message);
    } finally { settingsBusy(false); }
  });
  $('ai-refresh-history').addEventListener('click', refreshHistory);
  $('ai-restart').addEventListener('click', async () => {
    if (!confirm('Перезапустить сервис VHS-Sat-Lite? Активные каналы остановятся и запустятся по запросу зрителем.')) return;
    $('ai-restart').disabled = true;
    try {
      await api('/api/assistant/restart', {method: 'POST', body: '{}'});
      pollRestart();
    } catch (err) { $('ai-restart-status').textContent = err.message; }
    finally { $('ai-restart').disabled = false; }
  });

  fillSettingsForm();
  updateSettingsUi();
  renderHistory();
  if (state.settings.configured) {
    addMessage('assistant',
      'Я на связи. Доступны локальная диагностика ресурсов/логов/каналов и режим подключённой модели.\n\n' +
      (state.settings.allow_changes
        ? 'Администратор разрешил изменения: модель может точечно править код и настройки, запускать проверки и откатывать резервные копии. Каждое изменение сохраняется в аудите.'
        : 'Сейчас модели разрешено только чтение и диагностика. Чтобы разрешить правки кода и настроек, включите это в настройках справа.') +
      '\n\nНапример: «Проверь журнал и найди причину ошибок» или «Увеличь idle timeout on-demand до 120 секунд и проверь тесты».');
  } else {
    addMessage('assistant',
      'Привет! Я работаю локально и уже могу помочь без подключения модели:\n\n' +
      '• проверить память, диск, CPU и аптайм;\n' +
      '• прочитать журнал событий и найти закономерности ошибок;\n' +
      '• показать состояние каналов, on-demand и эффективную конфигурацию.\n\n' +
      'Нажмите быстрый вопрос ниже или напишите свой. Чтобы получить доступ к правкам кода и настроек, подключите модель справа.');
  }
})();
