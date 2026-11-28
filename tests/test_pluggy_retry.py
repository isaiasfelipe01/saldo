import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import httpx

from app import pluggy
from app.pluggy import PluggyClient, PluggyError, _send_with_retries


def response(status: int, body: str = "{}") -> httpx.Response:
    return httpx.Response(status, text=body, request=httpx.Request("GET", "https://api.pluggy.ai/x"))


class Script:
    """Devolve (ou levanta) uma resposta por chamada, na ordem, e conta as chamadas."""

    def __init__(self, *steps):
        self.steps = list(steps)
        self.calls = 0

    def __call__(self, *args, **kwargs):
        step = self.steps[min(self.calls, len(self.steps) - 1)]
        self.calls += 1
        if isinstance(step, Exception):
            raise step
        return step


def no_wait(script, **kwargs):
    sleeps = []
    return _send_with_retries(script, sleep=sleeps.append, **kwargs), sleeps


class SendWithRetriesTest(unittest.TestCase):
    def test_a_gateway_error_is_retried_until_it_works(self):
        script = Script(response(502), response(504), response(200))
        result, sleeps = no_wait(script, retry=True)

        self.assertEqual(200, result.status_code)
        self.assertEqual(3, script.calls)
        self.assertEqual(list(pluggy._RETRY_DELAYS), sleeps)

    def test_it_gives_up_after_the_last_attempt_and_returns_the_error(self):
        script = Script(response(502))
        result, _ = no_wait(script, retry=True)

        self.assertEqual(502, result.status_code)
        self.assertEqual(len(pluggy._RETRY_DELAYS) + 1, script.calls)

    def test_network_errors_are_retried_and_the_last_one_is_raised(self):
        script = Script(httpx.ConnectError("sem rede"), response(200))
        result, _ = no_wait(script, retry=True)
        self.assertEqual(200, result.status_code)

        broken = Script(httpx.ReadTimeout("lento"))
        with self.assertRaises(httpx.ReadTimeout):
            no_wait(broken, retry=True)
        self.assertEqual(len(pluggy._RETRY_DELAYS) + 1, broken.calls)

    def test_real_errors_are_not_retried(self):
        for status in (400, 401, 404):
            script = Script(response(status))
            result, sleeps = no_wait(script, retry=True)
            self.assertEqual(status, result.status_code)
            self.assertEqual(1, script.calls)
            self.assertEqual([], sleeps)

    def test_requests_that_change_things_are_never_repeated(self):
        script = Script(response(504), response(200))
        result, sleeps = no_wait(script, retry=False)

        self.assertEqual(504, result.status_code)
        self.assertEqual(1, script.calls)
        self.assertEqual([], sleeps)

        failing = Script(httpx.ConnectError("sem rede"))
        with self.assertRaises(httpx.ConnectError):
            no_wait(failing, retry=False)
        self.assertEqual(1, failing.calls)

    def test_it_stops_retrying_once_the_time_budget_is_spent(self):
        now = [0.0]

        def slow_gateway_timeout():
            now[0] += 30  # cada tentativa "gasta" 30 s: já passou do orçamento
            return response(504)

        result = _send_with_retries(slow_gateway_timeout, retry=True, sleep=lambda seconds: None, clock=lambda: now[0])

        self.assertEqual(504, result.status_code)
        self.assertEqual(30, now[0])  # uma única tentativa


class ClientRetryTest(unittest.TestCase):
    """Passa pelo cliente de verdade; só a rede (httpx) é trocada por respostas combinadas."""

    def make_client(self):
        client = PluggyClient("id", "segredo")
        client._api_key = "chave"
        client._expires_at = datetime(2999, 1, 1, tzinfo=timezone.utc)
        return client

    def network(self, script):
        # o cliente chama httpx.request (versão antiga) ou httpx.Client.request (com conexão reaproveitada)
        return (patch("httpx.request", side_effect=script), patch.object(httpx.Client, "request", side_effect=script),
                patch("httpx.post", side_effect=script), patch.object(httpx.Client, "post", side_effect=script),
                patch("app.pluggy.time.sleep", lambda seconds: None))

    def run_with(self, script, action):
        patches = self.network(script)
        for item in patches:
            item.start()
        try:
            return action()
        finally:
            for item in patches:
                item.stop()

    def test_a_read_survives_a_passing_gateway_error(self):
        script = Script(response(502, "<html>502</html>"), response(200, '{"results": [1]}'))
        client = self.make_client()

        payload = self.run_with(script, lambda: client._request("GET", "/accounts", params={"itemId": "x"}))

        self.assertEqual({"results": [1]}, payload)
        self.assertEqual(2, script.calls)

    def test_a_persistent_gateway_error_still_surfaces_as_a_pluggy_error(self):
        script = Script(response(502, "<html>502</html>"))
        client = self.make_client()

        with self.assertRaises(PluggyError) as caught:
            self.run_with(script, lambda: client._request("GET", "/accounts"))

        self.assertEqual(502, caught.exception.status_code)
        self.assertEqual(len(pluggy._RETRY_DELAYS) + 1, script.calls)

    def test_a_patch_is_sent_only_once(self):
        script = Script(response(504, "<html>504</html>"))
        client = self.make_client()

        with self.assertRaises(PluggyError):
            self.run_with(script, lambda: client._request("PATCH", "/items/abc", json={}))

        self.assertEqual(1, script.calls)

    def test_the_login_is_retried_too(self):
        script = Script(response(502), response(200, '{"apiKey": "nova"}'))
        client = PluggyClient("id", "segredo")

        key = self.run_with(script, client._get_api_key)

        self.assertEqual("nova", key)
        self.assertEqual(2, script.calls)


if __name__ == "__main__":
    unittest.main()
