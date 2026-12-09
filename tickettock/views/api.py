"""The API another app (Pen Pal) uses: JSON in and out, with an API key instead of a login.

    GET  /api/v1/tickets?status=open&since=2026-12-01T08:00:00Z   tickets changed since then
    GET  /api/v1/tickets/<number>                                 one ticket and its conversation
    POST /api/v1/tickets/<number>/replies  {"body": ..., "approved_by": ...}

Every request sends `Authorization: Bearer tt_...` (api.py). A key sees only its own
desk. Internal notes never leave Ticket Tock: the API shows what the customer sees.
A reply goes through tickets.reply(), like one typed here, written by the key's bot
account; its history line says which person approved it in the other app.
"""
from datetime import UTC, datetime

from flask import Blueprint, abort, current_app, g, jsonify, request
from sqlalchemy import select

from .. import api, db, workflow
from .. import permissions as can
from .. import tickets as ticket_rules
from ..dates import utcnow
from ..models import ACTIVE, Ticket

bp = Blueprint("api", __name__, url_prefix="/api/v1")

PAGE_MOST = 100
BODY_MOST = 10_000
NAME_MOST = 80


def stamp(moment):
    """Naive UTC (how Ticket Tock stores times) -> ISO 8601 with a Z."""
    return moment.replace(tzinfo=UTC).isoformat().replace("+00:00", "Z") if moment else None


def parse_time(text):
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        abort(400, "since must be a time like 2026-12-01T08:00:00Z.")
    return moment.astimezone(UTC).replace(tzinfo=None) if moment.tzinfo else moment


@bp.before_request
def check_key():
    header = request.headers.get("Authorization", "")
    token = header[7:].strip() if header.lower().startswith("bearer ") else ""
    s = db.session()
    key = api.find(s, token)
    if key is None:
        abort(401, "Send a working API key: Authorization: Bearer tt_...")
    now = utcnow()
    if key.last_used_at is None or (now - key.last_used_at).total_seconds() > 60:
        key.last_used_at = now
        s.commit()
    # The API acts as the key's bot, on the key's desk (never the browser's login).
    g.api_key, g.user, g.desk = key, key.user, key.user.desk


def as_json(error):
    return jsonify(error=error.description), error.code


# By code: the app's own error pages are by code too, and Flask tries every handler for
# the code before any for HTTPException in general.
for _code in (400, 401, 403, 404, 405, 409, 413):
    bp.register_error_handler(_code, as_json)


def summary(ticket):
    return {"number": ticket.number, "key": ticket.key, "subject": ticket.subject, "status": ticket.status,
            "priority": ticket.priority, "category": ticket.category.name if ticket.category else None,
            "customer": {"name": ticket.customer.name, "email": ticket.customer.email},
            "created_at": stamp(ticket.created_at), "updated_at": stamp(ticket.updated_at)}


def load(number):
    ticket = db.session().scalar(select(Ticket).where(Ticket.desk_id == g.desk.id, Ticket.number == number))
    if ticket is None:
        abort(404, f"No ticket {number} on this desk.")
    return ticket


@bp.get("/tickets")
def list_tickets():
    status = request.args.get("status", "open")
    query = select(Ticket).where(Ticket.desk_id == g.desk.id)
    if status == "open":
        query = query.where(Ticket.status.in_(ACTIVE))
    elif status != "all":
        abort(400, "status is open or all.")
    since = request.args.get("since")
    if since:
        query = query.where(Ticket.updated_at >= parse_time(since))
    most = min(max(request.args.get("limit", PAGE_MOST, type=int), 1), PAGE_MOST)
    rows = db.session().scalars(query.order_by(Ticket.updated_at, Ticket.id).limit(most)).all()
    return jsonify(tickets=[summary(ticket) for ticket in rows], now=stamp(utcnow()))


@bp.get("/tickets/<int:number>")
def show_ticket(number):
    ticket = load(number)
    messages = [{"id": message.id, "from": "team" if message.author and message.author.is_staff else "customer",
                 "author": message.author.name if message.author else "Ticket Tock", "body": message.body,
                 "created_at": stamp(message.created_at)}
                for message in ticket_rules.messages_for(db.session(), g.user, ticket) if not message.is_internal]
    return jsonify(ticket={**summary(ticket), "description": ticket.description, "messages": messages})


@bp.post("/tickets/<int:number>/replies")
def post_reply(number):
    ticket = load(number)
    data = request.get_json(silent=True) or {}
    body = str(data.get("body") or "").replace("\r\n", "\n").strip()
    approved_by = " ".join(str(data.get("approved_by") or "").split())[:NAME_MOST]
    if not body or len(body) > BODY_MOST:
        abort(400, f"body is the reply: 1 to {BODY_MOST:,} characters.")
    if not approved_by:
        abort(400, "approved_by is the name of the person who approved the reply.")
    now = utcnow()
    if not can.can_reply(g.user, ticket, now):
        abort(409, f"{ticket.key} is {ticket.status_name.lower()}: nobody can reply to it now.")
    s = db.session()
    try:
        message = ticket_rules.reply(s, ticket, g.user, body, now,
                                     note=f"approved by {approved_by} in {g.api_key.name}")
    except workflow.TicketChanged:
        s.rollback()
        abort(409, f"{ticket.key} changed while the reply was being saved. Try again.")
    s.commit()
    current_app.logger.info("API reply on %s by key %s", ticket.key, g.api_key.hint)
    return jsonify(id=message.id, created_at=stamp(message.created_at), status=ticket.status), 201


def init_app(app):
    app.config.setdefault("CSRF_EXEMPT", set()).add("api.post_reply")  # the API key stands in for the form's secret
