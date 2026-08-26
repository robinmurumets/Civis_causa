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

## El tono de los correos se edita desde el panel

**Settings > Email Style Guide.** Un cuadro de texto con la guía de estilo que
se le pasa al modelo cada vez que redacta un correo: tono, largo, cómo empezar,
qué evitar y ejemplos de fraseo. Se guarda con **Save** y se aplica al correo
siguiente — no hay que reiniciar nada ni volver a desplegar.

Está pensado para que lo lleve quien decide cómo tiene que sonar la
comunicación, sin pasar por quien tiene acceso al código.

En la misma página hay una **vista previa**: se elige una organización y se
generan uno o dos correos de verdad con la guía que haya en el cuadro, para ver
el efecto de un cambio sin salir de ahí. Si la base está vacía se ofrecen dos
organizaciones de ejemplo que viven sólo en memoria — no se guardan en la base
ni se les escribe nunca.

**Restore default** vuelve al texto de fábrica, que es
`compose.DEFAULT_EMAIL_STYLE_GUIDE`. La vuelta atrás borra el ajuste en vez de
copiar el texto, así que si mañana cambia el texto de fábrica, restaurar trae el
nuevo y no una copia envejecida.

### Qué puede y qué no puede cambiar la guía

| | |
|---|---|
| **Sí** | Tono, largo, saludo, qué evitar, ejemplos de fraseo |
| **No** | El pie legal, la línea de baja y las cabeceras `List-Unsubscribe` |
| **No** | La prohibición de inventar datos o prometer beneficios fiscales |
| **No** | La exigencia de decir por qué se escribe a esa organización |
| **No** | El formato JSON de la respuesta del modelo |
| **No** | Los cuatro roles de `target_role` (la guía va por encima de ellos, no los sustituye) |

Eso no depende de la buena fe de quien edita: el pie legal se añade en código
*después* de que el modelo termine (`compose._legal_footer`), y las reglas
fijas van **antes** de la guía en el prompt, con una frase que dice
expresamente cuál manda si se contradicen (`compose.build_system_prompt`).
Comprobado con una guía que pedía a propósito saltarse todo eso: el correo salió
con su pie, sin datos inventados y sin promesas fiscales.

Los correos a buzones genéricos (`info@`, `contacto@`) tienen además un tope
duro de 90 palabras que la guía no puede levantar: ese correo hace una sola
pregunta —a quién hay que dirigirse— y alargarlo lo estropea.

El ajuste vive en la tabla `settings` de la base de datos, que **no** se borra
con `reset-data`: vaciar los prospectos para empezar en producción no tiene por
qué deshacer cómo se ha decidido que suenen los correos.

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
| `Replied` | **Ha respondido** — llega por el webhook de Mailgun |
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

Las respuestas **entran solas**. Cuando alguien contesta a uno de nuestros
correos, Mailgun reenvía ese mensaje a nuestro servidor de webhooks y el
contacto se actualiza en ese momento. Antes esto iba al revés —había que
sondear un buzón por IMAP cada tantas horas— y se cambió por dos motivos:
dependía de la contraseña de una cuenta de correo concreta, y una petición de
baja podía tardar horas en atenderse, cuando el art. 21 del RGPD dice "sin
demora".

Para que lleguen hay que tener el receptor levantado:

```bash
python main.py webhook --port 8080
```

y **una Inbound Route dada de alta a mano en el panel de Mailgun** apuntando a
él (ver más abajo, "Puesta en marcha de Mailgun"). Sin esa ruta el envío
funciona igual, pero las respuestas no llegan a ninguna parte y quien conteste
acabará marcado como "No reply".

Qué hace con cada respuesta que llega:
- Ignora respuestas automáticas (vacaciones, rebotes, no-reply)
- Cruza el remitente con los prospectos ya contactados
- Si el remitente no es de nadie de la campaña, no toca nada
- Si el mensaje pide la baja → **suprime al contacto de inmediato**
- Si contesta una persona distinta del buzón genérico al que preguntamos, o el
  texto deriva a otra dirección → pasa a `escalated` con el contacto nuevo
- Si es una respuesta real → estado `Replied` + fecha

La detección de bajas reconoce: baja, darme de baja, no deseo recibir,
eliminar mis datos, unsubscribe, remove me, opt out, stop, y más.
Esto cumple el art. 21 del RGPD, que exige atender la oposición sin demora.

Lo único que sigue haciendo falta disparar a mano es la revisión del silencio,
porque nadie avisa de que no ha contestado:

```bash
# Marcar como "No reply" a los que llevan 21 días callados
python main.py replies
```

### Puesta en marcha de Mailgun (configuración manual, fuera del código)

Esta parte **no se puede hacer desde el programa**: son pasos en el panel de
Mailgun y en el DNS del dominio. Hasta que estén hechos, no sale ni entra nada.

**1. Dar de alta el dominio de envío.** En Mailgun, *Sending > Domains > Add New
Domain*. Lo normal es un subdominio (`mg.civiscausa.org`), no el dominio
principal: así un problema de reputación con la prospección no arrastra al
correo de la organización. Ese subdominio es el que va en `MAILGUN_DOMAIN`.

Ojo con la **región**: si la cuenta se crea en la europea, la API es
`https://api.eu.mailgun.net/v3` y hay que ponerlo en `MAILGUN_API_BASE`. Con la
región mal puesta, Mailgun devuelve `401` aunque la clave sea correcta, y ese
error despista mucho.

**2. Registros DNS.** Mailgun enseña los que hay que crear en el DNS del
dominio. Hacen falta todos:

| Tipo | Para qué |
|---|---|
| TXT (SPF) | Autoriza a Mailgun a enviar en tu nombre |
| TXT (DKIM) | Firma los correos; sin esto van derechos a spam |
| CNAME | Seguimiento de aperturas y clics |
| **MX (×2)** | **Recibir. Sin estos no hay respuestas, sólo envío** |

Los MX son los que más se olvidan, porque para *enviar* no hacen falta. Si el
subdominio no tiene MX apuntando a Mailgun, las Inbound Routes nunca se
dispararán. Espera a que Mailgun marque el dominio como *Verified*.

**3. Claves.** Al `.env`:
- `MAILGUN_API_KEY` — *Settings > API Keys*. Es la de enviar.
- `MAILGUN_WEBHOOK_SIGNING_KEY` — *Settings > Webhooks*, "HTTP webhook signing
  key". **Es otra clave distinta**, y es obligatoria: sin ella el receptor
  rechaza todo lo que llegue por `/mailgun/*`, respuestas de verdad incluidas.
  Se comprueba en cada petición porque un correo entrante puede dar de baja a
  un contacto o cambiarle la dirección: aceptar sin verificar sería dejar eso
  en manos de cualquiera que diera con la URL.

**4. Una URL pública que llegue al receptor.** El webhook es un servidor que
escucha en un puerto de tu máquina; Mailgun necesita alcanzarlo desde fuera,
por HTTPS. Vale un servidor con dominio y proxy inverso, o un túnel
(`cloudflared`, `ngrok`) mientras se prueba.

> Streamlit Community Cloud **no sirve** para esto: publica la aplicación, pero
> no acepta los POST de Mailgun. El webhook tiene que correr en otro sitio.

**5. Inbound Route — lo que trae las respuestas.** En Mailgun, *Receiving >
Create Route*:
- Expression type: `Match Recipient` → `.*@mg.civiscausa.org` (tu
  `MAILGUN_DOMAIN`), o `Catch All` para ese dominio
- Action: **Forward** → `https://TU-DOMINIO-PUBLICO/mailgun/inbound`
- Deja marcado *Stop* para que no sigan evaluándose más reglas

**6. Webhooks de entrega y rebote.** En Mailgun, *Sending > Webhooks*, la URL
`https://TU-DOMINIO-PUBLICO/mailgun/events` para estos eventos:
`delivered`, `permanent_fail`, `temporary_fail`, `complained`, `unsubscribed`.

Son los que marcan como `Bounced` una dirección que ya no existe y la sacan de
circulación. Sin ellos, un correo que nunca llegó acabaría contado como "no
contestaron", que es una lectura falsa del embudo — y se seguiría escribiendo a
buzones que rebotan, que es la forma más rápida de que los correos buenos
acaben en spam.

**7. Comprobar.** Con el receptor levantado, `curl https://TU-DOMINIO/health`
debe decir que la firma de Mailgun está activa. Después, contesta tú a un
correo de prueba desde otra dirección y mira el registro del webhook.

**Nota sobre el remitente.** Los correos salen `From: ORG_EMAIL`
(`info@civiscausa.org`), no desde el dominio de Mailgun, para que quien reciba
vea la dirección de siempre. Para que las respuestas pasen por Mailgun, quien
conteste tiene que escribir a una dirección de `MAILGUN_DOMAIN`; si respondiera
a `info@civiscausa.org` directamente, esa respuesta llega al buzón de la
organización y el sistema no se entera.

Para eso está `MAILGUN_REPLY_TO`: pon ahí una dirección del propio
`MAILGUN_DOMAIN` (por ejemplo `respuestas@mg.civiscausa.org`) y las respuestas
pasarán por Mailgun y se detectarán solas, mientras el `From` y el pie legal
siguen enseñando `info@civiscausa.org`. Déjalo vacío y todo se comporta igual
que antes de la migración: las respuestas van al buzón de la organización y hay
que verlas a mano.

Esa dirección tiene que existir como destino de la Inbound Route del paso 5, y
conviene que además reenvíe copia a una persona: el webhook actualiza el estado,
pero alguien tiene que leer lo que dicen.

### Rutina diaria en un solo comando

```bash
python main.py daily              # simulación
python main.py daily --send       # de verdad
```

Hace, en orden: revisar el silencio → enviar seguimientos pendientes →
enviar primeros contactos → sincronizar con Notion → mostrar el estado.
Las respuestas ya no se revisan aquí: entran por el webhook en cuanto llegan.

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
- Con `DEMO_SEED=true` **además**, si la base está vacía se rellena sola con
  `data/demo_seed.csv` (36 organizaciones, 7 países, 12 tipos de actividad).
  Hace falta porque en los alojamientos gratuitos el disco se borra al
  reiniciar.

`DEMO_SEED` va aparte de `DEMO_MODE` a propósito. Antes bastaba `DEMO_MODE`
para que se sembraran datos inventados al arrancar, y eso podía llenar una
instalación real de organizaciones que no existen — justo después de vaciarla,
además, porque la siembra se dispara precisamente cuando la base está vacía.
Una instalación de producción no pone `DEMO_SEED` y nunca verá esos datos.

Las filas de muestra se distinguen por la columna **Source**
(`DEMO — datos de muestra`) y usan dominios `example.*`, que por norma
(RFC 2606) no existen. El resto son organizaciones reales ya recogidas.

### Vaciar la base para pasar a producción

```bash
python main.py reset-data          # pregunta antes de borrar
python main.py reset-data --yes    # sin preguntar
```

Vacía `prospects`, `sends`, `extraction_runs`, `lists` y `list_members`, y
reinicia los contadores de id. Es un borrado real, no un filtro en la interfaz:
un prospecto de prueba meramente escondido seguiría contando para el tope
diario de envíos.

**`suppression` no se borra.** Es la lista de quien pidió no volver a recibir
nada, y es la única tabla cuyo contenido protege a alguien de fuera. Si se
borrara, una baja atendida en su día dejaría de constar y la siguiente campaña
volvería a escribir a esa dirección, que es lo que prohíbe el art. 21 del RGPD.
Existe `--include-suppression` para bases de pruebas de usar y tirar; en una
base que haya enviado correo de verdad, no se usa.

Los CSV de prueba y de muestra están en `data/fixtures-de-prueba/`, apartados
de `data/` para que no se importen por error. Todas sus organizaciones son
inventadas (dominios `example.*` o fichas tipo "GUI Test").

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
├── demo.py            # datos de muestra (sólo con DEMO_SEED=true)
├── compose.py         # redacción con OpenAI + pie legal + guía de estilo
├── send.py            # envío con límites de seguridad (Mailgun/Brevo/SMTP)
├── mailgun.py         # cliente de Mailgun: enviar y verificar firmas
├── inbox.py           # qué hacer con una respuesta (bajas, derivaciones)
├── webhook_handler.py # recibe respuestas, entregas y rebotes por HTTP
├── notion_sync.py     # sincronización con Notion
├── main.py            # línea de comandos
└── data/              # base de datos y CSVs
```

---

## Primeros pasos recomendados

1. Rellena `.env` (al menos `OPENAI_API_KEY`)
2. `python main.py import data/fixtures-de-prueba/ejemplo.csv` — organizaciones
   **inventadas**, sólo para ver el circuito funcionando. Antes de trabajar en
   serio, vacíalas con `python main.py reset-data`
3. `python main.py qualify`
4. `python main.py preview` ← revisa el correo que genera la IA
5. Ajusta el tono desde el panel, en **Settings > Email Style Guide** (no hace
   falta tocar código)
6. `python main.py send` (simulación) hasta que estés conforme
7. Solo entonces: configura SMTP y usa `--send`
