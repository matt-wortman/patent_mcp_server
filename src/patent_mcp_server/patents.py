"""
USPTO Patent Search MCP Server

This file provides a Model Context Protocol (MCP) server that exposes tools for interacting
with multiple USPTO patent data APIs:

1. ppubs.uspto.gov - Full text patent documents, PDF downloads, and advanced search
2. api.uspto.gov - Metadata, continuity information, transactions, and assignments
3. PTAB API v3 - Patent Trial and Appeal Board proceedings, trial documents,
   decisions, ex parte appeals, and interferences
4. DSAPI (api.uspto.gov) - Office actions, enriched citations, litigation, status codes

The server uses stdio transport for Claude Code/Cursor integration.

The package version lives in pyproject.toml and is exposed at runtime as
patent_mcp_server.config.PACKAGE_VERSION.
"""
import asyncio
import atexit
import json
import logging
import os
import re
import shutil
import sys
from contextlib import asynccontextmanager
from typing import Any, Awaitable, Callable, Dict, List, Optional, Union

import httpx
from mcp.server.fastmcp import FastMCP

from patent_mcp_server.config import config
from patent_mcp_server.constants import (
    Sources, Fields, PTABTrialTypes
)
from patent_mcp_server.util.errors import (
    ApiError,
    is_error,
    is_no_match,
    is_unreadable_search,
)
from patent_mcp_server.util.query import (
    and_join,
    has_apostrophe,
    looser_name_exprs,
    name_clause,
    name_expr,
    prefix_expr,
    prefix_terms,
)
from patent_mcp_server.util.validation import (
    validate_patent_number,
    validate_app_number,
    validate_pagination,
    validate_record_id,
    validate_status_code,
)
from patent_mcp_server.util.response import (
    ResponseEnvelope, check_and_truncate, claims_only_document, page_rows
)
from patent_mcp_server.resources import (
    get_cpc_section_info, get_cpc_subsection_info,
    get_data_source_info, get_all_data_sources,
    get_search_syntax_guide, CPC_SECTIONS
)
from patent_mcp_server.prompts import get_prompt
from patent_mcp_server.uspto.cpc_scheme import (
    CpcSchemeClient, normalize_cpc_symbol, subclass_of
)
from patent_mcp_server.uspto.ppubs_uspto_gov import PpubsClient
from patent_mcp_server.uspto.api_uspto_gov import ApiUsptoClient
from patent_mcp_server.uspto.document_download import (
    SUPPORTED_PREFERENCES,
    ancillary_download_options,
    asset_sha256,
    manifest_for_saved_document,
    rank_download_options,
    resolve_advertised_download_url,
    save_downloaded_document,
    save_unique_asset,
    validate_download_options,
    validate_record_growth,
)
from patent_mcp_server.uspto.ptab_client import (
    PARTY_NAME_FIELDS,
    PTABClient,
    party_clause_for,
)
from patent_mcp_server.uspto.dsapi_client import DsapiClient

# Maximum page size accepted at ODP/PTAB tool boundaries. Responses are
# fully buffered before truncation, so the page size is what actually
# bounds host memory (IR-05).
MAX_PAGE_LIMIT = 100

# Close clients inside the server's own event loop on shutdown. The atexit
# hook below runs on a fresh loop where connection pools created here can't
# be closed ("Event loop is closed"); it stays only as a fallback for exits
# that never entered the lifespan.
@asynccontextmanager
async def _lifespan(server):
    try:
        yield
    finally:
        await cleanup()


# Initialize FastMCP server. These instructions are sent during MCP
# initialization, so every client receives the native-text-first policy even
# when it does not use one of the server's optional workflow prompts.
mcp = FastMCP(
    "uspto_patent_tools",
    instructions=(
        "Prefer structured USPTO JSON or XML and native Word documents when "
        "reading text. For application file-wrapper documents, use "
        "odp_download_document with its default AUTO preference; it tries XML, "
        "then MS Word, and uses PDF only when no native representation works, "
        "while also retaining every unique advertised image or media asset. "
        "Use ppubs_get_full_document or ppubs_get_patent_by_number for patent "
        "text before requesting a PDF. Use PDF/OCR only for PDF-only records, "
        "when layout or images matter, or when the user explicitly requests it."
    ),
    lifespan=_lifespan,
)

# Advertise this package's version in serverInfo.version (IR-08). FastMCP
# doesn't expose a version parameter; without this, clients see the MCP SDK
# version instead, which confuses telemetry.
from patent_mcp_server.config import PACKAGE_VERSION
mcp._mcp_server.version = PACKAGE_VERSION

# Every tool declares this result size in its tools/list `_meta`. Claude Code
# otherwise saves any text result over 50,000 characters to a file and shows
# the agent only a file-path notice. Other clients ignore the key.
TOOL_META = {"anthropic/maxResultSizeChars": config.DECLARED_MAX_RESULT_CHARS}

# Set up logging with configured level
logging.basicConfig(
    level=config.get_log_level(),
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler(sys.stderr)]
)
logger = logging.getLogger('uspto_patent_mcp')

# Validate configuration
config.validate()

# Create client instances for each USPTO API
ppubs_client = PpubsClient()
api_client = ApiUsptoClient()
ptab_client = PTABClient()

# Create DSAPI client (api.uspto.gov — uses USPTO_API_KEY)
dsapi_client = DsapiClient()

# Create CPC scheme client (static scheme pages on www.uspto.gov — no key)
cpc_scheme_client = CpcSchemeClient()


# Register cleanup handler
_cleanup_done = False


async def cleanup():
    """Clean up resources on shutdown. Safe to call more than once."""
    global _cleanup_done
    if _cleanup_done:
        return
    _cleanup_done = True

    logger.info("Shutting down USPTO Patent MCP server, cleaning up resources...")
    try:
        await ppubs_client.close()
        await api_client.close()
        await ptab_client.close()
        await dsapi_client.close()
        await cpc_scheme_client.close()
        logger.info("Cleanup completed successfully")
    except Exception as e:
        logger.error(f"Error during cleanup: {str(e)}")


# Register cleanup with atexit (best effort for stdio shutdown)
def sync_cleanup():
    """Synchronous cleanup wrapper for atexit."""
    import asyncio
    try:
        try:
            loop = asyncio.get_running_loop()
            if loop.is_running():
                loop.create_task(cleanup())
                return
        except RuntimeError:
            pass

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(cleanup())
        finally:
            loop.close()
    except Exception as e:
        logger.debug(f"Cleanup during shutdown (non-critical): {str(e)}")


atexit.register(sync_cleanup)


# =====================================================================
# MCP Resources - Static data accessible via @ mentions
# =====================================================================

@mcp.resource("patents://cpc/{code}")
async def resource_cpc_classification(code: str) -> str:
    """Get CPC classification code information.

    Returns details about a CPC (Cooperative Patent Classification) code
    including section, class, and subclass information.
    """
    if len(code) == 1:
        info = get_cpc_section_info(code)
    else:
        info = get_cpc_subsection_info(code)
    return json.dumps(info, indent=2)


@mcp.resource("patents://cpc")
async def resource_cpc_sections() -> str:
    """Get all CPC section overview.

    Returns summary of all 9 CPC sections (A-H, Y) with their titles
    and descriptions for patent classification reference.
    """
    sections = {
        code: {"title": data["title"], "description": data["description"]}
        for code, data in CPC_SECTIONS.items()
    }
    return json.dumps(sections, indent=2)


def _derive_status_stage(code: str) -> str:
    """Derive coarse examination stage from a status code prefix.

    The authoritative DSAPI status-code dataset does not ship a stage
    field, so we bucket by numeric prefix for backward compatibility with
    callers that used the old static `STATUS_CODES` map.
    """
    try:
        n = int(str(code).strip())
    except (TypeError, ValueError):
        return "unknown"
    if 10 <= n <= 19:
        return "pre-exam"
    if 20 <= n <= 29:
        return "pre-exam"
    if 30 <= n <= 39:
        return "examination"
    if 40 <= n <= 49:
        return "appeal"
    if 50 <= n <= 59:
        return "granted"
    if 60 <= n <= 69:
        return "abandoned"
    if 70 <= n <= 79:
        return "published"
    if 80 <= n <= 89:
        return "continuity"
    return "unknown"


async def _lookup_status_code_via_dsapi(code: str) -> Dict[str, Any]:
    """Look up a single status code via the DSAPI source of truth.

    Returns a dict of shape ``{code, description, stage}`` on hit or an
    error dict on miss/upstream failure.
    """
    try:
        code = validate_status_code(code)
    except ValueError as e:
        return ApiError.validation_error(str(e), "code")

    criteria = f'appl_status_code:"{code}"'
    raw = await dsapi_client.search(
        dataset="oce_patent_examination_status_codes",
        version="v1",
        criteria=criteria,
        rows=5,
    )

    if is_error(raw):
        return raw

    inner = raw.get("response", {}) if isinstance(raw, dict) else {}
    docs = inner.get("docs", []) if isinstance(inner, dict) else []

    if not docs:
        return ApiError.create(
            message=f"Unknown status code: {code}",
            error_code="NOT_FOUND",
            status_code=404,
        )

    doc = docs[0]
    description = doc.get("status_description") or doc.get("statusDescription") or ""
    return {
        "code": str(code),
        "description": description,
        "stage": _derive_status_stage(code),
    }


@mcp.resource("patents://status-codes")
async def resource_status_codes() -> str:
    """Get USPTO application status code definitions.

    Delegates to the authoritative DSAPI status code dataset.
    """
    raw = await dsapi_client.search(
        dataset="oce_patent_examination_status_codes",
        version="v1",
        criteria="*:*",
        rows=500,
    )
    if is_error(raw):
        return json.dumps(raw, indent=2)

    inner = raw.get("response", {}) if isinstance(raw, dict) else {}
    docs = inner.get("docs", []) if isinstance(inner, dict) else []

    codes = {}
    for doc in docs:
        code = str(doc.get("appl_status_code") or doc.get("applStatusCode") or "").strip()
        if not code:
            continue
        codes[code] = {
            "description": doc.get("status_description") or doc.get("statusDescription") or "",
            "stage": _derive_status_stage(code),
        }

    return json.dumps(codes, indent=2)


@mcp.resource("patents://status-codes/{code}")
async def resource_status_code(code: str) -> str:
    """Get a specific USPTO status code definition (via DSAPI)."""
    return json.dumps(await _lookup_status_code_via_dsapi(code), indent=2)


@mcp.resource("patents://sources")
async def resource_data_sources() -> str:
    """Get information about available patent data sources.

    Returns details about all integrated APIs including coverage,
    rate limits, authentication requirements, and best use cases.
    """
    return json.dumps(get_all_data_sources(), indent=2)


@mcp.resource("patents://sources/{source}")
async def resource_data_source(source: str) -> str:
    """Get information about a specific data source."""
    return json.dumps(get_data_source_info(source), indent=2)


@mcp.resource("patents://search-syntax")
async def resource_search_syntax() -> str:
    """Get search query syntax guide for all APIs.

    Returns documentation on query syntax for PPUBS and ODP APIs with examples.
    """
    return get_search_syntax_guide()


# =====================================================================
# MCP Prompts - Workflow templates accessible via / commands
# =====================================================================

@mcp.prompt()
async def prior_art_search() -> str:
    """Guide for conducting a comprehensive prior art search.

    USE THIS PROMPT WHEN: You need to find existing patents and publications
    relevant to an invention for patentability assessment or invalidity analysis.
    """
    return get_prompt("prior_art_search")["content"]


@mcp.prompt()
async def patent_validity_analysis() -> str:
    """Guide for analyzing patent validity and prosecution history.

    USE THIS PROMPT WHEN: You need to assess the strength and validity
    of a patent by reviewing its prosecution history and any challenges.
    """
    return get_prompt("patent_validity")["content"]


@mcp.prompt()
async def competitor_portfolio_analysis() -> str:
    """Guide for analyzing a company's patent portfolio.

    USE THIS PROMPT WHEN: You need to understand a competitor's IP position,
    technology focus areas, and patent strategy.
    """
    return get_prompt("competitor_portfolio")["content"]


@mcp.prompt()
async def ptab_proceeding_research() -> str:
    """Guide for researching PTAB proceedings (IPR/PGR/CBM).

    USE THIS PROMPT WHEN: You need to research Patent Trial and Appeal Board
    proceedings, decisions, and outcomes for validity challenges.
    """
    return get_prompt("ptab_research")["content"]


@mcp.prompt()
async def freedom_to_operate() -> str:
    """Guide for freedom-to-operate (FTO) analysis.

    USE THIS PROMPT WHEN: You need to assess patent infringement risk
    for a product or technology before commercialization.
    """
    return get_prompt("freedom_to_operate")["content"]


@mcp.prompt()
async def patent_landscape() -> str:
    """Guide for patent landscape analysis.

    USE THIS PROMPT WHEN: You need to map the competitive patent environment
    in a technology area to identify trends and opportunities.
    """
    return get_prompt("patent_landscape")["content"]


# =====================================================================
# Helper Functions
# =====================================================================

def _normalize_inventor_name(name: str) -> str:
    """Normalize "Last, First" inventor names to "First Last".

    ODP requires "First Last" ordering and 404s on "Last, First". We only
    rewrite the unambiguous comma-separated form; bareword "Last First"
    vs "First Last" is not auto-detectable (ambiguous for single words
    or compound surnames), so we leave those alone.
    """
    if not name or not isinstance(name, str):
        return name
    if "," not in name:
        return name
    parts = [p.strip() for p in name.split(",", 1)]
    if len(parts) != 2 or not all(parts):
        return name.strip()
    last, first = parts
    return f"{first} {last}"


def _normalize_cpc_classification(cpc: str) -> str:
    """Normalize a CPC symbol for use in ODP filter queries.

    USPTO's filter API expects CPC values with no whitespace between the
    4-char subclass prefix and the group/subgroup: "C12N15/63", "G06N3/08",
    "A61K48/00". This is the OPPOSITE of USPTO's response-payload format,
    which pads with double spaces ("C12N  15/63") for fixed-width storage.
    Passing the padded form into filters[] returns 404 "no matching records".

    Accepts common user input variations and normalizes to the filter form:
      "C12N  15/63"  -> "C12N15/63"
      "C12N 15/63"   -> "C12N15/63"
      "C12N15/63"    -> "C12N15/63" (unchanged apart from upper-casing)
      "g06n3/08"     -> "G06N3/08"

    Inputs are upper-cased and whitespace-stripped; anything else is passed
    through unchanged so callers can supply atypical CPC strings.
    """
    if not cpc or not isinstance(cpc, str):
        return cpc
    return re.sub(r"\s+", "", cpc.strip().upper())


def _split_values(value: Optional[Union[str, int]]) -> list:
    """Split a comma-separated filter value into a list of trimmed strings.

    ODP filters treat a multi-value list as OR, so "102,103" matches either.
    """
    if value is None:
        return []
    return [part.strip() for part in str(value).split(",") if part.strip()]


def _apply_date_range(
    body: Dict[str, Any],
    field: str,
    date_from: Optional[str],
    date_to: Optional[str],
) -> None:
    """Add a date range on `field` to an ODP POST search body, in place.

    ODP rejects a rangeFilters entry that has only one bound (400 Bad
    Request), so a one-sided range becomes a `field:>=date` or
    `field:<=date` clause in the q string instead. Any existing q is
    parenthesized so an OR inside it cannot swallow the date clause.
    """
    if date_from and date_to:
        body.setdefault("rangeFilters", []).append({
            "field": field,
            "valueFrom": date_from,
            "valueTo": date_to,
        })
        return
    if date_from:
        clause = f"{field}:>={date_from}"
    elif date_to:
        clause = f"{field}:<={date_to}"
    else:
        return
    body["q"] = f"({body['q']}) AND {clause}" if body.get("q") else clause


def _sort_clause(field: str, sort_order: str) -> list:
    """Build an ODP sort list for `field`; sort_order must be asc or desc."""
    order = (sort_order or "").strip().lower()
    if order not in ("asc", "desc"):
        raise ValueError("sort_order must be 'asc' or 'desc'")
    return [{"field": field, "order": order}]


# Request keys that page through results rather than choose them.
_PAGING_KEYS = ("pagination", "offset", "limit")


def _search_reply(
    result: Dict[str, Any],
    source: str,
    offset: int,
    limit: int,
    request: Dict[str, Any],
) -> Dict[str, Any]:
    """Build an ODP or PTAB search tool's reply from USPTO's answer.

    Zero matches (USPTO's 404) become an empty result, other errors pass
    through, and a search USPTO could not parse becomes an error instead of
    a fake result. Every reply, including those, carries `query_sent`: the
    request as sent to USPTO without paging, so the caller can see exactly
    how their input was turned into a search.
    """
    if is_no_match(result):
        reply = ResponseEnvelope.no_matches(source, offset, limit)
    elif is_error(result):
        reply = result
    elif is_unreadable_search(result):
        reply = ApiError.create(
            message=(
                "USPTO could not read this search and returned no records. "
                "Check query_sent for an unbalanced bracket or quotation "
                "mark, or a character such as : ( ) that needs a backslash "
                "before it."
            ),
            error_code="UNREADABLE_SEARCH",
        )
    elif source == "ptab":
        reply = ResponseEnvelope.from_ptab(result, offset, limit)
    else:
        reply = ResponseEnvelope.from_odp(result, offset, limit)
    reply["query_sent"] = {
        k: v for k, v in request.items() if k not in _PAGING_KEYS
    }
    return check_and_truncate(reply)


# Records fetched from each looser-name search to show which stored names
# it matched.
NAME_SAMPLE_SIZE = 5
# Looser-name searches run at once. Six at once drew a 429 from USPTO
# (live 2026-10-14), which the retry absorbs only after a 5 s wait.
NAME_SEARCHES_AT_ONCE = 3

_LOOSER_NAMES_NOTE = (
    "Looser forms of the name were also searched; see name_variants. "
    "They are not exact matches: check names_found to judge whether they "
    "are the same person or organization. To run one, put its clause in "
    "query in place of the name input, keeping your other inputs."
)


def _sample_names(
    records: List[Dict[str, Any]],
    names_in: Callable[[Dict[str, Any]], List[str]],
    typed_name: str,
) -> List[str]:
    """Distinct stored names in `records` that share a word with the typed name.

    A word is shared when a stored word starts with one of the typed name's
    word prefixes ("Children*" matches "CHILDRENS"), ignoring case. This
    leaves out co-inventors and the other party of a trial.
    """
    stems = [t.rstrip("*").lower() for t in prefix_terms(typed_name)]
    found: List[str] = []
    for record in records:
        for stored in names_in(record):
            words = re.findall(r"[^\W_]+", stored.lower())
            if stored not in found and any(
                word.startswith(stem) for word in words for stem in stems
            ):
                found.append(stored)
    return found[:NAME_SAMPLE_SIZE]


async def _check_looser_names(
    reply: Dict[str, Any],
    offset: int,
    names: Dict[str, Optional[str]],
    clause_for: Callable[[str, str], str],
    run: Callable[[str, str], Awaitable[Dict[str, Any]]],
    records_in: Callable[[Dict[str, Any]], List[Dict[str, Any]]],
    names_in: Callable[[str, Dict[str, Any]], List[str]],
) -> Dict[str, Any]:
    """Add `name_variants` to a name search's reply when it may have missed records.

    If the search found nothing, looser forms of each name are searched
    (see looser_name_exprs). If it found records but a name has an
    apostrophe, one more search counts the records the exact name missed:
    stored spellings of an apostrophe vary (live 2026-10-14: "Children's
    Hospital Medical Center" missed 27 records stored as "CHILDRENS ...").
    Each looser search keeps every other input and replaces only that
    name's clause. Runs only on the first page: USPTO also reports a page
    past the last record as zero matches.

    Args:
        reply: The tool's reply, from _search_reply.
        offset: The reply's starting position.
        names: Name input (e.g. "assignee_name") -> the name as searched.
        clause_for: (input, name expression) -> that input's q clause.
        run: (input, clause) -> raw USPTO result of the same search with
            that clause in place of the input's name clause.
        records_in: Raw result -> its list of records.
        names_in: (input, record) -> the record's stored names for that input.
    """
    if reply.get("error") or offset != 0:
        return reply
    found_nothing = reply.get("total", 0) == 0
    checks = []  # (input, form, clause shown to the caller, clause searched)
    for input_name, name in names.items():
        if not name:
            continue
        if found_nothing:
            for form, expr in looser_name_exprs(name):
                clause = clause_for(input_name, expr)
                checks.append((input_name, form, clause, clause))
        elif has_apostrophe(name):
            expr = prefix_expr(name)
            if expr and expr != name_expr(name):
                looser = clause_for(input_name, expr)
                exact = clause_for(input_name, name_expr(name))
                checks.append((
                    input_name,
                    "every word as a prefix",
                    looser,
                    f"({looser} AND NOT {exact})",
                ))
    if not checks:
        return reply

    gate = asyncio.Semaphore(NAME_SEARCHES_AT_ONCE)

    async def gated(input_name: str, searched: str) -> Dict[str, Any]:
        async with gate:
            return await run(input_name, searched)

    raws = await asyncio.gather(
        *(gated(input_name, searched) for input_name, _, _, searched in checks)
    )
    variants = []
    for (input_name, form, shown, _), raw in zip(checks, raws):
        entry: Dict[str, Any] = {"input": input_name, "form": form, "clause": shown}
        if is_no_match(raw):
            count, records = 0, []
        elif is_error(raw) or is_unreadable_search(raw):
            entry["error"] = raw.get("message") or "USPTO did not answer this search"
            variants.append(entry)
            continue
        else:
            count, records = raw.get("count", 0), records_in(raw)
        if not found_nothing and count == 0:
            continue
        entry["missed_by_exact_name" if not found_nothing else "total"] = count
        entry["names_found"] = _sample_names(
            records,
            lambda record: names_in(input_name, record),
            names[input_name] or "",
        )
        variants.append(entry)
    if variants:
        reply["name_variants"] = variants
        reply["message"] = (
            f"{reply['message']} {_LOOSER_NAMES_NOTE}"
            if reply.get("message")
            else _LOOSER_NAMES_NOTE
        )
    return reply


async def _search_patent_by_number(patent_number: str) -> Dict[str, Any]:
    """Search for a patent by number and return the patent document metadata."""
    query = f'patentNumber:"{patent_number}"'
    logger.info(f"Searching for patent with query: {query}")

    result = await ppubs_client.run_query(
        query=query,
        sources=[Sources.GRANTED_PATENTS],
        limit=1
    )

    if is_error(result):
        return result

    patents = result.get(Fields.PATENTS, result.get(Fields.DOCS, []))

    if patents and len(patents) > 0:
        logger.info(f"Found patent: {patents[0].get(Fields.GUID)}")
        return {"success": True, "patent": patents[0]}

    # Try alternative query format
    alternative_query = f'"{patent_number}".pn.'
    logger.info(f"Trying alternative query: {alternative_query}")

    result = await ppubs_client.run_query(
        query=alternative_query,
        sources=[Sources.GRANTED_PATENTS],
        limit=1
    )

    if is_error(result):
        return result

    patents = result.get(Fields.PATENTS, result.get(Fields.DOCS, []))

    if not patents or len(patents) == 0:
        return ApiError.not_found("Patent", patent_number)

    logger.info(f"Found patent: {patents[0].get(Fields.GUID)}")
    return {"success": True, "patent": patents[0]}


# =====================================================================
# Diagnostic Tools
# =====================================================================

@mcp.tool(meta=TOOL_META)
async def check_api_status() -> Dict[str, Any]:
    """Check liveness of all patent data sources via real HTTP probes.

    USE THIS TOOL WHEN: You encounter errors or want to verify which APIs
    are actually reachable before starting research.

    Issues one cheap GET per client concurrently (2-second timeout each).
    Returns per-source: alive, latency_ms, http_status, base_url.
    """
    import asyncio
    import time
    import httpx

    probe_headers = {
        "User-Agent": config.USER_AGENT,
        "X-API-KEY": config.USPTO_API_KEY if config.USPTO_API_KEY else "",
        "Accept": "application/json",
    }

    probes = {
        "ppubs": f"{config.PPUBS_BASE_URL}/pubwebapp/",
        # Probe a stable, real ODP endpoint used by the tool surface. The old
        # singular /application/search path can return false-negative 403s even
        # when the actual /applications/* endpoints are healthy.
        "odp": f"{config.API_BASE_URL}/api/v1/patent/applications/14643719/meta-data",
        "ptab": f"{config.API_BASE_URL}/api/v1/patent/trials/proceedings/search?limit=1",
        # Probe the records endpoint the dsapi_* tools actually use (the
        # /fields route is not part of the supported surface). The
        # status-codes dataset is tiny, and rows=0 keeps the response small.
        "dsapi": (
            f"{config.API_BASE_URL}/api/v1/patent/oa/"
            "oce_patent_examination_status_codes/v1/records"
        ),
    }

    async def probe(name: str, url: str) -> tuple[str, dict]:
        t0 = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                if name == "dsapi":
                    # DSAPI search is a form-encoded POST, not a GET
                    resp = await client.post(
                        url,
                        headers=probe_headers,
                        data={"criteria": "*:*", "start": "0", "rows": "0"},
                    )
                else:
                    resp = await client.get(url, headers=probe_headers)
            latency_ms = int((time.monotonic() - t0) * 1000)
            return name, {
                "alive": resp.status_code < 500,
                "latency_ms": latency_ms,
                "http_status": resp.status_code,
                "base_url": url,
            }
        except httpx.TimeoutException:
            return name, {
                "alive": False,
                "latency_ms": None,
                "http_status": None,
                "error": "timeout (>2s)",
                "base_url": url,
            }
        except Exception as exc:
            return name, {
                "alive": False,
                "latency_ms": None,
                "http_status": None,
                "error": str(exc)[:120],
                "base_url": url,
            }

    results_list = await asyncio.gather(*(probe(n, u) for n, u in probes.items()))
    results = dict(results_list)

    return {
        "success": True,
        "results": results,
    }


@mcp.tool(meta=TOOL_META)
async def get_cpc_info(cpc_code: str) -> Dict[str, Any]:
    """Look up CPC (Cooperative Patent Classification) code information.

    USE THIS TOOL WHEN: You need to understand what technology area a CPC
    code represents, or find related classification codes.

    Args:
        cpc_code: CPC code to look up (e.g., "G06" for computing,
            "G06N3/08" for neural networks, "G01S17/32" for a full symbol)

    Returns:
        Classification details including section, title, and description.
        For section codes (A-H, Y), returns the subsection list. For symbols
        at subclass level or deeper (e.g. "G01S17/32"), also resolves the
        live USPTO CPC scheme and returns "definition" (the symbol's own
        title), "hierarchy" (the parent chain of titles from the subclass
        down to the symbol), "subclass", and "subclass_title". Falls back
        to the static section/subsection data when the live lookup fails.
    """
    code = normalize_cpc_symbol(cpc_code)
    if len(code) == 1:
        return get_cpc_section_info(code)

    static_info = get_cpc_subsection_info(code)

    # Class-level codes ("G01") and shorter fragments are only resolvable
    # from the static tables; full symbols get the live scheme lookup.
    if subclass_of(code) is None:
        return static_info

    live = await cpc_scheme_client.lookup(code)
    if is_error(live):
        if "error" not in static_info:
            static_info["note"] = (
                "Live CPC scheme lookup failed; returning static "
                "section/subsection data only"
            )
        return static_info

    # Merge: keep every key the static lookup used to return (backward
    # compatible), then add the real definition from the live scheme.
    result: Dict[str, Any] = {}
    if "error" not in static_info:
        result.update(static_info)
    else:
        section = code[0]
        result["code"] = code
        result["section"] = section
        if section in CPC_SECTIONS:
            result["section_title"] = CPC_SECTIONS[section]["title"]

    result["subclass"] = live["subclass"]
    result["subclass_title"] = live["subclass_title"]
    result["definition"] = live["definition"]
    result["hierarchy"] = live["hierarchy"]
    result["source"] = "USPTO CPC scheme (www.uspto.gov)"
    return result


@mcp.tool(meta=TOOL_META)
async def get_status_code(code: str) -> Dict[str, Any]:
    """Look up USPTO application status code meaning.

    USE THIS TOOL WHEN: You encounter a status code in application data
    and need to understand what examination stage it represents.

    Args:
        code: Status code number (e.g., "30" for "Docketed New Case")

    Returns:
        Status code description and examination stage. Delegates to the
        authoritative DSAPI oce_patent_examination_status_codes dataset
        (233 records).
    """
    return await _lookup_status_code_via_dsapi(code)


# =====================================================================
# PPUBS Tools - Full text patents and PDF downloads
# =====================================================================

@mcp.tool(meta=TOOL_META)
async def ppubs_search_patents(
    query: str,
    offset: int = 0,
    limit: int = 100,
    sort: str = "score desc",
) -> Dict[str, Any]:
    """Search granted US patents in Patent Public Search (ppubs.uspto.gov).

    USE THIS TOOL WHEN: You need full-text search of US patents with daily
    updates, or need access to the most recent patent filings.

    PREFER OVER ODP search WHEN: You need the most current data
    (PPUBS updates daily vs ODP periodic updates).

    Args:
        query: Search query using BRS (Boolean Retrieval System) syntax.
               Format: term.field_code. (value first, then field code with dots)
               Examples:
               - "machine learning" - searches all fields
               - "neural network".ttl. - title contains phrase
               - Smith.in. AND IBM.as. - inventor Smith, assignee IBM
               - Raytheon.aanm. - applicant name
               - G06N3/08.cpc. - CPC classification
               - (Sonata AND Jodele).in. - boolean combination in inventor field
               Note on assignee searches: the PPUBS index for assignee
               name is .as. (the legacy PatFT code .an. has no index here
               and would match nothing, so this tool automatically
               rewrites .an. to .as. before searching).
        offset: Starting position for pagination (default: 0). Pagination
                advances by family group, not by individual document.
        limit: Maximum results to return (default: 100, max: 500)
        sort: Sort order (default: "score desc" = relevance, best matches
              first). Use "date_publ desc" for newest-first ordering —
              note that with common terms, date ordering surfaces whatever
              was granted most recently rather than the best matches.

    Returns:
        Normalized response with patent results including GUID, title,
        abstract, dates, inventors, and classification codes.
        In the envelope, "count" is the number of documents in this page
        of results, and "total" is the number of documents matching the
        query across the whole collection. Results are grouped by patent
        family, so one page can hold slightly more documents than the
        requested page size when a family has several members.
    """
    result = await ppubs_client.run_query(
        query=query,
        start=offset,
        limit=min(limit, 500),
        sort=sort,
        sources=[Sources.GRANTED_PATENTS],
    )

    if is_error(result):
        return result

    response = ResponseEnvelope.from_ppubs(result, offset, limit)
    return check_and_truncate(response)


@mcp.tool(meta=TOOL_META)
async def ppubs_search_applications(
    query: str,
    offset: int = 0,
    limit: int = 100,
    sort: str = "score desc",
) -> Dict[str, Any]:
    """Search published US patent applications in Patent Public Search.

    USE THIS TOOL WHEN: You need to search pre-grant published applications
    (applications publish 18 months after filing, before grant).

    Args:
        query: Search query using BRS syntax (same as ppubs_search_patents).
               Format: term.field_code. (e.g., "neural network".ttl.)
               Assignee name is .as. (the legacy .an. code is rewritten
               to .as. automatically); applicant name is .aanm.
        offset: Starting position for pagination (default: 0)
        limit: Maximum results to return (default: 100, max: 500)
        sort: Sort order (default: "score desc" = relevance, best matches
              first). Use "date_publ desc" for newest-first ordering.

    Returns:
        Normalized response with application results. "count" is the
        number of documents in this page; "total" is the number of
        documents matching the query across the whole collection.
    """
    result = await ppubs_client.run_query(
        query=query,
        start=offset,
        limit=min(limit, 500),
        sort=sort,
        sources=[Sources.PUBLISHED_APPLICATIONS],
    )

    if is_error(result):
        return result

    response = ResponseEnvelope.from_ppubs(result, offset, limit)
    return check_and_truncate(response)


@mcp.tool(meta=TOOL_META)
async def ppubs_get_full_document(
    guid: str, source_type: str, claims_only: bool = False
) -> Dict[str, Any]:
    """Get complete patent document by GUID from PPUBS.

    USE THIS TOOL WHEN: You have a document GUID from search results
    and need the full patent text including all claims and description.
    Set claims_only=True when you only need the claims: the full document
    is often over 100,000 characters, the claims usually a few thousand.

    Args:
        guid: Document GUID (e.g., "US-9876543-B2")
        source_type: Document type - "USPAT" for patents, "US-PGPUB" for applications
        claims_only: Return only identifying fields (number, title, date,
            application number, assignees, inventors, claim count) and the
            claims as plain text, one claim per line

    Returns:
        Complete document with claims, description, drawings info, and metadata,
        or the claims-only form when claims_only is True.
    """
    result = await ppubs_client.get_document(guid, source_type)

    if is_error(result):
        return result

    if claims_only:
        return check_and_truncate(claims_only_document(result))
    return check_and_truncate(result)


@mcp.tool(meta=TOOL_META)
async def ppubs_get_patent_by_number(
    patent_number: str, claims_only: bool = False
) -> Dict[str, Any]:
    """Get a granted patent's full text by patent number.

    USE THIS TOOL WHEN: You know the patent number and need the complete
    document including claims, description, and all sections.
    Set claims_only=True when you only need the claims: the full document
    is often over 100,000 characters, the claims usually a few thousand.

    Args:
        patent_number: Patent number without commas (e.g., "7123456" or "10000000")
        claims_only: Return only identifying fields (number, title, date,
            application number, assignees, inventors, claim count) and the
            claims as plain text, one claim per line

    Returns:
        Complete patent document with full text of all sections, or the
        claims-only form when claims_only is True.
    """
    try:
        patent_number = validate_patent_number(str(patent_number))
    except ValueError as e:
        return ApiError.validation_error(str(e), "patent_number")

    search_result = await _search_patent_by_number(patent_number)

    if is_error(search_result):
        return search_result

    patent = search_result["patent"]
    result = await ppubs_client.get_document(patent[Fields.GUID], patent[Fields.TYPE])

    if is_error(result):
        return result

    if claims_only:
        return check_and_truncate(claims_only_document(result))
    return check_and_truncate(result)


@mcp.tool(meta=TOOL_META)
async def ppubs_download_patent_pdf(patent_number: str) -> Dict[str, Any]:
    """Download a patent as PDF. Saves to disk and returns file path.

    USE THIS TOOL WHEN: You need the official visual PDF, including layout or
    drawings, or the structured full-text tools could not supply needed text.
    For text analysis, prefer ppubs_get_full_document or
    ppubs_get_patent_by_number so OCR is not required.
    The PDF is written to the configured download directory; the caller
    reads it from disk rather than receiving bytes inline.

    Args:
        patent_number: Patent number without commas (e.g., "7123456")

    Returns:
        Dictionary with file_path to the saved PDF on success.
    """
    import os

    try:
        patent_number = validate_patent_number(str(patent_number))
    except ValueError as e:
        return ApiError.validation_error(str(e), "patent_number")

    search_result = await _search_patent_by_number(patent_number)

    if is_error(search_result):
        return search_result

    patent = search_result["patent"]
    result = await ppubs_client.download_image(
        guid=patent[Fields.GUID],
        image_location=patent[Fields.IMAGE_LOCATION],
        page_count=patent[Fields.PAGE_COUNT],
        document_type=patent[Fields.TYPE],
    )

    if is_error(result):
        return result

    download_dir = config.DOWNLOAD_DIR
    os.makedirs(download_dir, exist_ok=True)

    filename = f"ppubs_{patent_number}.pdf"
    file_path = os.path.join(download_dir, filename)

    with open(file_path, "wb") as f:
        f.write(result["content"])

    return {
        "success": True,
        "file_path": file_path,
        "size_bytes": result.get("size_bytes", len(result["content"])),
        "content_type": result.get("content_type", "application/pdf"),
        "filename": filename,
        "patent_number": patent_number,
    }


# =====================================================================
# ODP Tools - USPTO Open Data Portal (api.uspto.gov)
# =====================================================================

@mcp.tool(meta=TOOL_META)
async def odp_get_application(app_num: str) -> Dict[str, Any]:
    """Get patent application data from USPTO Open Data Portal.

    USE THIS TOOL WHEN: You need prosecution/file wrapper data for an
    application including status, dates, and basic metadata.

    Args:
        app_num: Application number without slashes or commas (e.g., "14412875")

    Returns:
        Application data including filing date, status, and basic info.
    """
    try:
        app_num = validate_app_number(str(app_num))
    except ValueError as e:
        return ApiError.validation_error(str(e), "app_num")

    url = f"{config.API_BASE_URL}/api/v1/patent/applications/{app_num}"
    result = await api_client.make_request(url)

    if is_error(result):
        return result

    return check_and_truncate(ResponseEnvelope.from_odp(result))


@mcp.tool(meta=TOOL_META)
async def odp_get_application_metadata(app_num: str) -> Dict[str, Any]:
    """Get detailed metadata for a patent application.

    USE THIS TOOL WHEN: You need comprehensive application metadata
    including examiner info, art unit, and detailed status.

    Args:
        app_num: Application number without slashes (e.g., "14412875")
    """
    try:
        app_num = validate_app_number(str(app_num))
    except ValueError as e:
        return ApiError.validation_error(str(e), "app_num")

    url = f"{config.API_BASE_URL}/api/v1/patent/applications/{app_num}/meta-data"
    result = await api_client.make_request(url)

    if is_error(result):
        return result

    return ResponseEnvelope.from_odp(result)


@mcp.tool(meta=TOOL_META)
async def odp_get_continuity(app_num: str) -> Dict[str, Any]:
    """Get patent family/continuity data (parent and child applications).

    USE THIS TOOL WHEN: You need to understand the patent family tree -
    parent applications, continuations, divisionals, and CIPs.

    Args:
        app_num: Application number without slashes (e.g., "14412875")

    Returns:
        Continuity data showing parent/child relationships and priority claims.
    """
    try:
        app_num = validate_app_number(str(app_num))
    except ValueError as e:
        return ApiError.validation_error(str(e), "app_num")

    url = f"{config.API_BASE_URL}/api/v1/patent/applications/{app_num}/continuity"
    result = await api_client.make_request(url)

    if is_error(result):
        return result

    return ResponseEnvelope.from_odp(result)


@mcp.tool(meta=TOOL_META)
async def odp_get_assignment(app_num: str) -> Dict[str, Any]:
    """Get patent assignment/ownership records.

    USE THIS TOOL WHEN: You need to know current and historical owners
    of a patent or application.

    Args:
        app_num: Application number without slashes (e.g., "14412875")
    """
    try:
        app_num = validate_app_number(str(app_num))
    except ValueError as e:
        return ApiError.validation_error(str(e), "app_num")

    url = f"{config.API_BASE_URL}/api/v1/patent/applications/{app_num}/assignment"
    return await api_client.make_request(url)


@mcp.tool(meta=TOOL_META)
async def odp_get_adjustment(app_num: str) -> Dict[str, Any]:
    """Get patent term adjustment (PTA) data.

    USE THIS TOOL WHEN: You need to calculate the actual expiration date
    of a patent accounting for USPTO delays.

    Args:
        app_num: Application number without slashes (e.g., "14412875")
    """
    try:
        app_num = validate_app_number(str(app_num))
    except ValueError as e:
        return ApiError.validation_error(str(e), "app_num")

    url = f"{config.API_BASE_URL}/api/v1/patent/applications/{app_num}/adjustment"
    result = await api_client.make_request(url)
    return _note_missing_pta(result)


PTA_MISSING_NOTE = (
    "USPTO returned no patent term adjustment record for this application. "
    "An empty record is not a finding of zero days. For a granted patent, "
    "the adjustment printed on the patent is the termOfExtension field "
    "(in days) of ppubs_get_patent_by_number."
)


def _note_missing_pta(result: Dict[str, Any]) -> Dict[str, Any]:
    """Add a note when USPTO's adjustment reply holds no adjustment data.

    For some applications (patent 10,000,000 is one) USPTO answers with only
    the application number, and that empty record is easy to misread as
    "no adjustment". Errors and replies with data pass through unchanged.
    """
    if is_error(result):
        return result
    bag = result.get("patentFileWrapperDataBag") or []
    if any(
        isinstance(record, dict) and record.get("patentTermAdjustmentData")
        for record in bag
    ):
        return result
    reply = dict(result)
    reply["note"] = PTA_MISSING_NOTE
    return reply


@mcp.tool(meta=TOOL_META)
async def odp_get_attorney(app_num: str) -> Dict[str, Any]:
    """Get attorney/agent of record for an application.

    Args:
        app_num: Application number without slashes (e.g., "14412875")
    """
    try:
        app_num = validate_app_number(str(app_num))
    except ValueError as e:
        return ApiError.validation_error(str(e), "app_num")

    url = f"{config.API_BASE_URL}/api/v1/patent/applications/{app_num}/attorney"
    return await api_client.make_request(url)


@mcp.tool(meta=TOOL_META)
async def odp_get_foreign_priority(app_num: str) -> Dict[str, Any]:
    """Get foreign priority claims for an application.

    USE THIS TOOL WHEN: You need to find priority claims to foreign
    applications that may affect the effective filing date.

    Args:
        app_num: Application number without slashes (e.g., "14412875")
    """
    try:
        app_num = validate_app_number(str(app_num))
    except ValueError as e:
        return ApiError.validation_error(str(e), "app_num")

    url = f"{config.API_BASE_URL}/api/v1/patent/applications/{app_num}/foreign-priority"
    return await api_client.make_request(url)


@mcp.tool(meta=TOOL_META)
async def odp_get_transactions(app_num: str) -> Dict[str, Any]:
    """Get prosecution transaction history for an application.

    USE THIS TOOL WHEN: You need the complete timeline of prosecution
    events including office actions, responses, and fee payments.

    Args:
        app_num: Application number without slashes (e.g., "14412875")
    """
    try:
        app_num = validate_app_number(str(app_num))
    except ValueError as e:
        return ApiError.validation_error(str(e), "app_num")

    url = f"{config.API_BASE_URL}/api/v1/patent/applications/{app_num}/transactions"
    result = await api_client.make_request(url)

    if is_error(result):
        return result

    return check_and_truncate(ResponseEnvelope.from_odp(result))


@mcp.tool(meta=TOOL_META)
async def odp_get_documents(app_num: str) -> Dict[str, Any]:
    """Get list of documents in the application file wrapper.

    WORKFLOW: Use the returned documentIdentifier with odp_download_document.
    That tool automatically prefers XML, then MS Word, and falls back to PDF
    only when no native-text representation works. It also downloads unique
    advertised images and other media needed for a complete record.

    Args:
        app_num: Application number without slashes (e.g., "14412875")
    """
    try:
        app_num = validate_app_number(str(app_num))
    except ValueError as e:
        return ApiError.validation_error(str(e), "app_num")

    url = f"{config.API_BASE_URL}/api/v1/patent/applications/{app_num}/documents"
    result = await api_client.make_request(url)

    if is_error(result):
        return result

    return check_and_truncate(ResponseEnvelope.from_odp(result))


@mcp.tool(meta=TOOL_META)
async def odp_get_associated_documents(app_num: str) -> Dict[str, Any]:
    """Get published-document metadata (pre-grant publication and grant XML)
    associated with an application.

    USE THIS TOOL WHEN: You need the bulk-data location of the published
    pgpub or grant XML for an application — each entry carries a
    fileLocationURI that odp_download_dataset_file can fetch.

    Args:
        app_num: Application number without slashes (e.g., "14412875")
    """
    try:
        app_num = validate_app_number(str(app_num))
    except ValueError as e:
        return ApiError.validation_error(str(e), "app_num")

    url = f"{config.API_BASE_URL}/api/v1/patent/applications/{app_num}/associated-documents"
    result = await api_client.make_request(url)

    if is_error(result):
        return result

    return check_and_truncate(ResponseEnvelope.from_odp(result))


@mcp.tool(meta=TOOL_META)
async def odp_download_document(
    app_num: str,
    document_id: str,
    preferred_format: str = "AUTO",
) -> Dict[str, Any]:
    """Download the best complete file-wrapper record without redundant formats.

    USE THIS TOOL WHEN: You need to read the actual content of a file
    wrapper document such as an office action, examiner interview summary,
    list of references cited (892 form), claims, specification, or any
    other document listed by odp_get_documents.

    DEFAULT POLICY: XML first, then MS Word, then PDF only when no native
    format works. The selected representation is safely unpacked, every unique
    separately advertised media asset is saved beside it, and redundant
    alternate primary formats are skipped. A failed preferred download
    automatically falls back to the next advertised primary format.

    WORKFLOW: First call odp_get_documents to identify the desired document,
    then call this tool with its document_id. Usually leave preferred_format
    as AUTO. Set XML, MS_WORD, or PDF only when a specific representation is
    useful; the remaining formats still act as fallbacks.

    Args:
        app_num: Application number without slashes (e.g., "18533474")
        document_id: Document identifier from odp_get_documents response
            (e.g., "MM26RN3L138X163")
        preferred_format: AUTO (default), XML, MS_WORD, or PDF.

    Returns:
        Dictionary with file_path, selected_format, record_files,
        asset_file_paths, integrity hashes, and completeness details. Native
        XML and Word paths should be read directly. PDF means no usable
        native-text representation was available or preferred. If any
        advertised asset fails, the tool returns INCOMPLETE_DOCUMENT_RECORD
        with the successfully saved partial record in error details.
    """
    try:
        app_num = validate_app_number(str(app_num))
    except ValueError as e:
        return ApiError.validation_error(str(e), "app_num")

    if not document_id or not document_id.strip():
        return ApiError.validation_error(
            "document_id is required", "document_id"
        )

    document_id = document_id.strip()
    if not re.fullmatch(r"[A-Za-z0-9-]{1,128}", document_id):
        return ApiError.validation_error(
            "document_id must contain only letters, digits, and hyphens",
            "document_id",
        )
    preferred_format = str(preferred_format).strip().upper()
    if preferred_format not in SUPPORTED_PREFERENCES:
        return ApiError.validation_error(
            "preferred_format must be AUTO, XML, MS_WORD, or PDF",
            "preferred_format",
        )

    documents_url = (
        f"{config.API_BASE_URL}/api/v1/patent/applications/{app_num}/documents"
    )
    listing = await api_client.make_request(documents_url)
    if is_error(listing):
        return listing

    document_bag = listing.get("documentBag", [])
    if not isinstance(document_bag, list) or any(
        not isinstance(item, dict) for item in document_bag
    ):
        return ApiError.create(
            "USPTO document listing contained an invalid documentBag",
            error_code="INVALID_UPSTREAM_RESPONSE",
        )

    document = next(
        (
            item
            for item in document_bag
            if item.get("documentIdentifier") == document_id
        ),
        None,
    )
    if document is None:
        return ApiError.not_found("File-wrapper document", document_id)

    advertised_options = document.get("downloadOptionBag", [])
    if not isinstance(advertised_options, list) or any(
        not isinstance(item, dict) for item in advertised_options
    ):
        return ApiError.create(
            "USPTO document listing contained an invalid downloadOptionBag",
            error_code="INVALID_UPSTREAM_RESPONSE",
        )
    try:
        validate_download_options(advertised_options)
    except ValueError as exc:
        return ApiError.create(
            str(exc),
            error_code="INVALID_UPSTREAM_RESPONSE",
        )
    ancillary_options = ancillary_download_options(advertised_options)
    options = rank_download_options(advertised_options, preferred_format)
    primary_is_advertised_asset = not options
    if primary_is_advertised_asset:
        options = ancillary_options
    if not options:
        return ApiError.create(
            f"File-wrapper document {document_id} has no downloadable format",
            error_code="NO_SUPPORTED_FORMAT",
        )
    available_formats = sorted(
        {
            format_name.strip()
            for item in advertised_options
            if isinstance((format_name := item.get("mimeTypeIdentifier")), str)
            and format_name.strip()
        }
    )

    attempts = []
    attempt_errors = []
    for option in options:
        format_name = option["mimeTypeIdentifier"]
        attempts.append(format_name)
        try:
            url = resolve_advertised_download_url(
                option["downloadUrl"],
                config.API_BASE_URL,
                app_num,
                document_id,
            )
        except ValueError as exc:
            attempt_errors.append({"format": format_name, "message": str(exc)})
            continue

        result = await api_client.download_file(url)
        if is_error(result):
            attempt_errors.append(
                {"format": format_name, "message": result.get("message", "download failed")}
            )
            continue

        saved = None
        try:
            saved = save_downloaded_document(
                result["content"],
                format_name,
                option["downloadUrl"],
                config.DOWNLOAD_DIR,
                app_num,
                document_id,
                result.get("content_type") or "application/octet-stream",
            )
            record_files = manifest_for_saved_document(
                saved,
                format_name,
                result.get("content_type") or "application/octet-stream",
            )
        except (KeyError, TypeError, OSError, ValueError) as exc:
            if saved and isinstance(saved.get("record_dir"), str):
                shutil.rmtree(saved["record_dir"], ignore_errors=True)
            attempt_errors.append({"format": format_name, "message": str(exc)})
            continue

        known_hashes = {
            item["sha256"]: item["file_path"] for item in record_files
        }
        asset_errors = []
        attempted_assets = []
        duplicate_assets = []
        asset_options = [
            item
            for item in ancillary_options
            if not (
                primary_is_advertised_asset
                and item.get("downloadUrl") == option.get("downloadUrl")
            )
        ]
        for asset_option in asset_options:
            asset_format = asset_option["mimeTypeIdentifier"].strip()
            attempted_assets.append(asset_format)
            try:
                asset_url = resolve_advertised_download_url(
                    asset_option["downloadUrl"],
                    config.API_BASE_URL,
                    app_num,
                    document_id,
                )
            except ValueError as exc:
                asset_errors.append(
                    {"format": asset_format, "message": str(exc)}
                )
                continue

            asset_result = await api_client.download_file(asset_url)
            if is_error(asset_result):
                asset_errors.append(
                    {
                        "format": asset_format,
                        "message": asset_result.get("message", "download failed"),
                    }
                )
                continue

            try:
                digest = asset_sha256(asset_result["content"])
            except (KeyError, TypeError, ValueError) as exc:
                asset_errors.append(
                    {"format": asset_format, "message": str(exc)}
                )
                continue
            if digest in known_hashes:
                duplicate_assets.append(
                    {
                        "format": asset_format,
                        "download_url": asset_option["downloadUrl"],
                        "duplicate_of": known_hashes[digest],
                    }
                )
                continue

            try:
                validate_record_growth(
                    sum(item["size_bytes"] for item in record_files),
                    asset_result.get("size_bytes", len(asset_result.get("content", b""))),
                )
            except (TypeError, ValueError) as exc:
                asset_errors.append(
                    {"format": asset_format, "message": str(exc)}
                )
                continue

            try:
                persisted = save_unique_asset(
                    asset_result["content"],
                    asset_format,
                    asset_option["downloadUrl"],
                    asset_result.get("content_type") or "application/octet-stream",
                    os.path.dirname(saved["file_path"]),
                    known_hashes,
                )
            except (KeyError, TypeError, OSError, ValueError) as exc:
                asset_errors.append(
                    {"format": asset_format, "message": str(exc)}
                )
                continue
            if persisted["duplicate"]:
                duplicate_assets.append(
                    {
                        "format": asset_format,
                        "download_url": asset_option["downloadUrl"],
                        "duplicate_of": persisted["duplicate_of"],
                    }
                )
            else:
                record_files.append(persisted["manifest"])

        asset_file_paths = [
            item["file_path"] for item in record_files if item["role"] == "asset"
        ]
        record_result = {
            "success": True,
            "complete": not asset_errors,
            "file_path": saved["file_path"],
            "extracted_file_paths": saved["extracted_file_paths"],
            "size_bytes": result["size_bytes"],
            "total_size_bytes": sum(item["size_bytes"] for item in record_files),
            "content_type": result["content_type"],
            "selected_format": format_name,
            "available_formats": available_formats,
            "attempted_formats": attempts,
            "attempted_assets": attempted_assets,
            "fallback_used": len(attempts) > 1,
            "ocr_may_be_required": format_name not in {"XML", "MS_WORD"},
            "record_files": record_files,
            "asset_file_paths": asset_file_paths,
            "skipped_duplicate_count": len(duplicate_assets),
            "duplicate_assets": duplicate_assets,
            "asset_errors": asset_errors,
            "document_id": document_id,
            "application_number": app_num,
        }
        if asset_errors:
            partial_record = dict(record_result)
            partial_record.pop("success")
            return ApiError.create(
                (
                    f"The best primary representation was saved, but one or more "
                    f"advertised assets failed for file-wrapper document {document_id}"
                ),
                error_code="INCOMPLETE_DOCUMENT_RECORD",
                details=partial_record,
            )
        return record_result

    return ApiError.create(
        f"All advertised formats failed for file-wrapper document {document_id}",
        error_code="DOCUMENT_DOWNLOAD_FAILED",
        details={"attempts": attempt_errors},
    )


@mcp.tool(meta=TOOL_META)
async def odp_search_applications(
    query: Optional[str] = None,
    application_number: Optional[str] = None,
    patent_number: Optional[str] = None,
    inventor_name: Optional[str] = None,
    assignee_name: Optional[str] = None,
    cpc_classification: Optional[str] = None,
    publication_category: Optional[str] = None,
    application_status: Optional[str] = None,
    application_type: Optional[str] = None,
    group_art_unit: Optional[Union[str, int]] = None,
    filing_date_from: Optional[str] = None,
    filing_date_to: Optional[str] = None,
    offset: int = 0,
    limit: int = 25,
) -> Dict[str, Any]:
    """Search patent applications in USPTO Open Data Portal.

    USE THIS TOOL WHEN: You need to search applications with filtering
    by applicant metadata, dates, or other criteria not available in PPUBS.

    Supports both simple queries and complex multi-field filtering.
    Uses the ODP POST search API with structured filters and range filters.

    Args:
        query: General search query (free-form text or ODP DSL field:value syntax)
        application_number: Filter by application number (exact match)
        patent_number: Filter by patent number (exact match)
        inventor_name: Filter by inventor name. Preferred format is
            "First Last" (e.g., "Sonata Jodele"). A comma-separated form
            "Last, First" (e.g., "Jodele, Sonata") is auto-normalized to
            "First Last" before querying. Plain "Last First" (no comma)
            cannot be auto-detected and matches nothing. Wildcards work the
            same way as for assignee_name (e.g., "Sonata Jodel*"); a bare
            surname wildcard such as "Jodele*" matches very broadly.
        assignee_name: Filter by the FIRST-named applicant only (applicants
            listed second or later, and later assignees, are not searched).
            Without a wildcard, a multi-word name must match as an exact
            phrase, so spelling variants are missed (e.g., "Children's" vs.
            "Children’s" with a curly apostrophe). With * or ? anywhere in a
            multi-word name, each word is matched separately, in any order
            (e.g., "Cincinnati Children*" also finds both apostrophe forms).
        cpc_classification: Filter by Cooperative Patent Classification symbol
            (e.g., "C12N 15/63" for recombinant DNA vectors, "G06N3/08" for
            neural networks with backpropagation). Input is auto-normalized
            to USPTO's filter-query format, which is whitespace-stripped
            ("C12N15/63"). Note that this differs from the padded format
            USPTO uses in response payloads ("C12N  15/63") — the filter
            API requires the no-space form. Builds a structured filter
            entry against applicationMetaData.cpcClassificationBag.
        publication_category: Filter by publication category. Values are
            exact phrases as stored by USPTO; the most common is
            "Pre-Grant Publications - PGPub". Builds a filter entry against
            applicationMetaData.publicationCategoryBag.
        application_status: Filter by application status description.
            IMPORTANT: Values are case-sensitive exact phrases (e.g.,
            "Non Final Action Mailed", "Patented Case", "Docketed New Case").
            Lowercase or partial phrases match nothing. To discover valid
            values, use the get_status_code tool — the authoritative DSAPI
            status-code dataset has 233 records. Builds a filter entry
            against applicationMetaData.applicationStatusDescriptionText.
        application_type: Filter by application type. Case-insensitive.
            Known values: "Utility", "Design", "Plant", "Reissue",
            "Provisional", "Statutory Invention Registration". Builds a
            filter entry against applicationMetaData.applicationTypeLabelName.
        group_art_unit: Filter by group art unit number (e.g., "1631" for
            molecular biology / microbiology, "2100" for computer
            architecture). Accepts str or int; both are cast to str. Builds
            a filter entry against applicationMetaData.groupArtUnitNumber.
        filing_date_from: Filing date range start (YYYY-MM-DD)
        filing_date_to: Filing date range end (YYYY-MM-DD)
        offset: Starting position (default: 0)
        limit: Max results (default: 25, max: 100)

    Returns:
        Normalized response with matching applications.

        NAME CHECKS: if an inventor_name or assignee_name search finds
        nothing, looser forms of the name (all words in any order, every
        word as a prefix, each word left out in turn) are also searched,
        with your other inputs unchanged. If it finds records but the name
        has an apostrophe, one more search counts records stored under
        other spellings of it (e.g. "CHILDRENS", "Children’s"). Results
        are in name_variants: each form's clause, its count ("total", or
        "missed_by_exact_name"), and up to 5 stored names it matched.
        These are NOT exact matches; check names_found, and rerun a
        clause by putting it in query in place of the name input. Runs on
        the first page only (offset 0).
    """
    try:
        validate_pagination(offset, limit, max_limit=MAX_PAGE_LIMIT)
    except ValueError as e:
        return ApiError.validation_error(str(e))

    # Build filters array for exact-match fields
    filters = []
    if application_number:
        filters.append({
            "name": "applicationNumberText",
            "value": [application_number],
        })
    if patent_number:
        filters.append({
            "name": "applicationMetaData.patentNumber",
            "value": [patent_number],
        })
    if cpc_classification:
        filters.append({
            "name": "applicationMetaData.cpcClassificationBag",
            "value": [_normalize_cpc_classification(cpc_classification)],
        })
    if publication_category:
        filters.append({
            "name": "applicationMetaData.publicationCategoryBag",
            "value": [publication_category],
        })
    if application_status:
        filters.append({
            "name": "applicationMetaData.applicationStatusDescriptionText",
            "value": [application_status],
        })
    if application_type:
        filters.append({
            "name": "applicationMetaData.applicationTypeLabelName",
            "value": [application_type],
        })
    if group_art_unit is not None:
        filters.append({
            "name": "applicationMetaData.groupArtUnitNumber",
            "value": [str(group_art_unit)],
        })

    names = {
        "inventor_name": (
            _normalize_inventor_name(inventor_name) if inventor_name else None
        ),
        "assignee_name": assignee_name,
    }

    def clause_for(input_name: str, expr: str) -> str:
        return f"{_APPLICATION_NAME_FIELDS[input_name]}:{expr}"

    def build_body(
        name_clauses: Dict[str, str], offset: int, limit: int
    ) -> Dict[str, Any]:
        """The POST body, with the free-form query and name clauses ANDed."""
        body: Dict[str, Any] = {
            "pagination": {"offset": offset, "limit": limit},
        }
        q = and_join(query, list(name_clauses.values()))
        if q:
            body["q"] = q
        if filters:
            body["filters"] = filters
        _apply_date_range(
            body, "applicationMetaData.filingDate", filing_date_from, filing_date_to
        )
        return body

    name_clauses = {
        input_name: clause_for(input_name, name_expr(name))
        for input_name, name in names.items()
        if name
    }
    body = build_body(name_clauses, offset, limit)
    url = f"{config.API_BASE_URL}/api/v1/patent/applications/search"
    result = await api_client.make_request(url, method="POST", data=body)
    reply = _search_reply(result, "odp", offset, limit, body)

    async def run(input_name: str, clause: str) -> Dict[str, Any]:
        sample = build_body({**name_clauses, input_name: clause}, 0, NAME_SAMPLE_SIZE)
        sample["fields"] = [_APPLICATION_NAME_SAMPLE_FIELDS[input_name]]
        return await api_client.make_request(url, method="POST", data=sample)

    return await _check_looser_names(
        reply, offset, names, clause_for, run,
        records_in=lambda raw: raw.get("patentFileWrapperDataBag") or [],
        names_in=_application_stored_names,
    )


_APPLICATION_NAME_FIELDS = {
    "inventor_name": "applicationMetaData.inventorBag.inventorNameText",
    "assignee_name": "applicationMetaData.firstApplicantName",
}
_APPLICATION_NAME_SAMPLE_FIELDS = {
    "inventor_name": "applicationMetaData.inventorBag",
    "assignee_name": "applicationMetaData.firstApplicantName",
}


def _application_stored_names(input_name: str, record: Dict[str, Any]) -> List[str]:
    """The stored inventor names or first-applicant name of one application."""
    meta = record.get("applicationMetaData") or {}
    if input_name == "inventor_name":
        return [
            inventor["inventorNameText"]
            for inventor in meta.get("inventorBag") or []
            if inventor.get("inventorNameText")
        ]
    applicant = meta.get("firstApplicantName")
    return [applicant] if applicant else []


@mcp.tool(meta=TOOL_META)
async def odp_search_datasets(
    query: Optional[str] = None,
    offset: int = 0,
    limit: int = 25,
) -> Dict[str, Any]:
    """Search USPTO bulk data products/datasets.

    USE THIS TOOL WHEN: You need to find bulk download datasets
    available from USPTO for large-scale analysis.

    Args:
        query: Search query for dataset names/descriptions
        offset: Starting position (default: 0)
        limit: Max results (default: 25, max: 100)
    """
    try:
        validate_pagination(offset, limit, max_limit=MAX_PAGE_LIMIT)
    except ValueError as e:
        return ApiError.validation_error(str(e))

    params: Dict[str, Any] = {"offset": offset, "limit": limit}
    if query:
        params["searchText"] = query

    query_string = api_client.build_query_string(params)
    url = f"{config.API_BASE_URL}/api/v1/datasets/products/search?{query_string}"

    return await api_client.make_request(url)


@mcp.tool(meta=TOOL_META)
async def odp_get_dataset(product_id: str) -> Dict[str, Any]:
    """Get details of a specific bulk dataset product.

    Args:
        product_id: Dataset product identifier
    """
    url = f"{config.API_BASE_URL}/api/v1/datasets/products/{product_id}"
    result = await api_client.make_request(url)

    if is_error(result):
        return result

    return check_and_truncate(
        ResponseEnvelope.success(results=result, source="odp")
    )


@mcp.tool(meta=TOOL_META)
async def odp_download_dataset_file(file_url: str) -> Dict[str, Any]:
    """Download a bulk dataset product file from USPTO.

    USE THIS TOOL WHEN: You have a file URL from odp_get_dataset or
    odp_get_associated_documents (fileLocationURI / fileDownloadURI) and
    need the actual file — e.g., the published grant XML or a bulk archive.

    WARNING: Many bulk products are multi-gigabyte archives. Check the
    file size in the dataset listing before downloading; per-application
    XML files (from odp_get_associated_documents) are small and safe.

    Args:
        file_url: Full file URL under
            https://api.uspto.gov/api/v1/datasets/products/files/...

    Returns:
        Dictionary with file_path to the saved file on success.
    """
    import os

    dataset_files_prefix = f"{config.API_BASE_URL}/api/v1/datasets/products/files/"
    if not file_url or not file_url.startswith(dataset_files_prefix):
        return ApiError.validation_error(
            f"file_url must start with {dataset_files_prefix}", "file_url"
        )

    result = await api_client.download_file(file_url)

    if is_error(result):
        return result

    download_dir = config.DOWNLOAD_DIR
    os.makedirs(download_dir, exist_ok=True)

    filename = os.path.basename(file_url.split("?")[0])
    file_path = os.path.join(download_dir, filename)

    with open(file_path, "wb") as f:
        f.write(result["content"])

    return {
        "success": True,
        "file_path": file_path,
        "size_bytes": result["size_bytes"],
        "content_type": result["content_type"],
        "file_url": file_url,
    }


@mcp.tool(meta=TOOL_META)
async def odp_search_petition_decisions(
    query: Optional[str] = None,
    app_num: Optional[str] = None,
    decision: Optional[str] = None,
    decision_date_from: Optional[str] = None,
    decision_date_to: Optional[str] = None,
    sort_order: str = "desc",
    offset: int = 0,
    limit: int = 25,
) -> Dict[str, Any]:
    """Search USPTO petition decisions (applications filed since 2001).

    USE THIS TOOL WHEN: You need decisions on petitions filed during
    prosecution — petitions to revive, to invoke supervisory authority,
    to make special, to accept late maintenance fees, etc. Each record
    includes the petition type, outcome, deciding office, dates, the
    application it belongs to, cited rules and statutes, and the OCR text
    of the decision letter (ocrSearchText).

    Args:
        query: Free-form query (searches the decision letter text too) or
            ODP DSL field:value syntax (e.g.,
            "finalDecidingOfficeName:\"OFFICE OF PETITIONS\"")
        app_num: Filter by application number (builds an
            applicationNumberText:<value> clause)
        decision: Filter by outcome. Values: "GRANTED", "DISMISSED",
            "DENIED", "GRANTED-IN-PART". Comma-separate to match any of
            several (e.g., "DENIED,DISMISSED"). Builds a filter on
            decidedPetitionTypeCodeDescriptionText.
        decision_date_from: Decision date range start (YYYY-MM-DD)
        decision_date_to: Decision date range end (YYYY-MM-DD)
        sort_order: Sort by decision date, "desc" (newest first, default)
            or "asc"
        offset: Starting position (default: 0)
        limit: Max results (default: 25, max: 100)
    """
    try:
        validate_pagination(offset, limit, max_limit=MAX_PAGE_LIMIT)
        sort = _sort_clause("decisionDate", sort_order)
    except ValueError as e:
        return ApiError.validation_error(str(e))

    if app_num:
        try:
            app_num = validate_app_number(str(app_num))
        except ValueError as e:
            return ApiError.validation_error(str(e), "app_num")

    body: Dict[str, Any] = {
        "pagination": {"offset": offset, "limit": limit},
        "sort": sort,
    }
    q = and_join(
        query, [f"applicationNumberText:{app_num}"] if app_num else []
    )
    if q:
        body["q"] = q

    decisions = [d.upper() for d in _split_values(decision)]
    if decisions:
        body["filters"] = [{
            "name": "decidedPetitionTypeCodeDescriptionText",
            "value": decisions,
        }]

    _apply_date_range(body, "decisionDate", decision_date_from, decision_date_to)

    url = f"{config.API_BASE_URL}/api/v1/petition/decisions/search"
    result = await api_client.make_request(url, method="POST", data=body)

    return _search_reply(result, "odp", offset, limit, body)


@mcp.tool(meta=TOOL_META)
async def odp_get_petition_decision(record_id: str) -> Dict[str, Any]:
    """Get one final petition decision by its record identifier.

    Args:
        record_id: petitionDecisionRecordIdentifier from
            odp_search_petition_decisions (a UUID-style string)
    """
    if not record_id or not record_id.strip():
        return ApiError.validation_error("record_id is required", "record_id")

    record_id = record_id.strip()
    url = f"{config.API_BASE_URL}/api/v1/petition/decisions/{record_id}"
    result = await api_client.make_request(url)

    if is_error(result):
        return result

    return check_and_truncate(ResponseEnvelope.from_odp(result))


# =====================================================================
# ODP Office Actions - examiner letters, 2007 to present
# =====================================================================

@mcp.tool(meta=TOOL_META)
async def odp_search_office_actions(
    query: Optional[str] = None,
    app_num: Optional[str] = None,
    patent_number: Optional[str] = None,
    document_code: Optional[str] = None,
    rejection_type: Optional[str] = None,
    group_art_unit: Optional[Union[str, int]] = None,
    submission_date_from: Optional[str] = None,
    submission_date_to: Optional[str] = None,
    sort_order: str = "desc",
    offset: int = 0,
    limit: int = 25,
) -> Dict[str, Any]:
    """Search USPTO office actions (examiner letters) in the Open Data Portal.

    USE THIS TOOL WHEN: You need office actions from 2020 onward, or need
    to search office actions by anything other than application number —
    rejection type, art unit, document type, date range, or words in the
    letter. Covers ~20M office actions mailed 2007 to present, updated
    continuously. (dsapi_search_office_actions covers only data through
    early 2020 and searches by application number only.)

    Each record has documentCode, submissionDate, applicationNumberText,
    patentNumber, groupArtUnitNumber, inventionTitle, rejectionTypeBag, and
    officeActionRecordIdentifier. officeActionText is CUT TO 500
    CHARACTERS here; pass the record identifier to
    odp_get_office_action_text for the complete letter.

    Args:
        query: Free-text or Lucene query across all fields, including the
            letter text (e.g., "obviousness AND Alice", or
            "documentCode:CTNF AND groupArtUnitNumber:1631")
        app_num: Filter by application number (exact match)
        patent_number: Filter by patent number (exact match)
        document_code: Filter by document type code. Common values:
            "CTNF" (non-final rejection), "CTFR" (final rejection),
            "NOA" (notice of allowance), "CTRS" (restriction requirement),
            "CTAV" (advisory action), "CTEQ" (Ex parte Quayle action).
            Comma-separate to match any of several (e.g., "CTNF,CTFR").
        rejection_type: Filter by rejection cited in the letter. Values:
            "101", "102", "103", "112", "DoublePatent", "Other".
            Comma-separate to match any of several (e.g., "102,103").
        group_art_unit: Filter by group art unit number (e.g., "1631")
        submission_date_from: Mail date range start (YYYY-MM-DD)
        submission_date_to: Mail date range end (YYYY-MM-DD)
        sort_order: Sort by mail date, "desc" (newest first, default)
            or "asc"
        offset: Starting position (default: 0)
        limit: Max results (default: 25, max: 100)

    Returns:
        Normalized response with matching office actions.
    """
    try:
        validate_pagination(offset, limit, max_limit=MAX_PAGE_LIMIT)
        sort = _sort_clause("submissionDate", sort_order)
    except ValueError as e:
        return ApiError.validation_error(str(e))

    body: Dict[str, Any] = {
        "pagination": {"offset": offset, "limit": limit},
        "sort": sort,
    }
    if query:
        body["q"] = query

    filters = []
    if app_num:
        try:
            filters.append({
                "name": "applicationNumberText",
                "value": [validate_app_number(str(app_num))],
            })
        except ValueError as e:
            return ApiError.validation_error(str(e), "app_num")
    if patent_number:
        try:
            filters.append({
                "name": "patentNumber",
                "value": [validate_patent_number(str(patent_number))],
            })
        except ValueError as e:
            return ApiError.validation_error(str(e), "patent_number")
    for name, value in (
        ("documentCode", document_code),
        ("rejectionTypeBag", rejection_type),
        ("groupArtUnitNumber", group_art_unit),
    ):
        values = _split_values(value)
        if values:
            filters.append({"name": name, "value": values})
    if filters:
        body["filters"] = filters

    _apply_date_range(
        body, "submissionDate", submission_date_from, submission_date_to
    )

    url = f"{config.API_BASE_URL}/api/v1/patent/office-action/search"
    result = await api_client.make_request(url, method="POST", data=body)

    return _search_reply(result, "odp", offset, limit, body)


@mcp.tool(meta=TOOL_META)
async def odp_get_office_action(record_id: str) -> Dict[str, Any]:
    """Get one office action's details by its record identifier.

    Returns the same fields as odp_search_office_actions, with
    officeActionText cut to 500 characters. For the complete letter use
    odp_get_office_action_text.

    Args:
        record_id: officeActionRecordIdentifier from
            odp_search_office_actions (a 32-character hex string)
    """
    try:
        record_id = validate_record_id(record_id)
    except ValueError as e:
        return ApiError.validation_error(str(e), "record_id")

    url = f"{config.API_BASE_URL}/api/v1/patent/office-action/{record_id}"
    result = await api_client.make_request(url)

    if is_error(result):
        return result

    return check_and_truncate(ResponseEnvelope.from_odp(result))


@mcp.tool(meta=TOOL_META)
async def odp_get_office_action_text(record_id: str) -> Dict[str, Any]:
    """Get the complete text of one office action.

    USE THIS TOOL WHEN: You need the examiner's full reasoning — the
    rejections, cited references, and claim-by-claim analysis. Search
    results and odp_get_office_action stop at 500 characters.

    Long letters exceed the response budget; the full text is then saved
    to disk and the response gives its file_path.

    Args:
        record_id: officeActionRecordIdentifier from
            odp_search_office_actions (a 32-character hex string)

    Returns:
        Response whose results hold officeActionRecordIdentifier and
        officeActionText (the full letter as plain text).
    """
    try:
        record_id = validate_record_id(record_id)
    except ValueError as e:
        return ApiError.validation_error(str(e), "record_id")

    url = (
        f"{config.API_BASE_URL}/api/v1/patent/office-action/"
        f"{record_id}/download/officeActionText"
    )
    result = await api_client.download_file(url)

    if is_error(result):
        return result

    text = result["content"].decode("utf-8", errors="replace")
    return check_and_truncate(ResponseEnvelope.success(
        results={
            "officeActionRecordIdentifier": record_id,
            "officeActionText": text,
        },
        source="odp",
        count=1,
        total=1,
    ))


# =====================================================================
# PTAB Tools - Patent Trial and Appeal Board
# =====================================================================

@mcp.tool(meta=TOOL_META)
async def ptab_search_proceedings(
    query: Optional[str] = None,
    trial_type: Optional[str] = None,
    patent_number: Optional[str] = None,
    party_name: Optional[str] = None,
    filing_date_from: Optional[str] = None,
    filing_date_to: Optional[str] = None,
    status: Optional[str] = None,
    offset: int = 0,
    limit: int = 25,
) -> Dict[str, Any]:
    """Search PTAB trial proceedings (IPR, PGR, CBM, derivation).

    USE THIS TOOL WHEN: You need to find patent validity challenges at
    the Patent Trial and Appeal Board.

    Trial types:
    - IPR: Inter Partes Review (most common, based on patents/publications)
    - PGR: Post-Grant Review (broader grounds, within 9 months of grant)
    - CBM: Covered Business Method (for financial method patents, sunsetted)
    - DER: Derivation proceedings

    Args:
        query: Free-form query or field:value clauses (ODP DSL)
        trial_type: Type of trial (IPR, PGR, CBM, DER)
        patent_number: Patent number being challenged
        party_name: Real-party-in-interest name, matched against
            petitioner or patent owner. A multi-word name without * or ?
            must match as an exact phrase; with * or ? each word is matched
            separately (e.g., "Samsung Elec*")
        filing_date_from: Petition filing date range start (YYYY-MM-DD)
        filing_date_to: Petition filing date range end (YYYY-MM-DD)
        status: Proceeding status (e.g., Pending, Instituted, Terminated,
            Final Written Decision)
        offset: Starting position (default: 0)
        limit: Max results (default: 25, max: 100)

    Returns:
        Normalized response with matching proceedings.

        NAME CHECKS: if a party_name search finds nothing, or the name has
        an apostrophe, looser forms of the name are also searched, exactly
        as described for odp_search_applications; results are in
        name_variants. They are NOT exact matches; check names_found.
    """
    try:
        validate_pagination(offset, limit, max_limit=MAX_PAGE_LIMIT)
    except ValueError as e:
        return ApiError.validation_error(str(e))

    if trial_type and trial_type not in PTABTrialTypes.ALL:
        return ApiError.validation_error(
            f"Invalid trial type. Must be one of: {', '.join(PTABTrialTypes.ALL)}",
            "trial_type"
        )

    result = await ptab_client.search_proceedings(
        query=query,
        trial_type=trial_type,
        patent_number=patent_number,
        party_name=party_name,
        filing_date_from=filing_date_from,
        filing_date_to=filing_date_to,
        status=status,
        offset=offset,
        limit=limit,
    )
    reply = _search_reply(result, "ptab", offset, limit, result.get("query_sent", {}))

    async def run(_input_name: str, clause: str) -> Dict[str, Any]:
        return await ptab_client.search_proceedings(
            query=query,
            trial_type=trial_type,
            patent_number=patent_number,
            filing_date_from=filing_date_from,
            filing_date_to=filing_date_to,
            status=status,
            offset=0,
            limit=NAME_SAMPLE_SIZE,
            party_clause=clause,
            fields=",".join(PARTY_NAME_FIELDS),
        )

    return await _check_looser_names(
        reply, offset, {"party_name": party_name},
        clause_for=lambda _input_name, expr: party_clause_for(expr),
        run=run,
        records_in=lambda raw: raw.get("patentTrialProceedingDataBag") or [],
        names_in=_party_stored_names,
    )


def _party_stored_names(_input_name: str, record: Dict[str, Any]) -> List[str]:
    """The stored petitioner and patent-owner names of one trial."""
    names = []
    for side in ("regularPetitionerData", "patentOwnerData"):
        name = (record.get(side) or {}).get("realPartyInInterestName")
        if name:
            names.append(name)
    return names


@mcp.tool(meta=TOOL_META)
async def ptab_get_proceeding(proceeding_number: str) -> Dict[str, Any]:
    """Get details of a specific PTAB proceeding.

    Args:
        proceeding_number: Proceeding number (e.g., "IPR2023-00001")

    Returns:
        Proceeding details including parties, patent, status, and dates.
    """
    return await ptab_client.get_proceeding(proceeding_number)


@mcp.tool(meta=TOOL_META)
async def ptab_search_decisions(
    query: Optional[str] = None,
    decision_type: Optional[str] = None,
    proceeding_number: Optional[str] = None,
    patent_number: Optional[str] = None,
    decision_date_from: Optional[str] = None,
    decision_date_to: Optional[str] = None,
    offset: int = 0,
    limit: int = 25,
) -> Dict[str, Any]:
    """Search PTAB trial decisions.

    USE THIS TOOL WHEN: You need to find institution decisions, final
    written decisions, or termination orders.

    Args:
        query: Free-form query or field:value clauses (ODP DSL)
        decision_type: Decision type prefix (institution, final,
            termination) matched against the document type description
        proceeding_number: Filter by trial number (e.g., IPR2023-00037)
        patent_number: Filter by patent number
        decision_date_from: Decision filing date range start (YYYY-MM-DD)
        decision_date_to: Decision filing date range end (YYYY-MM-DD)
        offset: Starting position (default: 0)
        limit: Max results (default: 25, max: 100)
    """
    try:
        validate_pagination(offset, limit, max_limit=MAX_PAGE_LIMIT)
    except ValueError as e:
        return ApiError.validation_error(str(e))

    result = await ptab_client.search_decisions(
        query=query,
        decision_type=decision_type,
        proceeding_number=proceeding_number,
        patent_number=patent_number,
        decision_date_from=decision_date_from,
        decision_date_to=decision_date_to,
        offset=offset,
        limit=limit,
    )

    return _search_reply(result, "ptab", offset, limit, result.get("query_sent", {}))


@mcp.tool(meta=TOOL_META)
async def ptab_get_decision(decision_id: str) -> Dict[str, Any]:
    """Get details of a specific PTAB decision.

    Args:
        decision_id: Decision identifier
    """
    return await ptab_client.get_decision(decision_id)


@mcp.tool(meta=TOOL_META)
async def ptab_search_trial_documents(
    query: Optional[str] = None,
    proceeding_number: Optional[str] = None,
    offset: int = 0,
    limit: int = 25,
) -> Dict[str, Any]:
    """Search documents filed in PTAB trial proceedings (petitions, motions,
    exhibits, orders).

    USE THIS TOOL WHEN: You need the paper trail of a PTAB trial — what was
    filed, by whom, and when. Each record includes a fileDownloadURI.

    Args:
        query: Free-form query or ODP DSL field:value syntax
        proceeding_number: Filter by trial number (e.g., "IPR2023-00037")
        offset: Starting position (default: 0)
        limit: Max results (default: 25, max: 100)
    """
    try:
        validate_pagination(offset, limit, max_limit=MAX_PAGE_LIMIT)
    except ValueError as e:
        return ApiError.validation_error(str(e))

    result = await ptab_client.search_documents(
        query=query,
        proceeding_number=proceeding_number,
        offset=offset,
        limit=limit,
    )

    return _search_reply(result, "ptab", offset, limit, result.get("query_sent", {}))


# Default page for ptab_get_proceeding_documents: the most rows a reply
# keeps inline (truncate_response's max_results), so a default page is
# never cut, with its tail left only in a file on disk.
PROCEEDING_DOCUMENTS_PAGE = 20


@mcp.tool(meta=TOOL_META)
async def ptab_get_proceeding_documents(
    proceeding_number: str,
    offset: int = 0,
    limit: int = PROCEEDING_DOCUMENTS_PAGE,
) -> Dict[str, Any]:
    """Get the documents filed in one PTAB proceeding, one page at a time.

    USPTO returns every document of the proceeding at once (a long trial
    has 100 or more); this tool hands them back a page at a time. When
    has_more is true, call again with offset set to offset + limit.

    Args:
        proceeding_number: Proceeding number (e.g., "IPR2023-00037")
        offset: Starting position (default: 0)
        limit: Max documents to return (default: 20, max: 100). A reply
            shows at most 20 rows inline, so a larger page keeps the rest
            only in the file named by _oversized_file.
    """
    if not proceeding_number or not proceeding_number.strip():
        return ApiError.validation_error(
            "proceeding_number is required", "proceeding_number"
        )
    try:
        validate_pagination(offset, limit, max_limit=MAX_PAGE_LIMIT)
    except ValueError as e:
        return ApiError.validation_error(str(e))

    result = await ptab_client.get_proceeding_documents(proceeding_number.strip())

    if is_error(result):
        return result

    envelope = ResponseEnvelope.from_ptab(result)
    return check_and_truncate(page_rows(envelope, offset, limit))


@mcp.tool(meta=TOOL_META)
async def ptab_search_appeal_decisions(
    query: Optional[str] = None,
    appeal_number: Optional[str] = None,
    app_num: Optional[str] = None,
    offset: int = 0,
    limit: int = 25,
) -> Dict[str, Any]:
    """Search PTAB ex parte appeal decisions (appeals from examiner
    rejections, distinct from IPR/PGR trials).

    USE THIS TOOL WHEN: You need Board decisions on ex parte appeals —
    e.g., how often an examiner or art unit is affirmed/reversed, or the
    outcome of a specific application's appeal.

    Args:
        query: Free-form query or ODP DSL field:value syntax
        appeal_number: Filter by appeal number (e.g., "2026002664")
        app_num: Filter by application number
        offset: Starting position (default: 0)
        limit: Max results (default: 25, max: 100)
    """
    try:
        validate_pagination(offset, limit, max_limit=MAX_PAGE_LIMIT)
    except ValueError as e:
        return ApiError.validation_error(str(e))

    if app_num:
        try:
            app_num = validate_app_number(str(app_num))
        except ValueError as e:
            return ApiError.validation_error(str(e), "app_num")

    result = await ptab_client.search_appeal_decisions(
        query=query,
        appeal_number=appeal_number,
        app_num=app_num,
        offset=offset,
        limit=limit,
    )

    return _search_reply(result, "ptab", offset, limit, result.get("query_sent", {}))


@mcp.tool(meta=TOOL_META)
async def ptab_get_appeal_decisions(appeal_number: str) -> Dict[str, Any]:
    """Get decisions for one PTAB ex parte appeal.

    Args:
        appeal_number: Appeal number (e.g., "2026002664")
    """
    if not appeal_number or not appeal_number.strip():
        return ApiError.validation_error(
            "appeal_number is required", "appeal_number"
        )

    result = await ptab_client.get_appeal_decisions(appeal_number.strip())

    if is_error(result):
        return result

    return check_and_truncate(ResponseEnvelope.from_ptab(result))


@mcp.tool(meta=TOOL_META)
async def ptab_search_interference_decisions(
    query: Optional[str] = None,
    interference_number: Optional[str] = None,
    offset: int = 0,
    limit: int = 25,
) -> Dict[str, Any]:
    """Search PTAB interference decisions (priority contests between
    parties claiming the same invention, pre-AIA).

    USE THIS TOOL WHEN: You need decisions from patent interference
    proceedings — mostly historical (pre-2013 filings) but still cited in
    priority disputes.

    Args:
        query: Free-form query or ODP DSL field:value syntax
        interference_number: Filter by interference number (e.g., "106130")
        offset: Starting position (default: 0)
        limit: Max results (default: 25, max: 100)
    """
    try:
        validate_pagination(offset, limit, max_limit=MAX_PAGE_LIMIT)
    except ValueError as e:
        return ApiError.validation_error(str(e))

    result = await ptab_client.search_interference_decisions(
        query=query,
        interference_number=interference_number,
        offset=offset,
        limit=limit,
    )

    return _search_reply(result, "ptab", offset, limit, result.get("query_sent", {}))


@mcp.tool(meta=TOOL_META)
async def ptab_get_interference_decisions(interference_number: str) -> Dict[str, Any]:
    """Get decisions for one PTAB interference.

    Args:
        interference_number: Interference number (e.g., "106130")
    """
    if not interference_number or not interference_number.strip():
        return ApiError.validation_error(
            "interference_number is required", "interference_number"
        )

    result = await ptab_client.get_interference_decisions(interference_number.strip())

    if is_error(result):
        return result

    return check_and_truncate(ResponseEnvelope.from_ptab(result))


# =====================================================================
# DSAPI Tools — USPTO Data Set API (api.uspto.gov)
# =====================================================================

@mcp.tool(meta=TOOL_META)
async def dsapi_search_enriched_citations(
    patent_app_number: str,
    rows: int = 25,
) -> Dict[str, Any]:
    """Search enriched cited reference metadata for a patent application.

    USE THIS TOOL WHEN: You need citation details from office actions for a
    specific application, including who cited it (examiner vs applicant),
    citation category codes, and passage locations.

    Data source: USPTO DSAPI enriched_cited_reference_metadata/v3
    (43.6M records, last updated 2024-07).

    Fields include: officeActionDate, citedDocumentIdentifier, kindCode,
    countryCode, inventorNameText, citationCategoryCode, passageLocationText,
    examinerCitedReferenceIndicator, applicantCitedExaminerReferenceIndicator,
    nplIndicator, qualitySummaryText, groupArtUnitNumber, techCenter.

    Args:
        patent_app_number: Patent application number (digits only, e.g., "16123456")
        rows: Maximum results to return (default: 25, max: 100)

    Returns:
        DSAPI response with matching enriched citation records.
    """
    try:
        patent_app_number = validate_app_number(patent_app_number)
    except ValueError as e:
        return ApiError.validation_error(str(e), "patent_app_number")

    criteria = f'patentApplicationNumber:"{patent_app_number}"'
    result = await dsapi_client.search(
        dataset="enriched_cited_reference_metadata",
        version="v3",
        criteria=criteria,
        rows=rows,
    )
    return result if is_error(result) else check_and_truncate(result)


@mcp.tool(meta=TOOL_META)
async def dsapi_get_citation_details(
    criteria: str,
    start: int = 0,
    rows: int = 25,
) -> Dict[str, Any]:
    """Advanced search of enriched cited reference metadata using Lucene syntax.

    USE THIS TOOL WHEN: You need flexible queries across enriched citation data,
    e.g., searching by cited document identifier, tech center, work group,
    or combining multiple field conditions.

    Data source: USPTO DSAPI enriched_cited_reference_metadata/v3
    (43.6M records, last updated 2024-07).

    IMPORTANT: The citedDocumentIdentifier field uses formatted patent numbers
    with spaces, commas, and kind codes (e.g., "US 7,725,375 B2"), NOT raw
    numbers. Use wildcards for partial matching: citedDocumentIdentifier:"US 7,725*"

    Example queries:
    - citedDocumentIdentifier:"US 7,725,375*" — find all citations of a specific patent
    - techCenter:"2100" — all citations from tech center 2100
    - examinerCitedReferenceIndicator:"true" AND countryCode:"US"

    Args:
        criteria: Lucene query string (e.g., 'citedDocumentIdentifier:"US 7,725,375*"')
        start: Pagination offset (default: 0)
        rows: Maximum results to return (default: 25, max: 100)

    Returns:
        DSAPI response with matching enriched citation records.
    """
    result = await dsapi_client.search(
        dataset="enriched_cited_reference_metadata",
        version="v3",
        criteria=criteria,
        start=start,
        rows=rows,
    )
    return result if is_error(result) else check_and_truncate(result)


@mcp.tool(meta=TOOL_META)
async def dsapi_search_litigation(
    criteria: str,
    start: int = 0,
    rows: int = 25,
) -> Dict[str, Any]:
    """Search USPTO patent litigation cases using Lucene query syntax.

    USE THIS TOOL WHEN: You need to find patent litigation cases by case name,
    court, parties, or any other field. Covers federal district court cases.

    Data source: USPTO DSAPI oce_patent_litigation_cases/v1
    (74.6K records, last updated 2021-10).

    Fields include: case_name, case_number, court_name, assigned_to,
    date_filed, date_closd, settlement, jury_demand, case_cause,
    jurisdictional_basis, pacer_id, related_case, lead_case.

    Example queries:
    - case_name:"Apple" — cases with Apple in the name
    - court_name:"Delaware" — cases in Delaware courts
    - settlement:"true" — cases that settled

    Args:
        criteria: Lucene query string
        start: Pagination offset (default: 0)
        rows: Maximum results to return (default: 25, max: 100)

    Returns:
        DSAPI response with matching litigation case records.
    """
    result = await dsapi_client.search(
        dataset="oce_patent_litigation_cases",
        version="v1",
        criteria=criteria,
        start=start,
        rows=rows,
    )
    return result if is_error(result) else check_and_truncate(result)


@mcp.tool(meta=TOOL_META)
async def dsapi_get_patent_litigation(
    patent_number: str,
    rows: int = 25,
) -> Dict[str, Any]:
    """Search litigation cases involving a specific patent number.

    USE THIS TOOL WHEN: You need to find all litigation cases where a
    specific patent was asserted or challenged in federal court.

    KNOWN LIMITATION: The litigation dataset has no patent_number field.
    This tool searches case_name and case_cause for the patent number string,
    which is a heuristic — it may return no results even if litigation exists.
    For more reliable results, look up the patent's assignee first and use
    dsapi_search_litigation with case_name:"<assignee name>".

    Data source: USPTO DSAPI oce_patent_litigation_cases/v1
    (74.6K records, last updated 2021-10).

    Args:
        patent_number: Patent number to search for (e.g., "7654321")
        rows: Maximum results to return (default: 25, max: 100)

    Returns:
        DSAPI response with matching litigation case records.
    """
    try:
        patent_number = validate_patent_number(patent_number)
    except ValueError as e:
        return ApiError.validation_error(str(e), "patent_number")

    criteria = f'case_name:"{patent_number}" OR case_cause:"{patent_number}"'
    result = await dsapi_client.search(
        dataset="oce_patent_litigation_cases",
        version="v1",
        criteria=criteria,
        rows=rows,
    )
    return result if is_error(result) else check_and_truncate(result)


@mcp.tool(meta=TOOL_META)
async def dsapi_search_rejections(
    patent_app_number: str,
    rows: int = 25,
) -> Dict[str, Any]:
    """Search office action rejections for a patent application.

    USE THIS TOOL WHEN: You need to understand what rejections an application
    received during prosecution, including 101/102/103/112 rejections and
    subject matter eligibility indicators (Alice, Bilski, Mayo, Myriad).

    Data source: USPTO DSAPI oa_rejections/v2
    (87.0M records, last updated 2021-05).

    Key fields:
    - hasRej101, hasRej102, hasRej103, hasRej112, hasRejDP — rejection type flags
    - aliceIndicator, bilskiIndicator, mayoIndicator, myriadIndicator — SME indicators
    - legalSectionCode — statutory section of the rejection
    - claimNumberArrayDocument — affected claims
    - allowedClaimIndicator — whether the claim was ultimately allowed
    - actionTypeCategory — type of office action (e.g., Non-Final, Final)

    Args:
        patent_app_number: Patent application number (digits only, e.g., "16123456")
        rows: Maximum results to return (default: 25, max: 100)

    Returns:
        DSAPI response with rejection records for the application.
    """
    try:
        patent_app_number = validate_app_number(patent_app_number)
    except ValueError as e:
        return ApiError.validation_error(str(e), "patent_app_number")

    criteria = f'patentApplicationNumber:"{patent_app_number}"'
    result = await dsapi_client.search(
        dataset="oa_rejections",
        version="v2",
        criteria=criteria,
        rows=rows,
    )
    return result if is_error(result) else check_and_truncate(result)


@mcp.tool(meta=TOOL_META)
async def dsapi_search_oa_citations(
    patent_app_number: str,
    rows: int = 25,
) -> Dict[str, Any]:
    """Search office action citations for a patent application.

    USE THIS TOOL WHEN: You need to find what references were cited in
    office actions during prosecution of a specific application, including
    whether the citation was by the examiner or applicant and under which
    legal section.

    Data source: USPTO DSAPI oa_citations/v2
    (132.8M records, last updated 2019-06).

    Fields include: referenceIdentifier, parsedReferenceIdentifier,
    legalSectionCode, actionTypeCategory, examinerCitedReferenceIndicator,
    applicantCitedExaminerReferenceIndicator, officeActionCitationReferenceIndicator,
    groupArtUnitNumber, techCenter, paragraphNumber.

    Args:
        patent_app_number: Patent application number (digits only, e.g., "16123456")
        rows: Maximum results to return (default: 25, max: 100)

    Returns:
        DSAPI response with office action citation records.
    """
    try:
        patent_app_number = validate_app_number(patent_app_number)
    except ValueError as e:
        return ApiError.validation_error(str(e), "patent_app_number")

    criteria = f'patentApplicationNumber:"{patent_app_number}"'
    result = await dsapi_client.search(
        dataset="oa_citations",
        version="v2",
        criteria=criteria,
        rows=rows,
    )
    return result if is_error(result) else check_and_truncate(result)


@mcp.tool(meta=TOOL_META)
async def dsapi_search_office_actions(
    patent_app_number: str,
    rows: int = 5,
) -> Dict[str, Any]:
    """Search full office action text for a patent application.

    USE THIS TOOL WHEN: You need the actual text content of office actions,
    including section-level rejection text (101, 102, 103, 112), claim
    analysis, citation details, and examiner reasoning, for letters mailed
    before 2020-03. For anything newer, or to search by rejection type,
    art unit, or date, use odp_search_office_actions and
    odp_get_office_action_text instead.

    CAUTION: Records are large (full text). Default limit is 5 to avoid
    oversized responses. Increase rows only if needed.

    Data source: USPTO DSAPI oa_actions/v1
    (19.1M records, last updated 2020-03).

    Key fields include: bodyText, inventionTitle, patentNumber,
    submissionDate, groupArtUnitNumber, techCenter, examinerEmployeeNumber,
    inventionSubjectMatterCategory, sections.section101RejectionText,
    sections.section102RejectionText, sections.section103RejectionText,
    sections.section112RejectionText, sections.summaryText,
    sections.detailCitationText, applicationStatusNumber.

    Args:
        patent_app_number: Patent application number (digits only, e.g., "16123456")
        rows: Maximum results to return (default: 5, max: 100; keep small — records are large)

    Returns:
        DSAPI response with full office action text records.
    """
    try:
        patent_app_number = validate_app_number(patent_app_number)
    except ValueError as e:
        return ApiError.validation_error(str(e), "patent_app_number")

    criteria = f'patentApplicationNumber:"{patent_app_number}"'
    result = await dsapi_client.search(
        dataset="oa_actions",
        version="v1",
        criteria=criteria,
        rows=rows,
    )

    if is_error(result):
        return result

    # DSAPI shape: {"response": {"start", "numFound", "docs": [...]}}
    inner = result.get("response", {}) if isinstance(result, dict) else {}
    docs = inner.get("docs", []) if isinstance(inner, dict) else []
    total = inner.get("numFound", len(docs)) if isinstance(inner, dict) else len(docs)

    return check_and_truncate(
        ResponseEnvelope.success(
            results=docs,
            source="dsapi",
            count=len(docs),
            total=total,
            limit=rows,
        )
    )


@mcp.tool(meta=TOOL_META)
async def dsapi_lookup_status_code(
    status_code: str,
) -> Dict[str, Any]:
    """Look up a USPTO patent examination status code description.

    USE THIS TOOL WHEN: You encounter a numeric status code in application
    data and need to understand what examination stage or disposition it
    represents.

    Data source: USPTO DSAPI oce_patent_examination_status_codes/v1
    (233 records, last updated 2018-02).

    Fields: appl_status_code, status_description.

    Args:
        status_code: Status code number to look up (e.g., "30", "150")

    Returns:
        DSAPI response with the status code description.
    """
    try:
        status_code = validate_status_code(status_code)
    except ValueError as e:
        return ApiError.validation_error(str(e), "status_code")

    criteria = f'appl_status_code:"{status_code}"'
    return await dsapi_client.search(
        dataset="oce_patent_examination_status_codes",
        version="v1",
        criteria=criteria,
        rows=5,
    )


@mcp.tool(meta=TOOL_META)
async def dsapi_list_status_codes(
    criteria: str = "*:*",
    rows: int = 50,
) -> Dict[str, Any]:
    """List or search USPTO patent examination status codes.

    USE THIS TOOL WHEN: You need to browse available status codes or search
    for status codes by description text.

    Data source: USPTO DSAPI oce_patent_examination_status_codes/v1
    (233 records, last updated 2018-02).

    Example queries:
    - "*:*" — list all status codes (default)
    - status_description:"abandoned" — codes related to abandonment
    - status_description:"patent" — codes related to patent grants

    Args:
        criteria: Lucene query string (default: "*:*" for all)
        rows: Maximum results to return (default: 50, max: 100)

    Returns:
        DSAPI response with matching status code records.
    """
    result = await dsapi_client.search(
        dataset="oce_patent_examination_status_codes",
        version="v1",
        criteria=criteria,
        rows=rows,
    )
    return result if is_error(result) else check_and_truncate(result)


# =====================================================================
# Main entry point
# =====================================================================

def main():
    """Initialize and run the server with stdio transport."""
    logger.info("Starting USPTO Patent MCP server with stdio transport")
    mcp.run(transport='stdio')


if __name__ == "__main__":
    main()
