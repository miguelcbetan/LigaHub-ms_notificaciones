"""Construcción y envío de correos (Gmail API). Sin lógica de autenticación de usuarios."""
import base64
import os
import pickle
import threading
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any, Callable, Optional

from jinja2 import Environment, FileSystemLoader, select_autoescape

from config import BASE_DIR

SCOPES = ["https://www.googleapis.com/auth/gmail.send"]
TEMPLATES_DIR = os.path.join(BASE_DIR, "templates")
LOGO_FILE = os.path.join(BASE_DIR, "assets", "logo.png")

# Colombia no usa horario de verano: UTC-5 fijo, sin depender de tzdata.
BOGOTA = timezone(timedelta(hours=-5))
MONTHS = [
    "enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
    "agosto", "septiembre", "octubre", "noviembre", "diciembre",
]

_html_env = Environment(
    loader=FileSystemLoader(TEMPLATES_DIR),
    autoescape=select_autoescape(["html"]),
)
_text_env = Environment(
    loader=FileSystemLoader(TEMPLATES_DIR),
    autoescape=False,
)


class MailConfigError(Exception):
    """Gmail no está configurado o autorizado en este servidor."""


class MailSendError(Exception):
    """Gmail rechazó o no pudo atender el envío."""


def format_request_time(moment: Optional[datetime] = None) -> str:
    local = (moment or datetime.now(timezone.utc)).astimezone(BOGOTA)
    return (
        f"{local.day} de {MONTHS[local.month - 1]} de {local.year}, "
        f"{local:%H:%M} (hora de Colombia)"
    )


def build_two_factor_message(
    to: str,
    sender: str,
    code: str,
    expires_minutes: int,
    requested_at: Optional[datetime] = None,
    logo_bytes: Optional[bytes] = None,
) -> EmailMessage:
    """Correo multipart: texto plano + HTML (con logo embebido por CID)."""
    context = {
        "code": code,
        "expires_minutes": expires_minutes,
        "requested_at": format_request_time(requested_at),
        "has_logo": logo_bytes is not None,
    }

    message = EmailMessage()
    message["To"] = to
    message["From"] = sender
    message["Subject"] = "Tu código de verificación de LigaHub"

    message.set_content(_text_env.get_template("two_factor.txt").render(**context))
    message.add_alternative(
        _html_env.get_template("two_factor.html").render(**context),
        subtype="html",
    )
    if logo_bytes is not None:
        html_part = message.get_payload()[1]
        html_part.add_related(logo_bytes, "image", "png", cid="<logo>")

    return message


def build_password_reset_message(
    to: str,
    sender: str,
    reset_url: str,
    expires_minutes: int,
    logo_bytes: Optional[bytes] = None,
) -> EmailMessage:
    """Correo de recuperación multipart: texto plano + HTML con logo opcional."""
    context = {
        "reset_url": reset_url,
        "expires_minutes": expires_minutes,
        "has_logo": logo_bytes is not None,
    }

    message = EmailMessage()
    message["To"] = to
    message["From"] = sender
    message["Subject"] = "Restablece tu contraseña de LigaHub"

    message.set_content(_text_env.get_template("password_reset.txt").render(**context))
    message.add_alternative(
        _html_env.get_template("password_reset.html").render(**context),
        subtype="html",
    )
    if logo_bytes is not None:
        html_part = message.get_payload()[1]
        html_part.add_related(logo_bytes, "image", "png", cid="<logo>")

    return message


def build_vinculacion_message(to: str, sender: str, clave: str, minutes: int, logo_bytes=None) -> EmailMessage:
    return _build_templated_message(
        to, sender, "Recupera tu perfil de aficionado en LigaHub",
        "vinculacion_aficionado", {"clave": clave, "minutes": minutes}, logo_bytes,
    )


def build_match_created_message(
    to: str,
    sender: str,
    recipient_name: str,
    match: dict,
    match_time: datetime,
    logo_bytes: Optional[bytes] = None,
) -> EmailMessage:
    """Aviso de nuevo partido (HU-GC-06): texto plano + HTML con logo opcional."""
    context = {
        "nombre": recipient_name,
        "equipo_local": match["equipo_local"],
        "equipo_visitante": match["equipo_visitante"],
        "fecha_hora": format_request_time(match_time),
        "torneo": match["torneo"],
        "fase": match["fase"],
        "escenario": match.get("escenario"),
        "direccion": match.get("direccion"),
        "has_logo": logo_bytes is not None,
    }

    message = EmailMessage()
    message["To"] = to
    message["From"] = sender
    message["Subject"] = (
        f"Nuevo partido: {match['equipo_local']} vs {match['equipo_visitante']}"
    )

    message.set_content(_text_env.get_template("match_created.txt").render(**context))
    message.add_alternative(
        _html_env.get_template("match_created.html").render(**context),
        subtype="html",
    )
    if logo_bytes is not None:
        html_part = message.get_payload()[1]
        html_part.add_related(logo_bytes, "image", "png", cid="<logo>")

    return message


def _build_templated_message(
    to: str,
    sender: str,
    subject: str,
    template: str,
    context: dict,
    logo_bytes: Optional[bytes],
) -> EmailMessage:
    """Texto plano (`<template>.txt`) + HTML (`<template>.html`) con logo opcional."""
    context = {**context, "has_logo": logo_bytes is not None}
    message = EmailMessage()
    message["To"] = to
    message["From"] = sender
    message["Subject"] = subject

    message.set_content(_text_env.get_template(f"{template}.txt").render(**context))
    message.add_alternative(
        _html_env.get_template(f"{template}.html").render(**context),
        subtype="html",
    )
    if logo_bytes is not None:
        html_part = message.get_payload()[1]
        html_part.add_related(logo_bytes, "image", "png", cid="<logo>")

    return message


def _marcador(score: dict) -> str:
    return (
        f"{score['equipo_local']} {score['goles_local']} - "
        f"{score['goles_visitante']} {score['equipo_visitante']}"
    )


def build_goal_scored_message(
    to: str,
    sender: str,
    recipient_name: str,
    score: dict,
    goal: dict,
    logo_bytes: Optional[bytes] = None,
) -> EmailMessage:
    """Aviso de gol (HU-GC-07) con el marcador actualizado."""
    context = {
        "nombre": recipient_name,
        "equipo_local": score["equipo_local"],
        "equipo_visitante": score["equipo_visitante"],
        "goles_local": score["goles_local"],
        "goles_visitante": score["goles_visitante"],
        "torneo": score["torneo"],
        "fase": score["fase"],
        "jugador": goal["jugador"],
        "equipo": goal["equipo"],
        "minuto": goal["minuto"],
    }
    return _build_templated_message(
        to,
        sender,
        f"¡Gol de {goal['equipo']}! {_marcador(score)}",
        "goal_scored",
        context,
        logo_bytes,
    )


def build_match_summary_message(
    to: str,
    sender: str,
    recipient_name: str,
    summary: dict,
    goals: list,
    match_time: datetime,
    logo_bytes: Optional[bytes] = None,
) -> EmailMessage:
    """Resumen del partido finalizado (HU-GC-07): marcador final y goles."""
    context = {
        "nombre": recipient_name,
        "equipo_local": summary["equipo_local"],
        "equipo_visitante": summary["equipo_visitante"],
        "goles_local": summary["goles_local"],
        "goles_visitante": summary["goles_visitante"],
        "torneo": summary["torneo"],
        "fase": summary["fase"],
        "escenario": summary.get("escenario"),
        "fecha_hora": format_request_time(match_time),
        "goles": sorted(goals, key=lambda goal: goal["minuto"]),
    }
    return _build_templated_message(
        to,
        sender,
        f"Final del partido: {_marcador(summary)}",
        "match_summary",
        context,
        logo_bytes,
    )


def format_pesos(valor) -> str:
    """$ 45.000 (formato colombiano, sin decimales si no los hay)."""
    entero = int(round(float(valor) * 100))
    pesos, centavos = divmod(entero, 100)
    texto = f"{pesos:,}".replace(",", ".")
    return f"$ {texto},{centavos:02d}" if centavos else f"$ {texto}"


def build_ticket_paid_message(
    to: str,
    sender: str,
    recipient_name: str,
    ticket: dict,
    match_time: datetime,
    logo_bytes: Optional[bytes] = None,
) -> EmailMessage:
    """HU-GE-04: confirmación de la boleta cuando ePayco aprueba el pago."""
    context = {
        "nombre": recipient_name,
        "codigo": ticket["codigo"],
        "equipo_local": ticket["equipo_local"],
        "equipo_visitante": ticket["equipo_visitante"],
        "fecha_hora": format_request_time(match_time),
        "escenario": ticket["escenario"],
        "localidad": ticket["localidad"],
        "precio": format_pesos(ticket["precio"]),
        "ref_payco": ticket["ref_payco"],
    }
    return _build_templated_message(
        to,
        sender,
        f"Tu boleta para {ticket['equipo_local']} vs {ticket['equipo_visitante']} está confirmada",
        "ticket_paid",
        context,
        logo_bytes,
    )


def format_cuota(valor) -> str:
    """2.5 -> "2,50" (cuota decimal con coma)."""
    return f"{float(valor):.2f}".replace(".", ",")


def build_bet_placed_message(
    to: str,
    sender: str,
    recipient_name: str,
    bet: dict,
    match_time: datetime,
    logo_bytes: Optional[bytes] = None,
) -> EmailMessage:
    """HU-GC-11: confirmación de la apuesta registrada."""
    context = {
        "nombre": recipient_name,
        "codigo": bet["codigo"],
        "equipo_local": bet["equipo_local"],
        "equipo_visitante": bet["equipo_visitante"],
        "fecha_hora": format_request_time(match_time),
        "seleccion": bet["seleccion"],
        "monto": format_pesos(bet["monto"]),
        "cuota": format_cuota(bet["cuota"]),
        "ganancia_potencial": format_pesos(bet["ganancia_potencial"]),
        "metodo_pago": bet["metodo_pago"],
    }
    return _build_templated_message(
        to,
        sender,
        f"Apuesta registrada: {bet['equipo_local']} vs {bet['equipo_visitante']}",
        "bet_placed",
        context,
        logo_bytes,
    )


# HU-GC-11: textos del correo de liquidación según el estado final.
_BET_SETTLED_TEXTS = {
    "GANADA": ("¡Ganaste tu apuesta!", "Ganada", "Valor a pagar"),
    "PERDIDA": ("Tu apuesta no resultó ganadora.", "Perdida", "Valor a pagar"),
    "ANULADA": ("Tu apuesta fue anulada.", "Anulada", "Valor devuelto"),
}


def build_bet_settled_message(
    to: str,
    sender: str,
    recipient_name: str,
    bet: dict,
    logo_bytes: Optional[bytes] = None,
) -> EmailMessage:
    """HU-GC-11: resultado de la liquidación (ganada, perdida o anulada)."""
    titular, estado, etiqueta_valor = _BET_SETTLED_TEXTS[bet["estado"]]
    context = {
        "nombre": recipient_name,
        "titular": titular,
        "codigo": bet["codigo"],
        "equipo_local": bet["equipo_local"],
        "equipo_visitante": bet["equipo_visitante"],
        "seleccion": bet["seleccion"],
        "monto": format_pesos(bet["monto"]),
        "cuota": format_cuota(bet["cuota"]),
        "estado": estado,
        "etiqueta_valor": etiqueta_valor,
        "valor_liquidado": format_pesos(bet["valor_liquidado"]),
        "motivo": bet["motivo"],
        "marcador": bet["marcador"],
    }
    return _build_templated_message(
        to,
        sender,
        f"Apuesta {estado.lower()}: {bet['equipo_local']} vs {bet['equipo_visitante']}",
        "bet_settled",
        context,
        logo_bytes,
    )


def load_logo() -> Optional[bytes]:
    try:
        with open(LOGO_FILE, "rb") as handle:
            return handle.read()
    except OSError:
        return None


class GmailMailer:
    """Envía mensajes con la API de Gmail usando credenciales OAuth guardadas."""

    def __init__(
        self,
        credentials_dir: str,
        service_factory: Optional[Callable[[], Any]] = None,
    ):
        self._credentials_dir = credentials_dir
        self._client_secret = os.path.join(credentials_dir, "credentials.json")
        self._token_file = os.path.join(credentials_dir, "token.pickle")
        self._service_factory = service_factory or self._default_service
        self._service = None
        self._lock = threading.Lock()

    def send(self, message: EmailMessage) -> None:
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode("utf-8")
        # El cliente httplib2 de Google no es seguro entre hilos.
        with self._lock:
            try:
                if self._service is None:
                    self._service = self._service_factory()
                self._service.users().messages().send(
                    userId="me", body={"raw": raw}
                ).execute()
            except MailConfigError:
                raise
            except Exception as exc:  # noqa: BLE001 - el proveedor lanza tipos variados
                self._service = None  # reconstruir (p. ej. token renovado) en el siguiente intento
                raise MailSendError(type(exc).__name__) from None

    # -- credenciales -----------------------------------------------------
    def _default_service(self) -> Any:
        from googleapiclient.discovery import build

        return build("gmail", "v1", credentials=self._load_credentials(), cache_discovery=False)

    def _load_credentials(self) -> Any:
        from google.auth.transport.requests import Request

        if not os.path.exists(self._token_file):
            raise MailConfigError(
                "Falta token.pickle. Autoriza Gmail con:  python app.py --authorize"
            )
        # token.pickle lo genera este mismo servicio; no debe provenir de terceros.
        with open(self._token_file, "rb") as handle:
            creds = pickle.load(handle)

        if not creds.valid:
            if creds.expired and creds.refresh_token:
                creds.refresh(Request())
                self._save_token(creds)
            else:
                raise MailConfigError(
                    "Las credenciales de Gmail no son válidas. Vuelve a autorizar con:  python app.py --authorize"
                )
        return creds

    def _save_token(self, creds: Any) -> None:
        os.makedirs(self._credentials_dir, exist_ok=True)
        with open(self._token_file, "wb") as handle:
            pickle.dump(creds, handle)

    def authorize_interactively(self) -> None:
        """Flujo OAuth de escritorio (abre el navegador). Solo desde la línea de comandos."""
        from google_auth_oauthlib.flow import InstalledAppFlow

        if not os.path.exists(self._client_secret):
            raise MailConfigError(f"No se encontró {self._client_secret}")
        flow = InstalledAppFlow.from_client_secrets_file(self._client_secret, SCOPES)
        self._save_token(flow.run_local_server(port=0))
