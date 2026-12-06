"""HU-GE-04: correo de confirmación de la boleta pagada con ePayco."""
import pytest

from app import create_app
from config import Settings
from mailer import MailConfigError, MailSendError, format_pesos

API_KEY = "clave-ficticia-de-pruebas"
URL = "/api/boletas/confirmacion"


class FakeMailer:
    def __init__(self, error=None):
        self.sent = []
        self.error = error

    def send(self, message):
        if self.error:
            raise self.error
        self.sent.append(message)


def make_client(mailer):
    settings = Settings(
        api_key=API_KEY,
        sender="envio@example.com",
        rate_per_recipient=1,
        rate_per_ip=100,
        rate_window_seconds=600,
    )
    return create_app(settings, mailer).test_client()


@pytest.fixture
def mailer():
    return FakeMailer()


@pytest.fixture
def client(mailer):
    return make_client(mailer)


def body(**ticket_updates):
    ticket = {
        "codigo": "550e8400-e29b-41d4-a716-446655440090",
        "equipo_local": "Once Caldas",
        "equipo_visitante": "Manizales FC",
        "fecha_hora": "2026-12-06T01:00:00.000Z",
        "escenario": "Estadio Palogrande",
        "localidad": "Oriental",
        "precio": 45000,
        "ref_payco": "123456789",
    }
    ticket.update(ticket_updates)
    return {
        "destinatario": {"email": "ana@example.com", "nombre": "Ana"},
        "boleta": ticket,
    }


def post(client, payload, key=API_KEY):
    return client.post(URL, json=payload, headers={"X-Service-Key": key})


def test_sends_the_ticket_confirmation(client, mailer):
    response = post(client, body())

    assert response.status_code == 200
    assert response.get_json()["enviados"] == 1
    message = mailer.sent[0]
    assert message["To"] == "ana@example.com"
    assert "Once Caldas vs Manizales FC" in message["Subject"]
    text = message.get_body(preferencelist=("plain",)).get_content()
    assert "Oriental" in text
    assert "$ 45.000" in text
    assert "123456789" in text
    assert "550e8400-e29b-41d4-a716-446655440090" in text
    # 01:00 UTC del 6 de diciembre = 20:00 del 5 en Colombia.
    assert "5 de diciembre de 2026, 20:00" in text


def test_rejects_an_invalid_service_key(client, mailer):
    assert post(client, body(), key="otra").status_code == 401
    assert mailer.sent == []


@pytest.mark.parametrize(
    "payload",
    [
        {"destinatario": {"email": "ana@example.com", "nombre": "Ana"}},
        {**body(), "extra": 1},
        body(precio="45000"),
        body(precio=True),
        body(precio=-1),
        body(fecha_hora="mañana"),
        body(localidad=""),
        body(equipo_local="Once\r\nBcc: x@example.com"),
        {**body(), "destinatario": {"email": "no-es-correo", "nombre": "Ana"}},
    ],
)
def test_rejects_invalid_bodies(client, mailer, payload):
    assert post(client, payload).status_code == 400
    assert mailer.sent == []


def test_reports_gmail_failures(mailer):
    assert post(make_client(FakeMailer(MailSendError("x"))), body()).status_code == 502
    assert post(make_client(FakeMailer(MailConfigError("x"))), body()).status_code == 500


@pytest.mark.parametrize(
    "valor, esperado",
    [(45000, "$ 45.000"), (1234567.5, "$ 1.234.567,50"), (0, "$ 0")],
)
def test_formats_colombian_pesos(valor, esperado):
    assert format_pesos(valor) == esperado
