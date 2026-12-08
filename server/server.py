import asyncio
import base64
from datetime import datetime, timezone
import json
import logging
import os
import shutil
import yaml
import aiohttp_jinja2
import jinja2
import sys

from aiohttp import web

# Import utils from the path relative anchor.py (this file).
sys.path.insert(1, os.path.realpath(os.path.dirname(__file__)))
from utils import env_bool, run_thread

from .anchor import (
    AnchorHandle,
    NotReadyException,
    INDY_ROLE_TYPES,
    INDY_TXN_TYPES,
    REGISTER_NEW_DIDS,
    DISPLAY_LEDGER_STATE
)

logging.basicConfig(level=(os.getenv("LOG_LEVEL", "").upper() or logging.INFO))
LOGGER = logging.getLogger(__name__)

PATHS = {"python": shutil.which("python3")}

os.chdir(os.path.dirname(__file__))

LOGGER.info("REGISTER_NEW_DIDS is set to %s", REGISTER_NEW_DIDS)

LOGGER.info("DISPLAY_LEDGER_STATE is set to %s", DISPLAY_LEDGER_STATE)

ENABLE_BROWSER_ROUTES = env_bool("ENABLE_BROWSER_ROUTES", "True")
LOGGER.info("ENABLE_BROWSER_ROUTES is set to %s", ENABLE_BROWSER_ROUTES)

VALIDATOR_STATUS_POLL_INTERVAL = int(os.getenv("VALIDATOR_STATUS_POLL_INTERVAL", "60"))
VALIDATOR_STATUS_REFRESH_INTERVAL = int(
    os.getenv("VALIDATOR_STATUS_REFRESH_INTERVAL", "300")
)
VALIDATOR_STATUS_MAX_AGE = int(
    os.getenv(
        "VALIDATOR_STATUS_MAX_AGE",
        str(VALIDATOR_STATUS_REFRESH_INTERVAL * 3),
    )
)
VALIDATOR_STATUS_RETRY_DELAY = int(os.getenv("VALIDATOR_STATUS_RETRY_DELAY", "30"))
if (
    VALIDATOR_STATUS_POLL_INTERVAL <= 0
    or VALIDATOR_STATUS_REFRESH_INTERVAL <= 0
    or VALIDATOR_STATUS_MAX_AGE <= 0
    or VALIDATOR_STATUS_RETRY_DELAY <= 0
):
    raise ValueError("Validator status cache intervals must be greater than zero")

LEDGER_INSTANCE_NAME = os.getenv("LEDGER_INSTANCE_NAME", "Ledger Browser")
LOGGER.info('LEDGER_INSTANCE_NAME is set to "%s"', LEDGER_INSTANCE_NAME)

LEDGER_DESCRIPTION = os.getenv("LEDGER_DESCRIPTION", "Contributed by the Province of British Columbia")
LOGGER.info('LEDGER_DESCRIPTION is set to "%s"', LEDGER_DESCRIPTION)

WEB_ANALYTICS_SCRIPT = os.getenv("WEB_ANALYTICS_SCRIPT", "")
LOGGER.info(
    "Web analytics are %s", "ENABLED" if not "WEB_ANALYTICS_SCRIPT" else "DISABLED"
)

INFO_SITE_URL = os.getenv("INFO_SITE_URL")
INFO_SITE_TEXT = os.getenv("INFO_SITE_TEXT") or os.getenv("INFO_SITE_URL")

INDY_SCAN_URL = os.getenv("INDY_SCAN_URL")
INDY_SCAN_TEXT = os.getenv("INDY_SCAN_TEXT") or os.getenv("INDY_SCAN_URL")

APP = web.Application()
aiohttp_jinja2.setup(APP, loader=jinja2.FileSystemLoader("./static"))
BACKGROUND_TASKS = web.AppKey("background_tasks", dict[str, asyncio.Task[None]])

BASE_ROUTES = web.RouteTableDef()
LEDGER_BROWSER_ROUTES = web.RouteTableDef()
DID_REGISTRATION_ROUTES = web.RouteTableDef()

TRUST_ANCHOR = AnchorHandle()


def render_validator_status(validators):
    validators_json = json.dumps(validators, indent=2, sort_keys=True)
    text = []
    for node in validators:
        text.extend(
            [
                node["Node_info"]["Name"],
                "",
                yaml.dump(node, Dumper=YAML_DUMPER),
                "",
            ]
        )
    return validators_json, "\n".join(text)


def filter_volatile_validator_info(value):
    if isinstance(value, dict):
        filtered = {}
        for key, item in value.items():
            normalized_key = key.lower().replace("-", "_").replace(" ", "_")
            if (
                any(
                    term in normalized_key
                    for term in ("time", "duration", "throughput", "latency")
                )
                or normalized_key in ("average_per_second", "instances_started")
            ):
                continue
            filtered[key] = filter_volatile_validator_info(item)
        return filtered
    if isinstance(value, list):
        return [filter_volatile_validator_info(item) for item in value]
    return value


class ValidatorStatusCache:
    def __init__(self):
        self.snapshot = None
        self._refresh_lock = None
        self._filtered_snapshot = None
        self._last_payload_update = None

    async def refresh(self):
        if self._refresh_lock is None:
            self._refresh_lock = asyncio.Lock()
        async with self._refresh_lock:
            validators = await TRUST_ANCHOR.validator_info()
            filtered = filter_volatile_validator_info(validators)
            updated_at = datetime.now(timezone.utc)
            refresh_payload = (
                self.snapshot is None
                or filtered != self._filtered_snapshot
                or self._last_payload_update is None
                or (
                    updated_at - self._last_payload_update
                ).total_seconds()
                >= VALIDATOR_STATUS_REFRESH_INTERVAL
            )
            if refresh_payload:
                validators_json, text = await run_thread(
                    render_validator_status, validators
                )
                self.snapshot = {
                    "validators": validators,
                    "validators_json": validators_json,
                    "text": text,
                    "updated_at": updated_at,
                }
                self._filtered_snapshot = filtered
                self._last_payload_update = updated_at
            else:
                self.snapshot["updated_at"] = updated_at


VALIDATOR_STATUS_CACHE = ValidatorStatusCache()


try:
    YAML_DUMPER = yaml.CSafeDumper
except AttributeError:
    YAML_DUMPER = yaml.SafeDumper


async def refresh_validator_status():
    while True:
        try:
            await VALIDATOR_STATUS_CACHE.refresh()
            delay = VALIDATOR_STATUS_POLL_INTERVAL
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("Error refreshing validator status")
            delay = VALIDATOR_STATUS_RETRY_DELAY
        await asyncio.sleep(delay)


@BASE_ROUTES.get("/")
@aiohttp_jinja2.template("index.html")
async def index(request):
    return {
        "LEDGER_INSTANCE_NAME": LEDGER_INSTANCE_NAME,
        "LEDGER_DESCRIPTION": LEDGER_DESCRIPTION,
        "WEB_ANALYTICS_SCRIPT": WEB_ANALYTICS_SCRIPT,
        "INFO_SITE_TEXT": INFO_SITE_TEXT,
        "INFO_SITE_URL": INFO_SITE_URL,
        "INDY_SCAN_URL": INDY_SCAN_URL,
        "INDY_SCAN_TEXT": INDY_SCAN_TEXT,
    }


@LEDGER_BROWSER_ROUTES.get("/browse/{ledger_ident:.*}")
@aiohttp_jinja2.template("ledger.html")
async def browse(request):
    return {
        "LEDGER_INSTANCE_NAME": LEDGER_INSTANCE_NAME,
        "WEB_ANALYTICS_SCRIPT": WEB_ANALYTICS_SCRIPT,
        "INFO_SITE_TEXT": INFO_SITE_TEXT,
        "INFO_SITE_URL": INFO_SITE_URL,
    }


@BASE_ROUTES.get("/favicon.ico")
async def favicon(request):
    return web.FileResponse("static/favicon.ico")


BASE_ROUTES.static("/include", "./static/include")


def json_response(data, status=200, **kwargs):
    # FIXME - use aiohttp-cors
    kwargs["headers"] = {"Access-Control-Allow-Origin": "*"}
    kwargs["text"] = json.dumps(data, indent=2, sort_keys=True)
    if "content_type" not in kwargs:
        kwargs["content_type"] = "application/json"
    return web.Response(status=status, **kwargs)


def cached_validator_json_response(data, validators_json):
    fields = []
    for key in sorted(set(data).union(["validators"])):
        if key == "validators":
            value = validators_json.replace("\n", "\n  ")
        else:
            value = json.dumps(data[key], indent=2, sort_keys=True)
            value = value.replace("\n", "\n  ")
        fields.append('  {}: {}'.format(json.dumps(key), value))
    body = "{\n" + ",\n".join(fields) + "\n}"
    return web.Response(
        text=body,
        content_type="application/json",
        headers={"Access-Control-Allow-Origin": "*"},
    )


def not_ready_json():
    return web.json_response(data={"detail": "Not ready"}, status=503)


@BASE_ROUTES.get("/status")
async def status(request):
    status = TRUST_ANCHOR.public_config
    if status["ready"] and not status["anonymous"] and request.query.get("validators"):
        snapshot = VALIDATOR_STATUS_CACHE.snapshot
        if snapshot is None:
            return not_ready_json()
        age = (datetime.now(timezone.utc) - snapshot["updated_at"]).total_seconds()
        status["validators_updated_at"] = (
            snapshot["updated_at"].isoformat().replace("+00:00", "Z")
        )
        status["validators_age_seconds"] = int(age)
        status["validators_stale"] = age > VALIDATOR_STATUS_MAX_AGE
        return cached_validator_json_response(status, snapshot["validators_json"])
    return json_response(status)


@BASE_ROUTES.get("/status/text")
async def status_text(request):
    snapshot = VALIDATOR_STATUS_CACHE.snapshot
    if not TRUST_ANCHOR.ready or TRUST_ANCHOR.anonymous or snapshot is None:
        return not_ready_json()
    return web.Response(text=snapshot["text"])


@LEDGER_BROWSER_ROUTES.get("/ledger/{ledger_name}")
async def ledger_json(request):
    if not TRUST_ANCHOR.ready:
        return not_ready_json()

    page = int(request.query.get("page", 1))
    page_size = int(request.query.get("page_size", 100))
    start = (page - 1) * page_size + 1
    end = start + page_size - 1
    query = request.query.get("query")
    if query is not None and not query.strip():
        query = None
    txn_type = request.query.get("type")
    if txn_type is not None and not txn_type.strip():
        txn_type = None

    if txn_type is not None or query is not None:
        rows, count = await TRUST_ANCHOR.get_txn_search(
            request.match_info["ledger_name"], query, txn_type, page_size, start - 1
        )
    else:
        rows = await TRUST_ANCHOR.get_txn_range(
            request.match_info["ledger_name"], start, end
        )
        count = await TRUST_ANCHOR.get_max_seqno(request.match_info["ledger_name"])
    last_modified = None
    results = []
    for row in rows:
        try:
            last_modified = max(last_modified, row[1]) if last_modified else row[1]
        except TypeError:
            last_modified = row[1]
        results.append(json.loads(row[3]))
    if not results and page > 1:
        data = {"detail": "Invalid page."}
        response = json_response(data, status=404)
    else:
        data = {
            "total": count,
            "page_size": page_size,
            "page": page,
            "first_index": start,
            "last_index": start + len(results) - 1,
            "results": results,
        }
        response = json_response(data)
        response.charset = "utf-8"
        response.last_modified = last_modified
    return response


@LEDGER_BROWSER_ROUTES.get("/ledger/{ledger_name}/text")
async def ledger_text(request):
    if not TRUST_ANCHOR.ready:
        return not_ready_json()

    response = web.StreamResponse()
    response.content_type = "text/plain"
    response.charset = "utf-8"
    await response.prepare(request)

    rows = await TRUST_ANCHOR.get_txn_range(request.match_info["ledger_name"])

    first = True
    for seq_no, added, row in rows:
        text = []
        if not first:
            text.append("")
        first = False
        row = json.loads(row)
        txn = row["txn"]
        data = txn["data"]
        metadata = txn["metadata"]

        type_name = INDY_TXN_TYPES.get(txn["type"], txn["type"])
        text.append("[" + str(seq_no) + "]  TYPE: " + type_name)

        ident = metadata.get("from")
        if ident is not None:
            text.append("FROM: " + ident)

        if type_name == "NYM":
            text.append("DEST: " + data["dest"])

            role = data.get("role")
            if role is not None:
                role_name = INDY_ROLE_TYPES.get(role, role)
                text.append("ROLE: " + role_name)

            verkey = data.get("verkey")
            if verkey is not None:
                text.append("VERKEY: " + verkey)

        txnTime = txn.get("txnTime")
        if txnTime is not None:
            ftime = datetime.fromtimestamp(txnTime).strftime("%Y-%m-%d %H:%M:%S")
            text.append("TIME: " + ftime)

        reqId = metadata.get("reqId")
        if reqId is not None:
            text.append("REQ ID: " + str(reqId))

        refNo = data.get("ref")
        if refNo is not None:
            text.append("REF: " + str(refNo))

        txnId = row["txnMetadata"].get("txnId")
        if txnId is not None:
            text.append("TXN ID: " + txnId)

        if type_name == "SCHEMA" or type_name == "CLAIM_DEF" or type_name == "NODE":
            data = data.get("data")
            text.append("DATA:")
            text.append(json.dumps(data, indent=4))

        sig = data.get("signature")
        if sig is not None:
            text.append("SIGNATURE: " + sig)

        sig_type = data.get("signature_type")
        if sig_type is not None:
            text.append("SIGNATURE TYPE: " + sig_type)

        text.append("")
        await response.write("\n".join(text).encode("utf-8"))

    await response.write_eof()
    return response


@LEDGER_BROWSER_ROUTES.get("/ledger/{ledger_name}/{txn_ident}")
async def ledger_seq(request):
    ident = request.match_info["txn_ident"]
    ledger = request.match_info["ledger_name"]
    try:
        data = await TRUST_ANCHOR.get_txn(ledger, ident)
        if not data:
            return web.Response(status=404)
    except NotReadyException:
        return not_ready_json()
    return json_response(json.loads(data[3]))


# Expose genesis transaction for easy connection.
@BASE_ROUTES.get("/genesis")
async def genesis(request):
    if not TRUST_ANCHOR.ready:
        return not_ready_json()
    genesis = await TRUST_ANCHOR.get_genesis()
    return web.Response(text=genesis)


# Easily write dids for new identity owners
@DID_REGISTRATION_ROUTES.post("/register")
async def register(request):
    if not TRUST_ANCHOR.ready:
        return not_ready_json()

    body = await request.json()
    if not body:
        return web.Response(text="Expected json request body", status=400)

    seed = body.get("seed")
    did = body.get("did")
    verkey = body.get("verkey")
    alias = body.get("alias")
    role = body.get("role", "ENDORSER")
    if role == "TRUST_ANCHOR":
        role = "ENDORSER"

    if seed:
        if seed.endswith("="):
            testseed = base64.b64decode(seed).decode("ascii")
            if len(testseed) != 32:
                return web.Response(text="Seed must be 32 characters long.", status=400)
        elif not 0 <= len(seed) <= 32:
            return web.Response(
                text="Seed must be between 0 and 32 characters long.", status=400
            )
        # Pad with zeroes
        seed += "0" * (32 - len(seed))
    else:
        if not did or not verkey:
            return web.Response(
                text=(
                  "Either seed the seed parameter or the did and "
                  "verkey parameters must be provided."),
                status=400,
            )

    if not did or not verkey:
        auto_did, verkey = await TRUST_ANCHOR.seed_to_did(seed)
        if not did:
            did = auto_did

    try:
        await TRUST_ANCHOR.register_did(did, verkey, alias, role)
    except NotReadyException:
        return not_ready_json()

    return json_response({"seed": seed, "did": did, "verkey": verkey})


async def initialize_anchor(app):
    LOGGER.info("Creating trust anchor...")
    await TRUST_ANCHOR.open()
    LOGGER.info("--- Trust anchor initialized ---")
    if not TRUST_ANCHOR.anonymous:
        app[BACKGROUND_TASKS]["validator_status_task"] = asyncio.create_task(
            refresh_validator_status()
        )


async def boot(app):
    tasks = app[BACKGROUND_TASKS] = {}
    init = tasks["anchor_init"] = asyncio.create_task(initialize_anchor(app))

    def log_initialization_error(task):
        if task.cancelled():
            return
        error = task.exception()
        if error:
            LOGGER.error(
                "Trust anchor initialization failed",
                exc_info=(type(error), error, error.__traceback__),
            )

    init.add_done_callback(log_initialization_error)


async def cleanup(app):
    for name in ("validator_status_task", "anchor_init"):
        task = app[BACKGROUND_TASKS].get(name)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


if __name__ == "__main__":
    APP.add_routes(BASE_ROUTES)

    if ENABLE_BROWSER_ROUTES is True:
        LOGGER.info("Including ledger browser routes ...")
        APP.add_routes(LEDGER_BROWSER_ROUTES)
    else:
        LOGGER.info("Deleting ledger browser routes ...")
        del LEDGER_BROWSER_ROUTES

    if REGISTER_NEW_DIDS is True:
        LOGGER.info("Including DID registration routes ...")
        APP.add_routes(DID_REGISTRATION_ROUTES)
    else:
        LOGGER.info("Deleting DID registration routes ...")
        del DID_REGISTRATION_ROUTES

    APP.on_startup.append(boot)
    APP.on_cleanup.append(cleanup)
    LOGGER.info("Running webserver...")
    PORT = int(os.getenv("PORT", "8000"))
    web.run_app(APP, host="0.0.0.0", port=PORT)
