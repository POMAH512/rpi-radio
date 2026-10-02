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
  };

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
  }

  /* ---------- Отрисовка ---------- */

  function render() {
    const b = bridge();
    const list = $("library-list");
    if (!b || !list) return;

    if (!state.items.length) {
      setVisible("library-empty", true);
      setVisible("library-list-container", false);
      return;
    }
    setVisible("library-empty", false);
    setVisible("library-list-container", true);

    b.renderTracks(list, state.items, "playlist", {
      onPlay: (index) => playIndex(index),
    });
    b.highlight();
  }

  /* ---------- Воспроизведение ---------- */

  function indexOf(id) {
    return state.items.findIndex((it) => it.id === id);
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

  function next() {
    if (!state.items.length) return;
    const i = currentIndex();
    playIndex(i < 0 ? 0 : i + 1);
  }

  function prev() {
    if (!state.items.length) return;
    const i = currentIndex();
    playIndex(i < 0 ? state.items.length - 1 : i - 1);
  }

  // Естественное окончание трека → следующий по кругу (список зациклен).
  function onEnded() {
    next();
  }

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
     Визуально как в «Моём плейлисте», но НИЧЕГО не отправляет: показываем
     «ок» ~1 секунду, затем очищаем поле. Текст никуда не уходит. */
  function initLibraryOrderForm() {
    const form = $("library-order-form");
    if (!form) return;
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const input = $("library-order-input");
      const submit = $("library-order-submit");
      const text = $("library-submit-text");
      if (!input || !submit || !text) return;
      const query = input.value.trim();
      if (!query) return;
      submit.disabled = true;
      text.textContent = "ок";
      setTimeout(() => {
        input.value = "";
        text.textContent = "Заказать";
        submit.disabled = false;
        const b = bridge();
        if (b) b.toast("ок", "success");
      }, 1000);
    });
  }

  window.RadioLibraryPlayer = {
    refresh,
    render,
    next,
    prev,
    onEnded,
    remove,
    count: () => state.items.length,
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initLibraryOrderForm);
  } else {
    initLibraryOrderForm();
  }
})();
