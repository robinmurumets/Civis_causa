# Sistema de prospección — Civis Causa

Extracción de organizaciones, cualificación, segmentación y envío de correos
de primer contacto. Cubre las cuatro fases del Stream 2.

**Coste: 0 €** salvo el consumo de la API de OpenAI (unos céntimos por cada
100 correos con `gpt-4o-mini`).

---

## Qué hace

| Fase | Módulo | Qué hace |
|---|---|---|
| 1. Extracción | `sources.py`, `discover.py` | Carga organizaciones y localiza su buzón de contacto |
| 1b. Búsqueda | `sources.py`, `geo.py` | Busca organizaciones por tipo y por país y/o ciudad |
| 2. Cualificación | `score.py` | Genera la nota de relevancia documentada |
| 2b. Agrupación | `categorise.py` | Agrupa cada organización por tipo de actividad |
| 3. Envío | `compose.py`, `send.py` | Redacta con IA y envía la secuencia (carta 1 + 2 seguimientos) |
| Sincronización | `notion_sync.py` | Vuelca todo en la misma base de datos de Notion |

---

## Instalación

```bash
pip install requests beautifulsoup4 lxml
cp .env.example .env
# edita .env con tus claves
python main.py init
```

---

## Uso

```bash
# 1. Cargar organizaciones desde un CSV
python main.py import data/empresas.csv

# 1b. O buscarlas por tipo y ubicación, sin CSV de partida
python main.py search "despachos de abogados" --city Sevilla --country Spain

# 2. (Opcional) Buscar buzones de contacto automáticamente
python main.py enrich --path data/empresas.csv --limit 20

# 2b. Agrupar por tipo de actividad (Law, Medical, Education…)
python main.py group

# 3. Generar la nota de relevancia
python main.py qualify

# 4. Ver un correo de ejemplo ANTES de enviar nada
python main.py preview

# 5. Simulación — no envía nada, solo muestra qué haría
python main.py send

# 6. Envío real (pide confirmación escribiendo SI)
python main.py send --send --limit 10

# 7. Seguimientos (a los 5 y 12 días)
python main.py followup --send

# 8. Sincronizar con Notion
python main.py notion

# 9. Dar de baja a alguien que lo pide
python main.py unsubscribe empresa@ejemplo.com

# 10. Ver el estado
python main.py stats
```

### Formato del CSV de entrada

```csv
organisation,website,sector,city,country,email
Fundación Ejemplo,https://ejemplo.org,Fundación jurídica,Madrid,Spain,info@ejemplo.org
```

`email` es opcional — si falta, `enrich` intenta encontrarlo. También vale una
sola columna `location` (`"Madrid, España"`): se separa en ciudad y país sola.

---

## Buscar por país y ciudad

```bash
python main.py search "despachos de abogados" --city Sevilla --country Spain
python main.py search "law firms" --country Denmark --num 10
```

Los dos filtros son opcionales e independientes: puedes buscar solo por país,
solo por ciudad, o por ambos. El país se manda además al buscador como código
ISO (`ES`, `DK`…), que acota mucho mejor que escribirlo en la consulta.

Los nombres de país se normalizan, así que `España`, `espana` y `Spain` son el
mismo país en la base de datos y los filtros no se fragmentan.
→ `geo.py`

Cada organización encontrada se guarda con su `city` y `country` por separado,
además de la `location` legible de siempre.

---

## Agrupación por tipo de actividad

Cada organización recibe **una** etiqueta amplia según el trabajo que hace:

```
Law · Medical · Education · Finance · Technology · Manufacturing
Construction · Retail · Hospitality · Transport · Energy · Media
Nonprofit · Government · Agriculture · Consulting · Culture · Other
```

La lista es **cerrada a propósito**. Si la IA pudiera inventar etiquetas
acabaríamos con cien tags de uno en uno y no se podría filtrar por nada: un
despacho de abogados es `Law`, un hospital es `Medical`, un colegio es
`Education`, y ya está.

Se agrupa por el **trabajo que hacen, no por su forma jurídica**: una
"Fundación Hospital X" es `Medical`, no `Nonprofit`. `Nonprofit` queda para
quien no tiene más señal que ser fundación o asociación.

```bash
python main.py group          # agrupa lo que aún no esté agrupado
python main.py group --all    # rehace también lo ya agrupado
```

Sin `OPENAI_API_KEY` sigue funcionando: cae a un clasificador por palabras
clave (español e inglés). Menos fino, pero nunca deja un registro sin agrupar.
→ `categorise.py`

---

## Cumplimiento legal — cómo está implementado

Eduardo confirmó que el enfoque es conforme a derecho. Estas son las
salvaguardas que están **en el código**, no solo en la documentación:

### 1. Solo buzones genéricos de empresa
Solo se recogen direcciones tipo `info@`, `contacto@`, `rsc@`.
Bajo el RGPD, `info@empresa.com` no identifica a una persona física, por lo que
**no es dato personal**. Si una web solo tiene correos nominales
(`nombre.apellido@`), la organización se descarta.
→ `discover.py`, `config.GENERIC_MAILBOXES`

### 2. Rastro de auditoría completo
Cada contacto guarda de qué fuente salió, con qué URL, en qué fecha, bajo qué
base legal y **por qué es relevante**. Si alguien pregunta "¿de dónde habéis
sacado mi correo?", la respuesta está en la base de datos.
→ `storage.py`, tabla `prospects`

### 3. Relevancia documentada, no envíos genéricos
La AEPD ha señalado que los envíos masivos genéricos **no** están protegidos por
interés legítimo. Cada correo se personaliza con el motivo real por el que se
contacta a esa organización concreta.
→ `score.py` genera `relevance_note`, que `compose.py` usa en el prompt

### 4. Pie legal imposible de omitir
Identificación del remitente, dirección física, registro, base legal, política
de privacidad y mecanismo de baja. Se añade **en código**, no lo escribe la IA,
por lo que nunca puede faltar.
→ `compose.py::_legal_footer()`

### 5. Baja inmediata y permanente
Lista de exclusión consultada antes de **cada** envío. Quien pide la baja no
vuelve a recibir nada, aunque se reimporte su organización.
→ `storage.suppress()`, comprobado en `send.send_one()`

### 6. Volumen bajo y ritmo humano
Máximo 40 correos al día, 45 segundos entre envíos. Protege la reputación del
dominio y refuerza que no es una campaña masiva.
→ `config.MAX_EMAILS_PER_DAY`, `MIN_SECONDS_BETWEEN_EMAILS`

### 7. Scraping educado
Se respeta `robots.txt`, el User-Agent identifica a la organización con correo
de contacto, y hay pausa de 3 segundos entre peticiones al mismo dominio.
→ `fetcher.py`

### 8. Simulación por defecto
`python main.py send` **no envía nada**. Hay que pasar `--send` y además
escribir `SI` para confirmar.
→ `send.py`, `main.py`

### 9. Fuentes prohibidas
**No hay ningún adaptador para LinkedIn** y no debe añadirse: viola sus
condiciones de uso y añade riesgo legal. Usar registros públicos, directorios
sectoriales y las propias webs corporativas.

---

## Seguimiento automático de respuestas

El sistema detecta por sí solo quién ha respondido y actualiza el estado.

### Estados del embudo

| Estado | Significado |
|---|---|
| `New` | Importado, sin contactar |
| `Contacted` | Enviada la carta 1 |
| `Following up` | Seguimiento enviado |
| `Replied` | **Ha respondido** — se detecta por IMAP |
| `No reply` | Agotados los seguimientos, 21 días en silencio |
| `Unsubscribed` | Pidió la baja — nunca volverá a recibir nada |

### Base de datos de seguimiento en Notion

```bash
# 1. Crear la base (solo una vez)
#    Necesitas el ID de una página de Notion compartida con tu integración
python main.py notion-create --parent PAGE_ID

# 2. Copiar el NOTION_OUTREACH_DB_ID que imprime, al .env

# 3. Sincronizar cuando quieras
python main.py track
```

Crea una base con: Organización, Email, Estado, Etapa, Último contacto,
Respondió, Sector, Ubicación, Web, Fuente, Relevancia y Notas. En Notion
puedes hacer una vista de tablero agrupada por **Estado** para ver el embudo
de un vistazo.

### Detección de respuestas

```bash
# Revisar el buzón y actualizar estados
python main.py replies

# Además, marcar como "No reply" los que llevan 21 días en silencio
python main.py replies --mark-stale
```

Qué hace exactamente:
- Lee los mensajes **no leídos** del buzón (no borra ni mueve nada)
- Cruza el remitente con los prospectos ya contactados
- Ignora respuestas automáticas (vacaciones, rebotes, no-reply)
- Si el mensaje pide la baja → **suprime al contacto de inmediato**
- Si es una respuesta real → estado `Replied` + fecha

La detección de bajas reconoce: baja, darme de baja, no deseo recibir,
eliminar mis datos, unsubscribe, remove me, opt out, stop, y más.
Esto cumple el art. 21 del RGPD, que exige atender la oposición sin demora.

### Rutina diaria en un solo comando

```bash
python main.py daily              # simulación
python main.py daily --send       # de verdad
```

Hace, en orden: revisar respuestas → enviar seguimientos pendientes →
enviar primeros contactos → sincronizar con Notion → mostrar el estado.

Para automatizarlo del todo, un cron diario:

```
0 9 * * 1-5  cd /ruta/prospector && python3 main.py daily --send >> logs/daily.log 2>&1
```


---

## Enseñar el sistema a alguien de fuera (modo demostración)

Con `DEMO_MODE=true`:

- **El envío real de correo queda bloqueado en el código**, dentro de
  `send.send_one()`, que es el punto por el que pasa todo envío. No es que se
  esconda el botón: tampoco puede enviar la línea de comandos, ni `daily`, ni
  un script. Enviar un correo no se deshace, así que la cerradura va donde
  está la puerta, no en el cartel.
- La interfaz no ofrece siquiera la opción "Send for real", y avisa del modo
  en la barra lateral.
- Si la base de datos está vacía, se rellena sola con `data/demo_seed.csv`
  (36 organizaciones, 7 países, 12 tipos de actividad). Hace falta porque en
  los alojamientos gratuitos el disco se borra al reiniciar.

Las filas de muestra se distinguen por la columna **Source**
(`DEMO — datos de muestra`) y usan dominios `example.*`, que por norma
(RFC 2606) no existen. El resto son organizaciones reales ya recogidas.

Para arrancarlo en modo demostración, **doble clic en `start_demo.bat`**
(`start_dashboard.bat` es el normal, con el envío real disponible). A mano:

```bat
set DEMO_MODE=true & streamlit run app.py       :: Windows, cmd
```
```powershell
$env:DEMO_MODE="true"; streamlit run app.py     # Windows, PowerShell
```
```bash
DEMO_MODE=true streamlit run app.py             # Linux/macOS
```

La variable de entorno manda sobre el `.env`, así que no hace falta editar
nada para lanzar la demo y luego volver al modo normal.

### Publicarlo en Streamlit Community Cloud

Gratis, y permite una aplicación **privada** invitando por correo a quien deba
verla.

1. **Antes de nada, comprueba que `.env` no se sube.** Ya hay un `.gitignore`
   que lo excluye. Un `.env` en GitHub, aunque el repositorio sea privado, es
   la forma más habitual de filtrar credenciales.
   ```bash
   git init && git add -A && git status   # .env NO debe aparecer
   ```
2. Sube el proyecto a un repositorio **privado** de GitHub.
3. En [share.streamlit.io](https://share.streamlit.io) → *New app*, elige el
   repositorio y `app.py`.
4. **Advanced settings → Python version: 3.11 o superior.** El código usa
   anotaciones tipo `dict | None`, que no existen en 3.9 y harían fallar el
   arranque.
5. **Settings → Secrets**: pega el contenido de
   `.streamlit/secrets.toml.example` con tus valores reales. Deja
   `DEMO_MODE = "true"` y, salvo que quieras lo contrario, deja vacías las
   claves `SMTP_*`: la demo no las necesita y así la contraseña del buzón no
   sale de casa. (Streamlit convierte solo cada clave de Secrets en variable
   de entorno, que es lo que lee `config.py`; no hay que configurar nada más.)
6. **Settings → Sharing**: pon la aplicación en privado e invita el correo de
   quien va a probarla.

La base de datos es efímera en este alojamiento: cada reinicio vuelve a los
datos de muestra. Para una demo es más una ventaja que un problema.

> **Ojo con las claves.** Quien tenga acceso a la aplicación gasta tu cuota de
> OpenAI y de búsqueda. Conviene ponerle un límite de gasto a la clave de
> OpenAI mientras la demo esté en pie, y rotarla al terminar.

---

## Marco legal aplicable

- **RGPD art. 6.1.f** — interés legítimo, base para el contacto B2B
- **RGPD art. 5.1.d** — exactitud de los datos
- **RGPD art. 14** — información cuando los datos no se obtienen del interesado
- **RGPD art. 21** — derecho de oposición (baja inmediata)
- **LSSI-CE (Ley 34/2002)** — comunicaciones comerciales electrónicas
- **LOPDGDD (LO 3/2018)** — protección de datos en España
- **Directiva ePrivacy 2002/58/CE**

**Pendiente antes de la primera campaña real:** redactar la Evaluación de
Interés Legítimo (LIA) por escrito — purpose, necessity, balancing — y
archivarla. Es lo que las autoridades piden en una inspección.

---

## Estructura

```
prospector/
├── config.py          # ajustes y constantes de cumplimiento
├── storage.py         # base de datos SQLite + rastro de auditoría
├── fetcher.py         # peticiones HTTP educadas (robots.txt, pausas)
├── discover.py        # localiza buzones genéricos
├── sources.py         # adaptadores de fuentes (CSV, directorios, búsqueda)
├── geo.py             # países y ciudades: códigos ISO y normalización
├── score.py           # nota de relevancia documentada
├── categorise.py      # agrupa por tipo de actividad (lista cerrada)
├── llm.py             # llamada compartida a OpenAI
├── compose.py         # redacción con OpenAI + pie legal
├── send.py            # envío SMTP con límites de seguridad
├── notion_sync.py     # sincronización con Notion
├── main.py            # línea de comandos
└── data/              # base de datos y CSVs
```

---

## Primeros pasos recomendados

1. Rellena `.env` (al menos `OPENAI_API_KEY`)
2. `python main.py import data/ejemplo.csv`
3. `python main.py qualify`
4. `python main.py preview` ← revisa el correo que genera la IA
5. Ajusta el tono en `compose.py::SYSTEM_PROMPT` si hace falta
6. `python main.py send` (simulación) hasta que estés conforme
7. Solo entonces: configura SMTP y usa `--send`
