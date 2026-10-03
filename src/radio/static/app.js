/* ====================================================
   Домашнее Радио — логика мобильного веб-интерфейса
   Работает поверх готовой разметки index.html и стилей app.css.
   Без сборки и внешних зависимостей.
   ==================================================== */

(() => {
  "use strict";

  const POLL_MS = 3000;
  const VOLUME_DEBOUNCE_MS = 200;
  const TOAST_MS = 3000;
  const SAFE_DEFAULT_VOLUME = 20; // на Pi ночь — не громче 20

  const $ = (id) => document.getElementById(id);

  const state = {
    now: { state: "stop", volume: SAFE_DEFAULT_VOLUME, source: null, station_id: null, title: "", subtitle: "", has_next: false },
    loaded: { radio: false },
    volumeTimer: null,
    library: { selectMode: false, selected: new Set() },
    activeTab: "radio",
    signatures: { orders: "", library: "" },
    activeGesture: false,
  };

  const CHECK_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3.5" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6 9 17l-5-5"/></svg>';

  /* ---------- Сеть ---------- */

  async function apiGet(path) {
    const res = await fetch(path, { headers: { Accept: "application/json" } });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.error) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  async function apiPost(path, body) {
    const res = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify(body || {}),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.ok === false || data.error) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  /* ---------- Тост ---------- */

  let toastTimer = null;
  const TOAST_ICONS = {
    success: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6 9 17l-5-5"/></svg>',
    error: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M18 6 6 18M6 6l12 12"/></svg>',
    info: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M12 16v-4M12 8h.01"/><circle cx="12" cy="12" r="9"/></svg>',
  };

  function toast(message, type = "info") {
    const box = $("toast");
    if (!box) return;
    box.classList.remove("toast-success", "toast-error", "toast-info");
    box.classList.add(`toast-${type}`);
    $("toast-icon-container").innerHTML = TOAST_ICONS[type] || TOAST_ICONS.info;
    $("toast-message").textContent = message;
    box.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => box.classList.add("hidden"), TOAST_MS);
  }

  /* ---------- Табы ---------- */

  function initTabs() {
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });
  }

  function switchTab(tab) {
    state.activeTab = tab;
    document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
    document.querySelectorAll(".tab-content").forEach((s) => s.classList.toggle("active", s.id === `tab-content-${tab}`));
    closeAllSwipedRows();
    if (tab === "orders") loadOrders();
    if (tab === "library") loadLibrary();
  }

  /* ---------- Плеер «сейчас играет» ---------- */

  // Светлая ли обложка — для адаптации текста к фону. Считаем один раз при
  // смене обложки: рисуем в canvas 16x16 и берём среднюю яркость (0..255).
  let lastCoverUrl = null;
  function applyCoverTone(url) {
    document.body.classList.remove("cover-light");
    if (!url) return;
    const img = new Image();
    img.onload = () => {
      try {
        const n = 16, cv = document.createElement("canvas");
        cv.width = n; cv.height = n;
        const ctx = cv.getContext("2d");
        ctx.drawImage(img, 0, 0, n, n);
        const d = ctx.getImageData(0, 0, n, n).data;
        let sum = 0;
        for (let i = 0; i < d.length; i += 4) sum += 0.2126 * d[i] + 0.7152 * d[i + 1] + 0.0722 * d[i + 2];
        document.body.classList.toggle("cover-light", sum / (d.length / 4) >= 150);
      } catch (_e) { /* canvas недоступен — оставляем тёмную тему */ }
    };
    img.src = url;
  }

  function renderNow(now) {
    state.now = now;
    $("player-title").textContent = now.title || (now.station_id ? "Радио" : "Ничего не играет");
    $("player-subtitle").textContent = now.subtitle || "";

    const cover = $("player-cover");
    if (cover) {
      if (now.cover) {
        if (cover.getAttribute("src") !== now.cover) cover.src = now.cover;
        cover.classList.remove("hidden");
      } else {
        cover.classList.add("hidden");
      }
    }
    // Глобальный ambient-фон включаем только при реальной обложке
    document.body.classList.toggle("has-cover", !!now.cover);
    if ((now.cover || null) !== lastCoverUrl) {
      lastCoverUrl = now.cover || null;
      applyCoverTone(lastCoverUrl);
    }

    const playing = now.state === "play";
    $("svg-play").classList.toggle("hidden", playing);
    $("svg-pause").classList.toggle("hidden", !playing);

    // next/prev доступны только когда есть что переключать
    $("btn-next").disabled = !now.has_next;
    $("btn-prev").disabled = !now.has_prev;

    if (!state.volumeTimer && typeof now.volume === "number") {
      $("volume-slider").value = String(now.volume);
      $("volume-val").textContent = `${now.volume}%`;
    }

    highlightPlaying();
  }

  let pollCounter = 0;

  async function pollNow() {
    try {
      const now = await apiGet("/api/now");
      renderNow(now);
    } catch (_e) {
      // тихо: не спамим тостами при временной недоступности
    }

    // ТИХОЕ ОБНОВЛЕНИЕ АКТИВНОЙ ВКЛАДКИ
    if (state.activeGesture) return;

    pollCounter++;
    if (state.activeTab === "orders") {
      await loadOrders({ silent: true }).catch(() => {});
    } else if (state.activeTab === "library" && !state.library.selectMode) {
      if (pollCounter % 5 === 0) {
        await loadLibrary({ silent: true }).catch(() => {});
      }
    }
  }

  /* ---------- Радио ---------- */

  async function loadRadio() {
    const loader = $("radio-loading");
    const list = $("genres-list");
    loader.classList.remove("hidden");
    list.classList.add("hidden");
    try {
      const data = await apiGet("/api/radio");
      renderGenres(data.genres || []);
      state.loaded.radio = true;
      list.classList.remove("hidden");
    } catch (_e) {
      toast("Не удалось загрузить радиостанции", "error");
    } finally {
      loader.classList.add("hidden");
    }
  }

  function renderGenres(genres) {
    const container = $("genres-list");
    container.innerHTML = "";
    genres.forEach((genre, index) => {
      const card = document.createElement("div");
      card.className = "genre-card" + (index === 0 ? "" : " collapsed");

      const header = document.createElement("button");
      header.className = "genre-header";
      header.type = "button";
      header.innerHTML = `<span class="genre-title"></span>
        <span class="genre-chevron"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m6 9 6 6 6-6"/></svg></span>`;
      header.querySelector(".genre-title").textContent = genre.name;
      header.addEventListener("click", () => card.classList.toggle("collapsed"));

      const stations = document.createElement("div");
      stations.className = "genre-stations";
      (genre.stations || []).forEach((station) => stations.appendChild(stationRow(station)));

      card.append(header, stations);
      container.appendChild(card);
    });
  }

  function stationRow(station) {
    const row = document.createElement("button");
    row.type = "button";
    row.className = "station-row";
    row.dataset.stationId = station.id;
    row.innerHTML = '<span class="station-name"></span><span class="playing-eq hidden"><span class="eq-bar"></span><span class="eq-bar"></span><span class="eq-bar"></span></span>';
    row.querySelector(".station-name").textContent = station.name;
    row.addEventListener("click", () => playStation(station));
    return row;
  }

  async function playStation(station) {
    try {
      await apiPost("/api/play", { station_id: station.id });
      toast(`Играю: ${station.name}`, "success");
      pollNow();
    } catch (_e) {
      toast("Не удалось включить станцию", "error");
    }
  }

  /* ---------- Списки треков (заказы / библиотека) ---------- */

  function renderTracks(listEl, items, source, options = {}) {
    const selectable = !!options.selectable && state.library.selectMode;
    listEl.innerHTML = "";
    items.forEach((item, index) => {
      const li = document.createElement("li");
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "track-item";
      btn.dataset.title = item.title || "";
      btn.dataset.id = item.id || "";

      const isLibrary = (source === "library");
      const isOrders = (source === "orders");
      const isWave = item.state === "wave";
      if (isWave) btn.classList.add("wave");

      if (selectable) {
        const on = state.library.selected.has(item.id);
        if (on) btn.classList.add("selected");
        const check = document.createElement("span");
        check.className = "track-check";
        check.innerHTML = on ? CHECK_SVG : "";
        btn.appendChild(check);
      }

      const body = document.createElement("div");
      body.className = "track-body";
      const title = document.createElement("span");
      title.className = "track-title";
      title.textContent = item.title || "Без названия";
      const artist = document.createElement("span");
      artist.className = "track-artist";
      let sub = item.subtitle;
      if (!sub && isWave) sub = item.source === "disk" ? "с диска" : "с сервера";
      artist.textContent = sub || "";
      body.append(title, artist);

      const dur = document.createElement("span");
      dur.className = "track-duration";
      dur.textContent = formatDuration(item.duration);

      btn.append(body, dur);

      if (isLibrary && !selectable) {
        li.className = "track-wrapper";
        const hint = document.createElement("div");
        hint.className = "swipe-hint-bg delete-hint";
        hint.textContent = "Удалить";
        li.appendChild(hint);
      } else if (isOrders) {
        li.className = "track-wrapper";
        if (item.removable !== false) {
          const hint = document.createElement("div");
          hint.className = "swipe-hint-bg remove-hint";
          hint.textContent = "Убрать";
          li.appendChild(hint);
        }
      }

      let pressTimer = null;
      let isLongPress = false;
      let pointerStartX = 0;
      let pointerStartY = 0;
      let isDragging = false;
      let isSwiping = false;
      let swipeDistance = 0;
      let toastShown = false;

      if ((isLibrary || isOrders) && !isWave) {
        li.className = "track-wrapper";

        btn.addEventListener("pointerdown", (e) => {
          if (e.button !== 0) return;
          if (isLibrary && state.library.selectMode) return;

          pointerStartX = e.clientX;
          pointerStartY = e.clientY;
          isDragging = true;
          isSwiping = false;
          swipeDistance = 0;
          toastShown = false;
          state.activeGesture = true;
          
          li.style.setProperty("--swipe-x", "0px");
          btn.setPointerCapture(e.pointerId);

          if (isLibrary && !state.library.selectMode) {
            isLongPress = false;
            btn.classList.add("holding");
            pressTimer = setTimeout(() => {
              isLongPress = true;
              btn.classList.remove("holding");
              
              if (navigator.vibrate) navigator.vibrate(50);
              
              setLibrarySelectMode(true);
              toggleLibrarySelection(item.id, btn);
            }, 500);
          }
        });

        btn.addEventListener("pointermove", (e) => {
          if (!isDragging) return;
          if (isLibrary && state.library.selectMode) return;

          const dx = e.clientX - pointerStartX;
          const dy = e.clientY - pointerStartY;

          if (!isSwiping && Math.abs(dx) > 10 && Math.abs(dx) > Math.abs(dy) * 1.5) {
            isSwiping = true;
            if (pressTimer) {
              clearTimeout(pressTimer);
              pressTimer = null;
              btn.classList.remove("holding");
            }
          }

          if (isSwiping) {
            if (isOrders && item.removable === false) {
              if (!toastShown && dx > 10) {
                toast("Нельзя: это буфер для подкачки", "info");
                toastShown = true;
              }
              li.style.setProperty("--swipe-x", "0px");
              isDragging = false;
              isSwiping = false;
              btn.style.transition = "transform 0.2s ease";
              btn.style.transform = "translateX(0)";
              btn.releasePointerCapture(e.pointerId);
              return;
            }

            swipeDistance = dx;
            if (dx > 0) {
              const threshold = btn.offsetWidth * 0.5;
              let translateVal = dx;
              if (dx > threshold) {
                translateVal = threshold + (dx - threshold) * 0.35;
              }
              li.style.setProperty("--swipe-x", `${translateVal}px`);
              btn.style.transition = "none";
              btn.style.transform = `translateX(${translateVal}px)`;
            } else {
              li.style.setProperty("--swipe-x", "0px");
              btn.style.transition = "none";
              btn.style.transform = "translateX(0)";
            }
          }
          
          if (pressTimer && (Math.abs(dx) > 10 || Math.abs(dy) > 10)) {
            clearTimeout(pressTimer);
            pressTimer = null;
            btn.classList.remove("holding");
          }
        });

        btn.addEventListener("pointerup", (e) => {
          if (!isDragging) return;
          isDragging = false;
          if (isLibrary && state.library.selectMode) return;
          
          btn.releasePointerCapture(e.pointerId);

          if (pressTimer) {
            clearTimeout(pressTimer);
            pressTimer = null;
          }
          btn.classList.remove("holding");

          if (isSwiping) {
            const threshold = btn.offsetWidth * 0.5;
            if (swipeDistance > threshold) {
              li.style.setProperty("--swipe-x", "100%");
              btn.style.transition = "transform 0.15s ease-out";
              btn.style.transform = "translateX(100%)";

              if (isLibrary) {
                setTimeout(() => {
                  deleteSingleTrack(item.id, item.title || "Без названия", btn);
                }, 150);
              } else if (isOrders) {
                setTimeout(() => {
                  removeSingleOrder(item.id, btn);
                }, 150);
              }
            } else {
              li.style.setProperty("--swipe-x", "0px");
              btn.style.transition = "transform 0.2s cubic-bezier(0.16, 1, 0.3, 1)";
              btn.style.transform = "translateX(0)";
            }
            setTimeout(() => { isSwiping = false; }, 50);
          }
          setTimeout(() => {
            state.activeGesture = false;
          }, 300);
        });

        btn.addEventListener("pointercancel", (e) => {
          if (pressTimer) {
            clearTimeout(pressTimer);
            pressTimer = null;
          }
          btn.classList.remove("holding");
          btn.style.transition = "transform 0.2s ease";
          btn.style.transform = "translateX(0)";
          li.style.setProperty("--swipe-x", "0px");
          isDragging = false;
          isSwiping = false;
          state.activeGesture = false;
        });
      }

      btn.addEventListener("click", (e) => {
        if (isWave) {
          e.preventDefault();
          e.stopPropagation();
          return;
        }
        if (source === "library" && isLongPress) {
          isLongPress = false;
          e.preventDefault();
          e.stopPropagation();
          return;
        }

        if (isSwiping) {
          e.preventDefault();
          e.stopPropagation();
          return;
        }

        if (selectable) {
          toggleLibrarySelection(item.id, btn);
        } else {
          playTrack(source, index, item);
        }
      });

      li.appendChild(btn);
      listEl.appendChild(li);
    });
  }

  async function playTrack(source, index, item) {
    try {
      await apiPost("/api/play", { source, index });
      toast(`Играю: ${item.title || ""}`, "success");
      pollNow();
    } catch (_e) {
      toast("Не удалось включить трек", "error");
    }
  }

  function updateOrdersWave(pending) {
    // Ненавязчивая подсказка «Загружаю волну…» — пока список наполняется.
    const wave = $("orders-wave");
    if (wave) wave.classList.toggle("hidden", !pending);
  }

  async function loadOrders(options = {}) {
    const silent = !!options.silent;
    if (!silent) {
      closeAllSwipedRows();
      const loader = $("orders-loading");
      const empty = $("orders-empty");
      const wrap = $("orders-list-container");
      loader.classList.remove("hidden");
      empty.classList.add("hidden");
      wrap.classList.add("hidden");
    }
    try {
      const data = await apiGet("/api/orders");
      const items = data.items || [];
      const pending = !!data.pending;

      const isPlayingTitle = state.now.source === "song" ? state.now.title : "";
      const signature = `${pending}|` + items.map(item => `${item.id}_${item.removable !== false}_${item.title === isPlayingTitle}`).join("|");

      if (silent && state.signatures.orders === signature) {
        updateOrdersWave(pending);
        return;
      }
      state.signatures.orders = signature;
      updateOrdersWave(pending);

      const empty = $("orders-empty");
      const wrap = $("orders-list-container");

      if (items.length === 0) {
        const text = $("orders-empty-text");
        const hint = $("orders-empty-hint");
        if (text) text.textContent = pending ? "Загружаю волну…" : "Список пуст";
        if (hint) hint.textContent = pending
          ? "Скоро приедут треки новой волны"
          : "Закажите композицию выше — она встанет в очередь";
        empty.classList.remove("hidden");
        wrap.classList.add("hidden");
      } else {
        empty.classList.add("hidden");
        renderTracks($("orders-list"), items, "orders");
        wrap.classList.remove("hidden");
      }
    } catch (_e) {
      if (!silent) {
        toast("Не удалось загрузить заказы", "error");
      }
    } finally {
      if (!silent) {
        $("orders-loading").classList.add("hidden");
      }
      highlightPlaying();
    }
  }

  async function loadLibrary(options = {}) {
    const silent = !!options.silent;
    if (!silent) {
      closeAllSwipedRows();
      const loader = $("library-loading");
      const empty = $("library-empty");
      const wrap = $("library-list-container");
      loader.classList.remove("hidden");
      empty.classList.add("hidden");
      wrap.classList.add("hidden");
    }
    try {
      const data = await apiGet("/api/library");
      const items = data.items || [];

      const isPlayingTitle = state.now.source === "song" ? state.now.title : "";
      const signature = items.map(item => `${item.id}_${item.title === isPlayingTitle}`).join("|");
      
      if (silent && state.signatures.library === signature) {
        return;
      }
      state.signatures.library = signature;

      const empty = $("library-empty");
      const wrap = $("library-list-container");

      if (items.length === 0) {
        empty.classList.remove("hidden");
        wrap.classList.add("hidden");
        state.library.selectMode = false;
        state.library.selected.clear();
        $("btn-library-select").classList.add("hidden");
        $("library-edit-actions").classList.add("hidden");
      } else {
        empty.classList.add("hidden");
        renderTracks($("library-list"), items, "library", { selectable: true });
        wrap.classList.remove("hidden");
        $("btn-library-select").classList.remove("hidden");
      }
    } catch (_e) {
      if (!silent) {
        toast("Не удалось загрузить библиотеку", "error");
      }
    } finally {
      if (!silent) {
        $("library-loading").classList.add("hidden");
      }
      highlightPlaying();
    }
  }

  /* ---------- Библиотека: режим выбора и удаление ---------- */

  function updateLibraryActions() {
    const btn = $("btn-library-delete-selected");
    if (!btn) return;
    const count = state.library.selected.size;
    btn.textContent = `Удалить (${count})`;
    btn.disabled = count === 0;
  }

  function setLibrarySelectMode(on) {
    closeAllSwipedRows();
    state.library.selectMode = on;
    state.library.selected.clear();
    const btnSelect = $("btn-library-select");
    btnSelect.textContent = on ? "Отмена" : "Выбрать";
    btnSelect.classList.toggle("active-cancel", on);
    $("library-edit-actions").classList.toggle("hidden", !on);
    updateLibraryActions();
    loadLibrary();
  }

  function toggleLibrarySelection(id, btn) {
    const check = btn.querySelector(".track-check");
    if (state.library.selected.has(id)) {
      state.library.selected.delete(id);
      btn.classList.remove("selected");
      if (check) check.innerHTML = "";
    } else {
      state.library.selected.add(id);
      btn.classList.add("selected");
      if (check) check.innerHTML = CHECK_SVG;
    }
    updateLibraryActions();
  }

  function setAllLibrarySelection(selected) {
    state.library.selected.clear();
    document.querySelectorAll("#library-list .track-item").forEach((btn) => {
      const check = btn.querySelector(".track-check");
      if (selected) {
        state.library.selected.add(btn.dataset.id);
        btn.classList.add("selected");
        if (check) check.innerHTML = CHECK_SVG;
      } else {
        btn.classList.remove("selected");
        if (check) check.innerHTML = "";
      }
    });
    updateLibraryActions();
  }

  async function deleteSelectedLibrary() {
    const ids = [...state.library.selected];
    if (ids.length === 0) return;
    if (!window.confirm(`Удалить выбранные треки (${ids.length})? Это необратимо.`)) return;

    const btn = $("btn-library-delete-selected");
    btn.disabled = true;
    try {
      const res = await apiPost("/api/library/delete", { items: ids });
      toast(`Удалено: ${res.deleted != null ? res.deleted : ids.length}`, "success");
      state.library.selected.clear();
      setLibrarySelectMode(false);
    } catch (_e) {
      toast("Не удалось удалить треки", "error");
      updateLibraryActions();
    }
  }

  async function deleteSingleTrack(id, title, btn) {
    if (!window.confirm(`Удалить «${title}»? Это необратимо.`)) {
      if (btn) {
        btn.style.transition = "transform 0.2s cubic-bezier(0.16, 1, 0.3, 1)";
        btn.style.transform = "translateX(0)";
      }
      return;
    }

    try {
      const res = await apiPost("/api/library/delete", { items: [id] });
      toast(`Удалено: ${res.deleted != null ? res.deleted : 1}`, "success");
      loadLibrary();
    } catch (_e) {
      toast("Не удалось удалить трек", "error");
      if (btn) {
        btn.style.transition = "transform 0.2s cubic-bezier(0.16, 1, 0.3, 1)";
        btn.style.transform = "translateX(0)";
      }
    }
  }

  async function removeSingleOrder(id, btn) {
    try {
      const res = await apiPost("/api/orders/remove", { items: [id] });
      toast("Убрано", "success");
      loadOrders();
    } catch (err) {
      toast(err.message || "Не удалось убрать трек", "error");
      if (btn) {
        btn.style.transition = "transform 0.2s cubic-bezier(0.16, 1, 0.3, 1)";
        btn.style.transform = "translateX(0)";
      }
    }
  }

  function closeAllSwipedRows() {
    document.querySelectorAll(".track-item.swiped").forEach((btn) => {
      btn.classList.remove("swiped");
      btn.style.transform = "";
    });
    // Гасим сдвиг подложки, если вкладку переключили во время свайпа.
    document.querySelectorAll(".track-wrapper").forEach((li) => li.style.removeProperty("--swipe-x"));
  }

  function initLibraryToolbar() {
    $("btn-library-select").addEventListener("click", () => setLibrarySelectMode(!state.library.selectMode));
    $("btn-library-select-all").addEventListener("click", () => setAllLibrarySelection(true));
    $("btn-library-deselect-all").addEventListener("click", () => setAllLibrarySelection(false));
    $("btn-library-delete-selected").addEventListener("click", deleteSelectedLibrary);
  }

  /* ---------- Подсветка активного ---------- */

  function highlightPlaying() {
    const now = state.now;

    document.querySelectorAll(".station-row").forEach((row) => {
      const active = now.source === "radio" && now.station_id && row.dataset.stationId === now.station_id;
      row.classList.toggle("playing-now", !!active);
      const eq = row.querySelector(".playing-eq");
      if (eq) eq.classList.toggle("hidden", !active);
    });

    document.querySelectorAll(".track-item").forEach((row) => {
      const active = now.source === "song" && now.title && row.dataset.title === now.title;
      row.classList.toggle("playing-now", !!active);
    });
  }

  /* ---------- Управление ---------- */

  function initControls() {
    $("btn-play-pause").addEventListener("click", () => control("toggle"));
    $("btn-next").addEventListener("click", () => control("next"));
    $("btn-prev").addEventListener("click", () => control("prev"));
    $("btn-weather").addEventListener("click", () => announce("weather"));
    $("btn-holidays").addEventListener("click", () => announce("holidays"));
  }

  async function control(action) {
    try {
      await apiPost("/api/control", { action });
      pollNow();
    } catch (_e) {
      toast("Команда не выполнена", "error");
    }
  }

  async function announce(kind) {
    const btn = $(kind === "weather" ? "btn-weather" : "btn-holidays");
    if (btn.disabled) return;
    const label = kind === "weather" ? "погоду" : "праздники";
    btn.disabled = true;
    toast(`Включаю ${label}…`, "info");
    try {
      await apiPost("/api/announce", { kind });
      pollNow();
    } catch (e) {
      toast((e && e.message) || "Не удалось включить объявление", "error");
    } finally {
      btn.disabled = false;
    }
  }

  function initVolume() {
    const slider = $("volume-slider");
    slider.value = String(SAFE_DEFAULT_VOLUME);
    $("volume-val").textContent = `${SAFE_DEFAULT_VOLUME}%`;

    slider.addEventListener("input", () => {
      const value = Number(slider.value);
      $("volume-val").textContent = `${value}%`;
      clearTimeout(state.volumeTimer);
      state.volumeTimer = setTimeout(async () => {
        state.volumeTimer = null;
        try {
          await apiPost("/api/volume", { volume: value });
        } catch (_e) {
          toast("Не удалось изменить громкость", "error");
        }
      }, VOLUME_DEBOUNCE_MS);
    });
  }

  /* ---------- Заказ ---------- */

  function initOrderForm() {
    const form = $("order-form");
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const input = $("order-input");
      const query = input.value.trim();
      if (!query) return;

      const submit = $("order-submit");
      const text = $("submit-text");
      const spinner = $("submit-spinner");
      submit.disabled = true;
      text.classList.add("hidden");
      spinner.classList.remove("hidden");
      try {
        const res = await apiPost("/api/order", { query });
        const queued = Array.isArray(res.queued) ? res.queued : [];
        if (queued.length) {
          const extra = queued.length > 1 ? ` … и ещё ${queued.length - 1}` : "";
          toast(`Заказ отправлен. Из библиотеки в очередь: ${queued[0]}${extra}`, "success");
        } else {
          toast("Заказ отправлен", "success");
        }
        input.value = "";
        loadOrders();
      } catch (_e) {
        toast("Не удалось отправить заказ", "error");
      } finally {
        submit.disabled = false;
        spinner.classList.add("hidden");
        text.classList.remove("hidden");
      }
    });
  }

  /* ---------- Утилиты ---------- */

  function formatDuration(seconds) {
    const s = Number(seconds);
    if (!s || s <= 0) return "";
    const m = Math.floor(s / 60);
    const rest = Math.floor(s % 60);
    return `${m}:${String(rest).padStart(2, "0")}`;
  }

  /* ---------- Запуск ---------- */

  function init() {
    initTabs();
    initControls();
    initVolume();
    initOrderForm();
    initLibraryToolbar();

    loadRadio();
    pollNow();
    setInterval(pollNow, POLL_MS);

    // при возврате во вкладку — обновить «сейчас играет» и контент активного таба
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) {
        pollNow();
        if (state.activeTab === "orders" && !state.activeGesture) {
          loadOrders({ silent: true }).catch(() => {});
        } else if (state.activeTab === "library" && !state.activeGesture && !state.library.selectMode) {
          loadLibrary({ silent: true }).catch(() => {});
        }
      }
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
