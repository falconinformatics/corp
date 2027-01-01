import threading

import httpx
import pytest

from corp import CorpClient
from corp.client import CorpError


class SlowServer(httpx.BaseTransport):
    def __init__(self):
        self.started, self.answer, self.closed = threading.Event(), threading.Event(), threading.Event()

    def handle_request(self, request):
        self.started.set()
        self.answer.wait(10)
        return httpx.Response(200, json={"closed_while_in_use": self.closed.is_set()})

    def close(self):
        self.closed.set()


def test_close_waits_for_requests_in_other_threads():
    client, server, results = CorpClient("http://127.0.0.1:1"), SlowServer(), []
    client._http.close()
    client._http = httpx.Client(base_url="http://127.0.0.1:1/api", transport=server)
    thread = threading.Thread(target=lambda: results.append(client.info()))
    thread.start()
    assert server.started.wait(10)
    client.close()  # returns at once, without cutting the request off
    assert not server.closed.is_set()
    with pytest.raises(CorpError) as refused:
        client.info()
    assert refused.value.code == "closed"
    server.answer.set()
    thread.join(10)
    assert results == [{"closed_while_in_use": False}]
    assert server.closed.is_set()
