"""The API for another app (api.py, views/api.py) and Admin > Connections, where its keys are made."""
from datetime import timedelta

from sqlalchemy import select

from tickettock import api, audit, db, desks, tickets
from tickettock.dates import utcnow
from tickettock.models import ApiKey, AuditEvent, Message, User

from .conftest import browser, get_ticket, make_team, make_ticket, make_user, post


def make_key(app, name="Pen Pal", by=None):
    """A key on the main desk. Returns the token."""
    with app.app_context():
        s = db.session()
        _, token = api.create(s, desks.main_desk(s), name, s.get(User, by) if by else None, utcnow())
        s.commit()
        return token


def call(app, method, url, token, **kwargs):
    return getattr(app.test_client(), method)(url, headers={"Authorization": f"Bearer {token}"}, **kwargs)


# ---------- Connections (the Admin's page) ----------

def test_an_admin_makes_a_key_that_is_shown_once(app):
    team = make_team(app)
    admin = browser(app, team["admin"])
    response = post(admin, "/admin/connections", {"name": "Pen Pal"}, follow_redirects=True)
    page = response.get_data(as_text=True)
    assert "New API Key" in page and "Copy it now" in page
    with app.app_context():
        s = db.session()
        key = s.scalar(select(ApiKey))
        token = page.split('id="new-key" value="')[1].split('"')[0]
        assert token.startswith("tt_") and key.hint == token[:8] and key.token_hash != token
        assert key.user.is_bot and key.user.name == "Pen Pal" and key.user.is_staff and not key.user.email_updates
        line = s.scalar(select(AuditEvent).where(AuditEvent.verb == audit.API_KEY_MADE))
        assert line.actor_name == "Sam Rivera" and line.new_value == "Pen Pal"
    again = admin.get("/admin/connections").get_data(as_text=True)
    assert token not in again and "New API Key" not in again
    assert "Pen Pal" in again and token[:8] in again and "not used yet" in again
    assert call(app, "get", "/api/v1/tickets", token).status_code == 200
    assert "last used" in admin.get("/admin/connections").get_data(as_text=True)


def test_only_admins_manage_keys(app):
    team = make_team(app)
    for role in ("agent", "lead", "customer"):
        client = browser(app, team[role])
        assert client.get("/admin/connections").status_code == 403, role
        assert post(client, "/admin/connections", {"name": "X"}).status_code == 403, role
    assert post(browser(app, team["admin"]), "/admin/connections", {"name": " "}, follow_redirects=True) \
        .get_data(as_text=True).count("Give the key a name") == 1


def test_turning_a_key_off_stops_it_and_its_bot(app):
    team = make_team(app)
    token = make_key(app, by=team["admin"])
    with app.app_context():
        key_id = db.session().scalar(select(ApiKey.id))
    post(browser(app, team["admin"]), f"/admin/connections/{key_id}/revoke")
    assert call(app, "get", "/api/v1/tickets", token).status_code == 401
    with app.app_context():
        s = db.session()
        key = s.get(ApiKey, key_id)
        assert key.revoked_at is not None and not key.user.is_active
        assert s.scalar(select(AuditEvent).where(AuditEvent.verb == audit.API_KEY_REVOKED)).old_value == "Pen Pal"
    assert "Turned off" in browser(app, team["admin"]).get("/admin/connections").get_data(as_text=True)


def test_bots_are_not_people(app):
    team = make_team(app)
    make_key(app)
    with app.app_context():
        s = db.session()
        assert "Pen Pal" not in [user.name for user in tickets.staff_on(s, desks.main_desk(s))]
    staff_page = browser(app, team["admin"]).get("/admin/staff").get_data(as_text=True)
    assert "Pen Pal" not in staff_page and "Ana Reyes" in staff_page


# ---------- The API ----------

def test_no_key_or_a_wrong_key_is_refused(app):
    make_key(app)
    for headers in ({}, {"Authorization": "Bearer tt_wrong"}, {"Authorization": "Basic abc"}):
        response = app.test_client().get("/api/v1/tickets", headers=headers)
        assert response.status_code == 401 and "API key" in response.get_json()["error"]


def test_listing_open_tickets_changed_since(app):
    team = make_team(app)
    token = make_key(app)
    old = make_ticket(app, team["customer"], "Old one", now=utcnow() - timedelta(days=3))
    new = make_ticket(app, team["customer"], "Charged twice", status="open")
    make_ticket(app, team["customer"], "Done", status="closed")
    data = call(app, "get", "/api/v1/tickets", token).get_json()
    assert [t["subject"] for t in data["tickets"]] == ["Old one", "Charged twice"]
    first = data["tickets"][1]
    assert first["number"] == new and first["key"] == f"TT-{new}" and first["status"] == "open"
    assert first["customer"] == {"name": "Maria Santos", "email": "maria@example.com"}
    assert first["created_at"].endswith("Z") and data["now"].endswith("Z")
    since = (utcnow() - timedelta(days=1)).isoformat() + "Z"
    assert [t["number"] for t in call(app, "get", f"/api/v1/tickets?since={since}", token).get_json()["tickets"]] \
        == [new]
    assert len(call(app, "get", "/api/v1/tickets?status=all", token).get_json()["tickets"]) == 3
    assert old
    assert call(app, "get", "/api/v1/tickets?since=yesterday", token).status_code == 400


def test_a_key_sees_only_its_own_desk(app):
    team = make_team(app)
    with app.app_context():
        s = db.session()
        other = desks.create_desk(s, "Another desk")
        s.commit()
        other_id = other.id
    stranger = make_user(app, "Lito Lapid", email="lito@example.com", desk_id=other_id)
    number = make_ticket(app, stranger, "Elsewhere")
    token = make_key(app)
    make_ticket(app, team["customer"], "Mine")
    subjects = [t["subject"] for t in call(app, "get", "/api/v1/tickets", token).get_json()["tickets"]]
    assert subjects == ["Mine"]
    assert number == 1 and call(app, "get", "/api/v1/tickets/1", token).get_json()["ticket"]["subject"] == "Mine"
    assert call(app, "get", "/api/v1/tickets/99", token).status_code == 404


def test_one_ticket_without_its_internal_notes(app):
    team = make_team(app)
    token = make_key(app)
    number = make_ticket(app, team["customer"], "Charged twice", status="open", assignee_id=team["agent"])
    with app.app_context():
        s = db.session()
        ticket = s.scalar(select(tickets.Ticket).where(tickets.Ticket.number == number))
        tickets.reply(s, ticket, s.get(User, team["agent"]), "Checking with billing.", utcnow())
        tickets.reply(s, ticket, s.get(User, team["agent"]), "Refund it, it's a bug.", utcnow(), internal=True)
        tickets.reply(s, ticket, s.get(User, team["customer"]), "Thank you!", utcnow())
        s.commit()
    data = call(app, "get", f"/api/v1/tickets/{number}", token).get_json()["ticket"]
    assert data["description"] == "It says my password is wrong."
    assert [(m["from"], m["author"], m["body"]) for m in data["messages"]] == [
        ("team", "Ana Reyes", "Checking with billing."), ("customer", "Maria Santos", "Thank you!")]


def test_posting_a_reply_a_person_approved(app):
    team = make_team(app)
    token = make_key(app)
    number = make_ticket(app, team["customer"], "Charged twice")
    response = call(app, "post", f"/api/v1/tickets/{number}/replies", token,
                    json={"body": "Hi Maria,\r\n\r\nWe refunded the second charge.", "approved_by": "Rina  Cruz"})
    assert response.status_code == 201, response.get_json()
    assert response.get_json()["status"] == "open"  # the team's first reply opens a New ticket
    ticket = get_ticket(app, number)
    message = ticket.messages[-1]
    assert message.body == "Hi Maria,\n\nWe refunded the second charge." and not message.is_internal
    assert ticket.first_response_at is not None
    with app.app_context():
        s = db.session()
        assert s.get(Message, message.id).author.name == "Pen Pal"
        line = s.scalar(select(AuditEvent).where(AuditEvent.verb == audit.REPLIED))
        assert line.actor_name == "Pen Pal" and line.note == "approved by Rina Cruz in Pen Pal"
    history = browser(app, team["lead"]).get(f"/tickets/{number}").get_data(as_text=True)
    assert "Pen Pal replied (approved by Rina Cruz in Pen Pal)" in history
    # The customer sees the reply.
    assert "We refunded the second charge." in browser(app, team["customer"]).get(f"/tickets/{number}") \
        .get_data(as_text=True)


def test_a_reply_needs_words_a_name_and_an_open_ticket(app):
    team = make_team(app)
    token = make_key(app)
    number = make_ticket(app, team["customer"], "Charged twice")
    url = f"/api/v1/tickets/{number}/replies"
    assert call(app, "post", url, token, json={"body": "", "approved_by": "Rina"}).status_code == 400
    assert call(app, "post", url, token, json={"body": "Hi"}).status_code == 400
    assert call(app, "post", url, token, data="not json").status_code == 400
    closed = make_ticket(app, team["customer"], "Old", status="closed")
    response = call(app, "post", f"/api/v1/tickets/{closed}/replies", token, json={"body": "Hi", "approved_by": "R"})
    assert response.status_code == 409 and "closed" in response.get_json()["error"]


def test_a_finished_demo_key_stops_working(app):
    make_team(app)
    token = make_key(app)
    with app.app_context():
        s = db.session()
        desk = desks.main_desk(s)
        desk.is_demo, desk.demo_expires_at = True, utcnow() - timedelta(minutes=1)
        s.commit()
    assert call(app, "get", "/api/v1/tickets", token).status_code == 401


def test_the_demo_shows_a_sample_key_but_cant_make_one(app):
    client = browser(app)
    post(client, "/demo")
    from tickettock import seed
    from tickettock.models import ADMIN
    with app.app_context():
        s = db.session()
        desk = s.scalar(select(desks.Desk).where(desks.Desk.is_demo.is_(True)))
        sam_id = seed.view_as_user(s, desk, ADMIN).id
    sam = browser(app, sam_id)
    page = sam.get("/admin/connections").get_data(as_text=True)
    assert "Pen Pal" in page and "last used" in page
    assert post(sam, "/admin/connections", {"name": "Mine"}).status_code == 403
