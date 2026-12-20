# Swile: lo observado en la web real (21 dic 2026)

Visto por el desarrollador con el dueño conectado en `team.swile.co` (el dueño inició
sesión él mismo). Esto MANDA sobre cualquier informe sacado de proyectos públicos.
No es una API oficial: es la interfaz privada de la web de Swile y puede cambiar.
Aquí no hay ningún dato personal ni ninguna llave.

## Sesión

- Inicio de sesión: `https://directory.swile.co/signin` (correo, luego contraseña o
  clave de acceso). NO se ha observado cómo es por dentro ese formulario ni si lleva
  protección contra programas. No dar por hecho que existe `grant_type=password`.
- Tras entrar, la web guarda dos cookies legibles en `team.swile.co`:
  `lunchr:jwt` (token de acceso, JWT de unos 1.100 caracteres, vida de 1800 s = 30 min)
  y `lunchr:rt` (token de renovación, 43 caracteres).
- Renovación (confirmada en el código de la web): `POST https://directory.swile.co/oauth/token`
  con cuerpo JSON `{"client_id": "533bf5c8dbd05ef18fd01e2bbbab3d7f69e3511dd08402862b5de63b9a238923",
  "grant_type": "refresh_token", "refresh_token": "<rt>"}` → `{access_token, refresh_token}`.
  El `client_id` es una constante pública de la web. La respuesta trae un token de
  renovación nuevo: hay que guardar siempre el último. No se sabe cuánto dura el de renovación.

## Cabeceras de las peticiones de datos

`authorization: Bearer <jwt>`, `X-API-Version: 0` (obligatoria: sin ella la ruta responde
404 «Cannot GET …»), `x-lunchr-platform: web`, `Content-Type: application/json`.
La web manda además `x-api-key` y `x-lunchr-app-version`; una petición de prueba
funcionó con un `x-api-key` equivocado, así que no parece exigirse.

## Saldo: `GET https://employee-bff-api.swile.co/api/wallets/get-wallets`

Respuesta 200: `{"wallets": [...], "claimableWallet": null, "hasClaimableWallet": bool}`.
Cada cartera: `id` (uuid), `type` y `walletDisplayType` (`meal_voucher` | `gift` | `currency`),
`label`, `balance` y `authorizableBalance` y `dailyAvailableBalance`
(`{"value": <entero>, "currency": {"iso3": "EUR", "decimalPosition": 2, ...}}`: el valor va
en CÉNTIMOS), `archivedAt` (fecha o null: las archivadas se ignoran), `isActivated`,
`expireOn`, `totalEmissionAmountCents`. La cuenta del dueño tiene 4 carteras; a Hucha solo
le interesa la de `type == "meal_voucher"` no archivada.

## Movimientos: `GET https://employee-bff-api.swile.co/api/operations/list-user-operations?per=<1..100>&before=<fecha ISO>`

Respuesta 200: `{"items": [...], "itemsCount": n, "hasMore": bool, "nextCursor": "<fecha ISO>"}`.
Paginación: repetir con `before=nextCursor` mientras `hasMore`. 100 operaciones cubrían
unos 4 meses. Existe también `api/operations/list-wallet-operations?wallet_id=<uuid>&per=&before=`
(vista en el código, no probada).

Cada operación (`items[]`):
- `id` (uuid), `date` (ISO con zona), `name` (comercio), `type`
  (`Operations::Merchant` = pago; `Operations::Emission` = recarga de la empresa),
  `displayType` (`Payment` | `Credit` | `Error during the payment`),
  `amount` (`{"value": <céntimos, NEGATIVO en los pagos>, "currency": {...}}`),
  `mainPaymentMethod` (`Wallets::MealVoucherWallet` | `Wallets::GiftWallet`), `isVisible`,
  `smallIcon.category` (p. ej. `bakery`, `market`, `burger`, `sushi`, `meal_voucher`, `gift`,
  `emission`, `error`).
- `transactions[]`: las partes de la operación. Cada una: `id`, `date`, `amount` (céntimos),
  `status` (`CAPTURED` | `DECLINED` | `VALIDATED`), `type` (visto `ORIGIN`, `TOPUP`),
  `paymentMethod` (`Wallets::MealVoucherWallet` | `Wallets::GiftWallet` | `CreditCard`),
  `wallet` (`{uuid, type, label}` o null), `refundedAmount`, `strikethrough`, `visible`.
- Un pago partido lleva varias `transactions`: la parte de la cartera de comida y la de
  `CreditCard` (la tarjeta bancaria enlazada). A Hucha solo le toca la parte cuya
  `wallet.type == "meal_voucher"`.
- Los pagos rechazados salen con `status: DECLINED`, `displayType: "Error during the payment"`
  y `strikethrough: true`: se saltan.
- En la cuenta del dueño aparecen también compras con la cartera de regalo (`gift`): no son
  comida y no pertenecen a la cuenta Swile de Hucha.

## Sin confirmar

- El inicio de sesión con contraseña desde un programa (no probado, no se va a forzar).
- Duración del token de renovación y si caduca por inactividad.
- Cómo aparece un reembolso de un comercio y una operación todavía no capturada.
- Qué significa exactamente `VALIDATED` (probablemente la recarga de la empresa ya abonada).

## Pedidos a domicilio (dicho por el dueño)

En Uber Eats, Deliveroo y similares, Swile solo paga la comida; el envío y los gastos
de gestión se cobran en la tarjeta personal del dueño (Revolut). Ejemplo: sándwich de
13 € + 3 € de envío → 13 € salen de Swile y 3 € de Revolut.

Consecuencias para Hucha:
- En la cuenta Swile solo entra la parte de la cartera de comida (13 €). Nunca el total.
- La parte de la tarjeta (3 €) NO se apunta desde Swile: llega sola por la importación
  del banco (Revolut). Apuntarla también desde Swile la duplicaría.
- Esa parte de Revolut es gasto de comida: el comercio es el mismo (Uber Eats, Deliveroo…),
  así que debe caer en la categoría «comida» por regla.
- Al mostrar el movimiento de Swile, si la operación trae una parte `CreditCard`, enséñalo
  en el detalle: «Pedido de 16,00 €: 13,00 € con Swile y 3,00 € con tu tarjeta», para que
  el dueño entienda por qué el importe no coincide con el del pedido. El total de comida
  del mes suma las dos partes (cada una desde su cuenta), sin contarlas dos veces.

## Corrección (20 dic 2026, primera conexión real)

El SALDO de las carteras (`balance`, `authorizableBalance`) llega en EUROS, como número con
decimales y `currency.decimalPosition: 0`. No en céntimos, al contrario de lo que decía la
sección de saldo de arriba. Las operaciones sí pasaron la comprobación de céntimos
(`decimalPosition: 2`): la primera sincronización real importó 172 movimientos.
