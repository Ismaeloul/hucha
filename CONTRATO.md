# Contrato entre la app y el servidor

Lo que la app de iPhone tiene que hacer para hablar con `hucha_servidor`. Las pruebas (`tests/conftest.py`, clase `IPhone`) son un ejemplo completo que funciona. `vectores.json` trae casos hechos para comprobar el Swift.

## Llaves (las crea el iPhone, con CryptoKit)

| Llave | Qué es | Dónde vive |
| --- | --- | --- |
| **firma** | P-256 `Signing`, en el Secure Enclave | Solo en ese iPhone. No se puede copiar |
| **datos** | P-256 `KeyAgreement`, normal (no del Secure Enclave, porque hay que poder recuperarla) | Llavero, tras Face ID |
| **maestra** | 32 bytes al azar | Llavero, tras Face ID |

`datos` y `maestra` se guardan en el llavero con `biometryCurrentSet` y `WhenUnlockedThisDeviceOnly`. **Se pierden** si se restablece Face ID, si la app se firma con otro equipo de Apple o si se borra el iPhone. Para eso está la recuperación.

**Código de recuperación:** lo genera la app, nunca lo elige la persona, con al menos 128 bits al azar (26 letras y números en base 32). Se enseña una vez para apuntarlo en papel. Con HKDF-SHA256 sale de él una llave AES-GCM que cierra `datos` + `maestra`. Esa caja (máximo 4096 bytes) se manda al emparejar. El código no se manda nunca. Quien tenga la caja puede probar códigos sin límite: por eso tiene que ser largo y al azar.

## Firmar cada petición

Se firma este texto, con saltos de línea `\n` y sin salto al final:

```
hucha1
<MÉTODO>
<ruta con su ?consulta, tal como viaja>
<hora Unix en segundos>
<nonce: de 16 a 64 caracteres A-Z a-z 0-9 _ ->
<SHA-256 del cuerpo en hexadecimal; el del cuerpo vacío si no hay>
```

Cabeceras: `X-Hucha-Fecha`, `X-Hucha-Nonce`, `X-Hucha-Cuerpo` (ese mismo SHA-256: así el servidor comprueba la firma antes de leer el contenido) y `X-Hucha-Firma` (`derRepresentation` en hexadecimal). Los relojes pueden diferir 120 s. Cada nonce vale una vez.

Los errores son `{"error": "CÓDIGO"}`: `FIRMA`, `HORA`, `REPETIDA`, `CODIGO`, `OTRAS_LLAVES`, `DATOS`, `COPIA_VIEJA`… `423 CERRADO` quiere decir que el servidor se ha reiniciado: mandar `/v1/abrir` y repetir. Los de un banco o Swile llegan con 502 y un `texto` en español.

## Direcciones

El `codigo` para emparejar se saca en el panel de control del servidor (abajo), vale 15 minutos y una sola vez.

Los binarios van en base64 dentro del JSON. Las llaves públicas, en `x963Representation`.

| | |
| --- | --- |
| `POST /v1/recuperar` (sin firma) | `{codigo}` → `{recuperacion, datos}`. No gasta el código |
| `POST /v1/emparejar` | `{codigo, firma, datos, maestra, recuperacion}`, firmada con esa misma `firma`. Echa al iPhone anterior. Si ya había datos exige las mismas `datos` y `maestra` |
| `POST /v1/abrir` | `{maestra}`. Al abrir la app, si `estado` dice que está cerrado |
| `POST /v1/cerrar` | Olvida la maestra |
| `GET /v1/estado` | Conexiones, si está sincronizando, último `orden` y versión de la copia |
| `GET /v1/cajas?desde=N&limite=500` | Sobres con `orden` mayor que N, hasta 1000. Guardar el `orden` que devuelve y pedir desde ahí, hasta que `cajas` venga vacío (el de `estado` no vale para esto) |
| `POST /v1/sincronizar` | La persona ha tirado para actualizar. Contesta al momento; mirar `estado` |
| `PUT /v1/bancos/credencial` | `{app_id, pem}` de Enable Banking. Dice si falta registrar la dirección de vuelta |
| `GET /v1/bancos?pais=FR` | Lista de bancos |
| `POST /v1/bancos` | `{banco, pais}` → `{url}` para `ASWebAuthenticationSession`. Al acabar enseña «Banco conectado» en `/banco/vuelta` |
| `DELETE /v1/bancos/{id}` | Quita el permiso. Lo ya leído se queda |
| `PUT /v1/swile`, `DELETE /v1/swile` | `{renovacion}`: el token. El correo, la contraseña y el código van del iPhone a Swile, nunca por aquí |
| `GET /v1/copia`, `PUT /v1/copia?anterior=N` | Los datos propios de la app, **ya cifrados por ella** con `maestra` (HKDF, uso `copia`). Guarda las 10 últimas; máximo 16 MB |

## Abrir un sobre

`sobre` = 65 bytes de `encapsulatedKey` + texto cifrado. HPKE base, `P256_SHA256_AES_GCM_256`, `info` = `hucha/caja/1/` + `ref`. Dentro: 4 bytes con el largo (big endian), el JSON y ceros de relleno.

Un sobre con una `ref` ya vista **sustituye** al anterior. Los hay de dos tipos:

- `movimiento`: asentado. `id`, `cuenta`, `fecha`, `importe` (texto con signo; negativo = sale), `moneda`, `centimos` (null si no son euros), `nombre`, `textos`, `codigo`, `mcc`. En Swile, además, `clase`, `comida`, `con_tarjeta`, `devuelto`.
- `cuenta`: saldo y movimientos **pendientes** de una cuenta, siempre la lista entera. Los pendientes no son definitivos: al asentarse llegan como `movimiento` con otro `id`.

Si el banco corrige el día o el importe de un movimiento ya asentado, llega como otro distinto.

## El panel de control

Lo sirve el mismo servidor en `/`, solo por su dirección `*.ts.net`. **No es la app y la app no lo usa**: es para la persona, desde un navegador. Todo está en `hucha_servidor/panel.py` y `hucha_servidor/web/`.

- Se entra con contraseña **y** passkey. La sesión no abre nada de `/v1`, y la firma del iPhone no abre nada de `/panel/api`.
- Enseña cómo está el servidor, las conexiones, si hay iPhone, lo que ocupa y lo que ha pasado. Nunca saldos, movimientos ni cuentas. Cerrado, tampoco dice qué bancos hay.
- Puede hacer lo mismo que la app con los bancos (poner la clave, conectar, renovar, quitar), quitar Swile, cerrar el servidor, dar un código para emparejar y desvincular el iPhone. No puede abrirlo ni conectar Swile: eso necesita al iPhone.
- Un iPhone desvinculado recibe `FIRMA`. Para volver hace falta un código nuevo y las mismas `datos` y `maestra`.

## Lo que decide la app

El servidor no decide si algo es gasto, reembolso o traspaso. Eso lo hace la app; las reglas están en `classify`, en `../referencia/hucha-antigua/bank_sync.py`.
