"""HU-GC-07: aviso de gol y resumen del partido."""
import pytest

from app import create_app
from config import Settings
from mailer import MailConfigError, MailSendError

API_KEY = "clave-ficticia-de-pruebas"
GOAL_URL = "/api/partidos/gol"
SUMMARY_URL = "/api/partidos/resumen"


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


RECIPIENTS = [
    {"email": "ana@example.com", "nombre": "Ana"},
    {"email": "luis@example.com", "nombre": "Luis"},
]


def score(**updates):
    body = {
        "equipo_local": "Once Caldas",
        "equipo_visitante": "Manizales FC",
        "goles_local": 2,
        "goles_visitante": 1,
        "torneo": "Copa Caldas",
        "fase": "Grupo A",
    }
    body.update(updates)
    return body


def goal(**updates):
    body = {"jugador": "Pedro Gómez", "equipo": "Once Caldas", "minuto": 67}
    body.update(updates)
    return body


def goal_payload(recipients=None, partido=None, gol=None):
    return {
        "destinatarios": RECIPIENTS if recipients is None else recipients,
        "partido": score() if partido is None else partido,
        "gol": goal() if gol is None else gol,
    }


def summary_payload(recipients=None, partido=None, goles=None):
    return {
        "destinatarios": RECIPIENTS if recipients is None else recipients,
        "partido": (
            {**score(), "fecha_hora": "2026-12-06T01:00:00.000Z", "escenario": "Estadio Palogrande"}
            if partido is None
            else partido
        ),
        "goles": (
            [
                goal(jugador="Luis Rojas", equipo="Manizales FC", minuto=40),
                goal(minuto=12),
                goal(minuto=67),
            ]
            if goles is None
            else goles
        ),
    }


def post(client, url, body, key=API_KEY):
    headers = {"X-Service-Key": key} if key is not None else {}
    return client.post(url, json=body, headers=headers)


def text_of(message):
    return message.get_body(("plain",)).get_content()


def html_of(message):
    return message.get_body(("html",)).get_content()


class TestGol:
    def test_sends_one_email_per_recipient_with_the_score(self, client, mailer):
        response = post(client, GOAL_URL, goal_payload())

        assert response.status_code == 200
        assert response.get_json() == {"message": "Correos enviados.", "enviados": 2, "fallidos": 0}
        message = mailer.sent[0]
        assert message["Subject"] == "¡Gol de Once Caldas! Once Caldas 2 - 1 Manizales FC"
        text = text_of(message)
        assert "Ana" in text
        assert "Pedro Gómez anotó en el minuto 67" in text
        assert "Once Caldas 2 - 1 Manizales FC" in text

    def test_escapes_html(self, client, mailer):
        post(client, GOAL_URL, goal_payload(gol=goal(jugador="<b>Pedro</b>")))

        assert "&lt;b&gt;Pedro&lt;/b&gt;" in html_of(mailer.sent[0])

    def test_allows_empty_torneo_and_fase(self, client, mailer):
        response = post(client, GOAL_URL, goal_payload(partido=score(torneo="", fase="")))

        assert response.status_code == 200

    @pytest.mark.parametrize("key", [None, "", "otra-clave"])
    def test_requires_valid_service_key(self, client, mailer, key):
        assert post(client, GOAL_URL, goal_payload(), key=key).status_code == 401
        assert mailer.sent == []

    def test_returns_502_when_nothing_was_sent(self):
        client = make_client(FakeMailer(error=MailSendError("x")))
        assert post(client, GOAL_URL, goal_payload()).status_code == 502

    def test_returns_500_when_gmail_is_not_configured(self):
        client = make_client(FakeMailer(error=MailConfigError("x")))
        assert post(client, GOAL_URL, goal_payload()).status_code == 500

    @pytest.mark.parametrize(
        "body",
        [
            {},
            {**goal_payload(), "extra": 1},
            goal_payload(recipients=[]),
            goal_payload(recipients=[{"email": "correo-invalido", "nombre": "X"}]),
            goal_payload(partido=score(goles_local=-1)),
            goal_payload(partido=score(goles_local="2")),
            goal_payload(partido=score(goles_local=True)),
            goal_payload(partido=score(equipo_local="")),
            goal_payload(partido={**score(), "otro": 1}),
            goal_payload(gol=goal(minuto=131)),
            goal_payload(gol=goal(minuto=1.5)),
            goal_payload(gol=goal(jugador="")),
            goal_payload(gol=goal(equipo="Once\r\nBcc: x@example.com")),
            goal_payload(gol={"jugador": "Pedro", "equipo": "Once Caldas"}),
        ],
    )
    def test_invalid_payload_is_rejected(self, client, mailer, body):
        assert post(client, GOAL_URL, body).status_code == 400
        assert mailer.sent == []


class TestResumen:
    def test_sends_the_final_score_and_goals_ordered_by_minute(self, client, mailer):
        response = post(client, SUMMARY_URL, summary_payload())

        assert response.status_code == 200
        assert response.get_json()["enviados"] == 2
        message = mailer.sent[0]
        assert message["Subject"] == "Final del partido: Once Caldas 2 - 1 Manizales FC"
        text = text_of(message)
        assert "5 de diciembre de 2026, 20:00 (hora de Colombia)" in text
        assert "Estadio Palogrande" in text
        assert text.index("12'") < text.index("40'") < text.index("67'")
        assert "Luis Rojas (Manizales FC)" in text

    def test_match_without_goals(self, client, mailer):
        body = summary_payload(
            partido={
                **score(goles_local=0, goles_visitante=0),
                "fecha_hora": "2026-12-06T01:00:00.000Z",
                "escenario": None,
            },
            goles=[],
        )
        response = post(client, SUMMARY_URL, body)

        assert response.status_code == 200
        text = text_of(mailer.sent[0])
        assert "El partido terminó sin goles." in text
        assert "Sin escenario asignado" in text
        assert "sin goles" in html_of(mailer.sent[0])

    def test_reports_partial_failures(self):
        client = make_client(FakeMailer(fail_for={"luis@example.com"}))
        response = post(client, SUMMARY_URL, summary_payload())

        assert response.get_json()["enviados"] == 1
        assert response.get_json()["fallidos"] == 1

    @pytest.mark.parametrize("key", [None, "otra-clave"])
    def test_requires_valid_service_key(self, client, mailer, key):
        assert post(client, SUMMARY_URL, summary_payload(), key=key).status_code == 401
        assert mailer.sent == []

    @pytest.mark.parametrize(
        "body",
        [
            {},
            {**summary_payload(), "gol": goal()},
            summary_payload(recipients=[]),
            summary_payload(partido=score()),
            summary_payload(partido={**score(), "fecha_hora": "mañana", "escenario": None}),
            summary_payload(partido={**score(), "fecha_hora": "2026-12-06T01:00:00", "escenario": None}),
            summary_payload(
                partido={**score(), "fecha_hora": "2026-12-06T01:00:00Z", "escenario": "A\nB"}
            ),
            summary_payload(goles="ninguno"),
            summary_payload(goles=[goal(minuto=-1)]),
            summary_payload(goles=[goal()] * 101),
        ],
    )
    def test_invalid_payload_is_rejected(self, client, mailer, body):
        assert post(client, SUMMARY_URL, body).status_code == 400
        assert mailer.sent == []
