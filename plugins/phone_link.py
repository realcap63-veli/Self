"""Bridge JARVIS voice commands to the paired phone."""

PLUGIN = {
    "name": "phone_link",
    "description": (
        "Use this for placing a call through the linked Android phone, or for "
        "answering, declining, or telling an incoming caller the user is busy or unavailable. "
        "Do not use it for messaging or emergency calls."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": ["call", "answer", "busy", "decline"],
                "description": "Call a contact, answer, attempt the busy/unavailable message, or decline.",
            },
            "target": {
                "type": "STRING",
                "description": "Contact name or phone number for an outgoing call.",
            },
        },
        "required": ["action"],
    },
}


def run(parameters: dict, player=None, session_memory=None) -> str:
    try:
        action = str(parameters.get("action", "")).strip().lower()
        if action not in {"call", "answer", "busy", "decline"}:
            return "I couldn't identify a supported phone action."

        from dashboard.server import get_server_instance

        server = get_server_instance()
        if server is None:
            return "The phone link is unavailable because the dashboard is not running."

        payload = {}
        if action == "call":
            target = str(parameters.get("target", "")).strip()
            if not target:
                return "Please say the contact name or phone number to call."
            payload["target"] = target[:120]
        if not server.send_phone_action(action, **payload):
            if action == "call":
                return "No linked phone or phone dashboard is connected right now."
            return "There is no active incoming call on the linked Android phone."

        if action == "call":
            if server.phone_is_connected():
                return f"I sent a request for the linked Android phone to call {target} using its SIM."
            return (
                f"I sent a call link for {target} to the connected dashboard. "
                "On iPhone, tap the link to open the phone dialer."
            )
        if action == "answer":
            return "I sent an answer request to the linked Android phone."
        if action == "busy":
            return (
                "I asked the linked Android phone to answer and try the busy message "
                "over speakerphone. The caller may not hear it on every device."
            )
        return "I sent a request to decline the incoming call."
    except Exception as exc:
        return f"The phone-link action failed: {exc}"
