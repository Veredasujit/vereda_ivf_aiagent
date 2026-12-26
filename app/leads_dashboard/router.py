"""
GET  /leads              the page
GET  /leads/data         leads as JSON (used by the page)
POST /leads/{id}/resend  send this lead's failed WhatsApp messages again

Everything needs the login from LEADS_ADMIN_USER / LEADS_ADMIN_PASSWORD.
"""
import secrets
from pathlib import Path

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from app.leads import config
from app.leads.service import get_store

_PAGE = Path(__file__).parent / "leads.html"
_NO_STORE = {"Cache-Control": "no-store"}
_basic = HTTPBasic(realm="Leads", auto_error=False)


def _require_login(credentials: HTTPBasicCredentials | None = Depends(_basic)) -> None:
    if not config.ADMIN_PASSWORD:
        raise HTTPException(503, "Set LEADS_ADMIN_PASSWORD in .env and restart the server.")
    if credentials is not None:
        user_ok = secrets.compare_digest(
            credentials.username.encode(), config.ADMIN_USER.encode()
        )
        password_ok = secrets.compare_digest(
            credentials.password.encode(), config.ADMIN_PASSWORD.encode()
        )
        if user_ok and password_ok:
            return
    raise HTTPException(
        401, "Login required", headers={"WWW-Authenticate": 'Basic realm="Leads"'}
    )


router = APIRouter(dependencies=[Depends(_require_login)], include_in_schema=False)


@router.get("/leads", response_class=HTMLResponse)
def leads_page():
    html = _PAGE.read_text(encoding="utf-8")
    return HTMLResponse(html, headers={**_NO_STORE, "X-Frame-Options": "DENY"})


@router.get("/leads/data")
def leads_data():
    leads, total = get_store().list_leads()
    return JSONResponse(
        {
            "clinic": config.CLINIC_NAME,
            "total": total,
            "whatsapp_on": not config.MISSING,
            "leads": leads,
        },
        headers=_NO_STORE,
    )


@router.post("/leads/{lead_id}/resend")
def resend(lead_id: int, x_leads_page: str | None = Header(default=None)):
    # Other websites cannot set this header, so they cannot trigger a send
    # through a logged-in staff member's browser.
    if x_leads_page != "1":
        raise HTTPException(403, "Use the /leads page")
    if config.MISSING:
        raise HTTPException(409, "WhatsApp is off. Missing: " + ", ".join(config.MISSING))
    return {"queued": get_store().retry_failed(lead_id)}
