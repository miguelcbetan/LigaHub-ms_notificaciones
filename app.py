"""Microservicio de correo de LigaHub (Flask + Gmail API).

Solo entrega mensajes: ms-security genera y valida códigos y tokens; este
servicio no es una autoridad de autenticación.
"""
import hmac
import ipaddress
import logging
import re
import sys
from datetime import datetime
from typing import Optional
from urllib.parse import urlsplit

from flask import Flask, jsonify, request

from config import Settings
from mailer import (
    GmailMailer,
    MailConfigError,
    MailSendError,
    build_bet_placed_message,
    build_bet_settled_message,
    build_goal_scored_message,
    build_match_created_message,
    build_match_summary_message,
    build_password_reset_message,
    build_ticket_paid_message,
    build_two_factor_message,
    build_vinculacion_message,
    load_logo,
)
from ratelimit import RateLimiter

EMAIL_PATTERN = re.compile(
    r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63})+"
)
CODE_PATTERN = re.compile(r"\d{6}")
ALLOWED_FIELDS = {"email", "code", "expires_minutes"}
PASSWORD_RESET_FIELDS = {"email", "reset_url", "expires_minutes"}
MAX_EMAIL_LENGTH = 254
MATCH_FIELDS = {"destinatarios", "partido"}
MATCH_REQUIRED = {"equipo_local", "equipo_visitante", "fecha_hora", "torneo", "fase"}
MATCH_OPTIONAL = {"escenario", "direccion"}
RECIPIENT_FIELDS = {"email", "nombre"}
MAX_MATCH_RECIPIENTS = 200
MAX_TEXT_LENGTH = 255
# HU-GC-07: aviso de gol y resumen del partido.
GOAL_FIELDS = {"destinatarios", "partido", "gol"}
SUMMARY_FIELDS = {"destinatarios", "partido", "goles"}
SCORE_FIELDS = {"equipo_local", "equipo_visitante", "goles_local", "goles_visitante", "torneo", "fase"}
SUMMARY_MATCH_FIELDS = SCORE_FIELDS | {"fecha_hora", "escenario"}
GOAL_DETAIL_FIELDS = {"jugador", "equipo", "minuto"}
MAX_GOALS = 100
MAX_GOAL_MINUTE = 130
MAX_SCORE = 999
# HU-GE-04: confirmación de la boleta pagada con ePayco.
TICKET_FIELDS = {"destinatario", "boleta"}
TICKET_DETAIL_FIELDS = {
    "codigo", "equipo_local", "equipo_visitante", "fecha_hora",
    "escenario", "localidad", "precio", "ref_payco",
}
TICKET_TEXT_FIELDS = TICKET_DETAIL_FIELDS - {"fecha_hora", "precio"}
MAX_TICKET_PRICE = 1_000_000_000
# HU-GC-11: apuesta registrada y apuesta liquidada.
BET_FIELDS = {"destinatario", "apuesta"}
BET_PLACED_FIELDS = {
    "codigo", "equipo_local", "equipo_visitante", "fecha_hora", "seleccion",
    "monto", "cuota", "ganancia_potencial", "metodo_pago",
}
BET_PLACED_TEXT_FIELDS = {"codigo", "equipo_local", "equipo_visitante", "seleccion", "metodo_pago"}
BET_SETTLED_FIELDS = {
    "codigo", "equipo_local", "equipo_visitante", "seleccion", "monto", "cuota",
    "estado", "valor_liquidado", "motivo", "marcador",
}
BET_SETTLED_TEXT_FIELDS = {"codigo", "equipo_local", "equipo_visitante", "seleccion"}
BET_FINAL_STATES = {"GANADA", "PERDIDA", "ANULADA"}
MAX_BET_AMOUNT = 1_000_000_000


def is_short_text(value, allow_empty: bool = False) -> bool:
    """Texto de una línea: sin saltos ni caracteres de control (evita inyección de cabeceras)."""
    return (
        isinstance(value, str)
        and len(value) <= MAX_TEXT_LENGTH
        and (allow_empty or bool(value.strip()))
        and not any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)
    )


def parse_match_time(value) -> Optional[datetime]:
    """ISO 8601 con zona horaria (p. ej. 2026-12-06T01:00:00.000Z)."""
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def is_valid_email(value) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= MAX_EMAIL_LENGTH
        and EMAIL_PATTERN.fullmatch(value) is not None
    )


def is_int_between(value, low: int, high: int) -> bool:
    """Entero (no booleano) dentro del rango [low, high]."""
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def is_recipient_list(value) -> bool:
    return isinstance(value, list) and 1 <= len(value) <= MAX_MATCH_RECIPIENTS


def are_valid_recipients(recipients) -> bool:
    return all(
        isinstance(item, dict)
        and set(item) == RECIPIENT_FIELDS
        and is_valid_email(item["email"])
        and is_short_text(item["nombre"], allow_empty=True)
        for item in recipients
    )


def is_valid_score(match, fields: set) -> bool:
    """Equipos y marcador del partido; torneo y fase pueden ir vacíos."""
    return (
        isinstance(match, dict)
        and set(match) == fields
        and is_short_text(match["equipo_local"])
        and is_short_text(match["equipo_visitante"])
        and is_short_text(match["torneo"], allow_empty=True)
        and is_short_text(match["fase"], allow_empty=True)
        and is_int_between(match["goles_local"], 0, MAX_SCORE)
        and is_int_between(match["goles_visitante"], 0, MAX_SCORE)
    )


def is_valid_goal(goal) -> bool:
    return (
        isinstance(goal, dict)
        and set(goal) == GOAL_DETAIL_FIELDS
        and is_short_text(goal["jugador"])
        and is_short_text(goal["equipo"])
        and is_int_between(goal["minuto"], 0, MAX_GOAL_MINUTE)
    )


def is_number_between(value, low: float, high: float) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and low <= value <= high
    )


def mask_email(address: str) -> str:
    """ab***@dominio: suficiente para trazar sin guardar el correo completo."""
    local, _, domain = address.partition("@")
    return f"{local[:2]}***@{domain}"


def is_accepted_reset_url(value: str) -> bool:
    """Acepta HTTPS y HTTP solo para destinos de loopback de desarrollo local."""
    if not value or any(ord(char) <= 0x20 or ord(char) == 0x7F for char in value) or "\\" in value:
        return False

    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        parsed.port  # fuerza la validación del formato y rango del puerto
    except ValueError:
        return False

    if (
        parsed.scheme not in {"https", "http"}
        or not parsed.netloc
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return False

    if parsed.scheme == "https":
        return True
    if hostname.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def create_app(settings: Optional[Settings] = None, mailer=None) -> Flask:
    settings = settings or Settings.from_env()
    mailer = mailer or GmailMailer(settings.credentials_dir)
    limiter = RateLimiter()
    logo = load_logo()

    app = Flask(__name__)
    app.logger.setLevel(logging.INFO)

    def error(message: str, status: int):
        return jsonify(error=message), status

    @app.post("/api/2fa/send")
    def send_2fa_code():
        if not settings.api_key or not settings.sender:
            app.logger.error("Servicio sin EMAIL_SERVICE_API_KEY o GMAIL_SENDER configurados")
            return error("El servicio de correo no está configurado.", 500)

        client_ip = request.remote_addr or "desconocida"
        if not limiter.allow(f"ip:{client_ip}", settings.rate_per_ip, settings.rate_window_seconds):
            return error("Demasiadas solicitudes.", 429)

        provided = request.headers.get("X-Service-Key", "")
        if not hmac.compare_digest(provided.encode("utf-8"), settings.api_key.encode("utf-8")):
            app.logger.warning("Solicitud rechazada: clave de servicio inválida")
            return error("No autorizado.", 401)

        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or set(payload) != ALLOWED_FIELDS:
            return error("Cuerpo inválido.", 400)

        recipient = payload["email"]
        code = payload["code"]
        minutes = payload["expires_minutes"]

        if (
            not isinstance(recipient, str)
            or len(recipient) > MAX_EMAIL_LENGTH
            or not EMAIL_PATTERN.fullmatch(recipient)
            or not isinstance(code, str)
            or not CODE_PATTERN.fullmatch(code)
            or not isinstance(minutes, int)
            or isinstance(minutes, bool)
            or not 1 <= minutes <= 30
        ):
            return error("Datos inválidos.", 400)

        if not limiter.allow(
            f"to:{recipient.lower()}", settings.rate_per_recipient, settings.rate_window_seconds
        ):
            return error("Demasiadas solicitudes.", 429)

        try:
            message = build_two_factor_message(
                to=recipient,
                sender=settings.sender,
                code=code,
                expires_minutes=minutes,
                logo_bytes=logo,
            )
            mailer.send(message)
        except MailConfigError as exc:
            app.logger.error("Gmail no configurado: %s", exc)
            return error("El servicio de correo no está configurado.", 500)
        except MailSendError as exc:
            # Solo el tipo de fallo: el detalle del proveedor puede incluir datos de la petición.
            app.logger.error("Gmail no pudo enviar el correo (%s)", exc)
            return error("No fue posible enviar el correo.", 502)

        app.logger.info("Correo 2FA enviado a %s", mask_email(recipient))
        return jsonify(message="Correo enviado."), 200

    @app.post("/api/password-reset/send")
    def send_password_reset():
        if not settings.api_key or not settings.sender:
            app.logger.error("Servicio sin EMAIL_SERVICE_API_KEY o GMAIL_SENDER configurados")
            return error("El servicio de correo no está configurado.", 500)

        client_ip = request.remote_addr or "desconocida"
        if not limiter.allow(f"ip:{client_ip}", settings.rate_per_ip, settings.rate_window_seconds):
            return error("Demasiadas solicitudes.", 429)

        provided = request.headers.get("X-Service-Key", "")
        if not hmac.compare_digest(provided.encode("utf-8"), settings.api_key.encode("utf-8")):
            app.logger.warning("Solicitud rechazada: clave de servicio inválida")
            return error("No autorizado.", 401)

        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or set(payload) != PASSWORD_RESET_FIELDS:
            return error("Cuerpo inválido.", 400)

        recipient = payload["email"]
        reset_url = payload["reset_url"]
        minutes = payload["expires_minutes"]

        if (
            not isinstance(recipient, str)
            or len(recipient) > MAX_EMAIL_LENGTH
            or not EMAIL_PATTERN.fullmatch(recipient)
            or not isinstance(reset_url, str)
            or not is_accepted_reset_url(reset_url)
            or not isinstance(minutes, int)
            or isinstance(minutes, bool)
            or not 1 <= minutes <= 30
        ):
            return error("Datos inválidos.", 400)

        if not limiter.allow(
            f"to:{recipient.lower()}", settings.rate_per_recipient, settings.rate_window_seconds
        ):
            return error("Demasiadas solicitudes.", 429)

        try:
            message = build_password_reset_message(
                to=recipient,
                sender=settings.sender,
                reset_url=reset_url,
                expires_minutes=minutes,
                logo_bytes=logo,
            )
            mailer.send(message)
        except MailConfigError:
            app.logger.error("Gmail no está configurado para enviar el correo de recuperación")
            return error("El servicio de correo no está configurado.", 500)
        except MailSendError:
            app.logger.error("Gmail no pudo enviar el correo de recuperación")
            return error("No fue posible enviar el correo.", 502)

        app.logger.info("Correo de recuperación enviado a %s", mask_email(recipient))
        return jsonify(message="Correo enviado."), 200

    def authorize_service():
        """Configuración, límite por IP y X-Service-Key; None si se puede continuar."""
        if not settings.api_key or not settings.sender:
            app.logger.error("Servicio sin EMAIL_SERVICE_API_KEY o GMAIL_SENDER configurados")
            return error("El servicio de correo no está configurado.", 500)

        client_ip = request.remote_addr or "desconocida"
        if not limiter.allow(f"ip:{client_ip}", settings.rate_per_ip, settings.rate_window_seconds):
            return error("Demasiadas solicitudes.", 429)

        provided = request.headers.get("X-Service-Key", "")
        if not hmac.compare_digest(provided.encode("utf-8"), settings.api_key.encode("utf-8")):
            app.logger.warning("Solicitud rechazada: clave de servicio inválida")
            return error("No autorizado.", 401)
        return None

    @app.post("/api/aficionados/vinculacion/send")
    def send_vinculacion():
        denied = authorize_service()
        if denied is not None:
            return denied

        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {"email", "clave", "expires_minutes"}:
            return error("Cuerpo inválido.", 400)
        email, clave, minutes = body["email"], body["clave"], body["expires_minutes"]
        if (
            not is_valid_email(email) or not isinstance(clave, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", clave)
            or not is_int_between(minutes, 1, 30)
        ):
            return error("Datos inválidos.", 400)
        if not limiter.allow(f"to:{email.lower()}", settings.rate_per_recipient, settings.rate_window_seconds):
            return error("Demasiadas solicitudes.", 429)
        try:
            mailer.send(build_vinculacion_message(email, settings.sender, clave, minutes, logo))
        except MailConfigError:
            return error("El servicio de correo no está configurado.", 500)
        except MailSendError:
            return error("No fue posible enviar el correo.", 502)
        return jsonify(enviados=1), 200

    def send_to_recipients(recipients, build, label: str):
        """Un correo por destinatario (nadie ve las direcciones de los demás).

        Sin límite por destinatario: un aficionado puede recibir varios avisos seguidos.
        """
        sent = 0
        failed = 0
        seen = set()
        for item in recipients:
            address = item["email"].lower()
            if address in seen:
                continue
            seen.add(address)
            try:
                mailer.send(build(item))
                sent += 1
            except MailConfigError:
                app.logger.error("Gmail no está configurado para enviar avisos de %s", label)
                return error("El servicio de correo no está configurado.", 500)
            except MailSendError:
                failed += 1
                app.logger.error(
                    "Gmail no pudo enviar el aviso de %s a %s", label, mask_email(item["email"])
                )

        app.logger.info("Aviso de %s: %d enviados, %d fallidos", label, sent, failed)
        if sent == 0:
            return error("No fue posible enviar los correos.", 502)
        return jsonify(message="Correos enviados.", enviados=sent, fallidos=failed), 200

    @app.post("/api/partidos/nuevo")
    def send_match_created():
        """HU-GC-06: aviso de nuevo partido a los aficionados de los equipos."""
        rejected = authorize_service()
        if rejected is not None:
            return rejected

        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or set(payload) != MATCH_FIELDS:
            return error("Cuerpo inválido.", 400)

        recipients = payload["destinatarios"]
        match = payload["partido"]
        if (
            not isinstance(recipients, list)
            or not 1 <= len(recipients) <= MAX_MATCH_RECIPIENTS
            or not isinstance(match, dict)
            or not MATCH_REQUIRED <= set(match) <= MATCH_REQUIRED | MATCH_OPTIONAL
        ):
            return error("Cuerpo inválido.", 400)

        match_time = parse_match_time(match["fecha_hora"])
        texts_ok = all(
            is_short_text(match[field])
            for field in MATCH_REQUIRED - {"fecha_hora"}
        ) and all(
            match.get(field) is None or is_short_text(match[field], allow_empty=True)
            for field in MATCH_OPTIONAL
        )
        if match_time is None or not texts_ok or not are_valid_recipients(recipients):
            return error("Datos inválidos.", 400)

        return send_to_recipients(
            recipients,
            lambda item: build_match_created_message(
                to=item["email"],
                sender=settings.sender,
                recipient_name=item["nombre"],
                match=match,
                match_time=match_time,
                logo_bytes=logo,
            ),
            "nuevo partido",
        )

    @app.post("/api/partidos/gol")
    def send_goal_scored():
        """HU-GC-07: aviso de gol a quienes tienen boleta o apuesta del partido."""
        rejected = authorize_service()
        if rejected is not None:
            return rejected

        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or set(payload) != GOAL_FIELDS:
            return error("Cuerpo inválido.", 400)

        recipients = payload["destinatarios"]
        score = payload["partido"]
        goal = payload["gol"]
        if (
            not is_recipient_list(recipients)
            or not is_valid_score(score, SCORE_FIELDS)
            or not is_valid_goal(goal)
            or not are_valid_recipients(recipients)
        ):
            return error("Datos inválidos.", 400)

        return send_to_recipients(
            recipients,
            lambda item: build_goal_scored_message(
                to=item["email"],
                sender=settings.sender,
                recipient_name=item["nombre"],
                score=score,
                goal=goal,
                logo_bytes=logo,
            ),
            "gol",
        )

    @app.post("/api/partidos/resumen")
    def send_match_summary():
        """HU-GC-07: resumen del partido finalizado (marcador y goles)."""
        rejected = authorize_service()
        if rejected is not None:
            return rejected

        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or set(payload) != SUMMARY_FIELDS:
            return error("Cuerpo inválido.", 400)

        recipients = payload["destinatarios"]
        summary = payload["partido"]
        goals = payload["goles"]
        match_time = (
            parse_match_time(summary.get("fecha_hora")) if isinstance(summary, dict) else None
        )
        if (
            not is_recipient_list(recipients)
            or not is_valid_score(summary, SUMMARY_MATCH_FIELDS)
            or match_time is None
            or not (summary["escenario"] is None or is_short_text(summary["escenario"]))
            or not isinstance(goals, list)
            or len(goals) > MAX_GOALS
            or not all(is_valid_goal(goal) for goal in goals)
            or not are_valid_recipients(recipients)
        ):
            return error("Datos inválidos.", 400)

        return send_to_recipients(
            recipients,
            lambda item: build_match_summary_message(
                to=item["email"],
                sender=settings.sender,
                recipient_name=item["nombre"],
                summary=summary,
                goals=goals,
                match_time=match_time,
                logo_bytes=logo,
            ),
            "resumen de partido",
        )

    @app.post("/api/boletas/confirmacion")
    def send_ticket_paid():
        """HU-GE-04: confirmación de la boleta cuando ePayco aprueba el pago."""
        rejected = authorize_service()
        if rejected is not None:
            return rejected

        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or set(payload) != TICKET_FIELDS:
            return error("Cuerpo inválido.", 400)

        recipient = payload["destinatario"]
        ticket = payload["boleta"]
        if not isinstance(ticket, dict) or set(ticket) != TICKET_DETAIL_FIELDS:
            return error("Cuerpo inválido.", 400)

        match_time = parse_match_time(ticket["fecha_hora"])
        price = ticket["precio"]
        if (
            match_time is None
            or not all(is_short_text(ticket[field]) for field in TICKET_TEXT_FIELDS)
            or isinstance(price, bool)
            or not isinstance(price, (int, float))
            or not 0 <= price <= MAX_TICKET_PRICE
            or not are_valid_recipients([recipient])
        ):
            return error("Datos inválidos.", 400)

        return send_to_recipients(
            [recipient],
            lambda item: build_ticket_paid_message(
                to=item["email"],
                sender=settings.sender,
                recipient_name=item["nombre"],
                ticket=ticket,
                match_time=match_time,
                logo_bytes=logo,
            ),
            "boleta pagada",
        )

    def read_bet_payload(detail_fields: set):
        """(destinatario, apuesta) o una respuesta de error."""
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or set(payload) != BET_FIELDS:
            return None, None, error("Cuerpo inválido.", 400)
        bet = payload["apuesta"]
        if not isinstance(bet, dict) or set(bet) != detail_fields:
            return None, None, error("Cuerpo inválido.", 400)
        return payload["destinatario"], bet, None

    @app.post("/api/apuestas/registrada")
    def send_bet_placed():
        """HU-GC-11: confirmación de la apuesta registrada."""
        rejected = authorize_service()
        if rejected is not None:
            return rejected

        recipient, bet, rejected = read_bet_payload(BET_PLACED_FIELDS)
        if rejected is not None:
            return rejected

        match_time = parse_match_time(bet["fecha_hora"])
        if (
            match_time is None
            or not all(is_short_text(bet[field]) for field in BET_PLACED_TEXT_FIELDS)
            or not is_number_between(bet["monto"], 0, MAX_BET_AMOUNT)
            or not is_number_between(bet["cuota"], 1, 1000)
            or not is_number_between(bet["ganancia_potencial"], 0, MAX_BET_AMOUNT * 1000)
            or not are_valid_recipients([recipient])
        ):
            return error("Datos inválidos.", 400)

        return send_to_recipients(
            [recipient],
            lambda item: build_bet_placed_message(
                to=item["email"],
                sender=settings.sender,
                recipient_name=item["nombre"],
                bet=bet,
                match_time=match_time,
                logo_bytes=logo,
            ),
            "apuesta registrada",
        )

    @app.post("/api/apuestas/liquidada")
    def send_bet_settled():
        """HU-GC-11: resultado de la liquidación de la apuesta."""
        rejected = authorize_service()
        if rejected is not None:
            return rejected

        recipient, bet, rejected = read_bet_payload(BET_SETTLED_FIELDS)
        if rejected is not None:
            return rejected

        if (
            bet["estado"] not in BET_FINAL_STATES
            or not all(is_short_text(bet[field]) for field in BET_SETTLED_TEXT_FIELDS)
            or not all(
                bet[field] is None or is_short_text(bet[field])
                for field in ("motivo", "marcador")
            )
            or not is_number_between(bet["monto"], 0, MAX_BET_AMOUNT)
            or not is_number_between(bet["cuota"], 1, 1000)
            or not is_number_between(bet["valor_liquidado"], 0, MAX_BET_AMOUNT * 1000)
            or not are_valid_recipients([recipient])
        ):
            return error("Datos inválidos.", 400)

        return send_to_recipients(
            [recipient],
            lambda item: build_bet_settled_message(
                to=item["email"],
                sender=settings.sender,
                recipient_name=item["nombre"],
                bet=bet,
                logo_bytes=logo,
            ),
            "apuesta liquidada",
        )

    return app


def main(argv: list) -> None:
    settings = Settings.from_env()

    if "--authorize" in argv:
        GmailMailer(settings.credentials_dir).authorize_interactively()
        print("Gmail autorizado. Se guardó token.pickle en la carpeta de credenciales.")
        return

    create_app(settings).run(host=settings.host, port=settings.port, debug=False, threaded=True)


if __name__ == "__main__":
    main(sys.argv[1:])
