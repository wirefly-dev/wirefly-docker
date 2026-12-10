def on_message(msg, send):
    """Marks which output of the node under test the message came from."""
    msg["_out"] = 0
    return msg
