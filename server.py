#!/usr/bin/env python3
"""
Zotero MCP Server — Medical Research Edition

Connects Claude to your Zotero library via the Zotero Web API.
Supports searching, browsing collections, retrieving full item details,
formatted citations, and tag-based filtering.

Environment variables:
    ZOTERO_API_KEY   — Your Zotero API key
    ZOTERO_USER_ID   — Your Zotero user ID
"""

import io
import json
import os
import sys
from enum import Enum
from typing import Any, Dict, List, Optional

import httpx
import pymupdf
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, Field, field_validator

# ── Constants ────────────────────────────────────────────────────────────────

ZOTERO_API_BASE = "https://api.zotero.org"
ZOTERO_API_KEY  = os.environ.get("ZOTERO_API_KEY", "")
ZOTERO_USER_ID  = os.environ.get("ZOTERO_USER_ID", "")

if not ZOTERO_API_KEY or not ZOTERO_USER_ID:
    print(
        "ERROR: ZOTERO_API_KEY and ZOTERO_USER_ID environment variables must be set.",
        file=sys.stderr,
    )

# ── Server ───────────────────────────────────────────────────────────────────

mcp = FastMCP("zotero_mcp")

# ── Enums ────────────────────────────────────────────────────────────────────

class ResponseFormat(str, Enum):
    MARKDOWN = "markdown"
    JSON     = "json"

class CitationStyle(str, Enum):
    APA        = "apa"
    VANCOUVER  = "vancouver"
    CHICAGO    = "chicago-note-bibliography"
    AMA        = "american-medical-association"
    NEJM       = "new-england-journal-of-medicine"

# ── Shared HTTP client ────────────────────────────────────────────────────────

def _headers() -> Dict[str, str]:
    return {
        "Zotero-API-Key":     ZOTERO_API_KEY,
        "Zotero-API-Version": "3",
        "Accept":             "application/json",
    }

def _user_url(path: str) -> str:
    return f"{ZOTERO_API_BASE}/users/{ZOTERO_USER_ID}{path}"

async def _get(path: str, params: Optional[Dict] = None) -> Any:
    """Core GET helper — raises on HTTP errors."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(_user_url(path), headers=_headers(), params=params or {})
        resp.raise_for_status()
        return resp.json()


async def _get_binary(path: str) -> bytes:
    """Download binary content (e.g. PDF files) from the Zotero API."""
    async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
        resp = await client.get(_user_url(path), headers=_headers())
        resp.raise_for_status()
        return resp.content


def _extract_pdf_text(pdf_bytes: bytes, page_start: int = 0, page_end: Optional[int] = None) -> str:
    """Extract text from PDF bytes using pymupdf. Returns plain text."""
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    total_pages = len(doc)
    start = max(0, page_start)
    end = min(total_pages, page_end) if page_end is not None else total_pages
    pages_text = []
    for i in range(start, end):
        page = doc[i]
        text = page.get_text("text")
        if text.strip():
            pages_text.append(f"--- Page {i + 1} of {total_pages} ---\n{text.strip()}")
    doc.close()
    if not pages_text:
        return "No extractable text found in the PDF."
    return "\n\n".join(pages_text)

def _handle_error(e: Exception) -> str:
    if isinstance(e, httpx.HTTPStatusError):
        code = e.response.status_code
        if code == 403:
            return "Error: Invalid API key or insufficient permissions. Check ZOTERO_API_KEY."
        if code == 404:
            return "Error: Resource not found. Check the ID is correct."
        if code == 429:
            return "Error: Rate limit hit. Wait a moment and try again."
        return f"Error: Zotero API returned HTTP {code}."
    if isinstance(e, httpx.TimeoutException):
        return "Error: Request timed out. Try again."
    return f"Error: {type(e).__name__}: {e}"

# ── Formatting helpers ────────────────────────────────────────────────────────

def _authors(creators: List[Dict]) -> str:
    parts = []
    for c in creators:
        if c.get("creatorType") in ("author", "editor"):
            last  = c.get("lastName", "")
            first = c.get("firstName", "")
            parts.append(f"{last}, {first}".strip(", "))
    return "; ".join(parts) if parts else "Unknown"

def _format_item_md(data: Dict) -> str:
    lines = []
    lines.append(f"### {data.get('title', 'Untitled')}")
    lines.append(f"- **Authors**: {_authors(data.get('creators', []))}")
    year = (data.get("date") or "")[:4]
    if year:
        lines.append(f"- **Year**: {year}")
    journal = data.get("publicationTitle") or data.get("bookTitle") or data.get("conferenceName")
    if journal:
        lines.append(f"- **Journal/Source**: {journal}")
    vol  = data.get("volume")
    iss  = data.get("issue")
    pgs  = data.get("pages")
    if vol or iss or pgs:
        loc = " ".join(filter(None, [
            f"Vol {vol}" if vol else "",
            f"({iss})" if iss else "",
            f"pp. {pgs}" if pgs else "",
        ]))
        lines.append(f"- **Location**: {loc}")
    doi = data.get("DOI")
    if doi:
        lines.append(f"- **DOI**: https://doi.org/{doi}")
    pmid = data.get("extra", "")
    if "PMID:" in pmid:
        for part in pmid.split("\n"):
            if part.startswith("PMID:"):
                lines.append(f"- **PMID**: {part.replace('PMID:', '').strip()}")
    abstract = data.get("abstractNote", "")
    if abstract:
        lines.append(f"- **Abstract**: {abstract[:400]}{'...' if len(abstract) > 400 else ''}")
    tags = [t.get("tag") for t in data.get("tags", []) if t.get("tag")]
    if tags:
        lines.append(f"- **Tags**: {', '.join(tags)}")
    lines.append(f"- **Item Key**: `{data.get('key', '')}`")
    return "\n".join(lines)

# ── Input models ──────────────────────────────────────────────────────────────

class SearchInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    query: str = Field(..., description="Search terms (e.g., 'PCSK9 heart failure', 'evolocumab')", min_length=1, max_length=300)
    limit: Optional[int] = Field(default=20, description="Max results to return (1–100)", ge=1, le=100)
    offset: Optional[int] = Field(default=0, description="Pagination offset", ge=0)
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)

    @field_validator("query")
    @classmethod
    def not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Query cannot be blank")
        return v.strip()

class ItemKeyInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    item_key: str = Field(..., description="Zotero item key (8-character alphanumeric, e.g. 'AB12CD34')", min_length=4, max_length=20)
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)

class CollectionInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    collection_key: str = Field(..., description="Zotero collection key returned by zotero_list_collections", min_length=4, max_length=20)
    limit: Optional[int] = Field(default=20, ge=1, le=100)
    offset: Optional[int] = Field(default=0, ge=0)
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)

class TagSearchInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    tag: str = Field(..., description="Tag name to filter by (exact or partial match)", min_length=1, max_length=100)
    limit: Optional[int] = Field(default=20, ge=1, le=100)
    offset: Optional[int] = Field(default=0, ge=0)
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)

class RecentInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    limit: Optional[int] = Field(default=10, description="Number of recent items to return (1–50)", ge=1, le=50)
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)

class CitationInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    item_key: str = Field(..., description="Zotero item key to generate citation for", min_length=4, max_length=20)
    style: CitationStyle = Field(default=CitationStyle.VANCOUVER, description="Citation style")

class FullTextInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    item_key: str = Field(..., description="Zotero item key for the parent item (e.g. 'AB12CD34')", min_length=4, max_length=20)
    page_start: Optional[int] = Field(default=None, description="First page to extract (0-indexed). Omit for all pages.", ge=0)
    page_end: Optional[int] = Field(default=None, description="Last page (exclusive, 0-indexed). Omit for all pages.", ge=1)

class ListCollectionsInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)

# ── Tools ─────────────────────────────────────────────────────────────────────

@mcp.tool(
    name="zotero_search_library",
    annotations={
        "title": "Search Zotero Library",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def zotero_search_library(params: SearchInput) -> str:
    """Search your Zotero library by keyword across titles, authors, abstracts, and tags.

    Use this as the primary tool for finding papers. Supports full-text search
    across all metadata fields. Returns titles, authors, year, journal, DOI, and abstract.

    Args:
        params (SearchInput):
            - query (str): Search terms, e.g. 'PCSK9 heart failure', 'statin LDL'
            - limit (int): Max results (default 20, max 100)
            - offset (int): Pagination offset (default 0)
            - response_format: 'markdown' (default) or 'json'

    Examples:
        - "Find papers on PCSK9 inhibitors" → query='PCSK9 inhibitor'
        - "Papers about evolocumab in HF patients" → query='evolocumab heart failure'
        - "Search for bococizumab trials" → query='bococizumab SPIRE'
    """
    try:
        data = await _get("/items", params={
            "q":      params.query,
            "limit":  params.limit,
            "start":  params.offset,
            "format": "json",
        })
        items = [i["data"] for i in data if i.get("data", {}).get("itemType") != "attachment"]
        if not items:
            return f"No items found in your Zotero library matching '{params.query}'."

        if params.response_format == ResponseFormat.JSON:
            return json.dumps({"query": params.query, "count": len(items), "offset": params.offset, "items": items}, indent=2)

        lines = [f"## Zotero Search: '{params.query}'", f"_Found {len(items)} items (offset {params.offset})_", ""]
        for item in items:
            lines.append(_format_item_md(item))
            lines.append("")
        return "\n".join(lines)

    except Exception as e:
        return _handle_error(e)


@mcp.tool(
    name="zotero_get_item",
    annotations={
        "title": "Get Zotero Item Details",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def zotero_get_item(params: ItemKeyInput) -> str:
    """Retrieve full metadata for a specific Zotero item by its key.

    Use after zotero_search_library or zotero_get_collection_items to get
    complete details including full abstract, all authors, DOI, PMID, and tags.

    Args:
        params (ItemKeyInput):
            - item_key (str): 8-character Zotero item key (e.g. 'AB12CD34')
            - response_format: 'markdown' or 'json'
    """
    try:
        data = await _get(f"/items/{params.item_key}")
        item = data.get("data", data)

        if params.response_format == ResponseFormat.JSON:
            return json.dumps(item, indent=2)

        lines = ["## Item Details", "", _format_item_md(item)]
        notes = item.get("note", "")
        if notes:
            lines += ["", f"**Notes**: {notes[:600]}"]
        return "\n".join(lines)

    except Exception as e:
        return _handle_error(e)


@mcp.tool(
    name="zotero_list_collections",
    annotations={
        "title": "List Zotero Collections",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def zotero_list_collections(params: ListCollectionsInput) -> str:
    """List all collections (folders) in your Zotero library.

    Returns collection names and keys. Use collection keys with
    zotero_get_collection_items to browse papers within a specific collection.

    Args:
        params (ListCollectionsInput):
            - response_format: 'markdown' or 'json'
    """
    try:
        data = await _get("/collections")

        if params.response_format == ResponseFormat.JSON:
            return json.dumps(data, indent=2)

        if not data:
            return "No collections found in your Zotero library."

        lines = ["## Your Zotero Collections", ""]
        for col in data:
            d = col.get("data", {})
            name      = d.get("name", "Unnamed")
            key       = d.get("key", "")
            n_items   = col.get("meta", {}).get("numItems", "?")
            parent    = d.get("parentCollection")
            indent    = "  " if parent else ""
            lines.append(f"{indent}- **{name}** (`{key}`) — {n_items} items")
        return "\n".join(lines)

    except Exception as e:
        return _handle_error(e)


@mcp.tool(
    name="zotero_get_collection_items",
    annotations={
        "title": "Get Items in a Zotero Collection",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def zotero_get_collection_items(params: CollectionInput) -> str:
    """Get all papers within a specific Zotero collection (folder).

    First use zotero_list_collections to find collection keys,
    then use this tool to browse papers in that collection.

    Args:
        params (CollectionInput):
            - collection_key (str): Key from zotero_list_collections
            - limit (int): Max results (default 20)
            - offset (int): Pagination offset
            - response_format: 'markdown' or 'json'
    """
    try:
        data = await _get(f"/collections/{params.collection_key}/items", params={
            "limit": params.limit,
            "start": params.offset,
            "format": "json",
        })
        items = [i["data"] for i in data if i.get("data", {}).get("itemType") != "attachment"]

        if not items:
            return f"No items found in collection `{params.collection_key}`."

        if params.response_format == ResponseFormat.JSON:
            return json.dumps({"collection_key": params.collection_key, "count": len(items), "items": items}, indent=2)

        lines = [f"## Collection Items (`{params.collection_key}`)", f"_{len(items)} items (offset {params.offset})_", ""]
        for item in items:
            lines.append(_format_item_md(item))
            lines.append("")
        return "\n".join(lines)

    except Exception as e:
        return _handle_error(e)


@mcp.tool(
    name="zotero_search_by_tag",
    annotations={
        "title": "Search Zotero Library by Tag",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def zotero_search_by_tag(params: TagSearchInput) -> str:
    """Find papers in your Zotero library with a specific tag.

    Useful for finding papers you've categorized with custom tags
    like 'read', 'key paper', 'methods', 'RCT', etc.

    Args:
        params (TagSearchInput):
            - tag (str): Tag name to filter by
            - limit (int): Max results (default 20)
            - offset (int): Pagination offset
            - response_format: 'markdown' or 'json'
    """
    try:
        data = await _get("/items", params={
            "tag":    params.tag,
            "limit":  params.limit,
            "start":  params.offset,
            "format": "json",
        })
        items = [i["data"] for i in data if i.get("data", {}).get("itemType") != "attachment"]

        if not items:
            return f"No items found with tag '{params.tag}'."

        if params.response_format == ResponseFormat.JSON:
            return json.dumps({"tag": params.tag, "count": len(items), "items": items}, indent=2)

        lines = [f"## Items Tagged: '{params.tag}'", f"_{len(items)} items_", ""]
        for item in items:
            lines.append(_format_item_md(item))
            lines.append("")
        return "\n".join(lines)

    except Exception as e:
        return _handle_error(e)


@mcp.tool(
    name="zotero_get_recent_items",
    annotations={
        "title": "Get Recently Added Zotero Items",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
async def zotero_get_recent_items(params: RecentInput) -> str:
    """Get the most recently added papers from your Zotero library.

    Useful for checking what you've added lately or catching up
    on new literature you've imported.

    Args:
        params (RecentInput):
            - limit (int): Number of recent items (default 10, max 50)
            - response_format: 'markdown' or 'json'
    """
    try:
        data = await _get("/items", params={
            "sort":      "dateAdded",
            "direction": "desc",
            "limit":     params.limit,
            "format":    "json",
        })
        items = [i["data"] for i in data if i.get("data", {}).get("itemType") != "attachment"]

        if not items:
            return "No items found in your Zotero library."

        if params.response_format == ResponseFormat.JSON:
            return json.dumps({"count": len(items), "items": items}, indent=2)

        lines = [f"## {len(items)} Most Recently Added Items", ""]
        for item in items:
            added = (item.get("dateAdded") or "")[:10]
            lines.append(f"_{added}_")
            lines.append(_format_item_md(item))
            lines.append("")
        return "\n".join(lines)

    except Exception as e:
        return _handle_error(e)


@mcp.tool(
    name="zotero_list_tags",
    annotations={
        "title": "List All Zotero Tags",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def zotero_list_tags(response_format: str = "markdown") -> str:
    """List all tags used in your Zotero library.

    Returns every tag with item counts. Use this to discover how your
    library is organized before using zotero_search_by_tag.

    Args:
        response_format (str): 'markdown' (default) or 'json'
    """
    try:
        data = await _get("/tags", params={"limit": 200})

        if not data:
            return "No tags found in your library."

        if response_format == "json":
            return json.dumps(data, indent=2)

        lines = ["## Your Zotero Tags", ""]
        for tag in sorted(data, key=lambda t: t.get("tag", "").lower()):
            name  = tag.get("tag", "")
            count = tag.get("meta", {}).get("numItems", "?")
            lines.append(f"- **{name}** ({count} items)")
        return "\n".join(lines)

    except Exception as e:
        return _handle_error(e)


@mcp.tool(
    name="zotero_get_citation",
    annotations={
        "title": "Get Formatted Citation from Zotero",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def zotero_get_citation(params: CitationInput) -> str:
    """Generate a formatted citation for a Zotero item in a medical citation style.

    Supports Vancouver (default for medical journals), APA, AMA, NEJM, and Chicago.
    Use the item key from zotero_search_library or zotero_get_collection_items.

    Args:
        params (CitationInput):
            - item_key (str): Zotero item key
            - style (CitationStyle): 'vancouver' (default), 'apa', 'ama',
              'new-england-journal-of-medicine', 'chicago-note-bibliography'

    Examples:
        - "Cite this paper in Vancouver style" → style='vancouver'
        - "Get NEJM-format citation for key AB12CD34" → item_key='AB12CD34', style='new-england-journal-of-medicine'
    """
    try:
        # Fetch item data to build citation manually (Web API doesn't return formatted citations directly)
        resp = await _get(f"/items/{params.item_key}")
        d    = resp.get("data", resp)

        authors   = _authors(d.get("creators", []))
        title     = d.get("title", "Untitled")
        journal   = d.get("publicationTitle") or d.get("bookTitle") or ""
        year      = (d.get("date") or "")[:4]
        volume    = d.get("volume", "")
        issue     = d.get("issue", "")
        pages     = d.get("pages", "")
        doi       = d.get("DOI", "")

        style = params.style

        if style == CitationStyle.VANCOUVER:
            citation = f"{authors}. {title}. {journal}. {year}"
            if volume:
                citation += f";{volume}"
            if issue:
                citation += f"({issue})"
            if pages:
                citation += f":{pages}"
            if doi:
                citation += f". doi:{doi}"

        elif style == CitationStyle.APA:
            citation = f"{authors} ({year}). {title}. *{journal}*"
            if volume:
                citation += f", *{volume}*"
            if issue:
                citation += f"({issue})"
            if pages:
                citation += f", {pages}"
            if doi:
                citation += f". https://doi.org/{doi}"

        elif style == CitationStyle.AMA:
            citation = f"{authors}. {title}. *{journal}*. {year}"
            if volume:
                citation += f";{volume}"
            if issue:
                citation += f"({issue})"
            if pages:
                citation += f":{pages}"
            if doi:
                citation += f". doi:{doi}"

        elif style == CitationStyle.NEJM:
            citation = f"{authors}. {title}. *N Engl J Med* {year}"
            if volume:
                citation += f";{volume}"
            if pages:
                citation += f":{pages}"
            if doi:
                citation += f". DOI: {doi}"

        else:
            citation = f"{authors}. \"{title}.\" *{journal}* {year}"
            if volume:
                citation += f", vol. {volume}"
            if pages:
                citation += f", pp. {pages}"
            if doi:
                citation += f". doi:{doi}"

        return f"**Citation ({style.value})**\n\n{citation}"

    except Exception as e:
        return _handle_error(e)


@mcp.tool(
    name="zotero_list_attachments",
    annotations={
        "title": "List Attachments for a Zotero Item",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def zotero_list_attachments(params: ItemKeyInput) -> str:
    """List all attachments (PDFs, snapshots, links) for a Zotero item.

    Use this to see what files are attached to a paper before fetching full text.

    Args:
        params (ItemKeyInput):
            - item_key (str): Zotero item key of the parent item
            - response_format: 'markdown' or 'json'
    """
    try:
        children = await _get(f"/items/{params.item_key}/children")
        attachments = []
        for child in children:
            d = child.get("data", {})
            if d.get("itemType") == "attachment":
                attachments.append({
                    "key": d.get("key", ""),
                    "title": d.get("title", "Untitled"),
                    "filename": d.get("filename", ""),
                    "contentType": d.get("contentType", ""),
                    "linkMode": d.get("linkMode", ""),
                    "url": d.get("url", ""),
                })

        if not attachments:
            return f"No attachments found for item `{params.item_key}`."

        if params.response_format == ResponseFormat.JSON:
            return json.dumps({"item_key": params.item_key, "attachments": attachments}, indent=2)

        lines = [f"## Attachments for `{params.item_key}`", ""]
        for att in attachments:
            icon = "📄" if "pdf" in att["contentType"].lower() else "📎"
            lines.append(f"- {icon} **{att['title']}**")
            if att["filename"]:
                lines.append(f"  - Filename: `{att['filename']}`")
            lines.append(f"  - Type: {att['contentType']}")
            lines.append(f"  - Key: `{att['key']}`")
            lines.append(f"  - Link mode: {att['linkMode']}")
        return "\n".join(lines)

    except Exception as e:
        return _handle_error(e)


@mcp.tool(
    name="zotero_get_fulltext",
    annotations={
        "title": "Get Full Text of a Zotero PDF",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def zotero_get_fulltext(params: FullTextInput) -> str:
    """Download and extract full text from a PDF attached to a Zotero item.

    Finds the PDF attachment for the given parent item, downloads it via the
    Zotero API, and extracts text using pymupdf. Supports optional page ranges
    for large papers.

    Args:
        params (FullTextInput):
            - item_key (str): Zotero item key of the parent item (e.g. 'AB12CD34')
            - page_start (int, optional): First page to extract (0-indexed)
            - page_end (int, optional): Last page exclusive (0-indexed)

    Examples:
        - Full paper: item_key='AB12CD34'
        - Pages 1-5 only: item_key='AB12CD34', page_start=0, page_end=5
        - From page 10 onward: item_key='AB12CD34', page_start=9
    """
    try:
        # 1. Find PDF attachment among children
        children = await _get(f"/items/{params.item_key}/children")
        pdf_key = None
        pdf_filename = None
        for child in children:
            d = child.get("data", {})
            if d.get("itemType") == "attachment" and "pdf" in (d.get("contentType") or "").lower():
                if d.get("linkMode") in ("imported_file", "imported_url"):
                    pdf_key = d.get("key")
                    pdf_filename = d.get("filename", "unknown.pdf")
                    break

        if not pdf_key:
            # Check if any linked_file attachments exist (local-only files)
            linked = [
                c["data"] for c in children
                if c.get("data", {}).get("itemType") == "attachment"
                and "pdf" in (c["data"].get("contentType") or "").lower()
            ]
            if linked:
                return (
                    f"Found PDF attachment(s) for `{params.item_key}`, but they are "
                    f"linked files (not uploaded to Zotero cloud). The file(s):\n"
                    + "\n".join(f"- `{l.get('title', '')}` (key: `{l.get('key', '')}`, mode: {l.get('linkMode', '')})" for l in linked)
                    + "\n\nTo fix: In Zotero desktop, right-click the attachment → "
                    "\"Convert Linked File to Stored File\", then sync."
                )
            return f"No PDF attachment found for item `{params.item_key}`. Use zotero_list_attachments to check what's available."

        # 2. Download the PDF
        pdf_bytes = await _get_binary(f"/items/{pdf_key}/file")

        if len(pdf_bytes) < 100:
            return f"Downloaded file for `{pdf_filename}` appears too small ({len(pdf_bytes)} bytes). It may not be synced to Zotero cloud."

        # 3. Extract text
        text = _extract_pdf_text(pdf_bytes, params.page_start or 0, params.page_end)

        header = f"## Full Text: {pdf_filename}\n_Extracted from item `{params.item_key}`, attachment `{pdf_key}`_\n"
        if params.page_start is not None or params.page_end is not None:
            header += f"_Pages: {(params.page_start or 0) + 1} to {params.page_end or 'end'}_\n"

        return header + "\n" + text

    except httpx.HTTPStatusError as e:
        if e.response.status_code == 404:
            return (
                f"PDF file not found on Zotero servers for item `{params.item_key}`. "
                "The attachment may exist locally but hasn't been synced to Zotero cloud. "
                "Sync your library in Zotero desktop to upload files."
            )
        return _handle_error(e)
    except Exception as e:
        return _handle_error(e)


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    mcp.run()
