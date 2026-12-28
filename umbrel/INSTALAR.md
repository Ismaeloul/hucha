# Publicar e instalar el servidor en el Umbrel

Va por GitHub, como el resto de sus apps: el código en `Ismaeloul/hucha`, la ficha en `Ismaeloul/umbrel-app-store`. **Los dos son públicos**, y la imagen también. Nunca llevan datos, claves ni la app de iPhone: solo se sube lo de esta carpeta `servidor/`.

(`umbrel/app/` y `tools/paquete-umbrel.sh` son de una idea anterior, sin GitHub. Sobran.)

**Publicar una versión**
1. Subir `VERSION` en `hucha_servidor/__init__.py`, la `version` de `umbrel-app.yml` y la imagen de `docker-compose.yml`.
2. En `hucha`: el contenido de `servidor/`, con `umbrel/imagen.yml` en `.github/workflows/`. Etiqueta `vX.Y.Z`. GitHub pasa las pruebas, construye la imagen y la publica.
3. Cuando la imagen esté, `umbrel/ismaeloul-hucha/` a la tienda. No antes: Umbrel la descarga al instalar.

**Instalar**
1. En Umbrel, instalar Hucha desde su tienda.
2. En los ajustes de la app, `TS_AUTHKEY`: una clave de Tailscale. La pone él. Solo hace falta la primera vez.
3. Abrir `https://hucha.<red>.ts.net` y crear el panel. El código es la contraseña que enseña Umbrel en la página de la app.
4. Añadir otra passkey desde otro aparato.

El icono de Umbrel abre `http://hucha/` (el `path` de la ficha), que lleva a la dirección segura. Si en Tailscale ya había otro aparato llamado `hucha`, este se llamará `hucha-1` y el icono irá al que no es: hay que quitar el viejo.

Si solo cambia la ficha, basta con subir su `version`; la imagen puede quedarse en la anterior.

La passkey queda atada a esa dirección. Si cambia, hay que rehacer el panel.

**Si se pierde la contraseña o la passkey**, en el Umbrel: `docker exec ismaeloul-hucha_web_1 python -m hucha_servidor panel`. Borra las dos y da un código nuevo. Los datos, los bancos y el iPhone se quedan como están.
