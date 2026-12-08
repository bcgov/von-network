import asyncio
from datetime import datetime, timezone
import json
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import base58
from indy_vdr import ledger, LedgerType
import nacl.signing

from . import server
from .anchor import (
    AnchorHandle,
    LedgerCache,
    format_validator_info,
    nacl_seed_to_did,
)


class WebserverCompatibilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_initializes_anchor_and_cleanup_cancels_refresh(self):
        anchor = AsyncMock()
        anchor.anonymous = False
        refresh_started = asyncio.Event()

        async def refresh():
            refresh_started.set()
            await asyncio.Event().wait()

        app = web.Application()
        app.on_startup.append(server.boot)
        app.on_cleanup.append(server.cleanup)
        with patch.object(server, "TRUST_ANCHOR", anchor), patch.object(
            server, "refresh_validator_status", refresh
        ):
            async with TestClient(TestServer(app)):
                await asyncio.wait_for(refresh_started.wait(), 5)
                anchor.open.assert_awaited_once()
            self.assertTrue(
                app[server.BACKGROUND_TASKS]["validator_status_task"].cancelled()
            )

    async def test_validator_cache_and_status_responses(self):
        validators = [{"Node_info": {"Name": "Node1"}}]
        anchor = AsyncMock()
        anchor.validator_info.return_value = validators
        anchor.ready = True
        anchor.anonymous = False
        anchor.public_config = {"ready": True, "anonymous": False}
        cache = server.ValidatorStatusCache()
        app = web.Application()
        app.add_routes(server.BASE_ROUTES)
        with patch.object(server, "TRUST_ANCHOR", anchor), patch.object(
            server, "VALIDATOR_STATUS_CACHE", cache
        ):
            async with TestClient(TestServer(app)) as client:
                response = await client.get("/status?validators=1")
                self.assertEqual(response.status, 503)
                await cache.refresh()
                response = await client.get("/status?validators=1")
                self.assertEqual(response.status, 200)
                data = await response.json()
                self.assertEqual(data["validators"], validators)
                self.assertGreaterEqual(data["validators_age_seconds"], 0)
                self.assertFalse(data["validators_stale"])
                self.assertTrue(data["validators_updated_at"].endswith("Z"))
                self.assertEqual(
                    datetime.fromisoformat(data["validators_updated_at"]),
                    cache.snapshot["updated_at"],
                )
                response = await client.get("/status/text")
                self.assertEqual(response.status, 200)
                self.assertIn("Node1", await response.text())

    async def test_validator_cache_ignores_volatile_changes(self):
        def validator_info(update_time, uptime, throughput, duration, txn_count):
            return [
                {
                    "Node_info": {
                        "Name": "Node1",
                        "Update_time": update_time,
                        "Metrics": {
                            "uptime": uptime,
                            "average-per-second": {
                                "write-transactions": throughput
                            },
                            "ordered request durations": {"0": duration},
                            "transaction-count": {"ledger": txn_count},
                        },
                    }
                }
            ]

        original = validator_info("first", 10, 1, 2, 100)
        volatile_change = validator_info("second", 20, 3, 4, 100)
        substantive_change = validator_info("third", 30, 5, 6, 101)
        periodic_refresh = validator_info("fourth", 40, 7, 8, 101)
        anchor = AsyncMock()
        anchor.validator_info.side_effect = [
            original,
            volatile_change,
            substantive_change,
            periodic_refresh,
        ]
        cache = server.ValidatorStatusCache()
        updated_at = [
            datetime(2026, 1, 1, 0, minute, tzinfo=timezone.utc)
            for minute in (0, 1, 2, 7)
        ]
        with patch.object(server, "TRUST_ANCHOR", anchor), patch.object(
            server, "datetime"
        ) as mock_datetime, patch.object(
            server, "VALIDATOR_STATUS_REFRESH_INTERVAL", 300
        ):
            mock_datetime.now.side_effect = updated_at
            await cache.refresh()
            original_json = cache.snapshot["validators_json"]

            await cache.refresh()
            self.assertEqual(cache.snapshot["validators"], original)
            self.assertEqual(cache.snapshot["validators_json"], original_json)
            self.assertEqual(cache.snapshot["updated_at"], updated_at[1])

            await cache.refresh()
            self.assertEqual(cache.snapshot["validators"], substantive_change)
            self.assertEqual(cache.snapshot["updated_at"], updated_at[2])

            await cache.refresh()
            self.assertEqual(cache.snapshot["validators"], periodic_refresh)
            self.assertEqual(cache.snapshot["updated_at"], updated_at[3])

    def test_format_validator_info_removes_ic_queue(self):
        reply = {
            "result": {
                "data": {
                    "Node_info": {
                        "Name": "Node1",
                        "View_change_status": {
                            "IC_queue": {"100": {"Voters": {}}},
                            "View_No": 3,
                        },
                    }
                }
            }
        }
        [data] = format_validator_info({"Node1": json.dumps(reply)})
        self.assertEqual(
            data["Node_info"]["View_change_status"], {"View_No": 3}
        )

    async def test_cleanup_cancels_pending_initialization(self):
        started = asyncio.Event()

        async def initialize(app):
            started.set()
            await asyncio.Event().wait()

        app = web.Application()
        with patch.object(server, "initialize_anchor", initialize):
            await server.boot(app)
            await asyncio.wait_for(started.wait(), 5)
            await server.cleanup(app)
        self.assertTrue(app[server.BACKGROUND_TASKS]["anchor_init"].cancelled())

    async def test_ledger_cache_transaction_round_trip(self):
        cache = LedgerCache()
        await cache.open()
        self.addAsyncCleanup(cache.close)
        txn = {
            "txn": {
                "type": "1",
                "data": {"dest": "test-did", "alias": "test-alias"},
                "metadata": {"from": "test-sender"},
            },
            "txnMetadata": {"txnId": "test-txn"},
        }
        added = datetime.now(timezone.utc)
        await cache.add_txn(
            LedgerType.DOMAIN, 1, "test-txn", added, json.dumps(txn), True
        )
        row = await cache.get_txn(LedgerType.DOMAIN, 1)
        self.assertEqual(json.loads(row[3]), txn)
        self.assertEqual(row[2], added.isoformat(" "))
        rows, count = await cache.get_txn_search(
            LedgerType.DOMAIN, "test-alias", None, 10, 0
        )
        self.assertEqual(count, 1)
        self.assertEqual(rows, [row])

    async def test_native_ledger_request_signing(self):
        seed = b"000000000000000000000000Trustee1"
        did, verkey = nacl_seed_to_did(seed)
        anchor = AnchorHandle()
        anchor._seed = seed
        anchor._did = did
        request = ledger.build_get_nym_request(did, did)
        anchor.sign_request(request)
        signature = base58.b58decode(json.loads(request.body)["signature"])
        nacl.signing.VerifyKey(base58.b58decode(verkey)).verify(
            request.signature_input, signature
        )
