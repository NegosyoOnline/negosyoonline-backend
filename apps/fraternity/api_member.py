"""The signed-in member's own routes."""
from apps.fraternity import gates, profiles, web

router = web.router()


@router.post("/me/")
def me(request, body: web.Private):
    gate = gates.member_gate(body.host, body.token)
    return {"me": profiles.me_out(gate.profile)}
