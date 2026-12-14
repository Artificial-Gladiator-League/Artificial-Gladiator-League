"""Per-person limits on saving, uploading and reading pasted answers.

Signed-in users are counted per account; everyone else per IP address. Every attempt counts, even
a failed one, so a script cannot keep the parser busy with bad input.
"""
from apps.skills import conf
from apps.users.guests import client_ip, rate_allowed

TOO_FAST = {
    "save": "You are saving too quickly. Wait a few minutes, then save again.",
    "upload": "You have uploaded a lot of files. Wait a few minutes, then try again.",
    "paste": "You have pasted a lot of answers. Wait a few minutes, then try again.",
    "report": "You have sent a lot of reports. Wait a few minutes, then try again.",
}


def allowed(request, action: str) -> bool:
    user = request.user
    who = f"user:{user.pk}" if user.is_authenticated else f"ip:{client_ip(request)}"
    return rate_allowed(f"skills-{action}", who, conf.rate_limit(action))
