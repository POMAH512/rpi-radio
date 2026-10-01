/* ====================================================
   Домашнее Радио — БРАУЗЕРНЫЙ КАНАЛ (порт 8082).
   Отдельный фронтенд: звук выводит <audio> клиента, очереди/волна — свои
   (серверный канал /api/browser/*). Разметка и стили — как на 8081.
   Без сборки и внешних зависимостей.
   ==================================================== */

(() => {
  "use strict";

  const POLL_MS = 3000;
  const VOLUME_DEBOUNCE_MS = 200;
  const TOAST_MS = 3000;
  const SAFE_DEFAULT_VOLUME = 30;

  const $ = (id) => document.getElementById(id);

  /* Идентификатор устройства: своя очередь/волна у каждого браузера.
     Генерируем один раз и храним в localStorage. "public" не используем —
     это легаси-канал без сессии. */
  function deviceSid() {
    let sid = null;
    try { sid = localStorage.getItem("radio_sid"); } catch (_e) { sid = null; }
    if (!sid || sid === "public") {
      if (window.crypto && typeof window.crypto.randomUUID === "function") {
        sid = window.crypto.randomUUID();
      } else {
        sid = "d" + Date.now().toString(36) + Math.random().toString(36).slice(2, 10);
      }
      try { localStorage.setItem("radio_sid", sid); } catch (_e) { /* приватный режим */ }
    }
    return sid;
  }

  const SID = deviceSid();

  function coverUrl(id) {
    return "/api/browser/cover/" + encodeURIComponent(id);
  }

  const state = {
    now: { state: "stop", volume: SAFE_DEFAULT_VOLUME, source: null, station_id: null, title: "", subtitle: "", has_next: false, has_prev: false },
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
    const res = await fetch(path, { headers: { Accept: "application/json", "X-Client-Id": SID } });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.error) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  async function apiPost(path, body) {
    const res = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json", "X-Client-Id": SID },
      body: JSON.stringify(body || {}),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.ok === false || data.error) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  function streamUrl(id) {
    return "/api/browser/stream/" + encodeURIComponent(id);
  }

  /* ---------- Локальный плеер ---------- */

  const player = {
    _audio: null,
    _currentId: null,
    _source: null,        // "radio" | "song" | null
    _hasCover: false,
    _wantPlay: false,
    _fallbackActive: false,
    _stations: {},        // id -> {id,name,url,genreName}
    _stationIds: [],
    _ordersLocal: [],
    _history: [],         // проигранные локальные треки (для «назад»)
    _future: [],          // треки, от которых вернулись «назад» (для «вперёд»)

    init() {
      this._audio = $("audio");
      if (!this._audio) return;
      this._audio.volume = SAFE_DEFAULT_VOLUME / 100;
      this._audio.addEventListener("ended", () => { if (this._source === "song") this.advance(); });
      this._audio.addEventListener("play", () => { state.now.state = "play"; renderNow(state.now); });
      this._audio.addEventListener("pause", () => { if (!this._audio.ended) { state.now.state = "pause"; renderNow(state.now); } });
    },

    setStations(genres) {
      const map = {}; const ids = [];
      (genres || []).forEach((genre) => {
        (genre.stations || []).forEach((s) => {
          map[s.id] = { id: s.id, name: s.name, url: s.url, genreName: genre.name };
          ids.push(s.id);
        });
      });
      this._stations = map;
      this._stationIds = ids;
    },

    getNow() { return state.now; },

    _refreshNav() {
      const n = state.now;
      if (n.source === "radio") { n.has_next = true; n.has_prev = true; return; }
      if (n.source === "song") {
        const idx = this._ordersLocal.findIndex((q) => q.id === this._currentId);
        n.has_next = this._future.length > 0 || (idx >= 0 && idx < this._ordersLocal.length - 1);
        n.has_prev = this._history.length > 0 || idx > 0;
      } else { n.has_next = false; n.has_prev = false; }
    },

    async playStation(station, fallback) {
      const s = this._stations[station.id] || station;
      this._source = "radio";
      this._fallbackActive = !!fallback;
      this._currentId = null;
      this._hasCover = false;
      this._history.length = 0;
      this._future.length = 0;
      this._wantPlay = true;
      this._audio.src = s.url;
      try { await this._audio.play(); } catch (_e) {}
      state.now = { state: "play", volume: Math.round(this._audio.volume * 100), source: "radio", station_id: s.id, title: s.name, subtitle: s.genreName || (fallback ? "заглушка" : ""), has_next: true, has_prev: true };
      try { await apiPost("/api/browser/play", { source: "radio", station_id: s.id }); } catch (_e) {}
      renderNow(state.now);
      highlightPlaying();
    },

    async playTrack(source, index, item) {
      let res = null;
      try { res = await apiPost("/api/browser/play", { source, index }); } catch (e) { throw e; }
      const it = (res && res.item) || item;
      if (!it || !it.id) throw new Error("Трек не найден");
      this._playFile(it.id, it.title, it.subtitle, it.cover);
    },

    _playFile(file, title, subtitle, hasCover, fromNav) {
      // История для кнопок «назад/вперёд»: запоминаем текущий трек, когда
      // переходим на другой (кроме переходов по самой истории/будущему).
      if (!fromNav && this._source === "song" && this._currentId && this._currentId !== file) {
        this._history.push({ id: this._currentId, title: state.now.title, subtitle: state.now.subtitle, hasCover: this._hasCover });
        if (this._history.length > 50) this._history.shift();
        this._future.length = 0;
      }
      this._currentId = file;
      this._source = "song";
      this._hasCover = !!hasCover;
      this._fallbackActive = false;
      this._wantPlay = true;
      this._audio.src = streamUrl(file);
      try { this._audio.play(); } catch (_e) {}
      state.now = { state: "play", volume: Math.round(this._audio.volume * 100), source: "song", station_id: null, title: title || "", subtitle: subtitle || "", has_next: false, has_prev: false };
      this._refreshNav();
      renderNow(state.now);
      highlightPlaying();
    },

    _stopLocal() {
      this._audio.pause();
      this._currentId = null;
      this._hasCover = false;
      this._history.length = 0;
      this._future.length = 0;
      state.now = { state: "stop", volume: Math.round(this._audio.volume * 100), source: this._source, station_id: null, title: "", subtitle: "", has_next: false, has_prev: false };
    },

    async control(action) {
      switch (action) {
        case "play":
          await this._resumeOrStart();
          break;
        case "pause":
          this._audio.pause();
          break;
        case "stop":
          this._wantPlay = false;
          this._audio.pause();
          state.now.state = "stop";
          renderNow(state.now);
          break;
        case "toggle":
          if (this._audio.paused) await this._resumeOrStart();
          else this._audio.pause();
          break;
        case "next":
          if (this._source === "radio") this._neighbour(1);
          else if (this._source === "song") await this._goNext();
          break;
        case "prev":
          if (this._source === "radio") this._neighbour(-1);
          else if (this._source === "song") this._goPrev();
          break;
      }
    },

    async _resumeOrStart() {
      if (this._source === "radio" && this._audio.getAttribute("src")) {
        this._wantPlay = true;
        try { await this._audio.play(); } catch (_e) {}
        return;
      }
      if (this._source === "song" && this._currentId && this._audio.getAttribute("src")) {
        this._wantPlay = true;
        try { await this._audio.play(); } catch (_e) {}
        return;
      }
      // ничего не выбрано — стартуем с фронта своей очереди
      if (!this._ordersLocal.length) {
        try { await loadOrders({ silent: true }); } catch (_e) {}
      }
      const front = this._ordersLocal[0];
      if (front) { this._playFile(front.id, front.title, front.subtitle, front.cover); }
    },

    _neighbour(step) {
      const ids = this._stationIds;
      if (!ids.length) return;
      let idx = ids.indexOf(state.now.station_id);
      if (idx === -1) idx = step > 0 ? -1 : 0;
      const targetId = ids[(idx + step + ids.length) % ids.length];
      const s = this._stations[targetId];
      if (s) this.playStation(s);
    },

    async advance() {
      const finished = this._currentId;
      let res = null;
      try { res = await apiPost("/api/browser/advance", { id: finished || "" }); } catch (_e) { this._stopLocal(); return; }
      const item = res && res.item;
      if (item && item.id) this._playFile(item.id, item.title, item.subtitle, item.cover);
      else { this._stopLocal(); }
      loadOrders({ silent: true }).catch(() => {});
    },

    // «Вперёд»: сначала — трек, от которого вернулись «назад», иначе следующий
    // в очереди с сервера (как у станций — переключение, а не перемотка).
    async _goNext() {
      if (this._future.length) {
        const item = this._future.pop();
        if (this._currentId && this._currentId !== item.id) {
          this._history.push({ id: this._currentId, title: state.now.title, subtitle: state.now.subtitle, hasCover: this._hasCover });
        }
        this._playFile(item.id, item.title, item.subtitle, item.hasCover, true);
        return;
      }
      // Переключать есть куда только если текущий трек не последний в очереди.
      const idx = this._ordersLocal.findIndex((q) => q.id === this._currentId);
      if (idx >= 0 && idx < this._ordersLocal.length - 1) await this.advance();
    },

    // «Назад»: возврат к предыдущему проигранному треку; если истории нет —
    // начинаем текущий трек сначала (для живого потока не вызывается).
    _goPrev() {
      if (this._history.length) {
        const item = this._history.pop();
        if (this._currentId && this._currentId !== item.id) {
          this._future.push({ id: this._currentId, title: state.now.title, subtitle: state.now.subtitle, hasCover: this._hasCover });
        }
        this._playFile(item.id, item.title, item.subtitle, item.hasCover, true);
        return;
      }
      if (this._audio) this._audio.currentTime = 0;
    },

    setVolume(volume) {
      this._audio.volume = Math.max(0, Math.min(100, volume)) / 100;
      state.now.volume = volume;
    },

    // Autoplay-возобновление: приехали треки — играем фронт.
    maybeResume() {
      if (!this._wantPlay || state.now.state !== "stop") return;
      if (this._fallbackActive) return;
      if (!this._ordersLocal.length) return;
      const front = this._ordersLocal[0];
      this._playFile(front.id, front.title, front.subtitle, front.cover);
    },
  };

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
    const hasArt = now.source === "song" && player._currentId && player._hasCover;
    if (cover) {
      if (hasArt) {
        const want = coverUrl(player._currentId);
        if (cover.getAttribute("src") !== want) cover.src = want;
        cover.classList.remove("hidden");
      } else {
        cover.classList.add("hidden");
      }
    }
    // Глобальный ambient-фон включаем только при реальной обложке
    document.body.classList.toggle("has-cover", !!hasArt);
    const coverNow = hasArt ? coverUrl(player._currentId) : null;
    if (coverNow !== lastCoverUrl) {
      lastCoverUrl = coverNow;
      applyCoverTone(coverNow);
    }
    updateMediaSession(now, hasArt);

    const playing = now.state === "play";
    $("svg-play").classList.toggle("hidden", playing);
    $("svg-pause").classList.toggle("hidden", !playing);

    $("btn-next").disabled = !now.has_next;
    $("btn-prev").disabled = !now.has_prev;

    if (!state.volumeTimer && typeof now.volume === "number") {
      $("volume-slider").value = String(now.volume);
      $("volume-val").textContent = `${now.volume}%`;
    }
    highlightPlaying();
  }

  /* Медиасессия (экран блокировки / системный плеер телефона). Доступна
     только в secure context (https или localhost); по http на LAN браузер
     API не даёт — поэтому всё под guard и молча ничего не делает. */

  let mediaHandlersBound = false;

  // Обработчики медиакнопок: play/pause/stop — один раз; «вперёд/назад» —
  // динамически (setNavHandlers), чтобы ОС скрывала их, когда переключать нечего.
  function bindMediaSessionHandlers() {
    if (!("mediaSession" in navigator) || mediaHandlersBound) return;
    mediaHandlersBound = true;
    const ms = navigator.mediaSession;
    const call = (action) => () => { player.control(action); };
    ms.setActionHandler("play", call("play"));
    ms.setActionHandler("pause", call("pause"));
    ms.setActionHandler("stop", call("stop"));
    // 10-секундную перемотку НЕ поддерживаем — явно отключаем, чтобы ОС не
    // показывала её «запасным» действием, когда нет next/prev.
    ms.setActionHandler("seekbackward", null);
    ms.setActionHandler("seekforward", null);
    ms.setActionHandler("seekto", null);
  }

  // Вперёд/назад = переключение (станция/трек), без 10-секундной перемотки.
  // ВАЖНО: обработчики ставим ВСЕГДА (никогда не null) — иначе Opera вместо
  // next/prev показывает «запасную» 10-секундную перемотку. Когда переключать
  // нечего, действие просто ничего не делает.
  function setNavHandlers() {
    if (!("mediaSession" in navigator)) return;
    const ms = navigator.mediaSession;
    const call = (action) => () => { player.control(action); };
    ms.setActionHandler("nexttrack", call("next"));
    ms.setActionHandler("previoustrack", call("prev"));
  }

  function updateMediaSession(now, hasArt) {
    if (!("mediaSession" in navigator)) return;
    bindMediaSessionHandlers();
    if (!now || !now.title || now.source === null) {
      try { navigator.mediaSession.metadata = null; } catch (_e) {}
      setNavHandlers();
      return;
    }
    if (typeof MediaMetadata !== "undefined") {
      const artwork = hasArt
        ? [{ src: coverUrl(player._currentId), sizes: "512x512", type: "image/jpeg" }]
        : [];
      navigator.mediaSession.metadata = new MediaMetadata({
        title: now.title,
        artist: now.subtitle || "",
        artwork,
      });
    }
    setNavHandlers();
  }

  let pollCounter = 0;

  async function pollNow() {
    try {
      renderNow(player.getNow());
    } catch (_e) {}
    if (state.activeGesture) return;
    pollCounter++;
    if (state.activeTab === "orders") {
      await loadOrders({ silent: true }).catch(() => {});
    } else if (state.activeTab === "library" && !state.library.selectMode) {
      if (pollCounter % 5 === 0) await loadLibrary({ silent: true }).catch(() => {});
    }
  }

  /* ---------- Радио ---------- */

  async function loadRadio() {
    const loader = $("radio-loading");
    const list = $("genres-list");
    loader.classList.remove("hidden");
    list.classList.add("hidden");
    try {
      const data = await apiGet("/api/browser/radio");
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
    player.setStations(genres);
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
      await player.playStation(station);
      toast(`Играю: ${station.name}`, "success");
    } catch (_e) {
      toast("Не удалось включить станцию", "error");
    }
  }

  /* ---------- Списки треков ---------- */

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
            if (pressTimer) { clearTimeout(pressTimer); pressTimer = null; btn.classList.remove("holding"); }
          }
          if (isSwiping) {
            if (isOrders && item.removable === false) {
              if (!toastShown && dx > 10) { toast("Нельзя: этот трек играет", "info"); toastShown = true; }
              isDragging = false; isSwiping = false;
              btn.style.transition = "transform 0.2s ease"; btn.style.transform = "translateX(0)";
              btn.releasePointerCapture(e.pointerId);
              return;
            }
            swipeDistance = dx;
            if (dx > 0) {
              const threshold = btn.offsetWidth * 0.5;
              let translateVal = dx;
              if (dx > threshold) translateVal = threshold + (dx - threshold) * 0.35;
              btn.style.transition = "none";
              btn.style.transform = `translateX(${translateVal}px)`;
            } else {
              btn.style.transition = "none";
              btn.style.transform = "translateX(0)";
            }
          }
          if (pressTimer && (Math.abs(dx) > 10 || Math.abs(dy) > 10)) {
            clearTimeout(pressTimer); pressTimer = null; btn.classList.remove("holding");
          }
        });

        btn.addEventListener("pointerup", (e) => {
          if (!isDragging) return;
          isDragging = false;
          if (isLibrary && state.library.selectMode) return;
          btn.releasePointerCapture(e.pointerId);
          if (pressTimer) { clearTimeout(pressTimer); pressTimer = null; }
          btn.classList.remove("holding");
          if (isSwiping) {
            const threshold = btn.offsetWidth * 0.5;
            if (swipeDistance > threshold) {
              btn.style.transition = "transform 0.15s ease-out";
              btn.style.transform = "translateX(100%)";
              if (isLibrary) setTimeout(() => deleteSingleTrack(item.id, item.title || "Без названия", btn), 150);
              else if (isOrders) setTimeout(() => removeSingleOrder(item.id, btn), 150);
            } else {
              btn.style.transition = "transform 0.2s cubic-bezier(0.16, 1, 0.3, 1)";
              btn.style.transform = "translateX(0)";
            }
            setTimeout(() => { isSwiping = false; }, 50);
          }
          setTimeout(() => { state.activeGesture = false; }, 300);
        });

        btn.addEventListener("pointercancel", () => {
          if (pressTimer) { clearTimeout(pressTimer); pressTimer = null; }
          btn.classList.remove("holding");
          btn.style.transition = "transform 0.2s ease";
          btn.style.transform = "translateX(0)";
          isDragging = false; isSwiping = false; state.activeGesture = false;
        });
      }

      btn.addEventListener("click", (e) => {
        if (isWave) { e.preventDefault(); e.stopPropagation(); return; }
        if (source === "library" && isLongPress) { isLongPress = false; e.preventDefault(); e.stopPropagation(); return; }
        if (isSwiping) { e.preventDefault(); e.stopPropagation(); return; }
        if (selectable) toggleLibrarySelection(item.id, btn);
        else playTrack(source, index, item);
      });

      li.appendChild(btn);
      listEl.appendChild(li);
    });
  }

  async function playTrack(source, index, item) {
    try {
      await player.playTrack(source, index, item);
      toast(`Играю: ${item.title || ""}`, "success");
    } catch (_e) {
      toast("Не удалось включить трек", "error");
    }
  }

  function updateOrdersWave(pending) {
    const wave = $("orders-wave");
    if (wave) wave.classList.toggle("hidden", !pending);
  }

  async function loadOrders(options = {}) {
    const silent = !!options.silent;
    if (!silent) {
      closeAllSwipedRows();
      $("orders-loading").classList.remove("hidden");
      $("orders-empty").classList.add("hidden");
      $("orders-list-container").classList.add("hidden");
    }
    try {
      const data = await apiGet("/api/browser/queue");
      const rawItems = data.items || [];
      const pending = !!data.pending;
      const fallback = data.fallback || null;

      // Локальные (не волновые) элементы + пометка «играет сейчас».
      const local = rawItems.filter((it) => it.state !== "wave");
      player._ordersLocal = local;
      rawItems.forEach((it) => { if (it.state !== "wave") it.removable = it.id !== player._currentId; });

      const isPlayingTitle = state.now.source === "song" ? state.now.title : "";
      const signature = `${pending}|` + rawItems.map(item => `${item.id}_${item.removable !== false}_${item.title === isPlayingTitle}`).join("|");
      if (silent && state.signatures.orders === signature) {
        updateOrdersWave(pending);
        player.maybeResume();
        player._refreshNav();
        return;
      }
      state.signatures.orders = signature;
      updateOrdersWave(pending);

      const empty = $("orders-empty");
      const wrap = $("orders-list-container");
      if (rawItems.length === 0) {
        const text = $("orders-empty-text");
        const hint = $("orders-empty-hint");
        if (text) text.textContent = pending ? "Загружаю волну…" : "Список пуст";
        if (hint) hint.textContent = pending ? "Скоро приедут треки новой волны" : "Закажите композицию выше — она встанет в очередь";
        empty.classList.remove("hidden");
        wrap.classList.add("hidden");
      } else {
        empty.classList.add("hidden");
        renderTracks($("orders-list"), rawItems, "orders");
        wrap.classList.remove("hidden");
      }

      // Заглушка: очередь пуста, а есть fallback-станция — играем её (если слушаем).
      if (!local.length && fallback && player._wantPlay && !player._fallbackActive) {
        player.playStation(fallback, true).catch(() => {});
      } else {
        player.maybeResume();
      }
      player._refreshNav();
    } catch (_e) {
      if (!silent) toast("Не удалось загрузить заказы", "error");
    } finally {
      if (!silent) $("orders-loading").classList.add("hidden");
      highlightPlaying();
    }
  }

  async function loadLibrary(options = {}) {
    const silent = !!options.silent;
    if (!silent) {
      closeAllSwipedRows();
      $("library-loading").classList.remove("hidden");
      $("library-empty").classList.add("hidden");
      $("library-list-container").classList.add("hidden");
    }
    try {
      const data = await apiGet("/api/browser/library");
      const items = data.items || [];
      const isPlayingTitle = state.now.source === "song" ? state.now.title : "";
      const signature = items.map(item => `${item.id}_${item.title === isPlayingTitle}`).join("|");
      if (silent && state.signatures.library === signature) return;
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
      if (!silent) toast("Не удалось загрузить библиотеку", "error");
    } finally {
      if (!silent) $("library-loading").classList.add("hidden");
      highlightPlaying();
    }
  }

  /* ---------- Библиотека: выбор и удаление ---------- */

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
      const res = await apiPost("/api/browser/library/delete", { items: ids });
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
      if (btn) { btn.style.transition = "transform 0.2s cubic-bezier(0.16, 1, 0.3, 1)"; btn.style.transform = "translateX(0)"; }
      return;
    }
    try {
      const res = await apiPost("/api/browser/library/delete", { items: [id] });
      toast(`Удалено: ${res.deleted != null ? res.deleted : 1}`, "success");
      loadLibrary();
    } catch (_e) {
      toast("Не удалось удалить трек", "error");
      if (btn) { btn.style.transition = "transform 0.2s cubic-bezier(0.16, 1, 0.3, 1)"; btn.style.transform = "translateX(0)"; }
    }
  }

  async function removeSingleOrder(id, btn) {
    try {
      await apiPost("/api/browser/remove", { items: [id] });
      toast("Убрано", "success");
      loadOrders();
    } catch (err) {
      toast(err.message || "Не удалось убрать трек", "error");
      if (btn) { btn.style.transition = "transform 0.2s cubic-bezier(0.16, 1, 0.3, 1)"; btn.style.transform = "translateX(0)"; }
    }
  }

  function closeAllSwipedRows() {
    document.querySelectorAll(".track-item.swiped").forEach((btn) => {
      btn.classList.remove("swiped");
      btn.style.transform = "";
    });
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
    $("btn-play-pause").addEventListener("click", () => player.control("toggle"));
    $("btn-next").addEventListener("click", () => player.control("next"));
    $("btn-prev").addEventListener("click", () => player.control("prev"));
  }

  function initVolume() {
    const slider = $("volume-slider");
    slider.value = String(SAFE_DEFAULT_VOLUME);
    $("volume-val").textContent = `${SAFE_DEFAULT_VOLUME}%`;
    slider.addEventListener("input", () => {
      const value = Number(slider.value);
      $("volume-val").textContent = `${value}%`;
      clearTimeout(state.volumeTimer);
      state.volumeTimer = setTimeout(() => {
        state.volumeTimer = null;
        player.setVolume(value);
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
        const res = await apiPost("/api/browser/order", { query });
        toast(res && res.busy ? "Сервер занят — волна придёт позже" : "Заказ отправлен", "success");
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
    player.init();
    bindMediaSessionHandlers();
    initTabs();
    initControls();
    initVolume();
    initOrderForm();
    initLibraryToolbar();
    loadRadio();
    pollNow();
    setInterval(pollNow, POLL_MS);
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) {
        pollNow();
        if (state.activeTab === "orders" && !state.activeGesture) loadOrders({ silent: true }).catch(() => {});
        else if (state.activeTab === "library" && !state.activeGesture && !state.library.selectMode) loadLibrary({ silent: true }).catch(() => {});
      }
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
