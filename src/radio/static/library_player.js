/* ====================================================
   Библиотека (порт 8082) — ОТДЕЛЬНЫЙ список воспроизведения.

   Читает статичный плейлист GET /api/browser/playlist и играет его в общий
   <audio> браузерного канала (через window.RadioBrowser.player.playPlaylist).
   Полностью изолирован от волны: НЕ вызывает /api/browser/play|advance|remove
   и никогда не трогает очередь/сид. Навигация «вперёд/назад» — по кругу
   (последний → первый, первый → последний).

   Свайп вправо по строке убирает её из плейлиста (JSON-only,
   POST /api/browser/playlist/remove) — и для записей SSD (disk), и для файлов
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
  };

  // Настройки режимов — на устройство (localStorage), с защитой от ошибок.
  const LS_SHUFFLE = "radio_playlist_shuffle";
  const LS_REPEAT = "radio_playlist_repeat";

  function loadPrefs() {
    try {
      state.shuffle = localStorage.getItem(LS_SHUFFLE) === "1";
      const r = localStorage.getItem(LS_REPEAT);
      state.repeat = (r === "all" || r === "one") ? r : "off";
    } catch (_e) {
      state.shuffle = false;
      state.repeat = "off";
    }
  }

  function saveShuffle() {
    try { localStorage.setItem(LS_SHUFFLE, state.shuffle ? "1" : "0"); } catch (_e) {}
  }

  function saveRepeat() {
    try { localStorage.setItem(LS_REPEAT, state.repeat); } catch (_e) {}
  }

  function bridge() { return window.RadioBrowser; }

  function labelFor(item) { return SOURCE_LABEL[item.source] || ""; }

  function decorated(items) {
    return (items || []).map((it) => Object.assign({}, it, { subtitle: labelFor(it) }));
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

    // Содержимое изменилось — пересобираем порядок, сохраняя текущий трек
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

  // Естественный порядок [0..n-1] либо перестановка (Fisher–Yates).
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
    b.player.playPlaylist(item, labelFor(item));
  }

  function currentIndex() {
    const b = bridge();
    if (!b) return -1;
    return indexOf(b.getNow().track_id);
  }

  // auto=true — трек закончился сам (onEnded); auto=false — нажата «вперёд».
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

    if (pos < 0) {                 // не знаем текущий — начинаем с начала порядка
      playIndex(state.order[0]);
      return;
    }
    if (pos < state.order.length - 1) {
      playIndex(state.order[pos + 1]);
      return;
    }

    // Дошли до конца порядка.
    if (state.shuffle) {           // перемешивание зациклено — новый порядок
      reshuffleAvoiding(cur);
      playIndex(state.order[0]);
      return;
    }
    if (state.repeat === "all") {  // повтор всех — в начало
      playIndex(state.order[0]);
      return;
    }
    // repeat === "off" и перемешивание выключено → конец плейлиста без повтора.
    // Включаем заглушку (Европа Плюс) вместо тишины; если она не настроена —
    // оставляем прежнее поведение (трек просто заканчивается).
    if (state.repeat === "off" && b.player && typeof b.player.playFallback === "function" && b.player.playFallback()) return;
  }

  // «Назад»: на шаг назад по порядку, с начала — к последнему (список зациклен,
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
    // Последний трек не убираем — иначе список (и цикл next/prev) опустеет.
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
      // Если убирали играющий трек — сразу переходим к следующему по кругу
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
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initLibraryOrderForm);
  } else {
    initLibraryOrderForm();
  }
})();
