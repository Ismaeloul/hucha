# Servidor de Hucha

La parte de servidor de una app privada de iPhone, para instalar en un Umbrel. Lee los bancos (Enable Banking, solo lectura) y Swile, y guarda cada movimiento cerrado con una llave pública del iPhone. Lleva un panel de control con contraseña y passkey.

- Cómo habla la app con él: [CONTRATO.md](CONTRATO.md)
- Publicarlo e instalarlo: [umbrel/INSTALAR.md](umbrel/INSTALAR.md)
- Pruebas: `pip install -r requirements.txt pytest && python -m pytest`

La versión 0.1, una app web entera, está en la etiqueta `v0.1.0`.
