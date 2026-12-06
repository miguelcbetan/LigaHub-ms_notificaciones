"""HU-GC-11: correos de apuesta registrada y apuesta liquidada."""
import pytest

from app import create_app
from config import Settings
from mailer import MailSendError

API_KEY = "clave-ficticia-de-pruebas"
URL_PLACED = "/api/apuestas/registrada"
URL_SETTLED = "/api/apuestas/liquidada"
RECIPIENT = {"email": "ana@example.com", "nombre": "Ana"}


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


def placed(**updates):
    bet = {
        "codigo": "550e8400-e29b-41d4-a716-446655440095",
        "equipo_local": "Once Caldas",
        "equipo_visitante": "Manizales FC",
        "fecha_hora": "2026-12-06T01:00:00.000Z",
        "seleccion": "Gana Once Caldas",
        "monto": 20000,
        "cuota": 2.5,
        "ganancia_potencial": 50000,
        "metodo_pago": "Visa · **** 4242",
    }
    bet.update(updates)
    return {"destinatario": RECIPIENT, "apuesta": bet}


def settled(**updates):
    bet = {
        "codigo": "550e8400-e29b-41d4-a716-446655440095",
        "equipo_local": "Once Caldas",
        "equipo_visitante": "Manizales FC",
        "seleccion": "Gana Once Caldas",
        "monto": 20000,
        "cuota": 2.5,
        "estado": "GANADA",
        "valor_liquidado": 50000,
        "motivo": None,
        "marcador": "Once Caldas 2 - 1 Manizales FC",
    }
    bet.update(updates)
    return {"destinatario": RECIPIENT, "apuesta": bet}


def post(client, url, payload, key=API_KEY):
    return client.post(url, json=payload, headers={"X-Service-Key": key})


def text_of(message):
    return message.get_body(preferencelist=("plain",)).get_content()


def test_sends_the_placed_bet(client, mailer):
    response = post(client, URL_PLACED, placed())

    assert response.status_code == 200
    assert response.get_json()["enviados"] == 1
    message = mailer.sent[0]
    assert message["To"] == "ana@example.com"
    assert "Once Caldas vs Manizales FC" in message["Subject"]
    text = text_of(message)
    assert "Gana Once Caldas" in text
    assert "$ 20.000" in text
    assert "2,50" in text
    assert "$ 50.000" in text
    assert "Visa · **** 4242" in text
    assert "5 de diciembre de 2026, 20:00" in text


def test_sends_the_won_bet(client, mailer):
    response = post(client, URL_SETTLED, settled())

    assert response.status_code == 200
    message = mailer.sent[0]
    assert message["Subject"].startswith("Apuesta ganada")
    text = text_of(message)
    assert "¡Ganaste tu apuesta!" in text
    assert "Valor a pagar: $ 50.000" in text
    assert "Once Caldas 2 - 1 Manizales FC" in text


def test_sends_the_lost_bet_with_zero(client, mailer):
    response = post(client, URL_SETTLED, settled(estado="PERDIDA", valor_liquidado=0))

    assert response.status_code == 200
    text = text_of(mailer.sent[0])
    assert "Valor a pagar: $ 0" in text


def test_sends_the_voided_bet_with_reason(client, mailer):
    response = post(
        client,
        URL_SETTLED,
        settled(
            estado="ANULADA",
            valor_liquidado=20000,
            motivo="El partido fue cancelado",
            marcador=None,
        ),
    )

    assert response.status_code == 200
    text = text_of(mailer.sent[0])
    assert "Valor devuelto: $ 20.000" in text
    assert "El partido fue cancelado" in text
    assert "Partido sin resultado" in text


@pytest.mark.parametrize(
    "url,payload",
    [
        (URL_PLACED, placed(monto="20000")),
        (URL_PLACED, placed(fecha_hora="ayer")),
        (URL_PLACED, placed(seleccion="")),
        (URL_PLACED, placed(cuota=True)),
        (URL_SETTLED, settled(estado="PENDIENTE")),
        (URL_SETTLED, settled(motivo="línea\nnueva")),
        (URL_SETTLED, settled(valor_liquidado=-1)),
    ],
)
def test_rejects_invalid_data(client, mailer, url, payload):
    response = post(client, url, payload)

    assert response.status_code == 400
    assert mailer.sent == []


def test_rejects_unknown_fields(client, mailer):
    payload = placed()
    payload["apuesta"]["extra"] = "x"

    assert post(client, URL_PLACED, payload).status_code == 400


def test_requires_the_service_key(client, mailer):
    assert post(client, URL_PLACED, placed(), key="otra").status_code == 401
    assert mailer.sent == []


def test_reports_gmail_failures():
    client = make_client(FakeMailer(MailSendError("falló")))

    assert post(client, URL_SETTLED, settled()).status_code == 502
