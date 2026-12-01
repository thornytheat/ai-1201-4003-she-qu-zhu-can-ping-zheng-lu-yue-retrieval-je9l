"""HTTP wiring for the reservation board endpoints."""

import json
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler

from mealrelay.api import credentials, server
from mealrelay.reserve_board.contracts import SoldOut
from tests.runtime_data import CaseData


class TestBoardHttp(CaseData):
    def start(self):
        instance = server(self.desk, credentials({}, self.demo), '127.0.0.1', 0)
        worker = Thread(target=instance.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
        worker.start()
        self.addCleanup(instance.server_close)
        self.addCleanup(worker.join, 3)
        self.addCleanup(instance.shutdown)
        return instance

    def call(self, service, method, path, body=None, key='field-demo-local'):
        content = None if body is None else json.dumps(body).encode()
        request = Request(f'http://127.0.0.1:{service.server_port}{path}', data=content,
                          headers={'Content-Type': 'application/json', 'Authorization': f'Bearer {key}'},
                          method=method)
        opener = build_opener(ProxyHandler({}))
        try:
            response = opener.open(request, timeout=3)
        except HTTPError as exc:
            response = exc
        with response:
            return response.status, json.load(response)

    def test_board_flow_over_http(self):
        service = self.start()
        self.assertEqual(self.call(service, 'POST', '/board/seed', {})[0], 200)
        status, search = self.call(service, 'GET', '/board/stalls')
        self.assertEqual(status, 200)
        self.assertGreater(search['returned'], 0)
        stall = search['stalls'][0]['stall_id']
        # Tighten the stall to a single portion through the operator-only cut route.
        self.assertEqual(self.call(service, 'POST', '/board/cuts',
                                   {'stall_id': stall, 'new_stock': 1, 'reason': 'http-demo'})[0], 200)
        # Reader cannot cut stock.
        self.assertEqual(self.call(service, 'POST', '/board/cuts',
                                   {'stall_id': stall, 'new_stock': 0}, key='field-reader-local')[0], 403)
        # Anonymous cannot book.
        self.assertEqual(self.call(service, 'POST', '/board/bookings',
                                   {'stall_id': stall, 'order_key': 'x', 'portions': 1},
                                   key='nobody')[0], 401)
        first = self.call(service, 'POST', '/board/bookings',
                          {'stall_id': stall, 'order_key': 'http-1', 'portions': 1})
        self.assertEqual(first[0], 200)
        # FR4: idempotent replay returns the same receipt.
        replay = self.call(service, 'POST', '/board/bookings',
                           {'stall_id': stall, 'order_key': 'http-1', 'portions': 1})
        self.assertEqual(replay[1]['receipt_id'], first[1]['receipt_id'])
        self.assertTrue(replay[1]['idempotent_replay'])
        # FR3: next booking is a 409 sold-out.
        denied = self.call(service, 'POST', '/board/bookings',
                           {'stall_id': stall, 'order_key': 'http-2', 'portions': 1})
        self.assertEqual(denied[0], 409)
        self.assertEqual(denied[1]['error_code'], SoldOut.__name__)
        # Lifecycle + lookup.
        rid = first[1]['receipt_id']
        self.assertEqual(self.call(service, 'POST', '/board/transit', {'receipt_id': rid})[1]['status'],
                         'in-transit')
        self.assertEqual(self.call(service, 'POST', '/board/redemptions', {'receipt_id': rid})[1]['status'],
                         'redeemed')
        lookup = self.call(service, 'POST', '/board/receipts/lookup', {'receipt_id': rid})
        self.assertEqual(lookup[1]['rebooking']['state'], 'not-required')
