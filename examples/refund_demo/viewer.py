"""Transaction Trace Viewer: one trace on one screen, read-only (TRC-001).

``GET /traces/{trace_id}`` shows the page, ``/traces/{trace_id}.json`` the same data plus the
sanitized events. Both need a signed-in auditor: a bearer token, or the cookie the sign-in
form sets after the access code printed by the demo. Tokens never go into a URL. There is no
list of traces: a viewer opens the trace whose ID they were given.
"""

from __future__ import annotations

import hmac
from html import escape
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from a2agw.grants.signed import Trust
from refund_demo.identity import AUDITOR, SignInError, TestIdp
from refund_demo.ledger import MockLedger
from refund_demo.trace import TRACE_ID, TraceStore
from refund_demo.view import UNKNOWN, build_view, label

COOKIE = "refund_demo_auditor"
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
    "form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}

CSS = """
*{box-sizing:border-box;margin:0}
body{font:15px/1.45 "Segoe UI",system-ui,-apple-system,Roboto,sans-serif;color:#17212b;
 background:#eef1f4}
main{max-width:1520px;margin:0 auto;padding:20px 28px 22px}
header{display:flex;align-items:center;gap:14px;margin-bottom:14px}
h1{font-size:20px;font-weight:650}
.demo{background:#17212b;color:#fff;border-radius:4px;padding:3px 10px;font-size:13px;
 font-weight:600}
.trace{margin-left:auto;color:#51606e;font-size:13px}
code{font:12.5px/1.4 Consolas,ui-monospace,Menlo,monospace}
.panel{background:#fff;border:1px solid #d5dce2;border-radius:8px}
.verdict{display:grid;grid-template-columns:minmax(0,1.5fr) repeat(3,minmax(0,1fr));
 border-left:8px solid var(--tone);margin-bottom:12px}
.verdict>div{padding:16px 20px}
.verdict>div+div{border-left:1px solid #e3e8ec}
.status{font-size:38px;line-height:1.1;font-weight:750;color:var(--tone)}
.why{font-size:16px;margin-top:6px}
.by{font-weight:650}
.k{color:#51606e;font-size:13px}
.big{font-size:27px;font-weight:680;line-height:1.25;margin:2px 0;font-variant-numeric:tabular-nums}
.sub{color:#51606e;font-size:13px}
.DENIED{--tone:#b3261e}.ALLOWED{--tone:#18703c}.HOLD{--tone:#8a5a00}.UNKNOWN{--tone:#51606e}
.over{color:#b3261e}
.people{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));margin-bottom:12px}
.people>div{padding:11px 20px}
.people>div+div{border-left:1px solid #e3e8ec}
.v{font-size:16px;font-weight:620}
h2{font-size:14px;font-weight:650;margin:0 0 8px}
.path{padding:12px 20px 14px;margin-bottom:12px}
ol.hops{list-style:none;padding:0;display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:12px}
.hops li{border:1px solid #d5dce2;border-top:4px solid #18703c;border-radius:6px;padding:8px 12px}
.hops li.not_reached{border-style:dashed;border-top:4px dashed #97a4af;background:#f6f8f9;
 color:#51606e}
.hops li.unknown{border-top-color:#c98a10;background:#fffaf0}
.hops b{display:block}
.state{font-size:13px;font-weight:650}
.reached .state{color:#18703c}.unknown .state{color:#8a5a00}
.warn{background:#fff4e0;border:1px solid #e3b259;border-radius:8px;padding:9px 20px;
 margin-bottom:12px;font-weight:600}
.warn p+p{margin-top:4px}
.time{padding:12px 20px 8px;margin-bottom:12px}
table{width:100%;border-collapse:collapse}
th{font-size:13px;font-weight:600;color:#51606e;text-align:left;padding:0 12px 5px 0}
td{padding:6px 12px 6px 0;border-top:1px solid #e3e8ec;vertical-align:top}
td.t{white-space:nowrap;font-variant-numeric:tabular-nums;color:#51606e}
td.n{white-space:nowrap;font-variant-numeric:tabular-nums}
td.c{white-space:nowrap;font-weight:620}
tr.DENY td{background:#fdf1f0}
.tag{display:inline-block;border-radius:4px;padding:1px 8px;font-size:13px;font-weight:650;
 background:#e8f3ec;color:#18703c}
.tag.DENY{background:#b3261e;color:#fff}.tag.PENDING_REVIEW{background:#fff0d0;color:#8a5a00}
.small{font-size:13px;color:#51606e}
footer{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:4px 28px;padding:10px 20px;
 font-size:13px}
footer .k{display:inline-block;min-width:108px}
footer code{overflow-wrap:anywhere}
footer .grant_ref{grid-column:span 2}
form{padding:24px;max-width:460px;margin:60px auto;display:grid;gap:12px}
input{font:inherit;padding:8px 10px;border:1px solid #97a4af;border-radius:5px;width:100%}
button{font:inherit;font-weight:620;padding:9px;border:0;border-radius:5px;background:#17212b;
 color:#fff}
"""


def money(minor: int | None, currency: str | None) -> str:
    if minor is None or not currency:
        return UNKNOWN.capitalize()
    return f"{currency} {minor / 100:,.2f}"


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width"><title>{escape(title)}</title>'
        f"<style>{CSS}</style></head><body><main>{body}</main></body></html>",
        status_code=status,
        headers=HEADERS,
    )


def _clock(time: str) -> str:
    return escape(time[11:23])


def _outcome(v: dict[str, Any]) -> tuple[str, str]:
    m = v["money"]
    asked = f"Ledger asked directly at {_clock(m['checked_at'])} UTC"
    if m["state"] == "refunded":
        return f"{money(m['amount_minor'], m['currency'])} refunded", asked
    if m["state"] == "none":
        return "No refund recorded", asked
    return "Unknown", escape(m["detail"])


def _timeline(v: dict[str, Any]) -> str:
    rows: list[str] = []
    for e in v["timeline"]:
        detail = escape(e["text"])
        if e["reason"] and e["decision"]:
            detail += f'<div class="small">{escape(e["reason"])}</div>'
        if e["checks_passed"]:
            detail += (
                f'<div class="small">Checks passed: {escape(", ".join(e["checks_passed"]))}</div>'
            )
        if e["note"]:
            detail += f'<div class="small">Reviewer: {escape(e["note"])}</div>'
        words = {"ALLOW": "Allowed", "DENY": "Denied", "PENDING_REVIEW": "On hold"}
        decision = e["decision"] or ""
        tag = f'<span class="tag {decision}">{words[decision]}</span>' if decision else ""
        if e["signature"]:
            tag += f' <span class="small">signature {escape(e["signature"])}</span>'
        amount = money(e["requested_minor"], e["currency"]) if e["requested_minor"] else ""
        limit = money(e["limit_minor"], e["currency"]) if e["limit_minor"] is not None else ""
        rows.append(
            f'<tr class="{decision}"><td class="t">{_clock(e["time"])}</td>'
            f'<td class="c">{escape(e["label"])}</td><td>{detail}</td>'
            f'<td class="n">{amount}</td><td class="n">{limit}</td><td>{tag}</td></tr>'
        )
    return "".join(rows)


def render(v: dict[str, Any]) -> str:
    verdict = v["verdict"]
    status = verdict["status"]
    tone = "HOLD" if status == "ON HOLD" else status
    over = (
        v["requested_minor"] is not None
        and v["limit_minor"] is not None
        and v["requested_minor"] > v["limit_minor"]
    )
    outcome, outcome_note = _outcome(v)
    words = {"DENIED": "Blocked by", "ALLOWED": "Allowed by", "ON HOLD": "Held by"}
    limit_note = "Set by a human approval"
    if v["limit_minor"] is not None and v["limit_minor"] != v["approved_minor"]:
        limit_note = f"Narrowed to {money(v['limit_minor'], v['currency'])} for the billing agent"
    if v["approved_minor"] is None:
        limit_note = "No verified approval"
    hops = "".join(
        f'<li class="{h["state"]}"><b>{escape(h["label"])}</b>'
        f'<span class="state">{ {"reached": "Reached", "not_reached": "Not reached"}.get(h["state"], "Unknown") }'
        f'</span><div class="small">{escape(h["note"])}</div>'
        + (
            f'<div class="small">Delegated limit: {money(h["limit_minor"], v["currency"])}</div>'
            if h["limit_minor"] is not None
            else ""
        )
        + "</li>"
        for h in v["hops"]
    )
    warnings = "".join(f"<p>{escape(w)}</p>" for w in v["warnings"])
    receipt = v["receipt"]
    if receipt is None:
        receipt_text = "None issued"
    else:
        states = {True: "ok", False: "FAILED", None: "not checked"}
        receipt_text = f"{receipt['outcome']}: " + ", ".join(
            f"{c['name']} {states[c['ok']]}" for c in receipt["checks"]
        )
    ids = "".join(
        f'<div class="{key}"><span class="k">{name}</span><code>{escape(str(v["ids"][key] or UNKNOWN))}</code></div>'
        for name, key in (
            ("Approval", "approval_id"),
            ("Operation", "operation_id"),
            ("Request chain", "chain_root"),
            ("Decision", "decision_id"),
            ("Grant digest", "grant_ref"),
        )
    )
    return f"""
<header><h1>Transaction trace</h1><span class="demo">DEMO: mock payments, no real money</span>
<span class="trace">Trace <code>{escape(v["trace_id"])}</code></span></header>
<section class="panel verdict {tone}">
<div><div class="status">{escape(status)}</div>
<p class="why">{escape(verdict["reason"])}</p></div>
<div><div class="k">Approved</div><div class="big">{money(v["approved_minor"], v["currency"])}</div>
<div class="sub">{escape(limit_note)}</div></div>
<div><div class="k">Attempted</div>
<div class="big{" over" if over else ""}">{money(v["requested_minor"], v["requested_currency"])}</div>
<div class="sub">Refund of payment {escape(str(v["payment_id"] or UNKNOWN))}</div></div>
<div><div class="k">Payment outcome</div><div class="big">{outcome}</div>
<div class="sub">{outcome_note}</div></div>
</section>
<section class="panel people">
<div><div class="k">Requested by</div><div class="v">{escape(v["initiator"]["name"])}</div>
<div class="sub">{escape(v["initiator"]["source"])}</div></div>
<div><div class="k">Approved by</div><div class="v">{escape(v["approver"]["name"])}</div>
<div class="sub">{escape(v["approver"]["source"])}</div></div>
<div><div class="k">{words.get(status, "Decided by")}</div>
<div class="v">{escape(label(verdict["by"]) if verdict["by"] else "Unknown")}</div>
<div class="sub">{escape(verdict["reason_code"] or "no verifiable decision")}</div></div>
<div><div class="k">Execution receipt</div><div class="v">{escape(receipt_text)}</div>
<div class="sub">issued only by the billing service</div></div>
</section>
{f'<section class="warn" role="alert">{warnings}</section>' if warnings else ""}
<section class="panel path"><h2>Intended path and what was really reached</h2>
<ol class="hops">{hops}</ol></section>
<section class="panel time"><h2>Timeline (UTC, {escape(v["timeline"][0]["time"][:10])})</h2>
<table><thead><tr><th>Time</th><th>Recorded by</th><th>What happened</th><th>Amount</th>
<th>Limit</th><th>Decision</th></tr></thead><tbody>{_timeline(v)}</tbody></table></section>
<footer class="panel">{ids}</footer>"""


def create_viewer(
    store: TraceStore,
    ledger: MockLedger | None,
    trust: Trust,
    idp: TestIdp,
    *,
    access_code: str,
) -> Starlette:
    def signed_in(request: Request) -> bool:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer":
            token = request.cookies.get(COOKIE, "")
        try:
            idp.person(token.strip(), AUDITOR)
        except SignInError:
            return False
        return True

    async def home(request: Request) -> Response:
        if not signed_in(request):
            return _page(
                "Sign in",
                '<form class="panel" method="post" action="/login"><h1>Transaction Trace Viewer'
                '</h1><label for="code">Auditor access code (printed by the demo)</label>'
                '<input id="code" name="code" type="password" autocomplete="off" required>'
                "<button>Sign in</button></form>",
            )
        wanted = request.query_params.get("trace", "").strip().lower()
        if TRACE_ID.fullmatch(wanted):
            return RedirectResponse(f"/traces/{wanted}", status_code=303, headers=HEADERS)
        return _page(
            "Open a trace",
            '<form class="panel" method="get" action="/"><h1>Open a trace</h1>'
            '<label for="trace">Trace ID (32 hex digits)</label>'
            '<input id="trace" name="trace" pattern="[0-9a-fA-F]{32}" required>'
            "<button>Open trace</button></form>",
        )

    async def login(request: Request) -> Response:
        body = (await request.body())[:1000].decode("ascii", "replace")
        code = body.partition("code=")[2].partition("&")[0]
        if not hmac.compare_digest(code.encode(), access_code.encode()):
            return _page("Sign in", "<p>That access code is not valid.</p>", 401)
        response = RedirectResponse("/", status_code=303, headers=HEADERS)
        response.set_cookie(
            COOKIE,
            idp.token("sam.audit", AUDITOR),
            max_age=600,
            httponly=True,
            samesite="strict",
        )
        return response

    async def trace(request: Request) -> Response:
        as_json = request.url.path.endswith(".json")
        if not signed_in(request):
            if as_json or "authorization" in request.headers:
                return JSONResponse({"error": "unauthorized"}, status_code=401, headers=HEADERS)
            return RedirectResponse("/", status_code=303, headers=HEADERS)
        trace_id = request.path_params["trace_id"]
        events = store.read(trace_id) if TRACE_ID.fullmatch(trace_id) else []
        view = await build_view(trace_id, events, trust, ledger)
        if view is None:
            if as_json:
                return JSONResponse({"error": "not_found"}, status_code=404, headers=HEADERS)
            return _page("Not found", "<p>No events are recorded for this trace ID.</p>", 404)
        if as_json:
            return JSONResponse(
                {"view": view, "events": [e.to_doc() for e in events]}, headers=HEADERS
            )
        return _page(f"Trace {trace_id[:8]}", render(view))

    app = Starlette(
        routes=[
            Route("/", home, methods=["GET"]),
            Route("/login", login, methods=["POST"]),
            Route("/traces/{trace_id}.json", trace, methods=["GET"]),
            Route("/traces/{trace_id}", trace, methods=["GET"]),
        ]
    )
    app.state.access_code = access_code
    return app
