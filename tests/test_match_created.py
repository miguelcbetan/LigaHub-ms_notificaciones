import pytest

from app import create_app
from config import Settings
from mailer import MailConfigError, MailSendError

API_KEY = "clave-ficticia-de-pruebas"
URL = "/api/partidos/nuevo"


class FakeMailer:
    def __init__(self, error=None, fail_for=None):
        self.sent = []
        self.error = error
        self.fail_for = fail_for or set()

    def send(self, message):
        if self.error:
            raise self.error
        if message["To"] in self.fail_for:
            raise MailSendError("rechazado")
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


def match(**updates):
    body = {
        "equipo_local": "Once Caldas",
        "equipo_visitante": "Manizales FC",
        "fecha_hora": "2026-12-06T01:00:00.000Z",
        "torneo": "Copa Caldas",
        "fase": "Grupo A",
        "escenario": "Estadio Palogrande",
        "direccion": "Cra 23 # 70-50",
    }
    body.update(updates)
    return body


def payload(recipients=None, **match_updates):
    return {
        "destinatarios": recipients
        if recipients is not None
        else [
            {"email": "ana@example.com", "nombre": "Ana"},
            {"email": "luis@example.com", "nombre": "Luis"},
        ],
        "partido": match(**match_updates),
    }


def post(client, body=None, key=API_KEY):
    headers = {"X-Service-Key": key} if key is not None else {}
    return client.post(URL, json=body if body is not None else payload(), headers=headers)


def test_sends_one_email_per_recipient(client, mailer):
    response = post(client)

    assert response.status_code == 200
    assert response.get_json() == {"message": "Correos enviados.", "enviados": 2, "fallidos": 0}
    assert [m["To"] for m in mailer.sent] == ["ana@example.com", "luis@example.com"]
    message = mailer.sent[0]
    assert message["Subject"] == "Nuevo partido: Once Caldas vs Manizales FC"
    text = message.get_body(("plain",)).get_content()
    assert "Ana" in text
    assert "5 de diciembre de 2026, 20:00 (hora de Colombia)" in text
    assert "Estadio Palogrande" in text


def test_escenario_por_definir(client, mailer):
    response = post(client, payload(escenario=None, direccion=None))

    assert response.status_code == 200
    assert "Por definir" in mailer.sent[0].get_body(("plain",)).get_content()


def test_does_not_apply_per_recipient_limit_and_skips_duplicates(client, mailer):
    recipients = [
        {"email": "ana@example.com", "nombre": "Ana"},
        {"email": "ANA@example.com", "nombre": "Ana"},
    ]
    assert post(client, payload(recipients)).status_code == 200
    assert post(client, payload(recipients)).status_code == 200
    assert len(mailer.sent) == 2


def test_reports_partial_failures():
    mailer = FakeMailer(fail_for={"luis@example.com"})
    response = post(make_client(mailer))

    assert response.status_code == 200
    assert response.get_json()["enviados"] == 1
    assert response.get_json()["fallidos"] == 1


def test_returns_502_when_nothing_was_sent():
    response = post(make_client(FakeMailer(error=MailSendError("x"))))
    assert response.status_code == 502


def test_returns_500_when_gmail_is_not_configured():
    response = post(make_client(FakeMailer(error=MailConfigError("x"))))
    assert response.status_code == 500


@pytest.mark.parametrize("key", [None, "", "otra-clave"])
def test_requires_valid_service_key(client, mailer, key):
    assert post(client, key=key).status_code == 401
    assert mailer.sent == []


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"destinatarios": []},
        {**payload(), "extra": 1},
        payload(recipients=[]),
        payload(recipients=[{"email": "x@example.com", "nombre": "X"}] * 201),
        payload(recipients=[{"email": "correo-invalido", "nombre": "X"}]),
        payload(recipients=[{"email": "x@example.com"}]),
        payload(recipients=["x@example.com"]),
        payload(fecha_hora="mañana"),
        payload(fecha_hora="2026-12-06T01:00:00"),
        payload(equipo_local=""),
        payload(equipo_local="Once\r\nBcc: x@example.com"),
        payload(torneo=42),
        {"destinatarios": payload()["destinatarios"], "partido": {"equipo_local": "A"}},
        {"destinatarios": payload()["destinatarios"], "partido": {**match(), "otro": "x"}},
    ],
)
def test_invalid_payload_is_rejected(client, mailer, body):
    assert post(client, body).status_code == 400
    assert mailer.sent == []
