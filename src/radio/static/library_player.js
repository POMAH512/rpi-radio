/* ====================================================
   Библиотека (порт 8082) - ОТДЕЛЬНЫЙ список воспроизведения.

   Читает статичный плейлист GET /api/browser/playlist и играет его в общий
   <audio> браузерного канала (через window.RadioBrowser.player.playPlaylist).
   Полностью изолирован от волны: НЕ вызывает /api/browser/play|advance|remove
   и никогда не трогает очередь/сид. Навигация «вперёд/назад» - по кругу
   (последний → первый, первый → последний).

   Свайп вправо по строке убирает её из плейлиста (JSON-only,
   POST /api/browser/playlist/remove) - и для записей SSD (disk), и для файлов
   РПи (internal). Файлы на диске при этом НЕ трогаются; физического удаления
   из плейлиста нет. Рендер строк с жестами делает общий рендерер browser.js
   (RadioBrowser.renderTracks, источник "playlist").
   ==================================================== */

(() => {
  "use strict";

  const SOURCE_LABEL = { disk: "с SSD", internal: "с РПи" };
  const $ = (id) => document.getElementById(id);

  const state = {
    items: [],
    signature: "",
    shuffle: false,
    repeat: "off",   // "off" | "all" | "one"
    order: [],       // порядок воспроизведения: индексы в state.items
    lastQuery: "",   // текст последнего запроса - для имени папки при сохранении
  };

  // Настройки режимов - на устройство (localStorage), с защитой от ошибок.
  const LS_SHUFFLE = "radio_playlist_shuffle";
  const LS_REPEAT = "radio_playlist_repeat";
  const LS_QUERY = "radio_library_last_query";

  function loadPrefs() {
    try {
      state.shuffle = localStorage.getItem(LS_SHUFFLE) === "1";
      const r = localStorage.getItem(LS_REPEAT);
      state.repeat = (r === "all" || r === "one") ? r : "off";
      state.lastQuery = localStorage.getItem(LS_QUERY) || "";
    } catch (_e) {
      state.shuffle = false;
      state.repeat = "off";
      state.lastQuery = "";
    }
  }

  function saveQuery() {
    try { localStorage.setItem(LS_QUERY, state.lastQuery); } catch (_e) {}
  }

  function saveShuffle() {
    try { localStorage.setItem(LS_SHUFFLE, state.shuffle ? "1" : "0"); } catch (_e) {}
  }

  function saveRepeat() {
    try { localStorage.setItem(LS_REPEAT, state.repeat); } catch (_e) {}
  }

  function bridge() { return window.RadioBrowser; }

  function labelFor(item) { return SOURCE_LABEL[item.source] || ""; }

  // Нижняя строка списка - исполнитель трека, а не источник («с SSD»/«с РПи»).
  // Источник по-прежнему показываем только как подпись плеера (``labelFor``).
  // Если artist пуст, сохраняем уже осмысленный subtitle.
  function decorated(items) {
    return (items || []).map((it) => {
      const artist = (it.artist || "").trim();
      return Object.assign({}, it, { subtitle: artist || it.subtitle || "" });
    });
  }

  function setVisible(id, visible) {
    const el = $(id);
    if (el) el.classList.toggle("hidden", !visible);
  }

  /* ---------- Загрузка ---------- */

  async function refresh(options = {}) {
    const silent = !!options.silent;
    const b = bridge();
    if (!b) return;
    if (!silent) {
      closeRows();
      setVisible("library-loading", true);
    }
    try {
      const data = await b.apiGet("/api/browser/playlist");
      const items = decorated(data.items);
      const signature = items.map((it) => it.id).join("|");
      state.items = items;
      if (silent && signature === state.signature) return;
      state.signature = signature;
      render();
    } catch (_e) {
      if (!silent) {
        b.toast("Не удалось загрузить плейлист", "error");
        if (!state.items.length) render();
      }
    } finally {
      if (!silent) setVisible("library-loading", false);
    }
  }

  // Закрыть «уведённые» свайпом строки перед перерисовкой (если есть).
  function closeRows() {
    document.querySelectorAll("#library-list .track-item.swiped").forEach((btn) => {
      btn.classList.remove("swiped");
      btn.style.transform = "";
    });
    document.querySelectorAll("#library-list .track-wrapper").forEach((li) => li.style.removeProperty("--swipe-x"));
  }

  /* ---------- Отрисовка ---------- */

  function render() {
    const b = bridge();
    const list = $("library-list");
    if (!b || !list) return;

    if (!state.items.length) {
      state.order = [];
      setVisible("library-empty", true);
      setVisible("library-list-container", false);
      return;
    }
    setVisible("library-empty", false);
    setVisible("library-list-container", true);

    // Содержимое изменилось - пересобираем порядок, сохраняя текущий трек
    // (при включённом перемешивании).
    buildOrder();
    if (state.shuffle) moveCurrentToFront(currentIndex());

    b.renderTracks(list, state.items, "playlist", {
      onPlay: (index) => playIndex(index),
    });
    b.highlight();
  }

  /* ---------- Воспроизведение ---------- */

  function indexOf(id) {
    return state.items.findIndex((it) => it.id === id);
  }

  /* ---------- Порядок воспроизведения (перемешивание) ---------- */

  // Естественный порядок [0..n-1] либо перестановка (Fisher-Yates).
  function buildOrder() {
    const n = state.items.length;
    const arr = [];
    for (let i = 0; i < n; i++) arr.push(i);
    if (state.shuffle) {
      for (let i = arr.length - 1; i > 0; i--) {
        const j = Math.floor(Math.random() * (i + 1));
        [arr[i], arr[j]] = [arr[j], arr[i]];
      }
    }
    state.order = arr;
  }

  // Ставим текущий трек в начало порядка, чтобы после включения перемешивания
  // воспроизведение не «прыгнуло» на другой трек.
  function moveCurrentToFront(itemIndex) {
    if (itemIndex < 0) return;
    const pos = state.order.indexOf(itemIndex);
    if (pos > 0) {
      state.order.splice(pos, 1);
      state.order.unshift(itemIndex);
    }
  }

  // Новый случайный порядок при зацикливании; только что закончившийся трек
  // не ставим первым, чтобы не повторять его сразу.
  function reshuffleAvoiding(excludeItemIndex) {
    const n = state.items.length;
    const arr = [];
    for (let i = 0; i < n; i++) arr.push(i);
    for (let i = arr.length - 1; i > 0; i--) {
      const j = Math.floor(Math.random() * (i + 1));
      [arr[i], arr[j]] = [arr[j], arr[i]];
    }
    if (excludeItemIndex >= 0 && arr.length > 1 && arr[0] === excludeItemIndex) {
      const swap = 1 + Math.floor(Math.random() * (arr.length - 1));
      [arr[0], arr[swap]] = [arr[swap], arr[0]];
    }
    state.order = arr;
  }

  function playIndex(index) {
    const b = bridge();
    if (!b || !state.items.length) return;
    const n = state.items.length;
    const i = ((index % n) + n) % n; // wrap-around
    const item = state.items[i];
    // Нижняя строка плеера: исполнитель, при отсутствии - прежняя подпись источника.
    b.player.playPlaylist(item, (item.artist || "").trim() || item.subtitle || labelFor(item));
  }

  function currentIndex() {
    const b = bridge();
    if (!b) return -1;
    return indexOf(b.getNow().track_id);
  }

  // auto=true - трек закончился сам (onEnded); auto=false - нажата «вперёд».
  function next(auto) {
    const b = bridge();
    if (!b || !state.items.length) return;
    if (!state.order.length) buildOrder();

    const cur = currentIndex();
    const pos = state.order.indexOf(cur);

    // Повтор одного: на естественном окончании играем тот же трек.
    if (auto && state.repeat === "one" && cur >= 0) {
      playIndex(cur);
      return;
    }

    if (pos < 0) {                 // не знаем текущий - начинаем с начала порядка
      playIndex(state.order[0]);
      return;
    }
    if (pos < state.order.length - 1) {
      playIndex(state.order[pos + 1]);
      return;
    }

    // Дошли до конца порядка.
    if (state.shuffle) {           // перемешивание зациклено - новый порядок
      reshuffleAvoiding(cur);
      playIndex(state.order[0]);
      return;
    }
    if (state.repeat === "all") {  // повтор всех - в начало
      playIndex(state.order[0]);
      return;
    }
    // repeat === "off" и перемешивание выключено → конец плейлиста без повтора.
    // Включаем заглушку (Европа Плюс) вместо тишины; если она не настроена -
    // оставляем прежнее поведение (трек просто заканчивается).
    if (state.repeat === "off" && b.player && typeof b.player.playFallback === "function" && b.player.playFallback()) return;
  }

  // «Назад»: на шаг назад по порядку, с начала - к последнему (список зациклен,
  // как и раньше).
  function prev() {
    if (!state.items.length) return;
    if (!state.order.length) buildOrder();
    const cur = currentIndex();
    const pos = state.order.indexOf(cur);
    if (pos < 0) {
      playIndex(state.order[state.order.length - 1]);
      return;
    }
    const newPos = pos <= 0 ? state.order.length - 1 : pos - 1;
    playIndex(state.order[newPos]);
  }

  // Естественное окончание трека.
  function onEnded() {
    next(true);
  }

  /* ---------- Режимы (перемешать / повтор) ---------- */

  function toggleShuffle() {
    state.shuffle = !state.shuffle;
    saveShuffle();
    buildOrder();
    if (state.shuffle) moveCurrentToFront(currentIndex());
    notifyModes();
  }

  function cycleRepeat() {
    state.repeat = state.repeat === "off" ? "all" : (state.repeat === "all" ? "one" : "off");
    saveRepeat();
    notifyModes();
  }

  // Обновить вид кнопок режимов в общем плеере (если мост доступен).
  function notifyModes() {
    const b = bridge();
    if (b && typeof b.updateModes === "function") b.updateModes();
  }

  function shuffleOn() { return state.shuffle; }
  function repeatMode() { return state.repeat; }

  /* ---------- Убрать строку из плейлиста (JSON-only) ---------- */

  async function remove(id, title, btn) {
    const b = bridge();
    if (!b) return;
    // Последний трек не убираем - иначе список (и цикл next/prev) опустеет.
    if (state.items.length <= 1) {
      b.toast("Нельзя убрать последний трек", "info");
      if (btn) {
        btn.style.transition = "transform 0.2s cubic-bezier(0.16, 1, 0.3, 1)";
        btn.style.transform = "translateX(0)";
      }
      return;
    }
    try {
      await b.apiPost("/api/browser/playlist/remove", { items: [id] });
      const idx = indexOf(id);
      if (idx < 0) { render(); return; }
      const wasPlaying = b.getNow().track_id === id;
      state.items.splice(idx, 1);
      state.signature = state.items.map((it) => it.id).join("|");
      b.toast("Убрано", "success");
      render();
      // Если убирали играющий трек - сразу переходим к следующему по кругу
      // (idx уже указывает на следующий, на конце списка сработает wrap-around).
      if (wasPlaying) playIndex(idx);
    } catch (_e) {
      b.toast("Не удалось убрать трек", "error");
      if (btn) {
        btn.style.transition = "transform 0.2s cubic-bezier(0.16, 1, 0.3, 1)";
        btn.style.transform = "translateX(0)";
      }
    }
  }

  /* ---------- Поле заказа в Библиотеке ----------
     Отправляет запрос в локальный обработчик (POST /api/browser/playlist/order):
     сгенерированный плейлист становится ЛИЧНЫМ списком пользователя (sid
     подставляется общим apiPost). Файлы на диске не трогаются. */
  function initLibraryOrderForm() {
    const form = $("library-order-form");
    if (!form) return;
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const input = $("library-order-input");
      const submit = $("library-order-submit");
      const text = $("library-submit-text");
      const spinner = $("library-submit-spinner");
      if (!input || !submit || !text) return;
      const query = input.value.trim();
      if (!query) return;
      const b = bridge();
      if (!b) return;

      submit.disabled = true;
      if (spinner) spinner.classList.remove("hidden");
      text.classList.add("hidden");

      Promise.resolve()
        .then(() => b.apiPost("/api/browser/playlist/order", { query }))
        .then((data) => {
          const items = decorated(data.items);
          state.items = items;
          state.signature = items.map((it) => it.id).join("|");
          // Запоминаем текст запроса - из него возьмём имя папки при
          // сохранении подборки на флешку.
          state.lastQuery = query;
          saveQuery();
          render();
          input.value = "";
          b.toast(data.message || "Готово", data.accepted === false ? "info" : "success");
        })
        .catch(() => {
          b.toast("Не удалось отправить запрос", "error");
        })
        .finally(() => {
          submit.disabled = false;
          if (spinner) spinner.classList.add("hidden");
          text.classList.remove("hidden");
          text.textContent = "Заказать";
        });
    });
  }

  /* ---------- Сохранение подборки одним ZIP ----------
     Кнопка «Сохранить» отдаёт подборку на сервер (POST /api/browser/export-zip):
     сервер берёт только треки с SSD (``source === "disk"``), аккуратно
     переименовывает их (``Исполнитель - Название.mp3``), кладёт в подпапку с
     именем из текста запроса и упаковывает всё в один ZIP (+ ``.m3u8``).
     Формат не передаём -> сервер по умолчанию отдаёт MP3: не-mp3 треки
     перекодируются ffmpeg, mp3 копируются как есть (магнитола играет только MP3).
     Браузер скачивает ZIP обычным окном «Сохранить как» - никакого .cmd и
     PowerShell. Файлы РПи (``internal``) в подборку не попадают. */

  function diskTracks() {
    return state.items.filter((it) => it.source === "disk" && it.file);
  }

  function extOf(file) {
    const s = String(file || "");
    const i = s.lastIndexOf(".");
    return i > -1 ? s.slice(i) : "";
  }

  // Имя подпапки из текста запроса: убираем недопустимые в Windows символы,
  // лишние пробелы и хвостовые точки; пустое → заглушка. Первую букву делаем
  // заглавной («ретро для вечера 50+» → «Ретро для вечера 50+»).
  function folderNameFromQuery(query) {
    let name = String(query || "")
      .replace(/[\\/:*?"<>|]/g, "")
      .replace(/[\u0000-\u001f]/g, "")
      .replace(/\s+/g, " ")
      .trim()
      .replace(/[.\s]+$/, "");
    if (name.length > 60) name = name.slice(0, 60).trim().replace(/[.\s]+$/, "");
    if (!name) return "Подборка";
    return name.charAt(0).toUpperCase() + name.slice(1);
  }

  // Собрать подборку из disk-треков и скачать её одним ZIP: сервер сам
  // переименует и упакует файлы (+ .m3u8), а браузер покажет обычное окно
  // «Сохранить как». Никакого .cmd/.PowerShell - только стандартное скачивание.
  function savePodborka() {
    const b = bridge();
    const disk = diskTracks();
    if (!disk.length) {
      if (b) b.toast("В подборке нет треков с SSD - нечего копировать", "info");
      return;
    }
    const records = disk.map((it) => ({
      file: String(it.file),
      artist: (it.artist || "").trim(),
      title: (it.title || "").trim(),
      ext: extOf(it.file),
    }));
    const payload = JSON.stringify({
      source: "disk",
      folder: folderNameFromQuery(state.lastQuery),
      files: records,
    });
    const form = document.createElement("form");
    form.method = "POST";
    form.action = "/api/browser/export-zip";
    form.style.display = "none";
    const input = document.createElement("input");
    input.type = "hidden";
    input.name = "payload";
    input.value = payload;
    form.appendChild(input);
    document.body.appendChild(form);
    form.submit();
    document.body.removeChild(form);
    if (b) b.toast("Файл подборки скачивается…", "info");
  }

  // Кнопка «Сохранить» скачивает ZIP с подборкой (копирование на флешку) и
  // осмысленна только на ПК в ЛОКАЛЬНОЙ сети. На телефоне и при заходе через
  // интернет-адрес релея она бесполезна и остаётся скрытой (см. hidden в HTML).
  function isLocalNetwork() {
    const h = (location.hostname || "").toLowerCase();
    if (h === "localhost" || h === "127.0.0.1" || h === "raspberrypi") return true;
    return /^10\./.test(h) ||
           /^192\.168\./.test(h) ||
           /^172\.(1[6-9]|2\d|3[01])\./.test(h);
  }

  function isPhone() {
    if (/Mobi|Android|iPhone|iPad|iPod/i.test(navigator.userAgent || "")) return true;
    try {
      return window.matchMedia("(pointer: coarse) and (max-width: 900px)").matches;
    } catch (_e) {
      return false;
    }
  }

  function initLibrarySaveButton() {
    const btn = $("library-save-btn");
    if (!btn) return;
    if (!isLocalNetwork() || isPhone()) return;  // остаётся скрытой
    btn.hidden = false;
    btn.addEventListener("click", savePodborka);
  }

  loadPrefs();

  window.RadioLibraryPlayer = {
    refresh,
    render,
    next,
    prev,
    onEnded,
    remove,
    toggleShuffle,
    cycleRepeat,
    shuffleOn,
    repeatMode,
    count: () => state.items.length,
    savePodborka,
  };

  function initLibrary() {
    initLibraryOrderForm();
    initLibrarySaveButton();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initLibrary);
  } else {
    initLibrary();
  }
})();
