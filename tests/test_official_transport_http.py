"""Real stdlib HTTP parsing over private socket pairs; synthetic bytes only.

No DNS, configured endpoint, database, credential file or AstrBot is used.
"""
from contextlib import contextmanager
import http.client
import json
import socket
import unittest

import test_official_transport as prior


@contextmanager
def wire_client(payload, *, status=200, framing="length", length_extra=0):
    raw = json.dumps(payload).encode("utf-8")
    headers = [f"HTTP/1.1 {status} Synthetic",
               "Content-Type: application/json",
               "Connection: close"]
    if framing == "length":
        headers.append("Content-Length: " + str(len(raw) + length_extra))
    elif framing == "chunked":
        headers.append("Transfer-Encoding: chunked")
        # Split the JSON to exercise deadline checks between available chunks.
        parts = [raw[:len(raw)//2], raw[len(raw)//2:]]
        raw = b"".join(f"{len(part):x}\r\n".encode() + part + b"\r\n" for part in parts) + b"0\r\n\r\n"
    with _pair() as (local, remote):
        local.settimeout(1)
        remote.settimeout(1)
        remote.sendall(("\r\n".join(headers) + "\r\n\r\n").encode() + raw)
        remote.shutdown(socket.SHUT_WR)
        connection = http.client.HTTPConnection("synthetic.example.invalid", 8080, timeout=1)
        connection.connect = lambda: setattr(connection, "sock", local)
        attempts = []
        def factory(target, timeout):
            attempts.append(1)
            return connection
        target = prior.transport.ModTarget(prior.SCOPE, "synthetic.example.invalid", 8080)
        yield prior.transport.V2ModClient(target, connection_factory=factory, total_timeout=1), attempts


@contextmanager
def _pair():
    local, remote = socket.socketpair()
    try:
        yield local, remote
    finally:
        local.close()
        remote.close()


class RealHttpTests(unittest.TestCase):
    def test_capability_success_survives_response_closing_socket(self):
        for framing in ("length", "chunked", "eof"):
            with self.subTest(framing=framing), wire_client(prior.capability(), framing=framing) as (client, attempts):
                result = client.handshake(token=prior.CREDENTIAL)
                self.assertEqual(result["storage_mode"], "hybrid")
                self.assertEqual(len(attempts), 1)

    def test_database_error_survives_response_closing_socket(self):
        with wire_client(prior.envelope(code="SCHEMA_MISMATCH", success=False), status=503) as (client, attempts):
            with self.assertRaises(prior.transport.TransportError) as caught:
                client.handshake(token=prior.CREDENTIAL)
            self.assertEqual(caught.exception.code, "SCHEMA_MISMATCH")
            self.assertEqual(caught.exception.category, "business")
            self.assertEqual(len(attempts), 1)

    def test_confirmed_mutation_survives_response_closing_socket(self):
        payload = prior.envelope(dict(operation_id=prior.OP, token_generation=prior.TOKEN, token_state="CONSUMED"))
        with wire_client(payload) as (client, attempts):
            result = client.request("token/finalize", dict(operation_id=prior.OP, reservation_id=prior.RES,
                decision="COMMITTED"), token=prior.CREDENTIAL)
            self.assertEqual(result["token_state"], "CONSUMED")
            self.assertEqual(len(attempts), 1)

    def test_truncated_content_length_is_rejected_for_reads_and_mutations(self):
        payload = prior.envelope(dict(operation_id=prior.OP, token_state="CONSUMED"))
        for mutation in (False, True):
            with self.subTest(mutation=mutation), wire_client(payload, length_extra=10) as (client, attempts):
                with self.assertRaises(prior.transport.TransportError) as caught:
                    if mutation:
                        client.request("token/finalize", dict(operation_id=prior.OP, reservation_id=prior.RES,
                            decision="COMMITTED"), token=prior.CREDENTIAL)
                    else:
                        client.handshake(token=prior.CREDENTIAL)
                self.assertEqual(caught.exception.category, "truncated_response")
                self.assertEqual(caught.exception.code, "RESULT_UNKNOWN" if mutation else "STORAGE_ERROR")
                self.assertEqual(caught.exception.may_have_executed, mutation)
                self.assertEqual(len(attempts), 1)


if __name__ == "__main__":
    unittest.main()
