/* Folder picker for the managed server library + upload progress for folder channels. */
(function () {
  'use strict';

  function formatBytes(n) {
    n = Number(n) || 0;
    if (n < 1024) return n + ' Б';
    const units = ['КБ', 'МБ', 'ГБ', 'ТБ'];
    let value = n;
    let i = -1;
    do { value /= 1024; i += 1; } while (value >= 1024 && i < units.length - 1);
    return value.toFixed(value >= 100 ? 0 : 1) + ' ' + units[i];
  }

  function csrfToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.content : '';
  }

  async function jsonRequest(url, options) {
    let response;
    try {
      response = await fetch(url, Object.assign({ credentials: 'same-origin' }, options || {}));
    } catch (err) {
      throw new Error('Нет связи с сервером: ' + err.message);
    }
    let data = null;
    try { data = await response.json(); } catch (err) { /* non-JSON error page */ }
    if (!response.ok || !data || !data.ok) {
      throw new Error((data && data.error) || ('Ошибка сервера: HTTP ' + response.status));
    }
    return data;
  }

  // ------------------------------------------------------------------ picker
  const picker = document.getElementById('media-picker');
  if (picker) {
    const pathEl = picker.querySelector('.media-path');
    const dirsEl = picker.querySelector('.media-dirs');
    const videosEl = picker.querySelector('.media-videos');
    const countEl = picker.querySelector('.media-video-count');
    const errorEl = picker.querySelector('.media-error');
    const upBtn = picker.querySelector('.media-up');
    const selectBtn = picker.querySelector('.media-select');
    const newNameInput = picker.querySelector('.media-new-name');
    const createBtn = picker.querySelector('.media-create-btn');
    const folderInput = document.getElementById('folder');
    let current = null;
    let requestSeq = 0;

    function showError(message) {
      errorEl.textContent = message || '';
      errorEl.hidden = !message;
    }

    function empty(el, text) {
      const div = document.createElement('div');
      div.className = 'media-empty';
      div.textContent = text;
      el.appendChild(div);
    }

    function render(data) {
      current = data;
      pathEl.textContent = data.path;
      upBtn.disabled = data.parent === null || data.parent === undefined;
      upBtn.dataset.rel = data.parent === null || data.parent === undefined ? '' : data.parent;

      dirsEl.textContent = '';
      if (!data.dirs.length) {
        empty(dirsEl, 'Подпапок нет. Создайте папку в поле выше.');
      } else {
        data.dirs.forEach(function (dir) {
          const row = document.createElement('button');
          row.type = 'button';
          row.className = 'media-dir-row';
          const name = document.createElement('span');
          name.className = 'media-dir-name';
          name.textContent = '📁 ' + dir.name;
          const count = document.createElement('span');
          count.className = 'media-dir-count';
          count.textContent = dir.video_count ? (dir.video_count + ' видео ›') : 'пусто ›';
          row.appendChild(name);
          row.appendChild(count);
          row.addEventListener('click', function () { load(dir.rel); });
          dirsEl.appendChild(row);
        });
      }

      videosEl.textContent = '';
      countEl.textContent = data.video_count ? (data.video_count + ' · ' + data.video_size) : '';
      if (!data.videos.length) {
        empty(videosEl, 'Видеофайлов здесь нет. Можно создать папку и загрузить видео в форму канала.');
      } else {
        data.videos.forEach(function (video) {
          const row = document.createElement('div');
          row.className = 'media-video-row';
          const name = document.createElement('span');
          name.className = 'media-video-name';
          name.textContent = '🎬 ' + video.name;
          const size = document.createElement('span');
          size.className = 'media-video-size';
          size.textContent = video.size;
          row.appendChild(name);
          row.appendChild(size);
          videosEl.appendChild(row);
        });
        if (data.video_count > data.videos.length) {
          empty(videosEl, '… и ещё ' + (data.video_count - data.videos.length) + ' файл(ов)');
        }
      }
    }

    async function load(rel) {
      const seq = ++requestSeq;
      showError('');
      dirsEl.textContent = '';
      videosEl.textContent = '';
      empty(dirsEl, 'Загрузка списка папок…');
      try {
        const data = await jsonRequest('/media/browse?path=' + encodeURIComponent(rel || ''), {
          headers: { 'Accept': 'application/json' }
        });
        if (seq !== requestSeq) return;
        render(data);
      } catch (err) {
        if (seq !== requestSeq) return;
        dirsEl.textContent = '';
        videosEl.textContent = '';
        showError(err.message);
      }
    }

    function openPicker() {
      showError('');
      picker.hidden = false;
      document.body.classList.add('media-modal-open');
      load(picker.dataset.initialRel || '');
    }

    function closePicker() {
      picker.hidden = true;
      document.body.classList.remove('media-modal-open');
      requestSeq += 1;
    }

    document.querySelectorAll('[data-media-open]').forEach(function (btn) {
      btn.addEventListener('click', openPicker);
    });
    picker.querySelector('.media-close').addEventListener('click', closePicker);
    picker.querySelector('.media-cancel').addEventListener('click', closePicker);
    picker.addEventListener('click', function (event) {
      if (event.target === picker) closePicker();
    });
    document.addEventListener('keydown', function (event) {
      if (event.key === 'Escape' && !picker.hidden) closePicker();
    });
    upBtn.addEventListener('click', function () {
      if (!upBtn.disabled) load(upBtn.dataset.rel || '');
    });
    selectBtn.addEventListener('click', function () {
      if (!current || !folderInput) return;
      folderInput.value = current.path;
      folderInput.dispatchEvent(new Event('input', { bubbles: true }));
      folderInput.dispatchEvent(new Event('change', { bubbles: true }));
      closePicker();
      folderInput.focus();
    });

    async function createFolder() {
      const name = newNameInput.value.trim();
      if (!name) {
        showError('Введите имя новой папки');
        newNameInput.focus();
        return;
      }
      showError('');
      createBtn.disabled = true;
      const oldText = createBtn.textContent;
      createBtn.textContent = 'Создание…';
      try {
        const created = await jsonRequest('/media/mkdir', {
          method: 'POST',
          headers: {
            'Accept': 'application/json',
            'Content-Type': 'application/json',
            'X-CSRF-Token': csrfToken()
          },
          body: JSON.stringify({ path: current ? current.rel : '', name: name })
        });
        newNameInput.value = '';
        await load(created.rel);
        newNameInput.focus();
      } catch (err) {
        showError(err.message);
      } finally {
        createBtn.disabled = false;
        createBtn.textContent = oldText;
      }
    }
    createBtn.addEventListener('click', createFolder);
    newNameInput.addEventListener('keydown', function (event) {
      if (event.key === 'Enter') {
        event.preventDefault();
        createFolder();
      }
    });
  }

  // ------------------------------------------------------- file selection / DnD
  function populateSelection(input) {
    const form = input.closest('form');
    if (!form) return;
    const target = form.querySelector('[data-upload-selection]');
    if (!target) return;
    target.textContent = '';
    const files = Array.from(input.files || []);
    if (!files.length) return;
    let total = 0;
    const list = document.createElement('ul');
    files.forEach(function (file) {
      total += file.size;
      const li = document.createElement('li');
      li.textContent = '🎬 ' + file.name + ' · ' + formatBytes(file.size);
      list.appendChild(li);
      if (file.size > 0 && file.name.lastIndexOf('.') !== -1) {
        // The actual extension allowlist is enforced by the server for the channel.
      }
    });
    const summary = document.createElement('div');
    summary.innerHTML = '<strong></strong>';
    summary.firstChild.textContent = 'Выбрано файлов: ' + files.length + ' · ' + formatBytes(total);
    target.appendChild(summary);
    target.appendChild(list);
  }

  document.querySelectorAll('input[name="videos"]').forEach(function (input) {
    input.addEventListener('change', function () { populateSelection(input); });
  });

  document.querySelectorAll('.upload-drop').forEach(function (drop) {
    const input = drop.querySelector('input[type="file"]');
    if (!input) return;
    ['dragenter', 'dragover'].forEach(function (evt) {
      drop.addEventListener(evt, function (event) {
        event.preventDefault();
        drop.classList.add('upload-dragging');
      });
    });
    ['dragleave', 'dragend'].forEach(function (evt) {
      drop.addEventListener(evt, function () { drop.classList.remove('upload-dragging'); });
    });
    drop.addEventListener('drop', function (event) {
      event.preventDefault();
      drop.classList.remove('upload-dragging');
      const dropped = event.dataTransfer && event.dataTransfer.files;
      if (!dropped || !dropped.length) return;
      try {
        const transfer = new DataTransfer();
        Array.from(dropped).forEach(function (file) { transfer.items.add(file); });
        input.files = transfer.files;
        populateSelection(input);
        input.dispatchEvent(new Event('change', { bubbles: true }));
      } catch (err) {
        // If the browser blocks assigning dropped files, the normal file dialog still works.
      }
    });
  });

  // ------------------------------------------------------ upload with progress
  document.querySelectorAll('form[data-upload-form]').forEach(function (form) {
    const input = form.querySelector('input[name="videos"]');
    const submit = form.querySelector('[data-upload-submit]');
    const progress = form.querySelector('[data-upload-progress]');
    const bar = form.querySelector('[data-upload-bar]');
    const status = form.querySelector('[data-upload-status]');
    const originalLabel = submit ? submit.textContent : '';
    if (!input || !submit) return;

    function fail(message) {
      progress.hidden = false;
      progress.classList.remove('is-done');
      progress.classList.add('is-error');
      status.textContent = message;
      submit.disabled = false;
      submit.textContent = originalLabel;
    }

    form.addEventListener('submit', function (event) {
      event.preventDefault();
      const files = Array.from(input.files || []);
      if (!files.length) {
        input.reportValidity();
        fail('Выберите хотя бы один видеофайл');
        return;
      }
      const maxBytes = Number(form.dataset.maxUploadBytes || 0);
      const total = files.reduce(function (sum, file) { return sum + file.size; }, 0);
      if (maxBytes > 0 && total > maxBytes) {
        fail('Выбрано ' + formatBytes(total) + ' — лимит одной загрузки ' + formatBytes(maxBytes));
        return;
      }
      if (files.some(function (file) { return file.size <= 0; })) {
        fail('Один из выбранных файлов пуст (0 байт)');
        return;
      }
      const data = new FormData(form);
      const xhr = new XMLHttpRequest();
      xhr.open('POST', form.action, true);
      xhr.setRequestHeader('X-Requested-With', 'XMLHttpRequest');
      xhr.setRequestHeader('Accept', 'application/json');
      progress.hidden = false;
      progress.classList.remove('is-error', 'is-done');
      bar.style.width = '0%';
      status.textContent = 'Подготовка загрузки…';
      submit.disabled = true;
      submit.textContent = '⏳ Загрузка видео…';

      xhr.upload.onprogress = function (evt) {
        if (!evt.lengthComputable) {
          status.textContent = 'Загружено: ' + formatBytes(evt.loaded);
          return;
        }
        const percent = Math.max(0, Math.min(100, Math.round(evt.loaded / evt.total * 100)));
        bar.style.width = percent + '%';
        status.textContent = 'Загрузка: ' + percent + '% · ' + formatBytes(evt.loaded)
          + ' из ' + formatBytes(evt.total);
      };
      xhr.onerror = function () {
        fail('Сетевая ошибка. Проверьте соединение с сервером и повторите загрузку.');
      };
      xhr.onabort = function () { fail('Загрузка отменена'); };
      xhr.onload = function () {
        let answer = null;
        try { answer = JSON.parse(xhr.responseText); } catch (err) { /* non-JSON error page */ }
        if (xhr.status >= 200 && xhr.status < 300 && answer && answer.ok) {
          bar.style.width = '100%';
          progress.classList.remove('is-error');
          progress.classList.add('is-done');
          status.textContent = answer.message || 'Видео загружено. Обновляем страницу…';
          submit.textContent = '✓ Готово';
          setTimeout(function () { window.location.reload(); }, 1200);
          return;
        }
        const message = (answer && answer.error)
          || ('Не удалось загрузить видео (HTTP ' + xhr.status + ')');
        fail(message);
      };
      xhr.send(data);
    });
  });

  // New folder channel: native submit (channel creation + files in one multipart request).
  const createForm = document.querySelector('form[data-create-folder-channel]');
  if (createForm) {
    const input = createForm.querySelector('input[name="videos"]');
    createForm.addEventListener('submit', function (event) {
      if (!input || !input.files.length) return; // existing folder without upload: normal create
      const maxBytes = Number(createForm.dataset.maxUploadBytes || 0);
      const total = Array.from(input.files).reduce(function (sum, f) { return sum + f.size; }, 0);
      if (maxBytes > 0 && total > maxBytes) {
        event.preventDefault();
        alert('Выбрано ' + formatBytes(total) + ' — лимит одной загрузки ' + formatBytes(maxBytes));
        return;
      }
      const button = createForm.querySelector('button[type="submit"]');
      if (button) {
        // Let the browser collect the form fields first; only change the caption.
        setTimeout(function () {
          button.disabled = true;
          button.textContent = '⏳ Создание и загрузка…';
        }, 0);
      }
    });
  }
})();
