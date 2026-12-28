// El panel de control del servidor. Aquí no hay nada de la app: ni saldos, ni movimientos, ni nombres de cuentas.
// La sesión vive en sessionStorage (de esta pestaña y de esta dirección con su puerto), nunca en una cookie: ver panel.py.
const $todo = document.getElementById('todo'), CLAVE = 'hucha.panel';
let sesion = sessionStorage.getItem(CLAVE), estado = null, pintado = '', reloj = null;

// ───────── piezas ─────────
/** h('p.nota', { onclick }, 'texto', otroNodo): nada de innerHTML, que aquí se enseñan nombres que vienen de fuera. */
function h(que, props, ...dentro) {
  const [tipo, ...cls] = que.split('.'), n = document.createElement(tipo || 'div');
  if (cls.length) n.className = cls.join(' ');
  if (props && (typeof props !== 'object' || props instanceof Node)) { dentro.unshift(props); props = null; }
  for (const [k, v] of Object.entries(props ?? {})) if (k in n && k !== 'list') n[k] = v; else if (v != null) n.setAttribute(k, v);
  n.append(...dentro.flat().filter((x) => x !== null && x !== undefined && x !== false));
  return n;
}
const boton = (t, onclick, cls = '') => h(`button.boton${cls && `.${cls}`}`, { type: 'button', onclick }, t);
const enlace = (t, onclick, cls = '') => h(`button.enlace${cls && `.${cls}`}`, { type: 'button', onclick }, t);
const fila = (nombre, detalle, final, antes) => h('div.fila', antes, h('div.textos', h('p.nombre', nombre), detalle && (detalle instanceof Node ? detalle : h('p.detalle', detalle))), final);
const n_ = (n, uno, varios = `${uno}s`) => `${n} ${n === 1 ? uno : varios}`;

const segundos = (x) => (typeof x === 'number' ? x : Math.floor(Date.parse(x) / 1000));
function hace(x) {
  const t = segundos(x), s = Date.now() / 1000 - t;
  if (!Number.isFinite(t)) return '';
  if (s < 60) return 'ahora mismo';
  if (s < 3600) return `hace ${Math.floor(s / 60)} min`;
  if (s < 86400) return `hace ${Math.floor(s / 3600)} h`;
  const d = Math.floor(s / 86400);
  return d < 30 ? `hace ${n_(d, 'día')}` : `el ${dia(t)}`;
}
const dia = (t) => new Date(t * 1000).toLocaleDateString('es-ES', { day: 'numeric', month: 'short', year: 'numeric' });
const hora = (t) => new Date(t * 1000).toLocaleString('es-ES', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
const tam = (b) => (b < 1e6 ? `${Math.max(1, Math.round(b / 1e3))} KB` : b < 1e9 ? `${(b / 1e6).toFixed(1).replace('.', ',')} MB` : `${Math.round(b / 1e9)} GB`);

const FALLOS = {
  CODIGO: 'Ese código no es. Míralo otra vez en Umbrel.', CLAVE_CORTA: 'Pon una contraseña de al menos 10 caracteres, que no sean casi todos iguales.', CLAVE_CODIGO: 'No uses el código como contraseña: se ve en Umbrel.',
  PASSKEY: 'Esa passkey no vale aquí. Prueba otra vez.', CLAVE: 'La contraseña no es esa.', ESPERA: 'Demasiados intentos. Espera 5 minutos y prueba otra vez.', SESION: 'La sesión se ha cerrado. Entra otra vez.',
  YA_HAY_PANEL: 'El panel ya está creado. Vuelve a cargar la página.', OTRA_DIRECCION: 'El panel se creó en otra dirección y la passkey solo vale allí.', CERRADO: 'El servidor está esperando al iPhone. Abre Hucha en él y vuelve a probar.',
  ULTIMA_LLAVE: 'Es la única passkey: añade otra antes de quitarla.', LLAVE_EN_USO: 'Has entrado con esa passkey. Entra con otra para quitarla.', DEMASIADAS: 'Ya hay 10 passkeys. Quita alguna antes.',
  CLAVE_BANCO: 'Ese fichero no es la clave de Enable Banking.', DATOS: 'Falta algo o no está bien escrito.', BANCO: 'Ese banco ya no está en la lista.', NO_HAY: 'Eso ya no está.', RED: 'No llego al servidor. Comprueba que Tailscale está encendido.',
};
class Fallo extends Error { constructor(codigo, texto) { super(texto ?? FALLOS[codigo] ?? 'Algo ha fallado en el servidor. Prueba otra vez.'); this.codigo = codigo; } }

async function pedir(metodo, camino, cuerpo, sola = false) {
  let r;
  try {
    r = await fetch(`/panel/api/${camino}`, { method: metodo, credentials: 'omit', cache: 'no-store', body: cuerpo === undefined ? undefined : JSON.stringify(cuerpo),
      headers: { ...(sesion ? { Authorization: `Bearer ${sesion}` } : {}), ...(sola ? { 'X-Hucha-Sola': '1' } : {}) } });
  } catch { throw new Fallo('RED'); }
  const d = await r.json().catch(() => ({}));
  if (r.ok) return d;
  if (d.error === 'SESION' && sesion) { guardarSesion(null); cerrarVentanas(); empezar(FALLOS.SESION); }
  throw new Fallo(d.error, d.texto);
}
/** Lo delicado: si el servidor pide la passkey otra vez, se la damos y se repite. */
async function pedirDelicado(...a) {
  try { return await pedir(...a); } catch (e) {
    if (e.codigo !== 'CONFIRMA') throw e;
    await pedir('POST', 'confirmar', { credencial: await usarPasskey(await pedir('POST', 'confirmar/reto')) });
    return pedir(...a);
  }
}
function guardarSesion(s) { sesion = s; if (s) sessionStorage.setItem(CLAVE, s); else sessionStorage.removeItem(CLAVE); }

// ───────── passkeys ─────────
const aBytes = (t) => Uint8Array.from(atob(t.replace(/-/g, '+').replace(/_/g, '/')), (c) => c.charCodeAt(0));
const aTexto = (b) => btoa(String.fromCharCode(...new Uint8Array(b))).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
async function conPasskey(hacer) {
  if (!window.PublicKeyCredential) throw new Fallo('', 'Este navegador no tiene passkeys. Prueba con Safari o Chrome al día.');
  try { return await hacer(); } catch (e) {
    if (e.name === 'InvalidStateError') throw new Fallo('', 'Este aparato ya tiene una passkey del panel.');
    throw new Fallo('', e.name === 'NotAllowedError' ? 'No se ha usado la passkey. Prueba otra vez.' : 'La passkey no ha funcionado en este navegador.');
  }
}
const comun = (c, mas) => ({ id: c.id, rawId: aTexto(c.rawId), type: c.type, clientExtensionResults: {}, response: { clientDataJSON: aTexto(c.response.clientDataJSON), ...mas } });
const crearPasskey = (o) => conPasskey(async () => {
  const c = await navigator.credentials.create({ publicKey: { ...o, challenge: aBytes(o.challenge), user: { ...o.user, id: aBytes(o.user.id) }, excludeCredentials: o.excludeCredentials.map((x) => ({ ...x, id: aBytes(x.id) })) } });
  return comun(c, { attestationObject: aTexto(c.response.attestationObject) });
});
const usarPasskey = (o) => conPasskey(async () => {
  const c = await navigator.credentials.get({ publicKey: { ...o, challenge: aBytes(o.challenge) } });
  return comun(c, { authenticatorData: aTexto(c.response.authenticatorData), signature: aTexto(c.response.signature), userHandle: c.response.userHandle ? aTexto(c.response.userHandle) : null });
});
const esteAparato = () => { const u = navigator.userAgent; return /iPhone/.test(u) ? 'iPhone' : /iPad/.test(u) ? 'iPad' : /Mac/.test(u) ? 'Mac' : /Windows/.test(u) ? 'PC' : /Android/.test(u) ? 'Android' : 'Mi aparato'; };

// ───────── formularios y ventanas ─────────
const campo = (rotulo, props, pista) => { const i = h('input', { autocomplete: 'off', autocapitalize: 'off', spellcheck: false, required: true, ...props }); return { i, el: h('label', rotulo, i, pista && h('small', pista)) }; };
/** Un formulario que no se envía dos veces y enseña su fallo. */
function formulario(texto, campos, hacer, extra) {
  const fallo = h('p.fallo', { role: 'alert' }), si = h('button.boton', { type: 'submit' }, texto);
  return h('form', { noValidate: true, onsubmit: async (e) => {
    e.preventDefault();
    if (si.disabled) return;
    si.disabled = true; fallo.textContent = '';
    try { await hacer(); } catch (x) { fallo.textContent = x.message; } finally { si.disabled = false; }
  } }, ...campos, fallo, extra ? h('div.botones', extra, si) : si);
}
function ventana(titulo, ...dentro) {
  const d = h('dialog', { 'aria-label': titulo }, h('h2', titulo), ...dentro);
  d.addEventListener('close', () => d.remove());
  d.addEventListener('click', (e) => { if (e.target === d) d.close(); });
  document.body.append(d); d.showModal();
  return d;
}
const cerrarVentanas = () => document.querySelectorAll('dialog').forEach((d) => d.close());
/** Pregunta antes de quitar algo. */
function preguntar(titulo, texto, si, hacer) {
  const fallo = h('p.fallo', { role: 'alert' });
  const b = boton(si, async () => { b.disabled = true; fallo.textContent = ''; try { poner(await hacer()); d.close(); } catch (e) { fallo.textContent = e.message; b.disabled = false; } }, 'peligro');
  const d = ventana(titulo, h('p', texto), fallo, h('div.botones', boton('Cancelar', () => d.close(), 'suave'), b));
}
function copiable(texto, largo) {
  const b = boton('Copiar', async () => { try { await navigator.clipboard.writeText(texto); b.textContent = 'Copiado'; } catch { b.textContent = 'Cópialo a mano'; } setTimeout(() => { b.textContent = 'Copiar'; }, 1800); }, 'suave');
  return { caja: h(`code.codigo${largo ? '.largo' : ''}`, texto), b };
}

// ───────── entrar ─────────
const puerta = (...x) => { clearInterval(reloj); estado = null; pintado = ''; $todo.replaceChildren(h('div.puerta', h('div', h('img', { src: '/panel/icono.svg', alt: '' }), ...x))); };
/** Para que el llavero guarde la contraseña con un nombre. */
const usuario = () => h('input', { type: 'text', name: 'username', autocomplete: 'username', value: 'Panel de Hucha', hidden: true, readOnly: true });
async function empezar(aviso) {
  let i;
  try { i = await pedir('GET', 'inicio'); } catch (e) { puerta(h('h1', 'No contesta'), h('p.sub', e.message), h('form', boton('Probar otra vez', () => empezar()))); return; }
  if (i.sitio && i.sitio !== i.aqui) { puerta(h('h1', 'El panel está en otra dirección'), h('p.sub', `Se creó en https://${i.sitio} y la passkey solo vale allí.`), h('form', boton('Ir a esa dirección', () => { location.href = `https://${i.sitio}/`; }))); return; }
  if (i.configurado) entrada(aviso); else creacion(i);
}
function entrada(aviso) {
  const c = campo('Contraseña', { type: 'password', name: 'password', autocomplete: 'current-password' });
  puerta(h('h1', 'Servidor de Hucha'), h('p.sub', aviso ?? 'Primero la contraseña y después tu passkey.'), formulario('Entrar', [usuario(), c.el], async () => {
    if (!c.i.value) throw new Fallo('', 'Escribe la contraseña.');
    const credencial = await usarPasskey(await pedir('POST', 'reto'));
    guardarSesion((await pedir('POST', 'entrar', { clave: c.i.value, credencial })).sesion);
    await cargar();
  }));
  c.i.focus();
}
function creacion(i) {
  const codigo = campo('Código', { name: 'codigo' }, i.umbrel ? 'La contraseña que enseña Umbrel en la página de esta app. Solo sirve para esto.' : 'Está en el registro de la app, en Umbrel.');
  const clave = campo('Contraseña nueva', { type: 'password', name: 'password', autocomplete: 'new-password' }, 'Al menos 10 caracteres. Que no sea la de Umbrel.');
  const otra = campo('Repítela', { type: 'password', name: 'password2', autocomplete: 'new-password' });
  puerta(h('h1', 'Crea el panel'), h('p.sub', 'Para entrar harán falta las dos cosas: una contraseña y una passkey.'), formulario('Crear con passkey', [codigo.el, usuario(), clave.el, otra.el], async () => {
    if (!codigo.i.value.trim()) throw new Fallo('', 'Falta el código.');
    if (clave.i.value.length < 10) throw new Fallo('CLAVE_CORTA');
    if (clave.i.value !== otra.i.value) throw new Fallo('', 'Las dos contraseñas no son iguales.');
    const o = await pedir('POST', 'empezar', { codigo: codigo.i.value });
    const credencial = await crearPasskey(o);
    guardarSesion((await pedir('POST', 'crear', { codigo: codigo.i.value, clave: clave.i.value, nombre: esteAparato(), credencial })).sesion);
    await cargar();
  }));
}

// ───────── el panel ─────────
/** Lo primero que se lee: cómo está todo y, si hace falta algo, qué. */
function frase(e) {
  if (!e.iphone.emparejado) return e.iphone.habia
    ? ['Sin iPhone', 'Lo guardado sigue aquí, cerrado. Para volver a usarlo, empareja un iPhone con tu código de recuperación.', [boton('Emparejar un iPhone', emparejar)]]
    : ['Falta tu iPhone', 'El servidor está listo. Empareja el iPhone para que cree las llaves y puedas conectar tus bancos.', [boton('Emparejar el iPhone', emparejar)]];
  if (!e.abierto) return ['Esperando a tu iPhone', 'El servidor olvida su llave cada vez que se reinicia o lo cierras. Abre Hucha en el iPhone y seguirá solo.', []];
  const c = [...e.bancos, ...(e.swile ? [{ ...e.swile, banco: 'Swile' }] : [])], mal = c.filter((x) => x.estado !== 'conectado');
  const leer = boton(e.sincronizando ? 'Leyendo…' : 'Leer ahora', async () => { leer.disabled = true; try { await pedir('POST', 'sincronizar'); await cargar(); } catch (x) { avisar(x); } }, 'suave');
  leer.disabled = e.sincronizando;
  if (!c.length) return ['Falta conectar un banco', e.credencial ? 'Elige tu banco y da el permiso de lectura en su web.' : 'Primero, la clave de Enable Banking. Después, tu banco.', [boton(e.credencial ? 'Conectar un banco' : 'Poner la clave', e.credencial ? elegirBanco : ponerClave)]];
  if (mal.length) return [mal.length === 1 ? `${mal[0].banco} necesita que lo mires` : `${mal.length} conexiones necesitan que las mires`, mal[0].error?.texto ?? 'El permiso ha caducado. Hay que renovarlo.', [leer]];
  const u = Math.max(...c.map((x) => (x.ultima ? segundos(x.ultima) : 0)));
  return [e.sincronizando ? 'Leyendo tus bancos' : 'Todo en marcha', u ? `Última lectura, ${hace(u)}. Vuelve a leer cada 6 horas, sin que hagas nada.` : 'Aún no ha leído nada: empieza en un momento.', [leer]];
}
const avisar = (e) => { const d = ventana('No se ha podido', h('p', e.message), h('div.botones', boton('Vale', () => d.close()))); };

function conexiones(e) {
  const c = h('section.caja', h('header', h('h2', 'Conexiones'), e.abierto && e.credencial && enlace('Conectar un banco', elegirBanco)));
  if (!e.abierto) { c.append(h('p.nota', e.iphone.emparejado ? 'Cerradas hasta que abras Hucha en el iPhone.' : 'Se podrán conectar cuando haya un iPhone emparejado.')); return c; }
  for (const b of e.bancos) {
    const quedan = b.vale_hasta ? Math.floor((segundos(b.vale_hasta) - Date.now() / 1000) / 86400) : null, mal = b.estado !== 'conectado';
    const permiso = quedan == null ? '' : quedan < 0 ? 'permiso caducado' : quedan < 14 ? `el permiso caduca en ${n_(quedan, 'día')}` : `permiso hasta el ${dia(segundos(b.vale_hasta))}`;
    const detalle = h('div', b.error && h(`p.detalle.${mal ? 'es-mal' : 'es-ojo'}`, b.error.texto), h(`p.detalle${quedan != null && quedan < 14 ? '.es-ojo' : ''}`, [n_(b.cuentas, 'cuenta'), b.ultima ? `leído ${hace(b.ultima)}` : 'sin leer todavía', permiso].filter(Boolean).join(' · ')));
    c.append(fila(b.banco, detalle, h('div.botones', (mal || (quedan != null && quedan < 14)) && enlace('Renovar', (x) => pedirPermiso(b.banco, b.pais, x.currentTarget)),
      enlace('Quitar', () => preguntar(`¿Quitar ${b.banco}?`, 'Se retira el permiso y deja de leerse. Lo que ya ha llegado a la app se queda.', 'Quitar', () => pedirDelicado('DELETE', `bancos/${b.id}`)), 'quitar')), h('span.inicial', { 'aria-hidden': 'true' }, b.banco.trim().charAt(0).toUpperCase())));
  }
  if (e.swile) c.append(fila('Swile', h('div', e.swile.error && h('p.detalle.es-mal', e.swile.error.texto), h('p.detalle', e.swile.ultima ? `leído ${hace(e.swile.ultima)}` : 'sin leer todavía')),
    enlace('Quitar', () => preguntar('¿Quitar Swile?', 'Se borra la sesión de este servidor. Lo que ya ha llegado a la app se queda.', 'Quitar', () => pedirDelicado('DELETE', 'swile')), 'quitar'), h('span.inicial', { 'aria-hidden': 'true' }, 'S')));
  else c.append(fila('Swile', 'Se conecta desde la app: tu contraseña no pasa por el servidor.', null, h('span.inicial', { 'aria-hidden': 'true' }, 'S')));
  c.append(fila('Clave de Enable Banking', e.credencial ? 'Puesta. Se guarda cifrada.' : 'Hace falta para leer Revolut, Boursobank y los demás.', enlace(e.credencial ? 'Cambiar' : 'Poner', ponerClave)));
  return c;
}
function iphone(e) {
  const c = h('section.caja', h('header', h('h2', 'iPhone')));
  c.append(fila(e.iphone.emparejado ? 'Emparejado' : 'Ninguno emparejado', e.iphone.emparejado ? (e.iphone.visto ? `Ha entrado ${hace(e.iphone.visto)}` : `No ha entrado desde que arrancó el servidor, ${hace(e.arranque)}`) : 'Solo puede haber uno.', enlace(e.iphone.emparejado ? 'Cambiar de iPhone' : 'Emparejar', emparejar)));
  if (e.iphone.emparejado) {
    if (e.abierto) c.append(fila('Cerrar el servidor', 'Olvida la llave y deja de leer hasta que abras la app.', enlace('Cerrar', async () => { try { poner(await pedir('POST', 'cerrar')); } catch (x) { avisar(x); } })));
    c.append(fila('Desvincular', 'Si lo has perdido: deja de poder entrar al momento.', enlace('Desvincular', () => preguntar('¿Desvincular el iPhone?', 'Dejará de poder entrar y no se leerán los bancos. Para volver a abrir lo guardado te hará falta tu código de recuperación en papel: sin él, se pierde.', 'Desvincular', () => pedirDelicado('DELETE', 'iphone')), 'quitar')));
  }
  return c;
}
function guardado(e) {
  const g = e.guardado, u = g.copias[0];
  return h('section.caja', h('header', h('h2', 'Guardado')), h('p.nota', 'Todo está cifrado para tu iPhone. Desde aquí no se puede abrir.'),
    fila('Sobres para la app', 'Movimientos y saldos cerrados', h('span.dato', g.sobres.toLocaleString('es-ES'))),
    fila('Copias de la app', u ? `La última, ${hace(u.creada)}, ${tam(u.largo)}` : 'Aún no hay ninguna', h('span.dato', String(g.copias.length))),
    fila('Ocupa', `Quedan ${tam(g.libre)} libres`, h('span.dato', tam(g.ocupa))));
}
function seguridad(e) {
  const l = e.seguridad.llaves;
  return h('section.caja', h('header', h('h2', 'Entrada al panel'), enlace('Añadir passkey', nuevaLlave)),
    ...l.map((x) => fila(x.nombre, `${x.esta ? 'Has entrado con esta' : `Usada ${hace(x.usada)}`} · creada el ${dia(x.creada)}`, !x.esta && enlace('Quitar', () => preguntar(`¿Quitar la passkey «${x.nombre}»?`, 'Ya no se podrá entrar con ella. Bórrala también de tu llavero.', 'Quitar', () => pedirDelicado('DELETE', `llaves/${encodeURIComponent(x.id)}`)), 'quitar'))),
    l.length === 1 && h('p.nota', 'Añade otra desde otro aparato: si pierdes la única que hay, tendrás que rehacer el panel desde Umbrel.'),
    fila('Contraseña', 'Al cambiarla se cierran las demás sesiones.', enlace('Cambiar', cambiarClave)),
    fila('Sesiones abiertas', 'Se cierran solas a los 15 minutos sin usarlas.', enlace(e.seguridad.sesiones > 1 ? `Cerrar las ${e.seguridad.sesiones}` : 'Cerrar', async () => { try { await pedir('POST', 'salir-todas'); } catch (x) { avisar(x); return; } guardarSesion(null); empezar('Sesiones cerradas.'); })));
}
const SUCESOS = { arranque: 'El servidor ha arrancado', abierto: 'El iPhone ha abierto el servidor', cerrado: 'Servidor cerrado', emparejado: 'iPhone emparejado', desvinculado: 'iPhone desvinculado', codigo_iphone: 'Código para emparejar pedido', credencial: 'Clave de Enable Banking cambiada',
  banco_conectado: 'Banco conectado', banco_quitado: 'Banco quitado', swile_conectado: 'Swile conectado', swile_quitado: 'Swile quitado', panel_creado: 'Panel creado', panel_borrado: 'Panel borrado desde Umbrel', entrada: 'Entrada al panel', entrada_fallida: 'Contraseña equivocada al entrar', sin_passkey: 'Alguien ha probado a entrar sin tu passkey', clave_cambiada: 'Contraseña cambiada', llave_nueva: 'Passkey añadida', llave_quitada: 'Passkey quitada', sesiones_cerradas: 'Sesiones cerradas' };
let todos = false;
function actividad(e) {
  const l = todos ? e.sucesos : e.sucesos.slice(0, 6);
  return h('section.caja', h('header', h('h2', 'Actividad'), e.sucesos.length > 6 && enlace(todos ? 'Ver menos' : 'Ver más', () => { todos = !todos; pintar(true); })),
    ...l.map((s) => fila(h(`span${['entrada_fallida', 'sin_passkey'].includes(s.que) ? '.es-mal' : ''}`, (SUCESOS[s.que] ?? s.que) + (s.veces > 1 && s.que !== 'sin_passkey' ? `, ${s.veces} veces` : '')), hora(s.cuando))));
}
function pintar(siempre) {
  const e = estado, { hora: _h, iphone: { visto, ...i }, ...r } = e, ahora = JSON.stringify([r, i, Math.floor(Date.now() / 60000)]);
  if (!siempre && ahora === pintado) return;                 // sin cambios no se toca nada: ni el foco ni lo que se esté leyendo
  pintado = ahora;
  const [titulo, texto, botones] = frase(e);
  $todo.replaceChildren(h('div.marco',
    h('div.cabeza', h('span.marca', h('img', { src: '/panel/icono.svg', alt: '' }), 'Servidor de Hucha'), enlace('Salir', async () => { try { await pedir('POST', 'salir'); } catch { /* ya no valía */ } guardarSesion(null); empezar(); })),
    h('div.frase', h('h1', titulo), h('p', texto), botones.length > 0 && h('div.botones', ...botones)),
    h('div.rejilla', h('div.columna', conexiones(e), iphone(e), actividad(e)), h('div.columna', guardado(e), seguridad(e), h('p.nota', `Versión ${e.version}. En marcha desde ${hace(e.arranque)}.`)))));
}
function poner(e) { if (e?.version) { estado = e; pintar(true); } }
async function cargar(sola) {
  estado = await pedir('GET', 'estado', undefined, sola); pintar(!sola);
  clearInterval(reloj);
  reloj = setInterval(() => { if (!document.hidden && !document.querySelector('dialog')) cargar(true).catch(() => {}); }, estado.sincronizando ? 1500 : 15000);
}

// ───────── lo que se hace desde aquí ─────────
async function emparejar() {
  try {
    const r = await pedirDelicado('POST', 'iphone/codigo'), c = copiable(r.codigo), d = ventana('Emparejar el iPhone', h('p', 'Escribe este código en Hucha, en el iPhone. Vale 15 minutos y una sola vez.'), c.caja,
      h('p.pista', `Dirección del servidor: ${r.direccion}`), r.habia && h('p', 'Como ya hay datos guardados, el iPhone nuevo te pedirá también tu código de recuperación. El de antes dejará de entrar.'), h('div.botones', c.b, boton('Hecho', () => { d.close(); cargar().catch(() => {}); })));
  } catch (e) { if (sesion) avisar(e); }
}
function ponerClave() {
  const id = campo('Identificador de la aplicación', { name: 'app_id', placeholder: '00000000-0000-0000-0000-000000000000' }), f = campo('Fichero de la clave (.pem)', { type: 'file', accept: '.pem' }, 'El que se descargó al crear la aplicación en Enable Banking.'), v = copiable(estado.vuelta, true);
  f.i.addEventListener('change', () => { const m = /[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}/i.exec(f.i.files[0]?.name ?? ''); if (m && !id.i.value) id.i.value = m[0]; });
  const d = ventana('Clave de Enable Banking', h('p', 'En tu aplicación de Enable Banking tiene que estar puesta esta dirección de vuelta, tal cual:'), v.caja, h('div.botones', v.b), formulario('Guardar', [f.el, id.el], async () => {
    const x = f.i.files[0];
    if (!x) throw new Fallo('', 'Elige el fichero .pem.');
    if (x.size > 20000) throw new Fallo('CLAVE_BANCO');
    const r = await pedirDelicado('PUT', 'credencial', { app_id: id.i.value.trim(), pem: await x.text() });
    d.close(); await cargar();
    const falta = [!r.vuelta_registrada && 'Añade la dirección de vuelta en tu aplicación de Enable Banking, tal cual: sin ella el banco no puede volver aquí.', !r.activa && 'La aplicación aún no está activa. En Enable Banking, pulsa «Activate by linking accounts» y enlaza tus cuentas.'].filter(Boolean);
    if (falta.length) { const c = copiable(r.vuelta, true), y = ventana('Guardada, pero falta algo', ...falta.map((t) => h('p', t)), !r.vuelta_registrada && c.caja, h('div.botones', !r.vuelta_registrada && c.b, boton('Vale', () => y.close()))); }
    else elegirBanco();
  }, boton('Cancelar', () => d.close(), 'suave')));
}
const PAISES = [['FR', 'Francia'], ['ES', 'España'], ['LT', 'Lituania'], ['BE', 'Bélgica'], ['DE', 'Alemania'], ['IT', 'Italia'], ['PT', 'Portugal'], ['NL', 'Países Bajos'], ['IE', 'Irlanda']];
function elegirBanco() {
  const pais = h('select', ...PAISES.map(([k, n]) => h('option', { value: k }, n))), busca = campo('Banco', { type: 'search', placeholder: 'Busca tu banco' }), lista = h('div.lista-bancos'), fallo = h('p.fallo', { role: 'alert' });
  let bancos = [], vez = 0;
  const llano = (t) => t.normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
  const filtrar = () => { const q = llano(busca.i.value.trim()), l = bancos.filter((b) => llano(b.nombre).includes(q)); lista.replaceChildren(...l.map((b) => h('button', { type: 'button', onclick: (x) => pedirPermiso(b.nombre, b.pais, x.currentTarget, fallo) }, b.nombre)), ...(l.length || !bancos.length ? [] : [h('p.pista', 'Ninguno se llama así en ese país.')])); };
  const traer = async () => { const yo = ++vez; bancos = []; fallo.textContent = ''; lista.replaceChildren(h('p.pista', 'Trayendo la lista…')); try { const r = await pedir('GET', `bancos?pais=${pais.value}`); if (yo === vez) { bancos = r.bancos; filtrar(); } } catch (e) { if (yo === vez) { lista.replaceChildren(); fallo.textContent = e.message; } } };
  pais.addEventListener('change', traer); busca.i.addEventListener('input', filtrar);
  const d = ventana('Conectar un banco', h('p', 'Se abre la web de tu banco y entras como siempre. El permiso es solo para leer: con él no se puede mover dinero.'), h('form', { onsubmit: (e) => e.preventDefault() }, h('label', 'País', pais), busca.el), lista, fallo, h('div.botones', boton('Cancelar', () => d.close(), 'suave')));
  traer();
}
async function pedirPermiso(banco, pais, b, fallo) {
  if (b) b.disabled = true;
  try {
    const { url } = await pedirDelicado('POST', 'bancos', { banco, pais });
    if (new URL(url).protocol !== 'https:') throw new Fallo('');
    location.href = url;
  } catch (e) { if (b) b.disabled = false; if (fallo) fallo.textContent = e.message; else avisar(e); }
}
function nuevaLlave() {
  const n = campo('Nombre', { value: esteAparato(), maxLength: 40 }, 'Para reconocerla en la lista.');
  const d = ventana('Añadir una passkey', h('p', 'Se guarda en este aparato o en tu llavero. También puedes elegir otro móvil o una llave USB.'), formulario('Añadir', [n.el], async () => {
    if (!n.i.value.trim()) throw new Fallo('', 'Ponle un nombre.');
    const credencial = await crearPasskey(await pedirDelicado('POST', 'llaves/reto'));
    poner(await pedirDelicado('POST', 'llaves', { credencial, nombre: n.i.value })); d.close();
  }, boton('Cancelar', () => d.close(), 'suave')));
}
function cambiarClave() {
  const a = campo('Contraseña de ahora', { type: 'password', autocomplete: 'current-password' }), b = campo('Contraseña nueva', { type: 'password', autocomplete: 'new-password' }, 'Al menos 10 caracteres.'), c = campo('Repítela', { type: 'password', autocomplete: 'new-password' });
  const d = ventana('Cambiar la contraseña', formulario('Cambiar', [usuario(), a.el, b.el, c.el], async () => {
    if (b.i.value !== c.i.value) throw new Fallo('', 'Las dos contraseñas nuevas no son iguales.');
    guardarSesion((await pedirDelicado('PUT', 'clave', { antes: a.i.value, nueva: b.i.value })).sesion);
    d.close(); await cargar();
  }, boton('Cancelar', () => d.close(), 'suave')));
}

if (sesion) cargar().catch((e) => { if (sesion) empezar(e.message); }); else empezar();
