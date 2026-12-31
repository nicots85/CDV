# Concha de Vidrio · Etapa Finalistas 2026 — Votación

Votación anónima con la mecánica de la encuesta original: cada votante elige
**una persona distinta para cada puntaje** (5, 4, 3, 2 y 1 punto).

- Los votos son **anónimos**: el servidor nunca guarda IP, navegador, nombre ni
  fecha junto al voto; solo la asignación de puntajes.
- **Un voto por navegador** (cookie anónima aleatoria + hash guardado aparte del voto).
- Los resultados y la distribución **solo se ven en el panel de administración**,
  protegido con contraseña (`/admin`).

## Archivos

| Archivo | Qué es |
|---|---|
| `server.py` | Servidor HTTP en Python estándar (API + páginas) |
| `public/index.html` | Página de votación |
| `public/admin.html` | Panel de administración (login + resultados) |
| `public/logo.webp` | Logo: premio con forma de jarrón de concha de vidrio |
| `render.yaml` | Blueprint de Render (servicio web + Postgres gratis) |
| `requirements.txt` | Única dependencia: `psycopg` para Postgres |

## Probar en local

```powershell
cd votacion-cdv
$env:ADMIN_PASSWORD = "mi-clave-secreta"   # opcional; si no, se genera una temporal
python server.py
```

- Votación: http://localhost:8000
- Administración: http://localhost:8000/admin

Sin `DATABASE_URL` los votos se guardan en `data/votes.json`.

## Publicar en Render (gratis)

1. Subí la carpeta `votacion-cdv` a un repositorio de GitHub.
2. En [Render](https://dashboard.render.com) → **New** → **Blueprint** →
   conectá el repositorio. Render detecta `render.yaml`.
3. Te va a pedir el valor de `ADMIN_PASSWORD`: escribí la contraseña que vas a
   usar para entrar al panel de administración.
4. **Apply**. Render crea el servicio web y la base Postgres gratis y los conecta
   solo (`DATABASE_URL`).
5. Cuando termine el deploy, la URL pública aparece arriba del servicio
   (algo como `https://concha-de-vidrio-2027.onrender.com`). Esa es la que se
   comparte para votar.
6. Panel de administración: esa misma URL + `/admin`
   (ej. `https://concha-de-vidrio-2027.onrender.com/admin`) → ingresar la
   contraseña.

### Notas importantes de Render gratis

- El servicio web **se duerme tras 15 minutos sin visitas**; la primera visita
  después de eso puede tardar ~1 minuto (Render muestra una pantalla de carga).
- El plan gratuito **no guarda archivos locales** (por eso se usa Postgres).
- La **base Postgres gratis vence a los 30 días** de creada. Si la votación va a
  durar más que eso, conviene exportar los resultados (botón **Exportar CSV**) o
  pasar a un plan pago.
- Render puede reiniciar o dormir el servicio en cualquier momento: gracias a
  Postgres, los votos no se pierden.

## Seguridad y privacidad

- `/api/admin/results`, `/api/admin/login` y `/api/admin/logout` son los únicos
  endpoints de administración. Los resultados responden `401` sin sesión válida.
- La contraseña de administración vive en la variable de entorno
  `ADMIN_PASSWORD`; nunca se envía al navegador ni se guarda en el código.
- La cookie del votante es aleatoria, `HttpOnly`, y en el servidor se guarda
  solo su hash SHA-256, en una tabla separada de los votos (no se puede
  relacionar un voto con quien lo emitió).
- Límite de 10 intentos fallidos de login cada 5 minutos por IP.
- Las páginas se sirven con CSP, `X-Frame-Options: DENY`, `no-store` y
  `noindex`.

## Resultados (panel admin)

- Total de votos emitidos y líder actual.
- Ranking por puntos totales, con barra comparativa.
- **Distribución por candidato**: cuántos votos de 5, 4, 3, 2 y 1 punto recibió.
- Botones **Actualizar**, **Exportar CSV** y **Salir**.
