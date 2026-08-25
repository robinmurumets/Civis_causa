"""
auth.py — login gate for the Streamlit dashboard.

Deliberately lightweight: no database, no third-party service, no password
reset. Credentials live in Streamlit secrets as {username: sha256 hex}, and
this module does two things only — put a login form in front of app.py, and
put a "Log out" button in the sidebar.

How it wraps app.py
───────────────────
app.py runs top to bottom on every rerun, so gating it is one call placed
right after st.set_page_config and before anything else renders:

    import auth
    auth.require_login()

If the visitor is not signed in, require_login() draws the form and calls
st.stop(), so not a single line of the dashboard below it ever executes.
Nothing in app.py had to move.

Generating a password hash — see also hash_password.py:

    python -c "import hashlib,getpass;print(hashlib.sha256(getpass.getpass().encode()).hexdigest())"

LO QUE ESTO PROTEGE Y LO QUE NO
───────────────────────────────
La URL de Streamlit Cloud es pública: cualquiera que la tenga llega a esta
pantalla. Lo único que hay detrás es esta contraseña, así que:

  · Los hashes son sha256 SIN sal, que es lo que se pidió. Es suficiente
    mientras el fichero de secretos no se filtre, pero sha256 es rapidísimo
    de probar por fuerza bruta fuera de línea: si alguna vez se filtran los
    hashes, hay que dar por perdidas esas contraseñas y cambiarlas. Elegir
    contraseñas largas (una frase de 4-5 palabras) es lo que más ayuda aquí.
  · El freno a los intentos repetidos (ver _attempts) vive en la memoria del
    proceso del servidor. Frena a una persona y a un script sencillo, pero se
    reinicia cuando Streamlit Cloud reinicia la aplicación, y no es un
    cortafuegos. No convierte la URL en algo que se pueda publicar.
"""
import hashlib
import hmac
import time

import streamlit as st

# Valores por defecto si el fichero de secretos no los fija.
DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_LOCKOUT_MINUTES = 15

# Pausa tras cada intento fallido. No molesta a una persona que se equivoca
# escribiendo, y hace inviable probar contraseñas en serie a máquina.
FAILED_ATTEMPT_DELAY_SECONDS = 1.0

# Intentos fallidos por usuario, EN EL PROCESO del servidor: {usuario: (n, hasta)}.
#
# El bloqueo por sesión solo (session_state) no sirve de mucho aquí: quien
# ataca abre otra pestaña y vuelve a tener cinco intentos. Contando también a
# nivel de proceso, que en Streamlit Cloud es común a todas las visitas, el
# bloqueo sigue en pie aunque se cambie de sesión. Se pierde al reiniciar la
# aplicación; es lo que se puede hacer sin base de datos.
_attempts: dict[str, tuple[int, float]] = {}


def hash_password(password: str) -> str:
    """The sha256 hex digest to paste into secrets.toml."""
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


# ── Reading the credentials ──────────────────────────────────────────────

def _auth_secrets() -> dict:
    """The [auth] table from Streamlit secrets, or {} if there isn't one.

    Missing secrets are not an error to raise in the user's face — they are a
    reason to deny access with a message that says what to fix. Everything
    downstream treats {} as "nobody can log in", never as "let them in".
    """
    try:
        return dict(st.secrets["auth"])
    except Exception:
        return {}


def _users() -> dict[str, str]:
    """{username: sha256 hex} from [auth.users] in secrets."""
    try:
        return {str(k): str(v) for k, v in _auth_secrets().get("users", {}).items()}
    except Exception:
        return {}


def _setting(name: str, default: int) -> int:
    try:
        return int(_auth_secrets().get(name, default))
    except (TypeError, ValueError):
        return default


# ── Rate limiting ────────────────────────────────────────────────────────

def _lockout_remaining(username: str) -> float:
    """Seconds left on this username's lockout. 0 if it isn't locked."""
    count, until = _attempts.get(username, (0, 0.0))
    return max(0.0, until - time.time())


def _record_failure(username: str):
    """Count a failed attempt and start the lockout once it hits the limit."""
    max_attempts = _setting("max_attempts", DEFAULT_MAX_ATTEMPTS)
    lockout = _setting("lockout_minutes", DEFAULT_LOCKOUT_MINUTES) * 60

    count, until = _attempts.get(username, (0, 0.0))
    count += 1
    if count >= max_attempts:
        until = time.time() + lockout
        count = 0  # al salir del bloqueo se empieza a contar de cero otra vez
    _attempts[username] = (count, until)

    st.session_state["auth_failures"] = st.session_state.get("auth_failures", 0) + 1


def _clear_failures(username: str):
    _attempts.pop(username, None)
    st.session_state["auth_failures"] = 0


def _attempts_left(username: str) -> int:
    max_attempts = _setting("max_attempts", DEFAULT_MAX_ATTEMPTS)
    count, _ = _attempts.get(username, (0, 0.0))
    return max(0, max_attempts - count)


# ── Checking a login ─────────────────────────────────────────────────────

def _check(username: str, password: str) -> bool:
    """Is this the right password for this user?

    hmac.compare_digest y no `==` para que el tiempo de respuesta no dependa
    de cuántos caracteres del hash coinciden. Y se compara contra un hash
    falso cuando el usuario no existe, para que tardar más o menos tampoco
    delate qué nombres de usuario son válidos.
    """
    users = _users()
    expected = users.get(username, "")
    candidate = hash_password(password)
    if not expected:
        hmac.compare_digest(candidate, candidate)  # mismo coste, resultado ignorado
        return False
    return hmac.compare_digest(candidate, expected.strip().lower())


def is_logged_in() -> bool:
    return bool(st.session_state.get("auth_user"))


def current_user() -> str:
    return st.session_state.get("auth_user", "")


# Prefijos de lo que guardan las páginas mientras se trabaja: resultados de
# una búsqueda, de un scrapeo, y las opciones elegidas para ellos. Llevan
# nombres y correos de organizaciones, así que salen al cerrar sesión igual
# que el usuario. Va por prefijo y no por lista cerrada a propósito: una
# página nueva que guarde "search_algo" queda cubierta sin tocar esto.
SESSION_DATA_PREFIXES = ("search_", "scrape_", "dashboard_")


def logout():
    """Cierra la sesión y borra lo que se estaba trabajando.

    No basta con quitar auth_user: si en la misma pestaña entra otra persona
    después, se encontraría la última búsqueda de quien estuvo antes. Se
    borran las dos cosas a la vez.
    """
    for key in ("auth_user", "auth_failures"):
        st.session_state.pop(key, None)

    for key in [k for k in st.session_state
                if isinstance(k, str) and k.startswith(SESSION_DATA_PREFIXES)]:
        st.session_state.pop(key, None)


# ── The login screen ─────────────────────────────────────────────────────

def _login_screen():
    """Draw the form. Nothing else from the app is on screen at this point."""
    # Centrado a base de columnas: es lo que hay sin CSS propio, y basta.
    _, middle, _ = st.columns([1, 1.4, 1])
    with middle:
        st.title("Civis Causa")
        st.caption("Outreach dashboard — please sign in")

        with st.form("login", clear_on_submit=False):
            username = st.text_input("Username").strip()
            password = st.text_input("Password", type="password")
            submitted = st.form_submit_button("Sign in", type="primary",
                                              use_container_width=True)

        if not _users():
            st.error(
                "No accounts are configured, so nobody can sign in yet. "
                "Whoever set this up needs to add an `[auth.users]` section to "
                "the app's secrets — see `.streamlit/secrets.toml.example`."
            )
            return

        if not submitted:
            return

        if not username or not password:
            st.error("Please fill in both fields.")
            return

        waiting = _lockout_remaining(username)
        if waiting > 0:
            st.error(f"Too many failed attempts. Try again in "
                     f"{int(waiting // 60) + 1} minute(s).")
            return

        if _check(username, password):
            _clear_failures(username)
            st.session_state["auth_user"] = username
            st.rerun()
            return

        # A partir de aquí, ha fallado. El mensaje es el mismo tanto si el
        # usuario no existe como si la contraseña es incorrecta: decir cuál de
        # las dos cosas falló regala la mitad de la credencial.
        time.sleep(FAILED_ATTEMPT_DELAY_SECONDS)
        _record_failure(username)

        if _lockout_remaining(username) > 0:
            minutes = _setting("lockout_minutes", DEFAULT_LOCKOUT_MINUTES)
            st.error(f"Too many failed attempts. This account is locked for "
                     f"{minutes} minutes.")
        else:
            left = _attempts_left(username)
            st.error(f"Incorrect username or password. "
                     f"{left} attempt(s) left before a temporary lockout.")


def require_login():
    """Gate everything below this call. Returns only if the visitor is signed in.

    Call it once, at the top of app.py, straight after st.set_page_config.
    """
    if is_logged_in():
        return
    _login_screen()
    st.stop()


def sidebar_logout():
    """Who's signed in, and a button to stop being signed in."""
    if not is_logged_in():
        return
    st.sidebar.markdown("---")
    st.sidebar.caption(f"Signed in as **{current_user()}**")
    if st.sidebar.button("Log out", use_container_width=True):
        logout()
        st.rerun()
