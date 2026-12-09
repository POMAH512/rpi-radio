/* ====================================================
   Домашнее Радио - БРАУЗЕРНЫЙ КАНАЛ (порт 8082).
   Отдельный фронтенд: звук выводит <audio> клиента, очереди/волна - свои
   (серверный канал /api/browser/*). Разметка и стили - как на 8081.
   Без сборки и внешних зависимостей.
   ==================================================== */

(() => {
  "use strict";

  const POLL_MS = 3000;
  const TOAST_MS = 3000;

  /* Фиксированное цифровое ослабление воспроизведения (без UI).
     На 8082 нет регулятора громкости: играем чуть тише единицы, чтобы
     громкие (почти 0 dBFS) треки не звучали резко/с клиппингом. */
  const PLAYBACK_GAIN = 0.7;

  const $ = (id) => document.getElementById(id);

  /* Идентификатор устройства: своя очередь/волна у каждого браузера.
     Генерируем один раз и храним в localStorage. "public" не используем -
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

  /* Общий секрет мутирующих API (если включён в config.yaml) сервер кладёт в
     <meta name="admin-token">. Пользователь ничего не вводит: apiPost сам
     добавляет заголовок X-Admin-Token ко всем изменяющим запросам. */
  const ADMIN_TOKEN = (() => {
    const el = document.querySelector('meta[name="admin-token"]');
    return el ? (el.getAttribute("content") || "") : "";
  })();

  function withAdminToken(headers) {
    if (ADMIN_TOKEN) headers["X-Admin-Token"] = ADMIN_TOKEN;
    return headers;
  }

  // Ключ трека - relpath внутри своего корня (может содержать "/"): кодируем
  // посегментно, иначе один %2F ломает маршрут <path:rel> на сервере.
  function encodeKey(id) {
    return String(id || "").split("/").map(encodeURIComponent).join("/");
  }

  function coverUrl(id) {
    return "/api/browser/cover/" + encodeKey(id);
  }

  const state = {
    now: { state: "stop", source: null, station_id: null, title: "", subtitle: "", has_next: false, has_prev: false },
    loaded: { radio: false },
    seeking: false,
    activeTab: "radio",
    signatures: { orders: "" },
    activeGesture: false,
  };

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
      headers: withAdminToken({ "Content-Type": "application/json", Accept: "application/json", "X-Client-Id": SID }),
      body: JSON.stringify(body || {}),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.ok === false || data.error) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  /* Скачивание ZIP подборки: POST JSON'ом (form-тело сервер больше не
     принимает), с токеном, и сохранение полученного blob обычным «Сохранить
     как». Имя берём из Content-Disposition. */
  async function apiDownload(path, body) {
    const res = await fetch(path, {
      method: "POST",
      headers: withAdminToken({
        "Content-Type": "application/json",
        Accept: "application/zip, application/json",
        "X-Client-Id": SID,
      }),
      body: JSON.stringify(body || {}),
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      throw new Error(data.error || `HTTP ${res.status}`);
    }
    const blob = await res.blob();
    let name = "podborka.zip";
    const cd = res.headers.get("Content-Disposition") || "";
    const m = /filename\*?=(?:UTF-8''|")?([^";]+)/i.exec(cd);
    if (m) {
      try { name = decodeURIComponent(m[1].replace(/"/g, "").trim()); }
      catch (_e) { name = m[1].replace(/"/g, "").trim() || name; }
    }
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = name;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    return blob;
  }

  /* library_player.js отправляет экспорт скрытой HTML-формой: нативная
     отправка не умеет ни JSON, ни заголовок X-Admin-Token. Перехватываем
     только форму export-zip и повторяем её fetch'ем через apiDownload. */
  (() => {
    const nativeSubmit = HTMLFormElement.prototype.submit;
    HTMLFormElement.prototype.submit = function () {
      try {
        const action = this.getAttribute("action") || "";
        if (action.indexOf("/api/browser/export-zip") !== -1) {
          const field = this.querySelector('input[name="payload"]');
          let payload = {};
          try { payload = JSON.parse(field ? field.value : "{}"); } catch (_e) { payload = {}; }
          apiDownload("/api/browser/export-zip", payload)
            .then(() => toast("Файл подборки скачивается…", "info"))
            .catch((err) => toast(err.message || "Не удалось сохранить подборку", "error"));
          return;
        }
      } catch (_e) { /* не наша форма - обычная отправка */ }
      return nativeSubmit.call(this);
    };
  })();

  function streamUrl(id) {
    return "/api/browser/stream/" + encodeKey(id);
  }

  /* ---------- Локальный плеер ---------- */

  const player = {
    _audio: null,
    _currentId: null,
    _source: null,        // "radio" | "song" | "playlist" | null
    _coverUrl: null,      // полный URL текущей обложки (song/playlist) или null
    _hasCover: false,
    _wantPlay: false,
    _fallbackActive: false,
    _fallbackStation: null,  // {id,name,url} из /api/browser/radio, для заглушки
    _stations: {},        // id -> {id,name,url,genreName}
    _stationIds: [],
    _ordersLocal: [],
    _history: [],         // проигранные локальные треки (для «назад»)
    _future: [],          // треки, от которых вернулись «назад» (для «вперёд»)

    init() {
      this._audio = $("audio");
      if (!this._audio) return;
      this._audio.volume = PLAYBACK_GAIN;
      this._audio.addEventListener("ended", () => {
        if (this._source === "song") this.advance();
        else if (this._source === "playlist" && window.RadioLibraryPlayer) window.RadioLibraryPlayer.onEnded();
      });
      this._audio.addEventListener("play", () => { state.now.state = "play"; renderNow(state.now); });
      // Трек не декодируется (битый файл / формат не поддержан браузером):
      // события "ended" в этом случае НЕ будет, и без обработчика плеер молча
      // залипал на одном треке (случай 28.10.2026: .flac из YandexMusic).
      this._audio.addEventListener("error", () => this._recoverAudioError());
      this._audio.addEventListener("playing", () => { this._errors = 0; });
      this._audio.addEventListener("pause", () => { if (!this._audio.ended) { state.now.state = "pause"; renderNow(state.now); } });
      this._audio.addEventListener("loadedmetadata", () => syncProgress(true));
      this._audio.addEventListener("durationchange", () => syncProgress(true));
      this._audio.addEventListener("timeupdate", () => { if (!state.seeking) syncProgress(false); });
      this._audio.addEventListener("seeked", () => syncProgress(true));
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
      if (n.source === "playlist") { n.has_next = true; n.has_prev = true; return; }
      if (n.source === "song") {
        const idx = this._ordersLocal.findIndex((q) => q.id === this._currentId);
        // «Назад» доступен только если есть КУДА возвращаться: трек из истории,
        // который всё ещё лежит в буфере, либо предыдущий пункт очереди. Иначе
        // (единственный трек в буфере) кнопка выключена - см. _goPrev.
        const ids = new Set(this._ordersLocal.map((q) => q.id));
        const hist = this._history.some((h) => ids.has(h.id));
        n.has_next = this._future.length > 0 || (idx >= 0 && idx < this._ordersLocal.length - 1);
        n.has_prev = hist || idx > 0;
      } else { n.has_next = false; n.has_prev = false; }
    },

    async playStation(station, fallback) {
      const s = this._stations[station.id] || station;
      this._source = "radio";
      this._fallbackActive = !!fallback;
      this._currentId = null;
      this._hasCover = false;
      this._coverUrl = null;
      this._history.length = 0;
      this._future.length = 0;
      this._wantPlay = true;
      this._audio.src = s.url;
      try { await this._audio.play(); } catch (_e) {}
      state.now = { state: "play", source: "radio", station_id: s.id, title: s.name, subtitle: s.genreName || (fallback ? "заглушка" : ""), has_next: true, has_prev: true };
      try { await apiPost("/api/browser/play", { source: "radio", station_id: s.id }); } catch (_e) {}
      renderNow(state.now);
      highlightPlaying();
    },

    /* Плейлист библиотеки (SSD/РПи). Играем прямо из <audio> по статичному
       url из /api/browser/playlist. НИКАКИХ обращений к /api/browser/play,
       advance, remove - очередь волны/сид не трогаются вообще. */
    playPlaylist(item, subtitle) {
      if (!item || !item.url) return;
      this._source = "playlist";
      this._fallbackActive = false;
      this._currentId = null;
      this._coverUrl = item.cover_url || null;
      this._hasCover = !!item.cover_url;
      this._wantPlay = true;
      this._audio.src = item.url;
      try { this._audio.play(); } catch (_e) {}
      state.now = {
        state: "play",
        source: "playlist",
        station_id: null,
        track_id: item.id,
        title: item.title || "",
        subtitle: subtitle || "",
        has_next: true,
        has_prev: true,
      };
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
      this._coverUrl = hasCover ? coverUrl(file) : null;
      this._fallbackActive = false;
      this._wantPlay = true;
      this._audio.src = streamUrl(file);
      try { this._audio.play(); } catch (_e) {}
      state.now = { state: "play", source: "song", station_id: null, title: title || "", subtitle: subtitle || "", has_next: false, has_prev: false };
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
      state.now = { state: "stop", source: this._source, station_id: null, title: "", subtitle: "", has_next: false, has_prev: false };
    },

    // Диагностика обрыва на клиенте: на Pi такой обрыв часто не виден вообще
    // (запрос просто не доходит до конца), поэтому перед пропуском трека шлём
    // состояние <audio> на /api/browser/clientlog. Отправка не должна ломать
    // плеер: любые сетевые/форматные ошибки глотаем.
    _sendClientLog() {
      const a = this._audio;
      if (!a || !a.error) return;
      let buffered = "";
      try {
        const n = a.buffered.length;
        if (n) {
          const start = a.buffered.start(n - 1);
          const end = a.buffered.end(n - 1);
          buffered = start.toFixed(1) + "-" + end.toFixed(1);
        }
      } catch (_e) { buffered = ""; }
      const payload = {
        url: a.currentSrc || a.getAttribute("src") || "",
        code: a.error.code,
        message: a.error.message || "",
        networkState: a.networkState,
        readyState: a.readyState,
        buffered,
        currentTime: Math.round((a.currentTime || 0) * 10) / 10,
        source: (state.now && state.now.source) || this._source || "",
        ua: navigator.userAgent || "",
        ts: Math.round(Date.now() / 1000),
      };
      try {
        const body = JSON.stringify(payload);
        if (navigator.sendBeacon) {
          const blob = new Blob([body], { type: "application/json" });
          if (navigator.sendBeacon("/api/browser/clientlog", blob)) return;
        }
        fetch("/api/browser/clientlog", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body,
          keepalive: true,
        }).catch(() => {});
      } catch (_e) { /* диагностика не важнее воспроизведения */ }
    },

    // Ошибка декодирования/загрузки трека: пропускаем его, но не больше трёх
    // подряд (иначе битый плейлист крутится вечно). Для плейлиста - «следующий»
    // внутри него, для очереди радио - следующий пункт.
    _recoverAudioError() {
      if (!this._audio || !this._audio.error) return;   // сброс src/abort - не ошибка
      if (!this._audio.getAttribute("src")) return;
      this._sendClientLog();
      this._errors = (this._errors || 0) + 1;
      if (this._errors > 3) {
        this._errors = 0;
        toast("Не удалось воспроизвести трек", "error");
        return;
      }
      toast("Трек не воспроизводится - пропускаю", "error");
      if (this._source === "playlist" && window.RadioLibraryPlayer) {
        window.RadioLibraryPlayer.next();
        return;
      }
      if (this._source === "song") this._goNext();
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
          else if (this._source === "playlist" && window.RadioLibraryPlayer) window.RadioLibraryPlayer.next();
          break;
        case "prev":
          if (this._source === "radio") this._neighbour(-1);
          else if (this._source === "song") this._goPrev();
          else if (this._source === "playlist" && window.RadioLibraryPlayer) window.RadioLibraryPlayer.prev();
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
      if (this._source === "playlist" && this._audio.getAttribute("src")) {
        this._wantPlay = true;
        try { await this._audio.play(); } catch (_e) {}
        return;
      }
      // ничего не выбрано - стартуем с фронта своей очереди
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

    // «Вперёд»: сначала - трек, от которого вернулись «назад», иначе следующий
    // в очереди с сервера (как у станций - переключение, а не перемотка).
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

    // «Назад»: только к треку, который РЕАЛЬНО есть в текущем буфере.
    // Очередь радио расходуется вперёд (advance), а «история» могла ссылаться на
    // трек, которого в буфере уже нет (его забрали/удалили снаружи) - возврат в
    // него ломал play. Одиночный трек в буфере → «назад» ничего не делает и НЕ
    // перематывает текущий в начало (для перемотки есть полоса прогресса).
    _goPrev() {
      const ids = new Set(this._ordersLocal.map((q) => q.id));
      while (this._history.length) {
        const item = this._history.pop();
        if (!ids.has(item.id)) continue;
        if (this._currentId && this._currentId !== item.id) {
          this._future.push({ id: this._currentId, title: state.now.title, subtitle: state.now.subtitle, hasCover: this._hasCover });
        }
        this._playFile(item.id, item.title, item.subtitle, item.hasCover, true);
        return;
      }
      const idx = this._ordersLocal.findIndex((q) => q.id === this._currentId);
      if (idx > 0) {
        const item = this._ordersLocal[idx - 1];
        if (this._currentId && this._currentId !== item.id) {
          this._future.push({ id: this._currentId, title: state.now.title, subtitle: state.now.subtitle, hasCover: this._hasCover });
        }
        this._playFile(item.id, item.title, item.subtitle, item.cover, true);
      }
    },

    // Autoplay-возобновление: приехали треки - играем фронт.
    maybeResume() {
      // Треки пришли, пока играла АВТОМАТИЧЕСКАЯ заглушка - возвращаемся к очереди.
      // Осознанный выбор станции пользователем сюда не попадает: _fallbackActive
      // выставляется только при playStation(station, true).
      if (this._fallbackActive && this._source === "radio" && this._ordersLocal.length) {
        const item = this._ordersLocal[0];
        this._fallbackActive = false;
        this._playFile(item.id, item.title, item.subtitle, item.cover);
        return;
      }
      if (!this._wantPlay || state.now.state !== "stop") return;
      if (this._fallbackActive) return;
      if (!this._ordersLocal.length) return;
      const front = this._ordersLocal[0];
      this._playFile(front.id, front.title, front.subtitle, front.cover);
    },

    // Заглушка (Европа Плюс) из /api/browser/radio. Возвращает false, если
    // станция не сконфигурирована/недоступна.
    playFallback() {
      if (!this._fallbackStation) return false;
      this.playStation(this._fallbackStation, true).catch(() => {});
      return true;
    },
  };

  /* ---------- Тост ---------- */

  let toastTimer = null;
  const TOAST_ICONS = {
    success: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6 9 17l-5-5"/></svg>',
    error: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M18 6 6 18M6 6l12 12"/></svg>',
    info: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M12 16v-4M12 8h.01"/><circle cx="12" cy="12" r="9"/></svg>',
    warning: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><path d="M12 9v4M12 17h.01"/></svg>',
  };

  function toast(message, type = "info") {
    const box = $("toast");
    if (!box) return;
    box.classList.remove("toast-success", "toast-error", "toast-info", "toast-warning");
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
    if (tab === "library") refreshLibraryView();
    updatePlaylistModes();
  }

  /* ---------- Плеер «сейчас играет» ---------- */

  // Светлая ли обложка - для адаптации текста к фону. Считаем один раз при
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
      } catch (_e) { /* canvas недоступен - оставляем тёмную тему */ }
    };
    img.src = url;
  }

  /* Кнопки режимов плейлиста (перемешать/повтор) показываем, когда активна
     вкладка «Библиотека» (сразу при входе) ИЛИ играет персональный плейлист
     Библиотеки (source "playlist"). Вне Библиотеки и в остановленном
     состоянии (радио, «Мой плейлист») - скрыты. */
  function updatePlaylistModes() {
    const now = state.now || {};
    const lp = window.RadioLibraryPlayer;
    const isPlaylist = state.activeTab === "library" ||
      (now.source === "playlist" && now.state !== "stop");
    const shuffleOn = !!(isPlaylist && lp && typeof lp.shuffleOn === "function" && lp.shuffleOn());
    const repeatMode = (lp && typeof lp.repeatMode === "function") ? lp.repeatMode() : "off";
    const repeatOne = isPlaylist && repeatMode === "one";

    const controls = $("player-controls");
    if (controls) controls.classList.toggle("has-modes", isPlaylist);

    const shuffleBtn = $("btn-shuffle");
    if (shuffleBtn) {
      shuffleBtn.classList.toggle("hidden", !isPlaylist);
      shuffleBtn.classList.toggle("active", shuffleOn);
      shuffleBtn.setAttribute("aria-pressed", shuffleOn ? "true" : "false");
    }

    const repeatBtn = $("btn-repeat");
    if (repeatBtn) {
      repeatBtn.classList.toggle("hidden", !isPlaylist);
      repeatBtn.classList.toggle("active", isPlaylist && repeatMode !== "off");
      repeatBtn.classList.toggle("repeat-one", repeatOne);
      repeatBtn.setAttribute("aria-pressed", (isPlaylist && repeatMode !== "off") ? "true" : "false");
    }
  }

  function renderNow(now) {
    state.now = now;
    $("player-title").textContent = now.title || (now.station_id ? "Радио" : "Ничего не играет");
    $("player-subtitle").textContent = now.subtitle || "";

    const cover = $("player-cover");
    // Обложка есть у локального трека (song) и у записи плейлиста (playlist);
    // url хранится в player._coverUrl (плейлист отдаёт готовый cover_url).
    const hasArt = !!(player._coverUrl && (now.source === "song" || now.source === "playlist"));
    if (cover) {
      if (hasArt) {
        if (cover.getAttribute("src") !== player._coverUrl) cover.src = player._coverUrl;
        cover.classList.remove("hidden");
      } else {
        cover.classList.add("hidden");
      }
    }
    // Глобальный ambient-фон включаем только при реальной обложке
    document.body.classList.toggle("has-cover", !!hasArt);
    const coverNow = hasArt ? player._coverUrl : null;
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

    const audio = player._audio;
    const seekable = (now.source === "song" || now.source === "playlist") && now.state !== "stop" &&
      audio && isFinite(audio.duration) && audio.duration > 0;
    const progressSlider = $("progress-slider");
    const progressTotal = $("progress-total");
    if (progressSlider) progressSlider.disabled = !seekable;
    if (seekable) {
      if (progressTotal) progressTotal.classList.remove("hidden");
      syncProgress(true);
    } else {
      if (progressSlider) progressSlider.value = "0";
      if (progressTotal) progressTotal.classList.add("hidden");
      const progressCur = $("progress-current");
      if (progressCur) progressCur.textContent = "0:00";
    }
    highlightPlaying();
    updatePlaylistModes();
  }

  /* Медиасессия (экран блокировки / системный плеер телефона). Доступна
     только в secure context (https или localhost); по http на LAN браузер
     API не даёт - поэтому всё под guard и молча ничего не делает. */

  let mediaHandlersBound = false;

  // Обработчики медиакнопок: play/pause/stop - один раз; «вперёд/назад» -
  // динамически (setNavHandlers), чтобы ОС скрывала их, когда переключать нечего.
  function bindMediaSessionHandlers() {
    if (!("mediaSession" in navigator) || mediaHandlersBound) return;
    mediaHandlersBound = true;
    const ms = navigator.mediaSession;
    const call = (action) => () => { player.control(action); };
    ms.setActionHandler("play", call("play"));
    ms.setActionHandler("pause", call("pause"));
    ms.setActionHandler("stop", call("stop"));
    // 10-секундную перемотку НЕ поддерживаем - явно отключаем, чтобы ОС не
    // показывала её «запасным» действием, когда нет next/prev.
    ms.setActionHandler("seekbackward", null);
    ms.setActionHandler("seekforward", null);
    ms.setActionHandler("seekto", null);
  }

  // Вперёд/назад = переключение (станция/трек), без 10-секундной перемотки.
  // ВАЖНО: обработчики ставим ВСЕГДА (никогда не null) - иначе Opera вместо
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
        ? [{ src: player._coverUrl, sizes: "512x512", type: "image/jpeg" }]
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
    } else if (state.activeTab === "library") {
      if (pollCounter % 5 === 0) await refreshLibraryView({ silent: true }).catch(() => {});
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
      player._fallbackStation = data.fallback || null;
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
    listEl.innerHTML = "";
    items.forEach((item, index) => {
      const li = document.createElement("li");
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "track-item";

      const isOrders = (source === "orders");
      const isPlaylist = (source === "playlist");
      const isWave = item.state === "wave";
      // Плейлист библиотеки: свайп вправо убирает строку из JSON (и disk, и
      // internal) - ровно как в «Моём плейлисте». Файл на SSD/в library при
      // этом НЕ трогаем. Физического удаления из плейлиста нет.
      const swipeRemove = isPlaylist;

      btn.dataset.title = item.title || "";
      btn.dataset.id = item.id || "";
      if (isWave) btn.classList.add("wave");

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

      if (swipeRemove) {
        li.className = "track-wrapper";
        const hint = document.createElement("div");
        hint.className = "swipe-hint-bg remove-hint";
        hint.textContent = "Убрать";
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

      let pointerStartX = 0;
      let pointerStartY = 0;
      let isDragging = false;
      let isSwiping = false;
      let swipeDistance = 0;
      let toastShown = false;

      if ((swipeRemove || isOrders) && !isWave) {
        li.className = "track-wrapper";

        // Единый «откáт» жеста: закрывает красную подложку, возвращает строку
        // на место и снимает активное состояние. Один и тот же путь для
        // недотянутого свайпа (<50%) и для запрещённого трека (removable=false),
        // чтобы после отмены не оставалось открытой полосы/подсказки «Убрать».
        const resetSwipe = () => {
          li.style.setProperty("--swipe-x", "0px");
          btn.style.transition = "transform 0.2s cubic-bezier(0.16, 1, 0.3, 1)";
          btn.style.transform = "translateX(0)";
          setTimeout(() => { isSwiping = false; }, 50);
          setTimeout(() => { state.activeGesture = false; }, 300);
        };

        btn.addEventListener("pointerdown", (e) => {
          if (e.button !== 0) return;
          pointerStartX = e.clientX;
          pointerStartY = e.clientY;
          isDragging = true;
          isSwiping = false;
          swipeDistance = 0;
          toastShown = false;
          state.activeGesture = true;
          // Гасим возможный «залипший» сдвиг подложки от прерванного жеста.
          li.style.setProperty("--swipe-x", "0px");
          btn.setPointerCapture(e.pointerId);
        });

        btn.addEventListener("pointermove", (e) => {
          if (!isDragging) return;
          const dx = e.clientX - pointerStartX;
          const dy = e.clientY - pointerStartY;
          if (!isSwiping && Math.abs(dx) > 10 && Math.abs(dx) > Math.abs(dy) * 1.5) {
            isSwiping = true;
          }
          if (isSwiping) {
            if (isOrders && item.removable === false) {
              if (!toastShown && dx > 10) { toast("Нельзя: этот трек играет", "info"); toastShown = true; }
              // Как и при недотянутом свайпе: тот же откáт (подложка + строка).
              isDragging = false;
              resetSwipe();
              btn.releasePointerCapture(e.pointerId);
              return;
            }
            swipeDistance = dx;
            if (dx > 0) {
              // Ведение вправо - подложка открывается на ширину сдвига.
              const threshold = btn.offsetWidth * 0.5;
              let translateVal = dx;
              if (dx > threshold) translateVal = threshold + (dx - threshold) * 0.35;
              li.style.setProperty("--swipe-x", `${translateVal}px`);
              btn.style.transition = "none";
              btn.style.transform = `translateX(${translateVal}px)`;
            } else {
              // Свайп влево/без сдвига - не показываем.
              li.style.setProperty("--swipe-x", "0px");
              btn.style.transition = "none";
              btn.style.transform = "translateX(0)";
            }
          }
        });

        btn.addEventListener("pointerup", (e) => {
          if (!isDragging) return;
          isDragging = false;
          btn.releasePointerCapture(e.pointerId);
          if (isSwiping) {
            const threshold = btn.offsetWidth * 0.5;
            if (swipeDistance > threshold) {
              li.style.setProperty("--swipe-x", "100%");
              btn.style.transition = "transform 0.15s ease-out";
              btn.style.transform = "translateX(100%)";
              if (swipeRemove) {
                setTimeout(() => {
                  if (window.RadioLibraryPlayer) window.RadioLibraryPlayer.remove(item.id, item.title || "Без названия", btn);
                }, 150);
              } else if (isOrders) {
                setTimeout(() => removeSingleOrder(item.id, btn), 150);
              }
              setTimeout(() => { isSwiping = false; }, 50);
              setTimeout(() => { state.activeGesture = false; }, 300);
            } else {
              // Недотянутый свайп - тот же общий откáт, что и для запрещённого трека.
              resetSwipe();
            }
          } else {
            setTimeout(() => { state.activeGesture = false; }, 300);
          }
        });

        btn.addEventListener("pointercancel", () => {
          btn.style.transition = "transform 0.2s ease";
          btn.style.transform = "translateX(0)";
          li.style.setProperty("--swipe-x", "0px");
          isDragging = false; isSwiping = false; state.activeGesture = false;
        });
      }

      btn.addEventListener("click", (e) => {
        if (isWave) { e.preventDefault(); e.stopPropagation(); return; }
        if (isSwiping) { e.preventDefault(); e.stopPropagation(); return; }
        if (isPlaylist) {
          if (typeof options.onPlay === "function") options.onPlay(index, item);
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

  // Относительное время для статуса загрузки: «только что», «N мин назад», …
  function relativeTime(ts) {
    const n = Number(ts);
    if (ts === null || ts === undefined || !isFinite(n)) return "";
    const sec = Math.max(0, Math.floor(Date.now() / 1000) - n);
    if (sec < 60) return "только что";
    const min = Math.floor(sec / 60);
    if (min < 60) return `${min} мин назад`;
    const hr = Math.floor(min / 60);
    if (hr < 24) return `${hr} ч назад`;
    return `${Math.floor(hr / 24)} дн назад`;
  }

  // Пассивный статус загрузки YouTube/сервера в шапке «Моего плейлиста».
  // Компактный значок-иконка: цвет и тинт кодируют состояние, а смысл и
  // подробности («загрузка N мин назад») - в title/aria-label. Видимого текста
  // нет. Обновляется на каждом loadOrders (в т.ч. тихом опросе). DOM трогаем
  // только при реальной смене состояния/подписи - чтобы не было мерцания.
  function updateDownloadStatus(download) {
    const el = $("download-status");
    if (!el) return;
    const d = download || {};
    const st = (d.state === "ok" || d.state === "down") ? d.state : "unknown";
    const rel = relativeTime(d.last_server_ok);
    let label;
    if (st === "ok") {
      label = rel ? `Ютуб: качает · загрузка ${rel}` : "Ютуб: качает";
    } else if (st === "down") {
      label = rel
        ? `Ютуб недоступен - играет из своей библиотеки · загрузка ${rel}`
        : "Ютуб недоступен - играет из своей библиотеки";
    } else {
      label = "Статус загрузки: нет данных";
    }
    if (el.dataset.state === st && el.getAttribute("aria-label") === label) return;
    el.dataset.state = st;
    el.setAttribute("aria-label", label);
    el.setAttribute("title", label);
    el.classList.remove("ok", "down", "unknown");
    el.classList.add(st);
    el.classList.remove("hidden");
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
      // Статус загрузки с YouTube/сервера - обновляем и при тихом опросе
      // (до раннего выхода по неизменной подписи списка).
      updateDownloadStatus(data.download || null);

      // Локальные (не волновые) элементы + пометка «играет сейчас».
      const local = rawItems.filter((it) => it.state !== "wave");
      player._ordersLocal = local;
      rawItems.forEach((it) => { if (it.state !== "wave") it.removable = (it.removable !== false) && (it.id !== player._currentId); });

      const isPlayingTitle = state.now.source === "song" ? state.now.title : "";
      const signature = `${pending}|` + rawItems.map(item => `${item.id}_${item.removable !== false}_${item.title === isPlayingTitle}`).join("|");
      if (silent && state.signatures.orders === signature) {
        updateOrdersWave(pending);
        // Пока играет плейлист библиотеки - НЕ возобновляем волну/заглушку.
        if (player._source !== "playlist") player.maybeResume();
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
        if (hint) hint.textContent = pending ? "Скоро приедут треки новой волны" : "Закажите композицию выше - она встанет в очередь";
        empty.classList.remove("hidden");
        wrap.classList.add("hidden");
      } else {
        empty.classList.add("hidden");
        renderTracks($("orders-list"), rawItems, "orders");
        wrap.classList.remove("hidden");
      }

      // ИЗОЛЯЦИЯ: пока играет плейлист библиотеки, опрос очереди не запускает
      // ни fallback-станцию, ни автовозобновление волны. Список «Мой плейлист»
      // при этом продолжает отрисовываться/обновляться как обычно.
      if (player._source === "playlist") {
        player._refreshNav();
        return;
      }

      // Заглушка: очередь пуста, а есть fallback-станция - играем её (если слушаем).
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

  /* Вкладка «Библиотека» = список воспроизведения из /api/browser/playlist
     (модуль library_player.js). Это ЕДИНСТВЕННЫЙ путь воспроизведения
     библиотеки: старый список /api/browser/library удалён, чтобы вкладка
     гарантированно не могла подмешать трек в волну через /api/browser/play. */
  function refreshLibraryView(options = {}) {
    if (window.RadioLibraryPlayer) return window.RadioLibraryPlayer.refresh(options);
    const loader = $("library-loading");
    if (loader) loader.classList.add("hidden");
    return Promise.resolve();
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
    // Гасим сдвиг подложки, если вкладку переключили во время свайпа.
    document.querySelectorAll(".track-wrapper").forEach((li) => li.style.removeProperty("--swipe-x"));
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
    // Локальные треки очереди: подсветка по названию (только список «Мой
    // плейлист», чтобы строки плейлиста библиотеки не подсвечивались ложно).
    document.querySelectorAll("#orders-list .track-item").forEach((row) => {
      const active = now.source === "song" && now.title && row.dataset.title === now.title;
      row.classList.toggle("playing-now", !!active);
    });
    // Плейлист библиотеки: подсветка по стабильному id записи.
    const libId = now.source === "playlist" ? now.track_id : null;
    document.querySelectorAll("#library-list .track-item").forEach((row) => {
      row.classList.toggle("playing-now", !!libId && row.dataset.id === libId);
    });
  }

  /* ---------- Управление ---------- */

  function initControls() {
    $("btn-play-pause").addEventListener("click", () => player.control("toggle"));
    $("btn-next").addEventListener("click", () => player.control("next"));
    $("btn-prev").addEventListener("click", () => player.control("prev"));

    // Режимы плейлиста Библиотеки (видны только для source "playlist").
    const shuffleBtn = $("btn-shuffle");
    if (shuffleBtn) shuffleBtn.addEventListener("click", () => {
      if (window.RadioLibraryPlayer) window.RadioLibraryPlayer.toggleShuffle();
      updatePlaylistModes();
    });
    const repeatBtn = $("btn-repeat");
    if (repeatBtn) repeatBtn.addEventListener("click", () => {
      if (window.RadioLibraryPlayer) window.RadioLibraryPlayer.cycleRepeat();
      updatePlaylistModes();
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
        if (res && res.local) toast("Сервер занят - ставлю волну из библиотеки, заказ ждёт очереди", "warning");
        else if (res && res.busy) toast("Сервер занят - заказ поставлен в очередь, волна придёт позже", "warning");
        else toast("Заказ отправлен", "success");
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

  /* ---------- Прогресс/перемотка трека ---------- */

  // Обновить ползунок и подписи времени из текущего <audio>. force=true -
  // принудительно двигать ползунок (когда не идёт перетаскивание).
  function syncProgress(force) {
    const audio = player._audio;
    const slider = $("progress-slider");
    const cur = $("progress-current");
    const tot = $("progress-total");
    if (!audio || !slider) return;
    const dur = audio.duration;
    if (!isFinite(dur) || dur <= 0) {
      if (cur) cur.textContent = "0:00";
      return;
    }
    if (force && !state.seeking) {
      slider.value = String(Math.round((audio.currentTime / dur) * 1000));
    }
    if (cur) cur.textContent = formatDuration(audio.currentTime) || "0:00";
    if (tot) tot.textContent = formatDuration(dur) || "0:00";
  }

  // Перемотка: во время перетаскивания только показываем время; применяем
  // позицию к <audio> на "change" (Range-запросы сервер уже поддерживает).
  function initProgress() {
    const slider = $("progress-slider");
    if (!slider) return;
    slider.addEventListener("input", () => {
      if (slider.disabled) return;
      state.seeking = true;
      const audio = player._audio;
      const dur = audio && audio.duration;
      const cur = $("progress-current");
      if (isFinite(dur) && dur > 0 && cur) {
        cur.textContent = formatDuration((Number(slider.value) / 1000) * dur) || "0:00";
      }
    });
    slider.addEventListener("change", () => {
      if (slider.disabled) return;
      const audio = player._audio;
      const dur = audio && audio.duration;
      if (isFinite(dur) && dur > 0) {
        audio.currentTime = (Number(slider.value) / 1000) * dur;
      }
      state.seeking = false;
      syncProgress(true);
    });
  }

  /* ---------- Запуск ---------- */

  function init() {
    player.init();
    bindMediaSessionHandlers();
    initTabs();
    initControls();
    initProgress();
    initOrderForm();
    loadRadio();
    pollNow();
    setInterval(pollNow, POLL_MS);
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) {
        pollNow();
        if (state.activeTab === "orders" && !state.activeGesture) loadOrders({ silent: true }).catch(() => {});
        else if (state.activeTab === "library" && !state.activeGesture) refreshLibraryView({ silent: true }).catch(() => {});
      }
    });
  }

  /* ---------- Мост для library_player.js ---------- */

  // Небольшой публичный фасад: отдельный модуль «Библиотеки» играет через общий
  // <audio>, читает «сейчас играет» и переиспользует рендер списка с жестами.
  // Никаких сетевых вызовов play/advance/remove здесь нет - изоляция от волны.
  window.RadioBrowser = {
    player,
    apiGet,
    apiPost,
    toast,
    renderTracks,
    highlight: highlightPlaying,
    getNow: () => state.now,
    updateModes: updatePlaylistModes,
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
