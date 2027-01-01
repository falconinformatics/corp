"""CORP - Communication, Operations & Request Platform.

Client side::

    from corp import CorpClient
    client = CorpClient("https://server:8470", ca_file="corp-server.crt")
    client.login("asha", "password")
    client.send_message("Hello", user="ravi")

Server side::

    from corp import CorpServer, ServerConfig
    CorpServer(ServerConfig(data_dir="corp-data")).run()
"""
from importlib import import_module

__version__ = "0.0.1"

_EXPORTS = {
    "CorpClient": "corp.client",
    "AsyncCorpClient": "corp.client",
    "CorpError": "corp.client",
    "discover": "corp.discovery",
    "CorpServer": "corp.server",
    "ServerConfig": "corp.config",
    "ModerationEngine": "corp.moderation",
}
__all__ = [*_EXPORTS, "__version__"]


def __getattr__(name):  # lazy: clients never import server code and vice versa
    if name in _EXPORTS:
        return getattr(import_module(_EXPORTS[name]), name)
    raise AttributeError(f"module 'corp' has no attribute {name!r}")
