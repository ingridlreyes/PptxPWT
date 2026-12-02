import getpass
import hashlib
import hmac
import io
import mimetypes
import os
import re
import secrets
import sys
import threading
import time
from pathlib import PurePosixPath
from urllib.parse import urlsplit
from uuid import uuid4


def password_digest(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=1,
                          maxmem=64 * 1024**2).hex()


if __name__ == "__main__" and sys.argv[1:] == ["--hash-password"]:
    password = getpass.getpass("Contraseña (mínimo 16 caracteres): ")
    if len(password) < 16 or password != getpass.getpass("Repite la contraseña: "):
        raise SystemExit("La contraseña es corta o no coincide.")
    salt = secrets.token_bytes(16)
    print(f"{salt.hex()}:{password_digest(password, salt)}")
    raise SystemExit(0)


import requests
import streamlit as st
from azure.core.exceptions import AzureError
from azure.identity import DefaultAzureCredential
from azure.storage.blob import BlobServiceClient, ContentSettings

JOB_ID = re.compile(r"proc-[0-9a-f]{16}")
VIDEO_TYPES = ("mp4", "mov", "mkv", "webm", "m4v")
TRANSCRIPT_TYPES = ("vtt", "srt", "json")
STATUSES = {
    "queued": "En cola", "analyzing": "Analizando", "exporting": "Generando documentos",
    "generated_pending_review": "Documentos listos para revisión", "needs_review": "Requiere revisión",
    "extracted_without_ai": "Extracción completa", "failed": "Falló",
    "pending_authorization": "Autorización pendiente", "busy": "En curso",
}
ACTIVE = {"queued", "analyzing", "exporting", "busy"}
FORMATS = {"pptx": "PowerPoint", "docx": "Word"}


class ServiceError(RuntimeError):
    pass


@st.cache_resource
def login_limiter():
    return threading.Lock(), {"failures": 0, "retry_at": 0}


def authenticate(username, password, configured_user, salt, digest):
    lock, limit = login_limiter()
    with lock:
        now = time.monotonic()
        if now < limit["retry_at"]:
            return "Espera un momento antes de volver a intentar."
        valid_user = hmac.compare_digest(username.encode(), configured_user.encode())
        valid_password = len(password) <= 1024 and hmac.compare_digest(
            password_digest(password, salt), digest)
        if valid_user and valid_password:
            limit.update(failures=0, retry_at=0)
            st.session_state["auth_until"] = now + 8 * 3600
            return None
        failures = min(limit["failures"] + 1, 10)
        limit.update(failures=failures, retry_at=now + min(60, 2**failures))
        return "Usuario o contraseña incorrectos."


EY_LOGO = '<span class="ey-logo" role="img" aria-label="EY"><span>EY</span></span>'


def login_header():
    st.html(f"""
    <div class="login-brand">
      {EY_LOGO}
      <h1>Documentación<br>de procesos<span>.</span></h1>
      <p>Convierte grabaciones en guías de Word y presentaciones.</p>
      <div class="login-motif" aria-hidden="true"></div>
    </div>
    """)


def login():
    user = os.getenv("APP_USERNAME", "")
    verifier = os.getenv("APP_PASSWORD_HASH", "")
    if not user or not re.fullmatch(r"[0-9a-f]{32}:[0-9a-f]{128}", verifier):
        st.error("Configura APP_USERNAME y APP_PASSWORD_HASH en el servidor.")
        st.stop()
    if st.session_state.get("auth_until", 0) > time.monotonic():
        return
    if "auth_until" in st.session_state:
        st.session_state.clear()
    login_header()
    with st.container(key="login_panel"):
        with st.form("login", clear_on_submit=True):
            st.subheader("Iniciar sesión")
            username = st.text_input("Usuario", autocomplete="username", max_chars=200)
            password = st.text_input("Contraseña", type="password",
                                     autocomplete="current-password", max_chars=1024)
            submitted = st.form_submit_button("Entrar", type="primary", width="stretch")
        if submitted:
            salt, digest = verifier.split(":")
            error = authenticate(username, password, user, bytes.fromhex(salt), digest)
            if error:
                st.error(error)
            else:
                st.rerun()
    st.stop()


def api(method, path, payload=None):
    base = os.getenv("FUNCTION_APP_URL", "").rstrip("/")
    key = os.getenv("FUNCTION_APP_KEY", "")
    parsed = urlsplit(base)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path or not key):
        raise ServiceError("Configura FUNCTION_APP_URL (raíz HTTPS) y FUNCTION_APP_KEY.")
    try:
        response = requests.request(method, base + path, json=payload,
                                    headers={"x-functions-key": key}, timeout=(10, 30),
                                    allow_redirects=False)
    except requests.RequestException:
        raise ServiceError("No se pudo conectar con la Function App.") from None

    if not 200 <= response.status_code < 300:
        messages = {400: "Solicitud inválida, configuración incompleta o archivo ausente en raw.",
                    401: "La Function App rechazó la clave configurada.",
                    403: "La Function App rechazó el acceso.",
                    404: "No se encontró el trabajo.",
                    409: "Revisa el estado del trabajo o si falta una transcripción autorizada."}
        raise ServiceError(messages.get(response.status_code,
                                        f"La Function App devolvió HTTP {response.status_code}."))
    try:
        body = response.json()
        if not isinstance(body, dict):
            raise ValueError
        return body
    except ValueError:
        raise ServiceError("La Function App devolvió una respuesta inesperada.") from None


@st.cache_resource
def storage():
    connection = os.getenv("AZURE_STORAGE_CONNECTION_STRING")
    if connection:
        return BlobServiceClient.from_connection_string(connection)
    url = os.getenv("AZURE_STORAGE_ACCOUNT_URL")
    if not url:
        raise ServiceError("Configura el acceso a Azure Blob Storage en el servidor.")
    return BlobServiceClient(url, credential=DefaultAzureCredential())


def blob_path(value, allowed):
    name = value.strip()
    if (not name or name.startswith("/") or "\\" in name or
            any(part in ("", ".", "..") for part in name.split("/")) or
            PurePosixPath(name).suffix.lower().lstrip(".") not in allowed):
        raise ServiceError("Ingresa una ruta de archivo válida del contenedor raw.")
    return name


def upload(file, prefix, allowed):
    ext = PurePosixPath(file.name).suffix.lower().lstrip(".")
    if ext not in allowed or not file.size:
        raise ServiceError("Selecciona un archivo válido y con contenido.")
    name = f"{prefix}/{uuid4().hex}.{ext}"
    file.seek(0)
    storage().get_blob_client("raw", name).upload_blob(
        file, length=file.size, max_concurrency=4, overwrite=False,
        content_settings=ContentSettings(content_type=mimetypes.guess_type(name)[0]))
    return name


def create_job():
    st.title("Nuevo análisis")
    st.caption("Crea una guía y una presentación a partir de una grabación.")
    source = st.segmented_control("Origen", ["Cargar archivos", "Archivos en Azure"],
                                  default="Cargar archivos", selection_mode="single") or "Cargar archivos"
    with st.form("new_job"):
        st.subheader("Archivos del análisis")
        if source == "Cargar archivos":
            video_column, transcript_column = st.columns(2)
            video = video_column.file_uploader("Grabación", type=VIDEO_TYPES, max_upload_size=1024)
            transcript = transcript_column.file_uploader("Transcripción opcional", type=TRANSCRIPT_TYPES,
                                                          max_upload_size=25)
        else:
            video = st.text_input("Ruta del video en raw", placeholder="entrada/grabacion.mp4")
            transcript = st.text_input("Ruta de la transcripción en raw (opcional)",
                                       placeholder="entrada/grabacion.vtt")
        st.divider()
        st.subheader("Reglas y alcance")
        title = st.text_input("Título (opcional)", max_chars=150)
        rules = st.text_area("Reglas de análisis (opcional)", max_chars=4000, height=95,
                             placeholder="Omite preguntas, saludos y comentarios ajenos al procedimiento.")
        left, right = st.columns(2)
        start = left.number_input("Omitir segundos al inicio", min_value=0, step=1,
                                  help="Por ejemplo, 1200 omite los primeros 20 minutos.")
        speaker = right.text_input("Instructor (opcional)", max_chars=200,
                                   help="Requiere una transcripción con el identificador del hablante.")
        submitted = st.form_submit_button("Iniciar análisis", type="primary")
    if not submitted:
        return
    if not video:
        st.error("Selecciona una grabación.")
        return
    if speaker.strip() and not transcript:
        st.error("Adjunta una transcripción con hablantes para filtrar por instructor.")
        return
    try:
        with st.spinner("Preparando el video y enviando el trabajo…"):
            if source == "Cargar archivos":
                video_name = upload(video, "streamlit/video", VIDEO_TYPES)
                transcript_name = upload(transcript, "streamlit/transcript", TRANSCRIPT_TYPES) if transcript else None
                job_title = title.strip() or PurePosixPath(video.name).stem
            else:
                video_name = blob_path(video, VIDEO_TYPES)
                transcript_name = blob_path(transcript, TRANSCRIPT_TYPES) if transcript.strip() else None
                job_title = title.strip()
            job = api("POST", "/api/jobs", {"video_blob": video_name, "transcript_blob": transcript_name,
                                           "title": job_title or None, "rules": rules,
                                           "start_seconds": start, "speaker": speaker.strip()})
        project = job.get("project_id", "")
        if not JOB_ID.fullmatch(project):
            raise ServiceError("La Function App no devolvió un identificador válido.")
        st.session_state["active_job"] = project
        st.session_state["job_field"] = project
        st.success("Trabajo enviado. Consulta su avance en Seguimiento.")
        st.code(project)
    except (ServiceError, AzureError, ValueError) as error:
        st.error(str(error) if isinstance(error, ServiceError) else
                 "No se pudo guardar el archivo en Azure. Revisa el acceso a Blob Storage.")


def artifact(project, container, name, label, key):
    if not isinstance(name, str) or not name.startswith(project + "/"):
        return
    if st.button(f"Preparar {label}", key=f"prepare_{key}"):
        try:
            data = io.BytesIO()
            with st.spinner(f"Preparando {label}…"):
                storage().get_blob_client(container, name).download_blob().readinto(data)
            st.session_state[f"download_{key}"] = data.getvalue()
        except (ServiceError, AzureError, ValueError):
            st.error("No se pudo recuperar el archivo privado de Azure.")
    data = st.session_state.get(f"download_{key}")
    if data is not None:
        st.download_button(f"Descargar {label}", data, PurePosixPath(name).name,
                           mime=mimetypes.guess_type(name)[0], key=f"file_{key}", on_click="ignore")


def show_job(project):
    if st.session_state.get("auth_until", 0) <= time.monotonic():
        st.rerun(scope="app")
    try:
        job = api("GET", f"/api/jobs/{project}")
    except ServiceError as error:
        st.error(str(error))
        return
    status = job.get("status", "")
    st.subheader(job.get("title") or "Análisis del proceso")
    st.caption(project)
    columns = st.columns(3)
    segments = len(job.get("segments") or [])
    completed = min(job.get("next_segment", 0), segments)
    columns[0].metric("Estado", STATUSES.get(status, "Desconocido"))
    columns[1].metric("Bloques completos", f"{completed}/{segments}" if segments else "—")
    columns[2].metric("Pasos detectados", job.get("steps", "—"))
    if segments:
        st.progress(completed / segments)
    if status in {"failed", "pending_authorization"}:
        error = job.get("error")
        st.error(error.get("message", "Revisa la configuración del trabajo.") if isinstance(error, dict)
                 else error or "Revisa la configuración del trabajo.")
        if st.button("Reintentar trabajo", type="primary"):
            try:
                api("POST", f"/api/jobs/{project}/retry")
                st.rerun(scope="app")
            except ServiceError as error:
                st.error(str(error))
    elif status in ACTIVE:
        st.info("Azure continúa procesando el trabajo en segundo plano.")
    deliveries = job.get("deliveries") or []
    if deliveries:
        st.markdown("### Entregables")
        for index, delivery in enumerate(deliveries, 1):
            with st.expander(f"Parte {index} · pasos {delivery['first_step']} a {delivery['last_step']}"):
                for extension, label in FORMATS.items():
                    artifact(project, "delivery", delivery.get(extension), label,
                             f"{project}_{index}_{extension}")
    if status in {"generated_pending_review", "needs_review", "extracted_without_ai"}:
        artifact(project, "analysis", f"{project}/procedure.json", "manifiesto JSON", f"{project}_manifest")


def tracking():
    st.title("Seguimiento")
    with st.form("lookup"):
        project = st.text_input("Identificador del trabajo", key="job_field",
                                placeholder="proc-…").strip()
        submitted = st.form_submit_button("Consultar", type="primary")
    if submitted:
        if not JOB_ID.fullmatch(project):
            st.error("Ingresa un identificador de trabajo válido.")
            return
        for key in list(st.session_state):
            if key.startswith("download_") and not key.startswith(f"download_{project}_"):
                del st.session_state[key]
        st.session_state["active_job"] = project
    active = st.session_state.get("active_job")
    if active:
        auto = st.toggle("Actualización automática cada 20 segundos")
        if auto:
            st.fragment(run_every=20)(show_job)(active)
        else:
            show_job(active)
    else:
        st.caption("Ingresa el identificador para ver el progreso, reintentar o descargar los documentos.")


st.set_page_config(page_title="EY | Documentación de procesos", page_icon="◼", layout="wide",
                   initial_sidebar_state="auto")
st.html("""
<style>
:root { color-scheme: light; }
[data-testid="stAppViewContainer"] {
    background-color: #ededeb;
    background-image: linear-gradient(90deg, #ba9b1724 1px, transparent 1px),
                      linear-gradient(#ba9b1724 1px, transparent 1px);
    background-size: 32px 32px;
    color: #272727;
}
[data-testid="stHeader"] { background: #ededebed; border-bottom: 1px solid #d9d9d4; }
[data-testid="stHeader"] button { color: #373737; }
.block-container { max-width: 1040px; padding: 4.45rem 2.5rem 3rem; }
[data-testid="stAppDeployButton"] { display: none; }
[data-testid="stSidebar"] { background: #292929; border-right: 1px solid #3e3e3e; }
[data-testid="stSidebar"] > div { padding-top: 1.35rem; }
[data-testid="stSidebar"] [data-testid="stWidgetLabel"] p,
[data-testid="stSidebar"] [data-testid="stRadio"] label p { color: #f6f6f8 !important; }
[data-testid="stSidebar"] [data-testid="stRadio"] label { border-radius: 8px; padding: .65rem .8rem; }
[data-testid="stSidebar"] [data-testid="stRadio"] label:has(input:checked) {
    background: #3d3d3d; box-shadow: inset 3px 0 #ffe600;
}
[data-testid="stSidebar"] [data-testid="stRadio"] label > div:first-child { display: none; }
[data-testid="stSidebar"] [data-testid="stButton"] button {
    background: transparent; color: #fff; border: 1px solid #626262;
}
[data-testid="stSidebar"] button svg { color: #f6f6f8; }
[data-testid="stSidebarCollapsedControl"] svg { color: #292929; }
[data-testid="stDivider"] hr { border-color: #ddddd8; }
.sidebar-brand { padding: 0 .65rem 1rem; color: white; }
.sidebar-brand strong { display: block; margin-top: .8rem; font-size: .96rem; }
.ey-logo { display: inline-flex; position: relative; align-items: end; width: 52px; height: 47px;
           color: #fff; font: 900 33px/.86 Arial, sans-serif; letter-spacing: -.105em; }
.ey-logo::before { position: absolute; content: ""; width: 52px; height: 12px; top: 0; left: 0;
                  background: #ffe600; clip-path: polygon(0 73%, 100% 0, 100% 60%, 0 100%); }
.login-brand { max-width: 840px; min-height: 210px; margin: 0 auto 1rem; padding: 2rem 2.5rem;
               position: relative; overflow: hidden; isolation: isolate; border-radius: 10px; border: 1px solid #3d3d3d;
               background: #292929; color: white; }
.login-brand h1 { color: white; position: relative; margin: 1rem 0 0; padding: 0;
                 font-size: clamp(2rem, 5vw, 3.15rem); letter-spacing: -.055em; line-height: 1; }
.login-brand h1 span { color: #ffe600; }
.login-brand p { color: #dededb; position: relative; margin: .8rem 0 0; }
.login-motif { position: absolute; z-index: -1; inset: 0 0 0 48%;
               background-image: linear-gradient(90deg, #ffe60038 1px, transparent 1px),
                                 linear-gradient(#ffe60038 1px, transparent 1px);
               background-size: 26px 26px;
               mask-image: linear-gradient(90deg, transparent, #000 70%); }
.st-key-login_panel { max-width: 410px; margin-inline: auto; }
[data-testid="stHeading"] :is(h1,h2,h3) { color: #252525; letter-spacing: -.035em; line-height: 1.15; }
[data-testid="stForm"], [data-testid="stMetric"] { background: white; border: 1px solid #d5d5d0;
                                                 border-radius: 12px; padding: 1.25rem; }
[data-testid="stForm"] { box-shadow: 0 4px 14px #2424240a; }
[data-testid="stMetricValue"] { white-space: normal; font-size: 1.2rem; }
[data-testid="stWidgetLabel"] p, [data-testid="stCaptionContainer"] p,
[data-testid="stMetric"] { color: #454545 !important; }
[data-baseweb="input"], [data-baseweb="base-input"], [data-baseweb="textarea"] {
    background: #f4f4f2 !important; color: #292929 !important;
}
[data-testid="stForm"] :is(input, textarea) { background: #f4f4f2 !important; color: #292929 !important; }
[data-testid="stForm"] :is(input, textarea)::placeholder { color: #61615e !important; }
[data-testid="stForm"] button:not([kind="primaryFormSubmit"]):not([kind="primary"]) {
    background: white; color: #292929; border-color: #d3d3ce;
}
[data-testid="stFileUploaderDropzone"] { background: #f4f4f2; border: 1px dashed #a1a19b; border-radius: 8px; }
[data-testid="stFileUploaderDropzone"] :is(span, small) { color: #454545 !important; }
[data-testid="stButtonGroup"] button[role="radio"] {
    background: #fff; color: #292929; border-color: #bfbfba;
}
[data-testid="stButtonGroup"] button[role="radio"][aria-checked="true"] {
    background: #fff8d6; color: #292929; border-color: #a88f27;
}
[data-testid="stButtonGroup"] button[role="radio"]:focus-visible {
    outline: 2px solid #766119; outline-offset: 2px;
}
button[kind="primary"], button[kind="primaryFormSubmit"] {
    background: #ffe600 !important; border-color: #ffe600 !important;
    color: #292929 !important; border-radius: 8px; font-weight: 700;
}
button[kind="primary"] p, button[kind="primaryFormSubmit"] p { color: #292929 !important; }
button[kind="primary"]:hover, button[kind="primaryFormSubmit"]:hover { background: #f2d900 !important; }
@media (max-width: 700px) {
    .block-container { padding: 3.5rem 1rem 2.5rem; }
    .login-brand { padding: 1.4rem; }
    [data-testid="stForm"] { padding: 1rem; }
}
</style>
""")
login()
with st.sidebar:
    st.html(f'<div class="sidebar-brand">{EY_LOGO}<strong>Documentación de procesos</strong></div>')
    page = st.radio("Sección", ["Nuevo análisis", "Seguimiento"], label_visibility="collapsed")
    if st.button("Cerrar sesión", width="stretch"):
        st.session_state.clear()
        st.rerun()
if page == "Nuevo análisis":
    create_job()
else:
    tracking()
