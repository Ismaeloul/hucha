/* ═══════════════════════════════════════════════════════════════════════════
   Hucha · armazón de la app (mejora progresiva)

   El servidor SIEMPRE devuelve páginas HTML completas. Este fichero las
   convierte en una app: navegación sin recargar, hojas inferiores, envío de
   formularios por fetch, avisos, confirmaciones y pequeños comportamientos
   guiados por atributos data-*.

   Piezas del DOM (están en base.html, fuera de la zona intercambiable):
     #view          <main> que se intercambia al navegar
     #sheet-host    hoja inferior; su contenido va en #sheet-body
     #confirm-host  confirmación
     #toasts        avisos
   API pública: window.Hucha  (ver el final del fichero)
   ═══════════════════════════════════════════════════════════════════════════ */
(function () {
  'use strict';

  var H = (window.Hucha = window.Hucha || {});
  if (H._started) return;
  H._started = true;

  var doc = document;
  var html = doc.documentElement;
  var view = doc.getElementById('view');
  if (!view) return;                       // página que no usa el armazón

  var appEl = doc.getElementById('app');
  var sheetHost = doc.getElementById('sheet-host');
  var sheetPanel = sheetHost ? sheetHost.querySelector('.sheet') : null;
  var sheetBody = doc.getElementById('sheet-body');
  var sheetHandle = sheetHost ? sheetHost.querySelector('[data-sheet-handle]') : null;
  var sheetBackdrop = sheetHost ? sheetHost.querySelector('.sheet-backdrop') : null;
  var confirmHost = doc.getElementById('confirm-host');
  var confirmPanel = confirmHost ? confirmHost.querySelector('.confirm') : null;
  var toastRegion = doc.getElementById('toasts');
  var progressEl = doc.getElementById('progress');
  var announcer = doc.getElementById('announcer');
  var prewarmEl = doc.getElementById('prewarm');

  var FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), ' +
    'select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

  // ───────────────────────── utilidades ─────────────────────────

  function $$(selector, root) { return Array.prototype.slice.call((root || doc).querySelectorAll(selector)); }
  function wait(ms) { return new Promise(function (ok) { setTimeout(ok, ms); }); }
  function reducedMotion() { return window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches; }
  function pathOf(url) { return url.pathname + url.search; }
  function here() { return location.pathname + location.search; }
  function pathnameOf(href) { return new URL(href, location.href).pathname; }

  /**
   * URL contra la que se resuelven las rutas relativas de `el` (action vacío, "?cuenta=x", "editar"...):
   * la de la hoja si el elemento está dentro de ella, y si no la de la página. Así una plantilla se
   * comporta igual abierta en hoja que como página suelta.
   */
  function baseFor(el) {
    if (el && sheetBody && sheetBody.contains(el) && sheet.url) return new URL(sheet.url, location.href).href;
    return location.href;
  }

  /** Espera a que termine una transición CSS de `el` (o a que pase `max` ms). */
  function transitionDone(el, max) {
    return new Promise(function (ok) {
      var done = false;
      function finish() { if (done) return; done = true; el.removeEventListener('transitionend', onEnd); ok(); }
      function onEnd(ev) { if (ev.target === el) finish(); }
      el.addEventListener('transitionend', onEnd);
      setTimeout(finish, max);
    });
  }

  /**
   * Quita el aviso (?toast=...) de una URL. Devuelve {url, msg, kind}.
   * El TEXTO del aviso nunca se lee de la URL (cualquiera puede escribir un enlace con
   * ?toast=lo que quiera): sale de la página que ha pintado el servidor, que solo pinta
   * los avisos que él mismo firmó (`page.toast`, ver fetchPage y web.toast_from).
   */
  function splitToast(href, page) {
    var url = new URL(href, location.href);
    url.searchParams.delete('toast');
    url.searchParams.delete('toast_kind');
    url.searchParams.delete('toast_sig');
    var shown = page && page.toast ? page.toast : null;
    return { url: url.pathname + url.search, hash: url.hash, msg: shown ? shown.msg : null,
      kind: shown ? shown.kind : 'ok' };
  }

  /** El aviso que el servidor pintó en un documento ({msg, kind}) o null. */
  function serverToastOf(root) {
    var el = root.querySelector('#toasts [data-server-toast]');
    if (!el) return null;
    var text = el.querySelector('.toast-text');
    var msg = text ? text.textContent : '';
    return msg ? { msg: msg, kind: el.getAttribute('data-kind') || 'ok' } : null;
  }

  // Formato de importes (por si la plantilla no cargó el arranque de _head.html)
  if (!H.fmt) {
    H.fmt = function (n, decimals) {
      decimals = decimals == null ? 2 : decimals;
      var parts = Math.abs(n).toFixed(decimals).split('.');
      parts[0] = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, '.');
      return (n < 0 ? '-' : '') + parts.join(',');
    };
    H.eur = function (n) { return H.fmt(n, 2) + ' €'; };
    H.parseAmount = function (text) {
      var t = String(text == null ? '' : text).replace(/[^\d.,-]/g, '');
      if (!t) return null;
      if (t.indexOf(',') !== -1) t = t.replace(/\./g, '').replace(',', '.');
      else if (/^-?\d{1,3}(\.\d{3})+$/.test(t)) t = t.replace(/\./g, '');
      var n = parseFloat(t);
      return isNaN(n) ? null : n;
    };
  }

  /** Contenedor (#view o la hoja) en el que vive un elemento o el <script> en ejecución. */
  H.root = function (el) {
    el = el || doc.currentScript;
    return (el && el.closest && el.closest('[data-view-root]')) || view;
  };

  // ───────────────────────── barra de progreso ─────────────────────────

  var progress = {
    timer: null,
    start: function () {
      if (!progressEl) return;
      clearTimeout(this.timer);
      this.timer = setTimeout(function () {
        progressEl.classList.remove('is-done');
        progressEl.classList.add('is-active');
      }, 150);                                   // solo se ve si la carga tarda
    },
    done: function () {
      if (!progressEl) return;
      clearTimeout(this.timer);
      if (!progressEl.classList.contains('is-active')) return;
      progressEl.classList.add('is-done');
      setTimeout(function () { progressEl.classList.remove('is-active', 'is-done'); }, 420);
    }
  };

  // ───────────────────────── avisos ─────────────────────────

  var TOAST_ICONS = { ok: 'check_circle', error: 'error', aviso: 'warning' };

  /** Hucha.toast('Guardado')  ·  Hucha.toast('No se pudo', {kind: 'error', duration: 5000}) */
  function toast(message, options) {
    if (!message || !toastRegion) return;
    options = options || {};
    var kind = TOAST_ICONS[options.kind] ? options.kind : 'ok';
    var el = doc.createElement('div');
    el.className = 'toast' + (kind === 'ok' ? '' : ' toast--' + kind);
    var icon = doc.createElement('span');
    icon.className = 'material-symbols-outlined';
    icon.setAttribute('aria-hidden', 'true');
    icon.textContent = TOAST_ICONS[kind];
    var text = doc.createElement('span');
    text.className = 'toast-text';
    text.textContent = String(message);
    el.appendChild(icon);
    el.appendChild(text);
    while (toastRegion.children.length >= 3) toastRegion.removeChild(toastRegion.firstElementChild);
    toastRegion.appendChild(el);
    var duration = options.duration || (kind === 'error' ? 5200 : 3400);
    function remove() { if (el.parentNode) el.parentNode.removeChild(el); }
    function leave() { el.classList.add('is-leaving'); setTimeout(remove, 320); }
    var timer = setTimeout(leave, duration);
    el.addEventListener('click', function () { clearTimeout(timer); leave(); });
  }

  // ───────────────────────── montaje de contenido ─────────────────────────

  var leaveHooks = new WeakMap();       // contenedor -> funciones de limpieza
  var viewHooks = [];                   // [{fn, key}] registradas con Hucha.onView
  var loadedScripts = {};               // <script src> ya ejecutados (solo una vez)

  function runLeave(root) {
    var hooks = leaveHooks.get(root);
    if (!hooks) return;
    leaveHooks.delete(root);
    hooks.forEach(function (fn) { try { fn(root); } catch (e) { console.error(e); } });
  }

  /** Ejecuta `fn` una vez, justo antes de que se sustituya o cierre el contenedor. */
  function onLeave(fn, root) {
    root = root || H.root();
    var hooks = leaveHooks.get(root);
    if (!hooks) leaveHooks.set(root, (hooks = []));
    hooks.push(fn);
  }

  /**
   * Los <script> que llegan dentro de HTML intercambiado no se ejecutan solos:
   * se recrean aquí. Los que van en línea se envuelven en un bloque para que
   * `const`/`let` no choquen al volver a la misma pantalla; los que tienen
   * `src` se cargan una sola vez por URL.
   */
  function activateScripts(root) {
    $$('script', root).forEach(function (old) {
      var type = (old.getAttribute('type') || '').trim().toLowerCase();
      var isModule = type === 'module';
      if (type && !isModule && type !== 'text/javascript' && type !== 'application/javascript') return;
      var src = old.getAttribute('src');
      if (src) {
        var key = new URL(src, location.href).href;
        if (loadedScripts[key]) { old.remove(); return; }
        loadedScripts[key] = true;
      }
      var fresh = doc.createElement('script');
      for (var i = 0; i < old.attributes.length; i++) {
        fresh.setAttribute(old.attributes[i].name, old.attributes[i].value);
      }
      if (!src) fresh.textContent = isModule ? old.textContent : '{\n' + old.textContent + '\n}';
      old.parentNode.replaceChild(fresh, old);
    });
  }

  /** Sustituye el contenido de `root` por los hijos de `source` (un #view ya analizado). */
  function mount(root, source) {
    runLeave(root);
    var fragment = doc.createDocumentFragment();
    while (source.firstChild) fragment.appendChild(doc.adoptNode(source.firstChild));
    root.replaceChildren(fragment);
    activateScripts(root);
  }

  /**
   * Tailwind (CDN) genera las clases al ver cambios en el DOM. Para que el
   * contenido nuevo llegue ya con estilos a la transición, se deja antes una
   * copia oculta (sin ejecutar scripts) y se le da un instante.
   */
  function prewarm(source) {
    if (!prewarmEl || !window.tailwind) return Promise.resolve();
    // La copia se prepara suelta (fuera del documento) y sin nada que pueda interferir con la
    // pantalla viva: ni scripts, ni ids, ni nombres de campo (grupos de radio), ni autofocus.
    var copy = doc.createElement('div');
    copy.innerHTML = source.innerHTML;
    $$('script, style, link', copy).forEach(function (el) { el.remove(); });
    $$('[id], [name], [autofocus], [for]', copy).forEach(function (el) {
      el.removeAttribute('id');
      el.removeAttribute('name');
      el.removeAttribute('autofocus');
      el.removeAttribute('for');
    });
    prewarmEl.replaceChildren(copy);
    return new Promise(function (ok) {
      var done = false;
      function finish() { if (done) return; done = true; prewarmEl.textContent = ''; ok(); }
      if (window.requestAnimationFrame) requestAnimationFrame(function () { setTimeout(finish, 0); });
      setTimeout(finish, 60);
    });
  }

  function emitView(root, detail) {
    detail.root = root;
    viewHooks.forEach(function (h) { try { h.fn(root, detail); } catch (e) { console.error(e); } });
    doc.dispatchEvent(new CustomEvent('hucha:view', { detail: detail }));
  }

  /** Lo que hay que hacer cada vez que entra contenido en #view o en la hoja. */
  function afterMount(root, detail) {
    initBehaviours(root);
    // Un temporizador por contenedor: el de un montaje anterior no puede cortar la entrada del nuevo
    clearTimeout(root._enterTimer);
    root.classList.remove('is-entering');
    if (detail.animate && !reducedMotion()) {
      void root.offsetWidth;
      root.classList.add('is-entering');
      root._enterTimer = setTimeout(function () { root.classList.remove('is-entering'); }, 1100);
      countUp(root);
    }
    emitView(root, detail);
  }

  // ───────────────────────── comportamientos por atributo ─────────────────────────

  function sizeAmount(input) {
    if (window.CSS && CSS.supports && CSS.supports('field-sizing', 'content')) return;
    input.style.width = Math.max(3.2, (input.value || input.placeholder || '').length + 0.6) + 'ch';
  }

  function initBehaviours(root) {
    $$('[data-stagger]', root).forEach(function (group) {
      Array.prototype.forEach.call(group.children, function (child, i) {
        child.style.setProperty('--i', String(Math.min(i, 14)));
      });
    });
    $$('input[data-amount]', root).forEach(sizeAmount);
    $$('[data-chips][data-chips-target]', root).forEach(function (group) {
      var active = group.querySelector('[data-chip][aria-pressed="true"]');
      if (active) applyChip(group, active, true);
    });
    $$('.chips', root).forEach(revealActiveChip);
  }

  /** En una fila de chips con scroll horizontal, deja a la vista el chip activo (sin mover la página). */
  function revealActiveChip(group) {
    if (group.scrollWidth <= group.clientWidth + 1) return;
    var active = group.querySelector('[aria-current="true"], [aria-current="page"], [aria-pressed="true"], input:checked');
    if (!active) return;
    if (active.tagName === 'INPUT') active = active.closest('.chip') || active.parentElement || active;
    var g = group.getBoundingClientRect(), c = active.getBoundingClientRect();
    if (!g.width || (c.left >= g.left + 8 && c.right <= g.right - 8)) return;      // ya se ve entero
    group.scrollLeft += (c.left - g.left) - (g.width - c.width) / 2;
  }

  /** Anima de 0 al valor final las cifras marcadas con data-countup (solo texto, sin etiquetas dentro). */
  function countUp(root) {
    $$('[data-countup]', root).forEach(function (el) {
      if (el.children.length) return;
      var raw = el.textContent;
      var match = raw.match(/\d[\d.]*(?:,\d+)?/);
      if (!match) return;
      var numberText = match[0];
      var hasDecimals = numberText.indexOf(',') !== -1;
      var target = H.parseAmount(hasDecimals ? numberText : numberText + ',0');
      if (target === null || target === 0) return;
      var decimals = hasDecimals ? numberText.length - numberText.indexOf(',') - 1 : 0;
      var before = raw.slice(0, match.index), after = raw.slice(match.index + numberText.length);
      var duration = Number(el.getAttribute('data-countup')) || 650;
      var start = null, token = {};
      el._countup = token;
      // Un único nodo de texto cuyo valor va cambiando
      el.textContent = before + H.fmt(0, decimals) + after;
      var node = el.firstChild;
      function frame(now) {
        if (el._countup !== token || !el.isConnected || el.firstChild !== node) return;
        if (start === null) start = now;
        var t = Math.min(1, (now - start) / duration);
        var eased = 1 - Math.pow(1 - t, 4);
        node.nodeValue = t >= 1 ? raw : before + H.fmt(target * eased, decimals) + after;
        if (t < 1) requestAnimationFrame(frame);
      }
      requestAnimationFrame(frame);
      // Red de seguridad: con la pestaña en segundo plano no hay fotogramas
      setTimeout(function () {
        if (el._countup === token && el.firstChild === node) node.nodeValue = raw;
      }, duration + 400);
    });
  }

  /** Chips de filtro en cliente: marca el pulsado y oculta lo que no coincide. */
  function applyChip(group, chip, silent) {
    $$('[data-chip]', group).forEach(function (other) {
      other.setAttribute('aria-pressed', other === chip ? 'true' : 'false');
    });
    var value = chip.getAttribute('data-chip');
    var targetSel = group.getAttribute('data-chips-target');
    if (targetSel) {
      var scope = H.root(group);
      $$(targetSel, scope).forEach(function (target) {
        $$('[data-chip-match]', target).forEach(function (item) {
          var tokens = (item.getAttribute('data-chip-match') || '').split(/\s+/);
          item.hidden = !(value === '*' || value === '' || tokens.indexOf(value) !== -1);
        });
      });
    }
    if (!silent) {
      group.dispatchEvent(new CustomEvent('hucha:chips', { bubbles: true, detail: { value: value, chip: chip, group: group } }));
    }
  }

  // ───────────────────────── carga de páginas ─────────────────────────

  var LOGIN_PATH = '/entrar';

  /** ¿Esta respuesta dice que hay que volver a entrar con la contraseña? */
  function needsLogin(res) {
    if (!res) return false;
    if (res.status === 401 && res.headers.get('X-Hucha-Login')) return true;
    try { return !!res.url && new URL(res.url, location.href).pathname === LOGIN_PATH; } catch (e) { return false; }
  }

  /** Navegación completa del navegador a /entrar, para volver luego a donde se estaba.
   *  Con `replace`: la pantalla caducada no deja una entrada en el historial, así que
   *  tras entrar el botón Atrás no pasa otra vez por /entrar. */
  var leavingForLogin = false;
  function goToLogin() {
    if (leavingForLogin) return;
    leavingForLogin = true;
    var back = here();
    location.replace(LOGIN_PATH + (back && back !== '/' && location.pathname !== LOGIN_PATH
      ? '?next=' + encodeURIComponent(back) : ''));
  }

  /** Pide una URL y devuelve {res, page}; page = {view, title} o null si no es una página de Hucha. */
  function fetchPage(url, init) {
    init = init || {};
    var headers = { 'X-Requested-With': 'Hucha', 'Accept': 'text/html' };
    if (init.sheet) headers['X-Hucha-Sheet'] = '1';
    return fetch(url, {
      method: init.method || 'GET',
      body: init.body,
      signal: init.signal,
      headers: headers,
      credentials: 'same-origin',
      redirect: 'follow'
    }).then(function (res) {
      // Sesión caducada o cerrada: el servidor contesta 401 con X-Hucha-Login (o
      // nos ha llevado a /entrar). Se sale de la app entera hacia la pantalla de
      // entrada; quien llamó no recibe respuesta, así no pinta nada ni avisa de error.
      if (needsLogin(res)) { goToLogin(); return new Promise(function () {}); }
      var type = res.headers.get('content-type') || '';
      if (type.indexOf('text/html') === -1) return { res: res, page: null };
      return res.text().then(function (text) {
        var parsed = new DOMParser().parseFromString(text, 'text/html');
        var found = parsed.getElementById('view');
        // El tema va en <html>, que el armazón no cambia: si la página que llega trae otro
        // (se acaba de cambiar en Ajustes, aquí o en otro dispositivo), se aplica al momento.
        var tema = found ? parsed.documentElement.getAttribute('data-tema-pref') : null;
        if (tema && H.theme && tema !== html.getAttribute('data-tema-pref')) H.theme(tema);
        return { res: res, page: found ? { view: found, title: parsed.title, toast: serverToastOf(parsed) } : null };
      });
    });
  }

  // ───────────────────────── navegación ─────────────────────────

  var viewUrl = here();        // URL (ruta + query) de lo que muestra #view ahora mismo
  var idx = 0;                 // posición en el historial de la app
  var navToken = 0;
  var navAbort = null;
  var navTarget = null;        // ruta (con query) de la carga en curso; null si no hay ninguna
  var vtToken = 0;
  var pendingPop = null;       // resolver de un history.back() que hemos pedido nosotros

  function currentState() { return history.state && history.state.hucha ? history.state : null; }

  function saveScroll() {
    var st = currentState();
    if (!st || sheet.open) return;
    if (here() !== viewUrl) return;              // la entrada actual aún no es la de lo que hay en pantalla
    if (st.scroll === window.scrollY) return;
    history.replaceState(Object.assign({}, st, { scroll: window.scrollY }), '');
  }

  function updateChrome() {
    var tab = view.dataset.tab || '';
    doc.body.dataset.chrome = view.dataset.chrome || 'full';
    $$('.app-nav a[data-tab]').forEach(function (a) {
      if (a.dataset.tab === tab) a.setAttribute('aria-current', 'page');
      else a.removeAttribute('aria-current');
    });
  }

  function announce(text) {
    if (!announcer || !text) return;
    announcer.textContent = '';
    setTimeout(function () { announcer.textContent = text; }, 60);
  }

  /** Recuerda qué control tiene el foco para devolvérselo al equivalente tras repintar en el sitio. */
  function focusMarker(el) {
    if (!el || el === doc.body || !view.contains(el)) return null;
    var marker = { id: el.id || null, tag: el.tagName, name: el.getAttribute('name'), action: null, start: null, end: null };
    var form = el.closest('form');
    if (form) marker.action = form.getAttribute('action');
    try { marker.start = el.selectionStart; marker.end = el.selectionEnd; } catch (e) { /* no es un campo de texto */ }
    return marker.id || marker.action ? marker : null;
  }
  function restoreFocus(marker) {
    if (!marker) return;
    var el = null;
    if (marker.action) {
      // Los ids generados con uid() cambian en cada respuesta: se busca por formulario + nombre
      var forms = $$('form', view).filter(function (f) { return f.getAttribute('action') === marker.action; });
      if (forms.length) {
        el = (marker.name && forms[0].querySelector('[name="' + marker.name + '"]')) ||
             forms[0].querySelector(marker.tag === 'BUTTON' ? 'button' : FOCUSABLE);
      }
    }
    if (!el && marker.id) el = doc.getElementById(marker.id);
    if (!el || !view.contains(el)) return;
    try {
      el.focus({ preventScroll: true });
      if (typeof marker.start === 'number' && el.setSelectionRange) el.setSelectionRange(marker.start, marker.end);
    } catch (e) { /* nada */ }
  }

  /**
   * Pone una página ya cargada en #view.
   *   o.url      URL final (sin ?toast)
   *   o.history  'push' | 'replace' | 'none' (la entrada ya existe: popstate)
   *   o.scroll   'top' | 'keep' | número
   *   o.transition  'auto' | 'none' | 'tab' | 'forward' | 'back'
   *   o.focus    marca de foco (focusMarker) a restaurar si se repinta en el sitio
   *   o.guard    función; si devuelve false al ir a pintar, la carga está superada y no se aplica
   * Devuelve Promise<boolean> (false = no se aplicó).
   */
  function applyPage(page, o) {
    var oldDepth = Number(view.dataset.depth) || 0;
    var newDepth = Number(page.view.dataset.depth) || 0;
    var type = o.transition || 'auto';
    if (type === 'auto') {
      type = o.scroll === 'keep' ? 'none' : newDepth > oldDepth ? 'forward' : newDepth < oldDepth ? 'back' : 'tab';
    }
    var inPlace = o.scroll === 'keep';
    var marker = inPlace ? (o.focus || focusMarker(doc.activeElement)) : null;

    return prewarm(page.view).then(function () {
      if (o.guard && !o.guard()) return false;
      if (o.history === 'push') saveScroll();
      var keepY = window.scrollY;

      function swap() {
        var previous = viewUrl;
        // Al repintar en el sitio, las filas con scroll horizontal (chips) conservan su posición
        var scrollers = inPlace ? $$('.chips, .no-scrollbar', view).map(function (el) { return el.scrollLeft; }) : null;
        if (o.history === 'push') {
          idx += 1;
          history.pushState({ hucha: 1, idx: idx, scroll: 0, prev: previous }, '', o.url + (o.hash || ''));
        } else if (o.history === 'replace') {
          var st = currentState() || {};
          history.replaceState({ hucha: 1, idx: idx, scroll: inPlace ? keepY : 0, prev: st.prev || null },
            '', o.url + (o.hash || ''));
        }
        viewUrl = o.url;
        ['tab', 'title', 'chrome', 'depth'].forEach(function (name) {
          view.dataset[name] = page.view.dataset[name] || '';
        });
        if (page.title) doc.title = page.title;
        mount(view, page.view);
        updateChrome();
        if (scrollers) {
          var rows = $$('.chips, .no-scrollbar', view);
          if (rows.length === scrollers.length) rows.forEach(function (el, i) { el.scrollLeft = scrollers[i]; });
        }
        if (inPlace) window.scrollTo(0, keepY);
        else if (typeof o.scroll === 'number') window.scrollTo(0, o.scroll);
        else {
          var anchor = o.hash && o.hash.length > 1 ? doc.getElementById(decodeURIComponent(o.hash.slice(1))) : null;
          if (anchor) anchor.scrollIntoView(); else window.scrollTo(0, 0);
        }
        afterMount(view, { kind: 'view', url: o.url, animate: !inPlace, initial: false });
        if (inPlace) {
          restoreFocus(marker);
          if (!sheet.open && !confirmState.open && (!doc.activeElement || doc.activeElement === doc.body)) {
            try { view.focus({ preventScroll: true }); } catch (e) { /* nada */ }   // el foco no se pierde
          }
        } else {
          try { view.focus({ preventScroll: true }); } catch (e) { /* nada */ }
          announce(view.dataset.title || doc.title);
        }
      }

      if (type !== 'none' && doc.startViewTransition && !reducedMotion() && !doc.hidden) {
        var token = ++vtToken;
        html.dataset.transition = type;
        var transition;
        try { transition = doc.startViewTransition(swap); } catch (e) { swap(); return true; }
        var clear = function () { if (vtToken === token) delete html.dataset.transition; };
        transition.finished.then(clear, clear);
        if (transition.ready) transition.ready.catch(function () { /* transición omitida: el cambio se hace igual */ });
        return transition.updateCallbackDone.then(function () { return true; }, function (error) {
          console.error(error);
          return true;
        });
      }
      swap();
      return true;
    });
  }

  /** Navegación normal del navegador (último recurso). */
  function hardNavigate(href, replace) {
    if (replace) location.replace(href); else location.assign(href);
  }

  function failureText(status) {
    return status === 404 || status === 410 ? 'Eso ya no existe.' : 'No se ha podido abrir (' + status + ').';
  }

  /**
   * Una carga ha fallado y nos quedamos en la pantalla que hay. Si veníamos de atrás/adelante, la
   * entrada del historial a la que se llegó ya no sirve: pasa a ser la de la pantalla visible.
   */
  function stayPut(options, message) {
    if (message && !options.silent) toast(message, { kind: 'error' });
    if (options.history === 'none' && here() !== viewUrl) {
      var st = currentState() || {};
      history.replaceState({ hucha: 1, idx: idx, scroll: window.scrollY, prev: st.prev || null }, '', viewUrl);
    }
  }

  /**
   * Hucha.navigate('/ahorro')
   * options: history 'push' (defecto) | 'replace' | 'none';  scroll 'top' (defecto) | 'keep' | número;
   *          transition 'auto' | 'none' | 'tab' | 'forward' | 'back'
   *   (internas) soft: si falla la red no recarga la página entera;  silent: sin avisos de error;
   *              focus: marca de foco para un repintado en el sitio
   */
  function navigate(href, options) {
    options = options || {};
    var target = new URL(href, location.href);
    if (target.origin !== location.origin) { hardNavigate(target.href); return Promise.resolve(false); }
    var token = ++navToken;
    if (navAbort) navAbort.abort();
    var controller = (navAbort = new AbortController());
    navTarget = pathOf(target);
    progress.start();
    return fetchPage(target.href, { signal: controller.signal }).then(function (out) {
      if (token !== navToken) return false;
      navAbort = null;
      navTarget = null;
      progress.done();
      if (!out.page) {
        if (!out.res.ok) {
          // Error del servidor (algo borrado: 404 en JSON; un 500...): avisamos y seguimos en la app
          stayPut(options, failureText(out.res.status));
          return false;
        }
        // Respuesta correcta que no es una página de Hucha (una descarga, p. ej.): cosa del navegador
        if (options.history === 'none') location.reload(); else hardNavigate(target.href);
        return false;
      }
      var final = splitToast(out.res.url || target.href, out.page);
      var mode = options.history || 'push';
      if (mode === 'none' && final.url !== here()) mode = 'replace';   // la URL pedida redirige a otra
      return applyPage(out.page, {
        url: final.url, hash: target.hash,
        history: mode,
        scroll: options.scroll === undefined ? 'top' : options.scroll,
        transition: options.transition,
        focus: options.focus,
        guard: function () { return token === navToken; }
      }).then(function (applied) {
        if (!applied) return false;
        if (final.msg) toast(final.msg, { kind: final.kind });
        return true;
      });
    }).catch(function (error) {
      if (error && error.name === 'AbortError') return false;
      if (token !== navToken) return false;
      console.error(error);
      navAbort = null;
      navTarget = null;
      progress.done();
      if (options.soft) {                    // un refresco que falla no saca al usuario de donde está
        stayPut(options, 'Sin conexión: no se ha podido actualizar.');
        return false;
      }
      toast('Sin conexión. Probando a cargar la página entera…', { kind: 'error' });
      setTimeout(function () {
        if (options.history === 'none') location.reload(); else hardNavigate(target.href);
      }, 900);
      return false;
    });
  }

  /** Cancela la carga que haya en marcha (si la hay). */
  function cancelLoad() {
    if (!navAbort) return;
    navToken += 1;
    navAbort.abort();
    navAbort = null;
    navTarget = null;
    progress.done();
  }

  /** Vuelve a pedir la pantalla actual y la repinta sin mover el scroll (ni el foco). */
  function refresh(options) {
    options = options || {};
    return navigate(viewUrl, { history: 'none', scroll: 'keep', transition: 'none', soft: true,
                               silent: !!options.silent, focus: options.focus });
  }

  /**
   * Tras un envío cuya respuesta llega cuando el usuario ya está en otra cosa: pone al día la pantalla
   * visible solo si es una de las afectadas, y nunca pisa una navegación que esté en marcha.
   */
  function refreshIfShowing(paths) {
    if (navTarget && navTarget !== viewUrl) return;
    var current = pathnameOf(viewUrl);
    for (var i = 0; i < paths.length; i++) {
      if (paths[i] && pathnameOf(paths[i]) === current) { refresh({ silent: true }); return; }
    }
  }

  /** Pide al navegador retroceder una entrada y espera a que ocurra. */
  function popEntry() {
    return new Promise(function (ok) {
      var done = false;
      function finish() { if (done) return; done = true; if (pendingPop === finish) pendingPop = null; ok(); }
      pendingPop = finish;
      history.back();
      setTimeout(finish, 500);
    });
  }

  /** Flecha «volver» (data-back): retrocede si venimos de dentro de la app; si no, va a su href. */
  function goBack(url) {
    var st = currentState();
    if (st && st.prev && idx > 0) { history.back(); return; }
    navigate(url.href, { history: 'replace' });
  }

  window.addEventListener('popstate', function (ev) {
    var st = ev.state && ev.state.hucha ? ev.state : null;
    if (st && typeof st.idx === 'number') idx = st.idx;
    if (pendingPop) { pendingPop(); return; }            // retroceso que pedimos nosotros
    if (confirmState.open) {
      // «Atrás» con una confirmación abierta: solo la cancela (la hoja o la pantalla de debajo siguen)
      var baseIdx = confirmState.baseIdx;
      closeConfirm(false, { fromHistory: true });
      if (st && st.idx === baseIdx) return;
    }
    if (st && st.confirm) {                              // «adelante» hasta una confirmación ya cerrada
      popEntry();
      return;
    }
    if (!st && here() === viewUrl) {
      // Entrada creada por el navegador (un ancla nativa): se adopta para poder guardar su scroll
      history.replaceState({ hucha: 1, idx: idx, scroll: window.scrollY, prev: null }, '');
    }
    var isSheetEntry = !!(st && st.sheet);
    if (sheet.open || sheet.loading) {
      if (!isSheetEntry) closeSheet({ fromHistory: true });
    } else if (isSheetEntry && here() === viewUrl) {
      openSheet(st.sheet, { history: false });           // «adelante» hasta una hoja
      return;
    }
    if (here() !== viewUrl) {
      navigate(location.href, {
        history: 'none',
        scroll: st && typeof st.scroll === 'number' ? st.scroll : 0,
        // Con un gesto del sistema (deslizar desde el borde) el navegador ya ha animado el cambio
        transition: ev.hasUAVisualTransition ? 'none' : 'auto'
      });
    } else {
      cancelLoad();            // volvemos a la pantalla que ya está pintada: sobra la carga en marcha
    }
  });

  // ───────────────────────── hoja inferior ─────────────────────────

  var sheet = { open: false, loading: false, url: null, opener: null, controller: null, closing: null,
                token: 0, titleSeq: 0 };

  function lockPage(on) {
    html.classList.toggle('is-locked', on);
    if (appEl) appEl.inert = on;
  }

  function sheetSkeleton() {
    runLeave(sheetBody);
    sheetBody.innerHTML = '<div class="sheet-skeleton" aria-hidden="true"><div class="skeleton"></div>' +
      '<div class="skeleton"></div><div class="skeleton"></div><div class="skeleton"></div></div>';
    sheetPanel.setAttribute('aria-label', 'Cargando');
    sheetPanel.removeAttribute('aria-labelledby');
    sheetPanel.setAttribute('aria-busy', 'true');
  }

  function presentSheet(options) {
    if (sheet.open) return;
    saveScroll();                                // guarda el scroll en la entrada de la página de debajo
    sheet.open = true;
    sheetHost.hidden = false;
    sheetHost.classList.remove('is-closing');
    sheetPanel.style.transform = '';
    lockPage(true);
    if (options.history !== false) {
      idx += 1;
      history.pushState({ hucha: 1, idx: idx, sheet: sheet.url, scroll: window.scrollY, prev: viewUrl }, '', location.href);
    }
    void sheetHost.offsetHeight;                 // fuerza el estado inicial antes de animar
    sheetHost.classList.add('is-open');
    try { sheetPanel.focus({ preventScroll: true }); } catch (e) { /* nada */ }
  }

  function fillSheet(page, animate) {
    mount(sheetBody, page.view);
    sheetBody.scrollTop = 0;
    sheetBody.classList.remove('is-busy');
    sheetPanel.removeAttribute('aria-busy');
    var title = sheetBody.querySelector('[data-sheet-title]') || sheetBody.querySelector('h1, h2');
    if (title) {
      if (!title.id) title.id = 'sheet-title-' + (++sheet.titleSeq);
      sheetPanel.setAttribute('aria-labelledby', title.id);
      sheetPanel.removeAttribute('aria-label');
    } else {
      sheetPanel.removeAttribute('aria-labelledby');
      sheetPanel.setAttribute('aria-label', page.view.dataset.title || page.title || 'Panel');
    }
    afterMount(sheetBody, { kind: 'sheet', url: sheet.url, animate: !!animate, initial: false });
    var focusTarget = sheetBody.querySelector('[autofocus]') || sheetBody.querySelector('[role="alert"]');
    if (focusTarget && focusTarget.getAttribute('role') === 'alert') {
      focusTarget.setAttribute('tabindex', '-1');
    }
    try { (focusTarget || sheetPanel).focus({ preventScroll: true }); } catch (e) { /* nada */ }
  }

  /** La hoja no se ha podido cargar: avisa y deja las cosas como estaban. */
  function sheetFailed(wasOpen, message) {
    sheetBody.classList.remove('is-busy');
    if (message) toast(message, { kind: 'error' });
    if (sheet.open && !wasOpen) return closeSheet();     // se veía el esqueleto: se cierra y se retira su entrada
    if (!sheet.open) {
      sheet.url = null;
      var st = currentState();
      if (st && st.sheet) return popEntry();             // «adelante» hasta una hoja que ya no existe
    }
    return Promise.resolve();
  }

  /**
   * Hucha.openSheet('/suscripciones/nueva')
   * Carga la URL y muestra su #view dentro de la hoja. Si ya hay una hoja abierta, cambia su contenido.
   */
  function openSheet(href, options) {
    options = options || {};
    if (!sheetHost) return navigate(href);
    var target = new URL(href, location.href);
    if (target.origin !== location.origin) { hardNavigate(target.href); return Promise.resolve(false); }
    var before = sheet.closing || Promise.resolve();
    return before.then(function () {
      if (sheet.controller) sheet.controller.abort();
      var controller = (sheet.controller = new AbortController());
      var token = ++sheet.token;                 // cambia si otra apertura o un cierre nos adelantan
      var wasOpen = sheet.open;
      if (!wasOpen) {
        sheet.opener = options.opener || (doc.activeElement !== doc.body ? doc.activeElement : null);
        sheet.url = pathOf(target);
      }
      sheet.loading = true;
      var request = fetchPage(target.href, { signal: controller.signal, sheet: true })
        .then(function (out) { return { out: out }; }, function (error) { return { error: error }; });

      return Promise.race([request, wait(140).then(function () { return null; })]).then(function (early) {
        if (early) return early;
        if (token !== sheet.token) return request;
        // La respuesta tarda: enseña ya la hoja con un esqueleto
        if (!wasOpen) { sheetSkeleton(); presentSheet(options); }
        else sheetBody.classList.add('is-busy');
        return request;
      }).then(function (result) {
        if (token !== sheet.token) return false;                  // otra apertura o un cierre la han sustituido
        sheet.controller = null;
        sheet.loading = false;
        if (result.error) {
          var aborted = result.error.name === 'AbortError';
          if (!aborted) console.error(result.error);
          return sheetFailed(wasOpen, aborted ? null : 'No se ha podido abrir. Comprueba la conexión.')
            .then(function () { return false; });
        }
        if (!result.out.page) {
          if (!result.out.res.ok) {
            // Error del servidor (p. ej. 404 en JSON de algo ya borrado): seguimos en la app
            return sheetFailed(wasOpen, failureText(result.out.res.status)).then(function () { return false; });
          }
          // Respuesta correcta que no es una página de Hucha (una descarga): cosa del navegador
          var done = sheet.open && !wasOpen ? closeSheet() : Promise.resolve();
          return done.then(function () { hardNavigate(target.href); return false; });
        }
        return prewarm(result.out.page.view).then(function () {
          if (token !== sheet.token || sheet.closing) return false;      // se cerró mientras tanto
          sheet.url = pathOf(target);
          var firstPaint = !sheet.open;
          if (firstPaint) presentSheet(options);
          fillSheet(result.out.page, true);
          return true;
        });
      });
    });
  }

  /** Hucha.closeSheet() → Promise que se cumple cuando la hoja ha terminado de cerrarse. */
  function closeSheet(options) {
    options = options || {};
    if (sheet.closing) return sheet.closing;
    sheet.token += 1;
    if (sheet.controller) { sheet.controller.abort(); sheet.controller = null; }
    sheet.loading = false;
    if (!sheet.open) return Promise.resolve();
    sheet.open = false;
    // La hoja ocupa una entrada del historial: al cerrarla a mano hay que retirarla
    var entry = currentState();
    var popped = !options.fromHistory && entry && entry.sheet ? popEntry() : Promise.resolve();
    sheetHost.classList.remove('is-open', 'is-dragging');
    sheetHost.classList.add('is-closing');
    sheetPanel.classList.remove('is-dragging');
    sheetPanel.style.transform = '';
    sheetBackdrop.style.opacity = '';
    var opener = sheet.opener;
    sheet.opener = null;
    sheet.closing = Promise.all([popped, transitionDone(sheetPanel, 320)]).then(function () {
      sheetHost.hidden = true;
      sheetHost.classList.remove('is-closing');
      runLeave(sheetBody);
      sheetBody.replaceChildren();
      sheetBody.classList.remove('is-busy');
      sheet.url = null;
      sheet.closing = null;
      if (!confirmState.open) lockPage(false);
      var target = opener && opener.isConnected ? opener : view;
      try { target.focus({ preventScroll: true }); } catch (e) { /* nada */ }
    });
    return sheet.closing;
  }

  // Arrastrar el tirador hacia abajo para cerrar
  (function setupDrag() {
    if (!sheetHandle) return;
    var drag = null;
    sheetHandle.addEventListener('pointerdown', function (ev) {
      if (!sheet.open || (ev.pointerType === 'mouse' && ev.button !== 0)) return;
      drag = { id: ev.pointerId, startY: ev.clientY, dy: 0, lastY: ev.clientY, lastT: ev.timeStamp, velocity: 0 };
      try { sheetHandle.setPointerCapture(ev.pointerId); } catch (e) { /* nada */ }
      sheetPanel.classList.add('is-dragging');
      sheetHost.classList.add('is-dragging');
    });
    sheetHandle.addEventListener('pointermove', function (ev) {
      if (!drag || ev.pointerId !== drag.id) return;
      var dy = Math.max(0, ev.clientY - drag.startY);
      var dt = Math.max(1, ev.timeStamp - drag.lastT);
      drag.velocity = (ev.clientY - drag.lastY) / dt;
      drag.lastY = ev.clientY;
      drag.lastT = ev.timeStamp;
      drag.dy = dy;
      sheetPanel.style.transform = 'translateY(' + dy + 'px)';
      sheetBackdrop.style.opacity = String(Math.max(0.15, 1 - dy / Math.max(1, sheetPanel.offsetHeight)));
    });
    function end(ev) {
      if (!drag || ev.pointerId !== drag.id) return;
      var d = drag;
      drag = null;
      sheetPanel.classList.remove('is-dragging');
      sheetHost.classList.remove('is-dragging');
      sheetBackdrop.style.opacity = '';
      var far = d.dy > Math.min(160, sheetPanel.offsetHeight * 0.3);
      var fast = d.velocity > 0.55 && d.dy > 24;
      if (ev.type === 'pointerup' && (far || fast)) closeSheet();
      else sheetPanel.style.transform = '';
    }
    sheetHandle.addEventListener('pointerup', end);
    sheetHandle.addEventListener('pointercancel', end);
  })();

  // Teclado en pantalla: sube la hoja, la confirmación y los avisos por encima de él (--kb) y
  // esconde la barra inferior mientras está abierto (html.kb-open). Hay dos maneras de saberlo:
  // el teclado tapa parte de la ventana (iOS: --kb > 0) o la ventana entera encoge mientras se
  // escribe (Android, interactive-widget=resizes-content: se compara con el alto más grande
  // visto con ese mismo ancho).
  if (window.visualViewport) {
    var fullHeights = {};
    var typingNow = function () {
      var el = doc.activeElement;
      if (!el || el === doc.body) return false;
      if (el.isContentEditable || el.tagName === 'TEXTAREA') return true;
      return el.tagName === 'INPUT' && !/^(checkbox|radio|button|submit|reset|range|file|color|hidden)$/i.test(el.type || '');
    };
    var syncKeyboard = function () {
      var vv = window.visualViewport;
      var covered = Math.max(0, Math.round(window.innerHeight - vv.height - vv.offsetTop));
      html.style.setProperty('--kb', (covered > 80 ? covered : 0) + 'px');
      if (vv.scale && Math.abs(vv.scale - 1) > 0.01) return;      // con zoom de pellizco las alturas no valen
      var w = Math.round(window.innerWidth);
      var typing = typingNow();
      // Sin nada en que escribir, el alto de ahora es el completo (vale tras girar el móvil o cambiar la ventana)
      if (!typing || !fullHeights[w]) fullHeights[w] = window.innerHeight;
      var shrunk = fullHeights[w] - vv.height;
      html.classList.toggle('kb-open', typing && (covered > 80 || shrunk > 150));
    };
    window.visualViewport.addEventListener('resize', syncKeyboard);
    window.visualViewport.addEventListener('scroll', syncKeyboard);
    doc.addEventListener('focusin', syncKeyboard);
    doc.addEventListener('focusout', function () { setTimeout(syncKeyboard, 60); });
    syncKeyboard();
  }

  // ───────────────────────── confirmación ─────────────────────────

  var confirmState = { open: false, resolve: null, lastFocus: null, baseIdx: null };

  /**
   * Hucha.confirm({title: '¿Eliminar Netflix?', text: 'No se puede deshacer.', action: 'Eliminar', tone: 'danger'})
   *   → Promise<boolean>.  tone: 'danger' (defecto) | 'neutral'
   */
  function confirmDialog(options) {
    if (typeof options === 'string') options = { title: options };
    options = options || {};
    if (!confirmHost) return Promise.resolve(true);
    if (confirmState.open) closeConfirm(false, { keepEntry: true });   // la nueva reutiliza su entrada
    confirmHost.querySelector('#confirm-title').textContent = options.title || '¿Seguro?';
    confirmHost.querySelector('#confirm-text').textContent = options.text || '';
    confirmHost.querySelector('[data-confirm-ok]').textContent = options.action || 'Confirmar';
    confirmHost.querySelector('button[data-confirm-cancel]').textContent = options.cancel || 'Cancelar';
    confirmHost.dataset.tone = options.tone === 'neutral' ? 'neutral' : 'danger';
    confirmState.open = true;
    confirmState.lastFocus = doc.activeElement;
    // Ocupa una entrada del historial: «atrás» (el botón de Android) la cancela y nada más
    var entry = currentState();
    if (!(entry && entry.confirm)) {
      confirmState.baseIdx = idx;
      idx += 1;
      history.pushState({ hucha: 1, idx: idx, confirm: true, scroll: window.scrollY,
        prev: entry ? entry.prev || null : null }, '', location.href);
    }
    confirmHost.hidden = false;
    confirmHost.classList.remove('is-closing');
    html.classList.add('is-locked');
    if (appEl) appEl.inert = true;
    if (sheetHost) sheetHost.inert = true;
    void confirmHost.offsetHeight;
    confirmHost.classList.add('is-open');
    try { confirmHost.querySelector('button[data-confirm-cancel]').focus({ preventScroll: true }); } catch (e) { /* nada */ }
    return new Promise(function (ok) { confirmState.resolve = ok; });
  }

  /** options.fromHistory: la cierra «atrás» (la entrada ya no está);  options.keepEntry: se va a abrir otra. */
  function closeConfirm(result, options) {
    if (!confirmState.open) return;
    options = options || {};
    confirmState.open = false;
    var resolve = confirmState.resolve, last = confirmState.lastFocus;
    confirmState.resolve = null;
    confirmState.lastFocus = null;
    confirmHost.classList.remove('is-open');
    confirmHost.classList.add('is-closing');
    if (sheetHost) sheetHost.inert = false;
    if (!sheet.open) lockPage(false);
    setTimeout(function () {
      if (confirmState.open) return;             // se ha vuelto a abrir
      confirmHost.hidden = true;
      confirmHost.classList.remove('is-closing');
    }, 200);
    if (last && last.isConnected) { try { last.focus({ preventScroll: true }); } catch (e) { /* nada */ } }
    // Quien espera la respuesta sigue cuando la entrada de la confirmación ya se ha retirado
    var entry = currentState();
    var popped = !options.fromHistory && !options.keepEntry && entry && entry.confirm ? popEntry() : Promise.resolve();
    popped.then(function () { if (resolve) resolve(!!result); });
  }

  if (confirmHost) {
    confirmHost.addEventListener('click', function (ev) {
      var target = ev.target instanceof Element ? ev.target : null;
      if (!target) return;
      if (target.closest('[data-confirm-ok]')) closeConfirm(true);
      else if (target.closest('[data-confirm-cancel]')) closeConfirm(false);
    });
  }

  /** Si el elemento lleva data-confirm, pregunta; si no, sigue. */
  function confirmFor(el) {
    if (!el || !el.hasAttribute('data-confirm')) return Promise.resolve(true);
    return confirmDialog({
      title: el.getAttribute('data-confirm') || '¿Seguro?',
      text: el.getAttribute('data-confirm-text') || '',
      action: el.getAttribute('data-confirm-action') || 'Confirmar',
      tone: el.getAttribute('data-confirm-tone') || 'danger'
    });
  }

  // ───────────────────────── formularios ─────────────────────────

  function collect(form, submitter) {
    var data;
    try { data = new FormData(form, submitter || undefined); }
    catch (e) {
      data = new FormData(form);
      if (submitter && submitter.name) data.append(submitter.name, submitter.value);
    }
    var enctype = ((submitter && submitter.getAttribute('formenctype')) || form.getAttribute('enctype') || '').toLowerCase();
    if (enctype === 'multipart/form-data') return data;
    var params = new URLSearchParams();
    data.forEach(function (value, key) { if (typeof value === 'string') params.append(key, value); });
    return params;
  }

  function setPending(form, submitter, on) {
    if (on) form.dataset.pending = '1';
    else { delete form.dataset.pending; delete form.dataset.autoPending; }
    form.setAttribute('aria-busy', on ? 'true' : 'false');
    $$('button:not([type="button"]), input[type="submit"]', form).forEach(function (button) {
      if (on) {
        if (!button.disabled) { button.disabled = true; button.dataset.wasEnabled = '1'; }
      } else if (button.dataset.wasEnabled) {
        button.disabled = false;
        delete button.dataset.wasEnabled;
      }
    });
    if (submitter) submitter.classList.toggle('is-loading', on);
  }

  var autoForm = null;                  // formulario que se está enviando por data-autosubmit

  /** Envía un formulario como lo haría data-autosubmit (sin botón). */
  function autoSubmit(form) {
    autoForm = form;
    try {
      if (form.requestSubmit) form.requestSubmit(); else form.submit();
    } finally { autoForm = null; }
  }

  function onSubmit(ev) {
    var form = ev.target;
    if (!(form instanceof HTMLFormElement) || ev.defaultPrevented) return;
    if (form.hasAttribute('data-native')) return;
    var submitter = ev.submitter || null;
    var targetAttr = (submitter && submitter.getAttribute('formtarget')) || form.getAttribute('target');
    if (targetAttr && targetAttr !== '_self') return;
    var method = ((submitter && submitter.getAttribute('formmethod')) || form.getAttribute('method') || 'get').toLowerCase();
    if (method === 'dialog') return;
    // Un action vacío o relativo se resuelve contra la URL de la hoja si el formulario está en ella
    var base = baseFor(form);
    var action = new URL((submitter && submitter.getAttribute('formaction')) || form.getAttribute('action') || base, base);
    if (action.origin !== location.origin) return;

    ev.preventDefault();
    var auto = autoForm === form;
    // Doble envío: se ignora. Pero un cambio con data-autosubmit hecho mientras el anterior sigue en
    // camino no se puede perder: se apunta y se reenvía el formulario vivo en cuanto vuelva la respuesta.
    function busy() {
      if (form.dataset.pending !== '1') return false;
      if (auto && form.dataset.autoPending === '1') form.dataset.resubmit = '1';
      return true;
    }
    if (busy()) return;

    var askOn = submitter && submitter.hasAttribute('data-confirm') ? submitter
      : form.hasAttribute('data-confirm') ? form : null;
    confirmFor(askOn).then(function (accepted) {
      if (!accepted || busy()) return;
      if (!form.isConnected) return;
      var inSheet = !!(sheetBody && sheetBody.contains(form));
      var data = collect(form, submitter);
      var focus = focusMarker(submitter || doc.activeElement);   // antes de desactivar los botones
      // Dónde estaba el usuario al enviar: si al llegar la respuesta ya no está ahí, no se le mueve
      var originView = viewUrl;
      var originSheet = sheet.token;

      if (method === 'get') {                                 // búsquedas y filtros: es una navegación
        action.search = data instanceof URLSearchParams ? data.toString() : new URLSearchParams(data).toString();
        if (inSheet) openSheet(action.href);
        else navigate(action.href, { history: form.getAttribute('data-nav') === 'push' ? 'push' : 'replace', scroll: 'keep' });
        return;
      }

      setPending(form, submitter, true);
      if (auto) form.dataset.autoPending = '1';
      progress.start();
      fetchPage(action.href, { method: 'POST', body: data, sheet: inSheet }).then(function (out) {
        progress.done();
        var final = splitToast(out.res.url || action.href, out.page);
        var redirected = out.res.redirected;      // redirección = el servidor ha aceptado el envío
        var follow = form.hasAttribute('data-follow');

        // Hubo otro cambio con data-autosubmit mientras tanto: esta respuesta ya es vieja. Se reenvía
        // el formulario tal como está ahora (lleva los dos cambios) y se pintará la respuesta de ese envío.
        if (form.dataset.resubmit === '1' && form.isConnected) {
          delete form.dataset.resubmit;
          setPending(form, submitter, false);
          autoSubmit(form);
          return;
        }
        delete form.dataset.resubmit;

        // ¿El usuario sigue donde envió el formulario? Si navegó, cerró la hoja o abrió otra, la
        // respuesta no toca ni el historial ni el contenido: solo avisa y, si procede, refresca.
        var moved = !form.isConnected || viewUrl !== originView || (navTarget !== null && navTarget !== viewUrl) ||
          (inSheet && (!sheet.open || sheet.token !== originSheet));
        if (moved) {
          if (form.isConnected) setPending(form, submitter, false);
          if (redirected) {
            if (final.msg) toast(final.msg, { kind: final.kind });
            refreshIfShowing([originView, final.url]);
          } else {
            toast(out.page ? 'No se ha guardado: revisa el formulario.'
              : 'Algo ha fallado al guardar (' + out.res.status + ').', { kind: 'error' });
          }
          return;
        }

        if (!out.page) {
          setPending(form, submitter, false);
          if (!redirected) {
            toast('Algo ha fallado al guardar (' + out.res.status + ').', { kind: 'error' });
            return;
          }
          // Se guardó (hubo redirección) pero la pantalla de destino no se ha podido cargar
          toast(final.msg || 'Guardado.', { kind: final.msg ? final.kind : 'ok' });
          return (inSheet ? closeSheet() : Promise.resolve()).then(function () { return refresh({ silent: true }); });
        }
        var work;
        // Lo que venga ahora es más reciente que un refresco de esta misma pantalla que siga en camino
        if (!inSheet) cancelLoad();
        if (inSheet) {
          if (redirected) {
            // Hecho: cierra la hoja y pone al día la pantalla de debajo. Se pide de nuevo (no se
            // reutiliza esta respuesta, que viajó con la cabecera X-Hucha-Sheet de la hoja).
            work = closeSheet().then(function () {
              if (follow && final.url !== viewUrl) return navigate(final.url);
              return refresh();
            });
          } else {
            // Error de validación: la respuesta es el formulario repintado (ahora en la URL del envío)
            sheet.url = final.url;
            fillSheet(out.page, false);
            work = Promise.resolve();
          }
        } else if (redirected && final.url !== viewUrl && !follow && pathnameOf(final.url) === pathnameOf(viewUrl)) {
          // Misma pantalla con otros filtros (la ruta redirige a /lista y estamos en /lista?cuenta=x):
          // es una acción rápida; se repinta en el sitio conservando filtros, scroll y foco
          work = refresh({ focus: focus });
        } else if (redirected && final.url !== viewUrl) {
          // El servidor nos manda a otra pantalla
          var st = currentState();
          if (!follow && st && st.prev === final.url && idx > 0) {
            // ...que es justo la anterior (formulario a página completa): volvemos a ella
            work = popEntry().then(function () {
              var back = currentState();
              return applyPage(out.page, { url: final.url, history: 'none',
                scroll: back && typeof back.scroll === 'number' ? back.scroll : 0 });
            });
          } else {
            work = applyPage(out.page, { url: final.url, history: follow ? 'push' : 'replace', scroll: 'top' });
          }
        } else {
          // Misma pantalla (acción rápida) o formulario con errores: repinta en el sitio
          work = applyPage(out.page, { url: viewUrl, history: 'none', scroll: 'keep', transition: 'none', focus: focus }).then(function () {
            if (!redirected) {
              var alert = view.querySelector('[role="alert"]');
              if (alert) alert.scrollIntoView({ block: 'center', behavior: reducedMotion() ? 'auto' : 'smooth' });
            }
          });
        }
        return work.then(function () {
          if (form.isConnected) setPending(form, submitter, false);
          if (final.msg) toast(final.msg, { kind: final.kind });
        });
      }).catch(function (error) {
        console.error(error);
        progress.done();
        delete form.dataset.resubmit;
        if (form.isConnected) setPending(form, submitter, false);
        // El envío y la carga posterior son una sola petición: si se corta, no se sabe si el
        // servidor llegó a guardar. Decir «no se ha guardado» invitaría a duplicarlo.
        toast('No sabemos si se ha guardado. Comprueba la conexión y revisa la lista antes de repetirlo.',
          { kind: 'aviso', duration: 7000 });
        if (inSheet && viewUrl === originView && !navTarget) refresh({ silent: true });   // la lista de debajo lo dirá
      });
    });
  }

  // ───────────────────────── clics ─────────────────────────

  function plainClick(ev) {
    return ev.button === 0 && !ev.metaKey && !ev.ctrlKey && !ev.shiftKey && !ev.altKey;
  }

  /** Destino de un enlace; lo relativo se resuelve contra la hoja si el enlace está dentro de ella. */
  function linkUrl(a) {
    try { return new URL(a.getAttribute('href'), baseFor(a)); } catch (e) { return null; }
  }

  function routable(a, url) {
    url = url || linkUrl(a);
    if (!url) return false;
    if (a.target && a.target !== '_self') return false;
    if (a.hasAttribute('download') || a.hasAttribute('data-native')) return false;
    if ((a.getAttribute('rel') || '').split(/\s+/).indexOf('external') !== -1) return false;
    if (url.protocol !== 'http:' && url.protocol !== 'https:') return false;
    if (url.origin !== location.origin) return false;
    if (url.pathname.indexOf('/static/') === 0) return false;
    return true;
  }

  /**
   * Enlace a un ancla de la propia pantalla (href="#detalle"): se desplaza hasta ella sin crear una
   * entrada nueva en el historial (la URL de la entrada actual pasa a llevar el #ancla).
   * href="#" a secas no hace nada.
   */
  function jumpTo(a, hash) {
    if (!hash || hash === '#') return;
    var root = H.root(a), id = hash.slice(1), el;
    try { id = decodeURIComponent(id); } catch (e) { /* se usa tal cual */ }
    el = doc.getElementById(id);
    if (!el || !root.contains(el)) return;
    el.scrollIntoView({ block: 'start', behavior: reducedMotion() ? 'auto' : 'smooth' });
    if (!el.hasAttribute('tabindex') && !el.matches(FOCUSABLE)) el.setAttribute('tabindex', '-1');
    try { el.focus({ preventScroll: true }); } catch (e) { /* nada */ }
    if (root === view && here() === viewUrl) {
      var st = currentState() || { hucha: 1, idx: idx, scroll: window.scrollY, prev: null };
      history.replaceState(st, '', viewUrl + hash);
    }
  }

  /** ¿El clic cayó en un control anidado dentro de `owner` (un botón dentro de una fila, p. ej.)? */
  function nestedControl(target, owner) {
    var control = target.closest('a[href], button, input, select, textarea, label, summary, [data-no-sheet]');
    return !!(control && control !== owner && owner.contains(control));
  }

  function onClick(ev) {
    if (ev.defaultPrevented) return;
    var target = ev.target instanceof Element ? ev.target : null;
    if (!target) return;

    // Cerrar la hoja
    var closer = target.closest('[data-sheet-close]');
    if (closer && sheetHost && sheetHost.contains(closer)) {
      ev.preventDefault();
      closeSheet();
      return;
    }

    // Chips de filtro en cliente
    var chip = target.closest('button[data-chip]');
    if (chip) {
      var group = chip.closest('[data-chips]');
      if (group) applyChip(group, chip, false);
    }

    // Enlace «saltar al contenido»
    if (target.closest('.skip-link')) {
      ev.preventDefault();
      try { view.focus(); } catch (e) { /* nada */ }
      return;
    }

    // Abrir en hoja (en un enlace, Ctrl/⌘ + clic sigue abriendo pestaña nueva)
    var opener = target.closest('[data-sheet]');
    if (opener && !nestedControl(target, opener) && (plainClick(ev) || opener.tagName !== 'A')) {
      var sheetUrl = opener.getAttribute('data-sheet') || opener.getAttribute('href');
      if (sheetUrl && sheetHost && !(opener.tagName === 'A' && !routable(opener))) {
        ev.preventDefault();
        var sheetHref = new URL(sheetUrl, baseFor(opener)).href;      // antes de que cambie la hoja
        confirmFor(opener).then(function (ok) { if (ok) openSheet(sheetHref, { opener: opener }); });
        return;
      }
    }

    // Enlaces
    if (!plainClick(ev)) return;
    var a = target.closest('a[href]');
    if (!a) return;
    var url = linkUrl(a);
    if (!url || !routable(a, url)) return;
    var inSheet = !!(sheetBody && sheetBody.contains(a));
    var same = pathOf(url) === (inSheet ? sheet.url || viewUrl : here());
    if ((a.getAttribute('href') || '').charAt(0) === '#' || (url.hash && same)) {
      ev.preventDefault();                           // ancla de la propia pantalla (o un href="#" de adorno)
      jumpTo(a, url.hash);
      return;
    }
    ev.preventDefault();
    confirmFor(a).then(function (ok) {
      if (!ok) return;
      if (inSheet) {
        if (a.hasAttribute('data-back')) { closeSheet(); return; }
        // Otra vista de lo mismo que enseña la hoja (un chip con href="?cuenta=x"): cambia su contenido
        if (a.getAttribute('data-nav') === 'replace' || url.pathname === pathnameOf(sheet.url || viewUrl)) {
          openSheet(url.href);
          return;
        }
        // La pantalla que ya está debajo (un «Cancelar» con href de reserva): basta con cerrar
        if (pathOf(url) === viewUrl) { closeSheet(); return; }
        closeSheet().then(function () { navigate(url.href); });
        return;
      }
      if (a.hasAttribute('data-back')) { goBack(url); return; }
      if (same) {
        if (a.closest('.app-nav')) window.scrollTo({ top: 0, behavior: reducedMotion() ? 'auto' : 'smooth' });
        else refresh();
        return;
      }
      var replace = a.getAttribute('data-nav') === 'replace';
      navigate(url.href, {
        history: replace ? 'replace' : 'push',
        scroll: replace || a.hasAttribute('data-keep-scroll') ? 'keep' : 'top'
      });
    });
  }

  // ───────────────────────── teclado ─────────────────────────

  function trapTab(ev, scope) {
    var items = $$(FOCUSABLE, scope).filter(function (el) {
      return el.getClientRects().length > 0;
    });
    if (!items.length) { ev.preventDefault(); scope.focus(); return; }
    var first = items[0], last = items[items.length - 1];
    var active = doc.activeElement;
    if (!scope.contains(active)) { ev.preventDefault(); first.focus(); }
    else if (ev.shiftKey && (active === first || active === scope)) { ev.preventDefault(); last.focus(); }
    else if (!ev.shiftKey && active === last) { ev.preventDefault(); first.focus(); }
  }

  function onKeydown(ev) {
    if (ev.key === 'Escape') {
      if (confirmState.open) { ev.preventDefault(); closeConfirm(false); }
      else if (sheet.open) { ev.preventDefault(); closeSheet(); }
      return;
    }
    if (ev.key === 'Tab') {
      var scope = confirmState.open ? confirmPanel : sheet.open ? sheetPanel : null;
      if (scope) trapTab(ev, scope);
      return;
    }
    if ((ev.key === 'Enter' || ev.key === ' ') && ev.target instanceof Element &&
        ev.target.matches('[data-sheet][role="button"], [data-sheet][tabindex]') &&
        !ev.target.matches('a, button, input, select, textarea')) {
      ev.preventDefault();
      ev.target.click();
    }
  }

  // ───────────────────────── arranque ─────────────────────────

  doc.addEventListener('click', onClick);
  doc.addEventListener('submit', onSubmit);
  doc.addEventListener('keydown', onKeydown);

  // data-autosubmit: envía el formulario al cambiar el control (interruptores, selects de filtro)
  doc.addEventListener('change', function (ev) {
    var el = ev.target instanceof Element ? ev.target : null;
    if (!el || !el.hasAttribute('data-autosubmit') || !el.form) return;
    autoSubmit(el.form);
  });
  doc.addEventListener('input', function (ev) {
    var el = ev.target instanceof Element ? ev.target : null;
    if (el && el.matches('input[data-amount]')) sizeAmount(el);
  });

  var scrollTimer = null;
  window.addEventListener('scroll', function () {
    clearTimeout(scrollTimer);
    scrollTimer = setTimeout(saveScroll, 120);
  }, { passive: true });
  window.addEventListener('pagehide', saveScroll);

  // API pública
  H.navigate = function (href, options) {
    // Navegar con una hoja abierta: primero se cierra (y se retira su entrada del historial)
    if ((sheet.open || sheet.closing) && !(options && options.history === 'none')) {
      return closeSheet().then(function () { return navigate(href, options); });
    }
    return navigate(href, options);
  };
  H.refresh = function () { return refresh(); };
  H.openSheet = openSheet;
  H.closeSheet = closeSheet;
  H.toast = toast;
  H.confirm = confirmDialog;
  H.onLeave = onLeave;
  /**
   * Hucha.loginNeeded(respuesta) — para quien haga su propio fetch: si la respuesta dice que
   * la sesión ya no vale (401 con X-Hucha-Login), lleva el navegador a /entrar y devuelve true.
   */
  H.loginNeeded = function (res) {
    if (!needsLogin(res)) return false;
    goToLogin();
    return true;
  };
  /**
   * Hucha.onView(fn, key?)  — para ficheros JS estáticos: `fn(root, detalle)` se llama ahora
   * (con lo que ya hay en pantalla) y cada vez que entra contenido nuevo en #view o en la hoja.
   * Con `key`, volver a registrar la misma clave sustituye a la anterior.
   */
  H.onView = function (fn, key) {
    if (typeof fn !== 'function') return;
    if (key) viewHooks = viewHooks.filter(function (h) { return h.key !== key; });
    viewHooks.push({ fn: fn, key: key || null });
    try {
      fn(view, { root: view, kind: 'view', url: viewUrl, initial: true, animate: false });
      if (sheet.open && sheetBody.childElementCount) {
        fn(sheetBody, { root: sheetBody, kind: 'sheet', url: sheet.url, initial: true, animate: false });
      }
    } catch (e) { console.error(e); }
  };

  function boot() {
    if ('scrollRestoration' in history) history.scrollRestoration = 'manual';

    // Estado inicial del historial
    var st = currentState();
    idx = st && typeof st.idx === 'number' ? st.idx : 0;
    var first = splitToast(location.href, null);
    history.replaceState({ hucha: 1, idx: idx, scroll: st && typeof st.scroll === 'number' ? st.scroll : 0,
      prev: st ? st.prev || null : null }, '', first.url + location.hash);
    viewUrl = first.url;
    if (st && typeof st.scroll === 'number' && st.scroll > 0) window.scrollTo(0, st.scroll);

    // El aviso que pintó el servidor se sustituye por uno vivo (se anuncia y se cierra solo)
    var serverToast = toastRegion ? toastRegion.querySelector('[data-server-toast]') : null;
    if (serverToast) {
      var text = serverToast.querySelector('.toast-text');
      var kind = serverToast.getAttribute('data-kind') || 'ok';
      serverToast.remove();
      if (text && text.textContent) toast(text.textContent, { kind: kind });
    }

    // Los <script src> que ya ejecutó el navegador al cargar no deben repetirse después
    $$('script[src]', view).forEach(function (el) {
      loadedScripts[new URL(el.getAttribute('src'), location.href).href] = true;
    });

    updateChrome();
    afterMount(view, { kind: 'view', url: viewUrl, animate: true, initial: true });

    // Llamadas hechas antes de que este fichero cargara (ver _head.html)
    var queued = H._q || [];
    H._q = [];
    queued.forEach(function (entry) {
      var name = entry[0], args = Array.prototype.slice.call(entry[1] || []), resolve = entry[2];
      try {
        var result = H[name].apply(H, args);
        if (resolve) Promise.resolve(result).then(resolve);
      } catch (e) { console.error(e); }
    });
  }

  if (doc.readyState === 'loading') doc.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
