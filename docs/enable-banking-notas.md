# Enable Banking: notas de la API (leídas de la documentación oficial, dic 2026)

Fuentes: https://enablebanking.com/docs/api/reference/ , /docs/faq/ , /docs/api/linked-accounts/ , /docs/api/sandbox/ , /docs/api/control-panel/ .
Lo marcado SIN CONFIRMAR no aparece en la documentación: el código debe tolerar ambas posibilidades.

## Autenticación
- Base: `https://api.enablebanking.com`. Cabeceras: `Authorization: Bearer <JWT>`, `Accept: application/json`.
- JWT RS256. Header `{"typ":"JWT","alg":"RS256","kid":"<application_id>"}`. Payload `{"iss":"enablebanking.com","aud":"api.enablebanking.com","iat":<unix>,"exp":<unix>}`. TTL máximo 86400 s. Se puede generar uno por petición. Identifica a la aplicación, no al usuario.

## Alta de la aplicación (lo hace el usuario en https://enablebanking.com/cp/applications)
1. Entrar en https://enablebanking.com/sign-in/ con el correo (enlace de un solo uso).
2. Registrar aplicación: entorno Production (o Sandbox), "Generate" la clave en el navegador (se descarga `<app_id>.pem`, no se envía a nadie), nombre, redirect URLs. Production pide además descripción, correo de protección de datos, URL de privacidad y de términos (NO se comprueban si se activa enlazando cuentas).
3. Se obtiene el app id (UUID).
4. Production: pulsar "Activate by linking accounts" y pasar por la autorización del banco: la app queda activa en modo restringido ("can only fetch data from accounts linked to the application"), pensado para evaluación y "individual non-commercial use". Coste del modo restringido: SIN CONFIRMAR (la doc no dice "gratis"; precios por volumen para el modo sin restricciones).
5. Enlazar no autoriza: después hay que hacer igualmente POST /auth -> POST /sessions. Si se autoriza una cuenta no enlazada antes, la API devuelve la lista de cuentas vacía: hay que enlazar TODAS las cuentas (Boursobank y Revolut) antes.
- `GET /application` devuelve `name, description, kid, environment, redirect_urls, active, countries, services`: sirve para comprobar clave y activación.
- Sandbox: apps activadas solas; existe "Mock ASPSP" (todos los países, sin credenciales, configurable en el panel).

## Redirect URL
- Lista `redirect_urls` registrada en la app; `redirect_url` en POST /auth. Error `REDIRECT_URI_NOT_ALLOWED`.
- SIN CONFIRMAR: si exige https, si admite http://localhost o una IP privada, y si la coincidencia es exacta. Por eso Hucha ofrece también pegar a mano la dirección final.
- Al volver llegan en la query: `code` y `state` (éxito) o `error` (p. ej. `access_denied`) y `error_description`.

## Endpoints
### GET /aspsps?country=FR&psu_type=personal
`{"aspsps":[{"name","country","logo","bic","beta","maximum_consent_validity"(segundos),"psu_types","auth_methods":[{"approach","name","psu_type","hidden_method","credentials"}],"required_psu_headers":["Psu-Ip-Address"],"payments"}]}`
Un banco se identifica por `name` + `country`. Los nombres exactos de BoursoBank/Boursorama y Revolut están SIN CONFIRMAR (hay que buscarlos en la lista; Revolut puede estar bajo otro país).

### POST /auth
```json
{"access":{"valid_until":"2027-06-01T12:00:00.000000+00:00","balances":true,"transactions":true},
 "aspsp":{"name":"...","country":"FR"},"state":"<aleatorio>","redirect_url":"https://.../banco/callback",
 "psu_type":"personal","language":"es"}
```
- `access.valid_until` (obligatorio, RFC3339 con offset) no puede pasar de ahora + `maximum_consent_validity` (180 días en la mayoría).
- `access.transactions_extended_history` (bool, por defecto true): puede pedir una confirmación extra para historial de más de 90 días.
- Respuesta: `{"url","authorization_id","psu_id_hash"}`. Se manda al usuario a `url`.

### POST /sessions  `{"code":"..."}`
Respuesta: `session_id`, `accounts[]`, `aspsp{name,country}`, `psu_type`, `access{valid_until}`.
Cada cuenta: `account_id{iban}` (o `{other}`), `all_account_ids`, `name`, `details`, `usage`, `cash_account_type` (CACC, CARD, CASH, LOAN, OTHR, SVGS), `product`, `currency`, `uid` (válido solo mientras la sesión esté AUTHORIZED; cambia en cada sesión), `identification_hash` (estable entre sesiones: sirve para reconocer la misma cuenta al renovar), `identification_hashes`.

### GET /sessions/{id}  ·  DELETE /sessions/{id}
`status`: AUTHORIZED, CANCELLED, CLOSED, EXPIRED, INVALID, PENDING_AUTHORIZATION, RETURNED_FROM_BANK, REVOKED. También `accounts` (uids), `accounts_data[{identification_hash,uid}]`, `access`, `created`, `authorized`, `closed`. DELETE -> `{"message":"OK"}`.

### GET /accounts/{uid}/balances
`{"balances":[{"name","balance_amount":{"currency","amount":"1.23"},"balance_type","last_change_date_time","reference_date"}]}`
Tipos: CLAV, CLBD (contable al cierre), FWAV, INFO, ITAV (disponible ahora), ITBD (contable ahora), OPAV, OPBD, OTHR, PRCD, VALU, XPCD (esperado). Los más comunes: CLBD, ITAV, XPCD.

### GET /accounts/{uid}/transactions
Query: `date_from`, `date_to` (fechas, incluidas), `continuation_key`, `transaction_status`, `strategy` (`default` | `longest`).
Respuesta: `{"transactions":[...],"continuation_key":<texto o null>}`. Paginación: repetir con `continuation_key` y los MISMOS parámetros hasta que venga null; puede venir una página vacía con clave. La clave solo vale en la sesión actual.
Cada movimiento: `entry_reference` (único casi siempre, no garantizado; puede faltar), `transaction_id` (opcional, no usar como id único), `transaction_amount{currency,amount}` (texto decimal, sin signo), `credit_debit_indicator` (CRDT entra / DBIT sale), `status` (BOOK, PDNG, CNCL, HOLD, OTHR, RJCT, SCHD), `booking_date`, `value_date`, `transaction_date`, `creditor{name}`, `debtor{name}`, `creditor_account{iban}`, `debtor_account{iban}`, `remittance_information` (lista de textos), `bank_transaction_code{description,code,sub_code}`, `merchant_category_code`, `balance_after_transaction`, `exchange_rate{...,instructed_amount}`, `reference_number`, `note`.
Errores de consulta: DATE_FROM_IN_FUTURE, DATE_TO_WITHOUT_DATE_FROM, WRONG_DATE_INTERVAL, WRONG_TRANSACTIONS_PERIOD, WRONG_CONTINUATION_KEY.

## Historial
- Tras autorizar, el historial completo suele estar disponible "around one hour"; después muchos bancos lo limitan a 90 días. Muchos dan al menos un año.
- `strategy=longest`: busca el movimiento más antiguo disponible y trae todo desde ahí (`date_from` es solo el límite inferior, `date_to` se ignora, lista vacía en vez de error). Recomendado para la primera descarga. `default`: trae el rango pedido o da WRONG_TRANSACTIONS_PERIOD. Recomendado para las siguientes.

## Cabeceras PSU y límites
- Opcionales: `Psu-Ip-Address`, `Psu-User-Agent`, `Psu-Referer`, `Psu-Accept`, `Psu-Accept-Charset`, `Psu-Accept-Encoding`, `Psu-Accept-language`, `Psu-Geo-Location`.
- Regla: o TODAS las que el banco exige (`required_psu_headers`) cuando el usuario está delante, o NINGUNA cuando la app sincroniza sola. Parcial -> 422 `PSU_HEADER_NOT_PROVIDED`.
- Sin usuario delante muchos bancos limitan a 4 consultas al día. Al chocar: 429 `ASPSP_RATE_LIMIT_EXCEEDED`; esperar 6 horas.

## Errores
`{"message","code"(=estado HTTP),"error"(código),"detail"}`. Estados: 400, 401, 403, 404, 408, 422, 429, 500.
Códigos relevantes: EXPIRED_SESSION (401; hay que volver a autorizar), REVOKED_SESSION, CLOSED_SESSION, WRONG_SESSION_STATUS, SESSION_DOES_NOT_EXIST, ASPSP_ERROR (reintentar más tarde), ASPSP_TIMEOUT, ASPSP_PSU_ACTION_REQUIRED, ASPSP_ACCOUNT_NOT_ACCESSIBLE, ASPSP_RATE_LIMIT_EXCEEDED, NO_ACCOUNTS_ADDED (app restringida sin cuentas enlazadas), EXPIRED_AUTHORIZATION_CODE, WRONG_AUTHORIZATION_CODE, REDIRECT_URI_NOT_ALLOWED, UNAUTHORIZED_ACCESS, WRONG_ASPSP_PROVIDED, WRONG_REQUEST_PARAMETERS, ACCOUNT_DOES_NOT_EXIST, INVALID_ACCOUNT_ID.

## Validez del permiso
- Hasta `valid_until`; se renueva con una autorización nueva (nuevo `session_id` y nuevos `uid`; reconocer cuentas por `identification_hash`). Puede caducar antes (otra sesión nueva del mismo usuario, revisión anual del banco).
- Cuentas de ahorro (Livret A, LEP): SIN CONFIRMAR que el banco las muestre; existe el tipo `SVGS`.
