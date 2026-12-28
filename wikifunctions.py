"""Functions for retrieving and parsing data from MediaWiki APIs.

The functions cover revision histories, page content, links, redirects,
categories, users, and pageviews. They default to the English Wikipedia; use the
`endpoint` parameter to query another MediaWiki project.

Notes
-----
Three environment variables are read when the module is imported:

- `WIKIFUNCTIONS_USER_AGENT` overrides the default `User-Agent` header.
- `WIKIFUNCTIONS_TIMEOUT_SECONDS` overrides the default 30 second timeout.
- `WIKIFUNCTIONS_MAX_RETRIES` overrides the default of 5 retries for requests
  that are rate limited or made while the service is unavailable.

Every function that makes a request can raise `requests.RequestException` when
the request fails, and `RuntimeError` when the MediaWiki API reports an error.
"""

import os
import re
import time
from urllib.parse import quote

import pandas as pd
import requests
from bs4 import BeautifulSoup

DEFAULT_USER_AGENT = os.environ.get(
    "WIKIFUNCTIONS_USER_AGENT",
    "wikifunctions/0.1 (https://github.com/brianckeegan/wikifunctions)",
)
DEFAULT_REQUEST_TIMEOUT = float(os.environ.get("WIKIFUNCTIONS_TIMEOUT_SECONDS", "30"))
DEFAULT_MAX_RETRIES = int(os.environ.get("WIKIFUNCTIONS_MAX_RETRIES", "5"))

# The longest time to wait before retrying a request, in seconds
MAX_RETRY_WAIT = 60

# The `id` attributes of end-of-article sections ignored when parsing HTML
END_SECTIONS = ("See_also", "Notes", "References", "Bibliography", "External_links")

# Titles of links ignored when parsing HTML
IGNORED_TITLE_PREFIXES = (
    "Special:",
    "Wikipedia:",
    "Help:",
    "Template:",
    "Category:",
    "Portal:",
    "File:",
    "International Standard",
    "Digital object identifier",
)
IGNORED_TITLE_SUFFIXES = ("(identifier)", "(page does not exist)")

# Revision fields requested from the API, followed by the computed fields
REVISION_COLUMNS = [
    "revid",
    "parentid",
    "user",
    "userid",
    "anon",
    "temp",
    "timestamp",
    "minor",
    "size",
    "sha1",
    "comment",
    "tags",
    "page",
    "date",
    "lag",
    "age",
    "diff",
]


def _get_json(*args, **kwargs):
    """Execute an HTTP GET request and return the parsed JSON.

    Adds a default `User-Agent` and timeout while preserving any
    caller-provided headers. Requests with a 429 or 503 status are retried up to
    `DEFAULT_MAX_RETRIES` times, after the wait given by the `Retry-After` header
    or an exponentially increasing one. Waits longer than `MAX_RETRY_WAIT` are
    not attempted.

    Parameters
    ----------
    *args
        Positional arguments forwarded to `requests.get`.
    **kwargs
        Keyword arguments forwarded to `requests.get`.

    Returns
    -------
    dict or list
        Parsed JSON response body.

    Raises
    ------
    requests.HTTPError
        If the HTTP response has an error status.
    RuntimeError
        If the JSON response contains a MediaWiki `"error"` key.
    """
    headers = dict(kwargs.pop("headers", None) or {})
    headers.setdefault("User-Agent", DEFAULT_USER_AGENT)
    kwargs.setdefault("timeout", DEFAULT_REQUEST_TIMEOUT)

    for attempt in range(DEFAULT_MAX_RETRIES + 1):
        response = requests.get(*args, headers=headers, **kwargs)
        if response.status_code not in (429, 503) or attempt == DEFAULT_MAX_RETRIES:
            break
        retry_after = response.headers.get("Retry-After", "")
        wait = int(retry_after) if retry_after.isdigit() else 2**attempt
        if wait > MAX_RETRY_WAIT:
            break
        time.sleep(max(wait, 1))
    response.raise_for_status()
    json_response = response.json()

    if isinstance(json_response, dict) and "error" in json_response:
        api_error = json_response["error"]
        code = api_error.get("code", "unknown")
        info = api_error.get("info", "No error detail was provided.")
        raise RuntimeError(f"MediaWiki API error ({code}): {info}")

    return json_response


def _query(endpoint, redirects=False, **params):
    """Make an `action=query` request and yield every page of results.

    Parameters
    ----------
    endpoint : str
        MediaWiki `api.php` endpoint host/path.
    redirects : bool or int, default False
        Whether to resolve redirects.
    **params
        Additional API parameters.

    Yields
    ------
    dict
        Parsed JSON response for each page of results.
    """
    params.update(action="query", format="json", formatversion=2)
    # MediaWiki treats a flag as true whenever it is present, even as "0"
    if redirects:
        params["redirects"] = 1

    # An empty `continue` requests the current continuation format on old wikis
    continuation = {"continue": ""}
    while continuation:
        json_response = _get_json(
            f"https://{endpoint}", params={**params, **continuation}
        )
        yield json_response
        continuation = json_response.get("continue")


def _query_titles(page_list, endpoint, prop="info", **params):
    """Query page titles in batches of 50, the API limit for most users.

    Redirects are resolved.

    Parameters
    ----------
    page_list : list of str
        Page titles to query.
    endpoint : str
        MediaWiki `api.php` endpoint host/path.
    prop : str, default "info"
        Properties to retrieve for each page.
    **params
        Additional API parameters.

    Yields
    ------
    dict
        The `query` object of each response, which can contain `pages`,
        `normalized`, and `redirects` lists.
    """
    for chunk in chunks(page_list, 50):
        for json_response in _query(
            endpoint, redirects=True, prop=prop, titles="|".join(chunk), **params
        ):
            yield json_response.get("query", {})


def _resolve_title(title, normalized, redirects):
    """Follow title normalization and redirects to a final title.

    Parameters
    ----------
    title : str
        Page title as given in a request.
    normalized : dict of {str: str}
        Given titles mapped to normalized titles.
    redirects : dict of {str: str}
        Normalized titles of redirects mapped to their targets.

    Returns
    -------
    str
        Final page title.
    """
    title = normalized.get(title, title)
    # Redirects can point to each other
    visited = set()
    while title in redirects and title not in visited:
        visited.add(title)
        title = redirects[title]
    return title


def _parse(endpoint, prop, redirects=False, **params):
    """Make an `action=parse` request and return one property of the result.

    Parameters
    ----------
    endpoint : str
        MediaWiki `api.php` endpoint host/path.
    prop : str
        Property to retrieve, for example `text` or `externallinks`.
    redirects : bool or int, default False
        Whether to resolve redirects.
    **params
        Additional API parameters, for example `page` or `oldid`.

    Returns
    -------
    str or list
        Value of the requested property.
    """
    params.update(
        action="parse",
        prop=prop,
        disableeditsection=1,
        disabletoc=1,
        format="json",
        formatversion=2,
    )
    # MediaWiki treats a flag as true whenever it is present, even as "0"
    if redirects:
        params["redirects"] = 1

    return _get_json(f"https://{endpoint}", params=params)["parse"][prop]


def _format_date(date, date_format="%Y-%m-%dT%H:%M:%SZ"):
    """Format a date as a UTC string.

    Parameters
    ----------
    date : str or datetime-like
        Date to format. Values without a time zone are interpreted as UTC, and
        `"today"` is the current time.
    date_format : str, default "%Y-%m-%dT%H:%M:%SZ"
        Format passed to `strftime`.

    Returns
    -------
    str
        Formatted date.
    """
    return pd.to_datetime(date, utc=True).strftime(date_format)


def _add_common_fields(df):
    """Convert user IDs and timestamps and add a date column, in place.

    Parameters
    ----------
    df : pandas.DataFrame
        Revisions or contributions returned by the API.
    """
    if "userid" in df.columns:
        # User IDs are missing when a username has been hidden
        df["userid"] = df["userid"].fillna(0).astype(int).astype(str)
    if "timestamp" in df.columns:
        df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
        df["date"] = df["timestamp"].dt.date


def _get_revisions(page_title, endpoint, redirects, **params):
    """Retrieve a page's revisions as a DataFrame.

    Parameters
    ----------
    page_title : str
        Page title.
    endpoint : str
        MediaWiki `api.php` endpoint host/path.
    redirects : bool or int
        Whether to resolve redirects.
    **params
        Additional API parameters, for example `rvstart` and `rvend`.

    Returns
    -------
    pandas.DataFrame
        Revisions in chronological order with computed helper fields.
    """
    revision_list = []
    final_title = page_title
    for json_response in _query(
        endpoint,
        redirects=redirects,
        titles=page_title,
        prop="revisions",
        rvprop="ids|flags|timestamp|user|userid|size|sha1|comment|tags",
        rvlimit=500,
        rvdir="newer",
        **params,
    ):
        revision_list += response_to_revisions(json_response)
        final_title = json_response["query"]["pages"][0].get("title", page_title)

    # Use the same columns for every page, even if the API omits some of them
    df = pd.DataFrame(revision_list).reindex(columns=REVISION_COLUMNS)
    for flag in ("anon", "temp", "minor"):
        # The API only returns some flags when they are true
        df[flag] = df[flag].eq(True)
    df["page"] = final_title
    _add_common_fields(df)
    df["lag"] = df["timestamp"].diff() / pd.Timedelta(1, "s")
    df["age"] = (df["timestamp"] - df["timestamp"].min()) / pd.Timedelta(1, "D")
    df["diff"] = df["size"].diff()

    return df


def _remove_end_sections(soup):
    """Remove end-of-article sections from parsed HTML, in place.

    Parameters
    ----------
    soup : bs4.BeautifulSoup
        Parsed page HTML.
    """
    for h2 in soup.find_all("h2"):
        # Older MediaWiki versions put the id on a <span> inside the heading
        span = h2.find("span", id=True)
        section_id = h2.get("id") or (span.get("id") if span else None)
        if section_id not in END_SECTIONS:
            continue

        # Newer MediaWiki versions wrap the heading in a <div class="mw-heading">
        wrapped = "mw-heading" in h2.parent.get("class", [])
        heading = h2.parent if wrapped else h2

        # Remove everything up to the next section
        for sibling in heading.find_next_siblings():
            if sibling.name == "h2" or "mw-heading2" in sibling.get("class", []):
                break
            sibling.decompose()


def _format_category_title(category_title, prepend=True):
    """Normalize a category title.

    Parameters
    ----------
    category_title : str
        Category title with or without the `Category:` prefix.
    prepend : bool, default True
        Whether to prepend `Category:` when it is missing.

    Returns
    -------
    str
        Category title with spaces instead of underscores.
    """
    category_title = category_title.replace("_", " ")
    if prepend and not category_title.lower().startswith("category:"):
        category_title = "Category:" + category_title
    return category_title


def response_to_revisions(json_response):
    """Extract the revisions of the first page in a MediaWiki `query` response.

    Parameters
    ----------
    json_response : dict
        MediaWiki API response containing `query.pages`.

    Returns
    -------
    list of dict
        Revisions, or an empty list when the page has none.

    Raises
    ------
    ValueError
        If the response does not contain a list or dictionary of pages.
    """
    pages = json_response.get("query", {}).get("pages")
    # Responses are keyed by page ID unless formatversion=2 is used
    if isinstance(pages, dict):
        pages = list(pages.values())
    if not isinstance(pages, list):
        raise ValueError("There are no pages in the JSON response.")
    return pages[0].get("revisions", []) if pages else []


def get_all_page_revisions(
    page_title,
    endpoint="en.wikipedia.org/w/api.php",
    redirects=1,
    user=None,
    excludeuser=None,
):
    """Get the full revision history of a page.

    Parameters
    ----------
    page_title : str
        Page title.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.
    redirects : bool or int, default 1
        Whether to resolve redirects.
    user : str, optional
        Only include revisions by this user.
    excludeuser : str, optional
        Exclude revisions by this user. Cannot be combined with `user`.

    Returns
    -------
    pandas.DataFrame
        One row per revision in chronological order, always with the columns in
        `REVISION_COLUMNS`. The computed fields are `page` (resolved title),
        `date`, `lag` (seconds since the previous revision), `age` (days since
        the first revision), and `diff` (change in bytes from the previous
        revision). `anon` and `temp` identify IP and temporary accounts.
        Information hidden from public view is missing.

    See Also
    --------
    get_page_revisions_from_date : Get revisions between two dates.

    Notes
    -----
    `lag`, `age`, and `diff` are relative to the revisions returned, so filtering
    by user changes their values.
    """
    return _get_revisions(
        page_title, endpoint, redirects, rvuser=user, rvexcludeuser=excludeuser
    )


def get_page_revisions_from_date(
    page_title,
    endpoint="en.wikipedia.org/w/api.php",
    redirects=1,
    start="2001-01-01",
    stop="today",
    user=None,
    excludeuser=None,
):
    """Get the revisions of a page between two dates.

    Parameters
    ----------
    page_title : str
        Page title.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.
    redirects : bool or int, default 1
        Whether to resolve redirects.
    start : str or datetime-like, default "2001-01-01"
        Inclusive start of the window, in UTC.
    stop : str or datetime-like, default "today"
        Inclusive end of the window, in UTC. `"today"` is the current time.
    user : str, optional
        Only include revisions by this user.
    excludeuser : str, optional
        Exclude revisions by this user. Cannot be combined with `user`.

    Returns
    -------
    pandas.DataFrame
        Same columns as `get_all_page_revisions`. `lag`, `age`, and `diff` are
        relative to the revisions returned.

    Notes
    -----
    A date without a time means midnight, so `stop="2024-12-31"` excludes
    revisions made during December 31. Use `stop="2025-01-01"` to include them.
    """
    return _get_revisions(
        page_title,
        endpoint,
        redirects,
        rvstart=_format_date(start),
        rvend=_format_date(stop),
        rvuser=user,
        rvexcludeuser=excludeuser,
    )


def chunks(l, n=50):
    """Split a list into fixed-size chunks.

    Parameters
    ----------
    l : list
        List to split.
    n : int, default 50
        Maximum chunk size.

    Yields
    ------
    list
        Consecutive slices of `l` with up to `n` items.
    """
    for i in range(0, len(l), n):
        yield l[i : i + n]


def search_pages(query, endpoint="en.wikipedia.org/w/api.php", namespace=0, limit=500):
    """Search for pages by title and text.

    Parameters
    ----------
    query : str
        Search query. Wikimedia projects also support operators such as
        `intitle:` and `incategory:`.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.
    namespace : int or str, default 0
        Namespace of the pages to include.
    limit : int, default 500
        Maximum number of results, which can be slightly fewer after duplicates
        are removed. Wikimedia projects return at most 10,000.

    Returns
    -------
    pandas.DataFrame
        One row per page in order of relevance, with the columns `title`,
        `pageid`, `ns`, `size` (in bytes), `wordcount`, `timestamp` (of the
        latest revision), and `snippet` (plain text of the matching passage).
    """
    results = []
    for json_response in _query(
        endpoint,
        list="search",
        srsearch=query,
        srnamespace=namespace,
        srprop="size|wordcount|timestamp|snippet",
        srlimit=min(limit, 500),
    ):
        results += json_response.get("query", {}).get("search", [])
        if len(results) >= limit:
            break

    columns = ["title", "pageid", "ns", "size", "wordcount", "timestamp", "snippet"]
    df = pd.DataFrame(results[:limit], columns=columns)
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    # Snippets contain HTML that highlights the matching words
    df["snippet"] = [
        BeautifulSoup(f"<p>{snippet}</p>", "lxml").text for snippet in df["snippet"]
    ]
    # Rankings can shift between requests, which repeats some pages
    return df.drop_duplicates("pageid", ignore_index=True)


def get_redirects_linking_here(
    page_title, endpoint="en.wikipedia.org/w/api.php", namespace=0
):
    """Get the redirects that point to a page.

    Parameters
    ----------
    page_title : str
        Title of the target page. It is not itself resolved if it is a redirect.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.
    namespace : int or str, default 0
        Namespace of the redirects to include.

    Returns
    -------
    list of str
        Titles of redirects to the page.
    """
    redirect_list = []
    for json_response in _query(
        endpoint,
        titles=page_title,
        prop="redirects",
        rdprop="title",
        rdnamespace=namespace,
        rdlimit=500,
    ):
        for page in json_response.get("query", {}).get("pages", []):
            redirect_list += [r["title"] for r in page.get("redirects", [])]
    return redirect_list


def get_redirects_map(page_list, endpoint="en.wikipedia.org/w/api.php"):
    """Map the redirects in a list of page titles to their targets.

    Parameters
    ----------
    page_list : list of str
        Page titles to resolve.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.

    Returns
    -------
    dict of {str: str}
        Redirect titles mapped to target titles. Titles that are not redirects
        are omitted, and keys use MediaWiki's normalized form (for example,
        spaces instead of underscores).

    See Also
    --------
    get_page_redirects : Map every input title, as given, to its target.
    """
    redirects_map = {}
    for query in _query_titles(page_list, endpoint):
        for redirect in query.get("redirects", []):
            redirects_map[redirect["from"]] = redirect["to"]
    return redirects_map


def resolve_redirects(page_list, endpoint="en.wikipedia.org/w/api.php"):
    """Resolve a list of page titles to their final titles.

    Parameters
    ----------
    page_list : list of str
        Page titles to resolve.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.

    Returns
    -------
    list of str
        Resolved titles. The API chooses the order and merges titles in the same
        batch of 50 that resolve to the same page, so the list may not align
        with `page_list`.

    See Also
    --------
    get_page_redirects : Map every input title, as given, to its target.
    """
    resolved_page_list = []
    for query in _query_titles(page_list, endpoint):
        resolved_page_list += [page["title"] for page in query.get("pages", [])]
    return resolved_page_list


def get_page_redirects(page_list, endpoint="en.wikipedia.org/w/api.php"):
    """Map every title in a list of page titles to its final title.

    Parameters
    ----------
    page_list : list of str
        Page titles to resolve.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.

    Returns
    -------
    dict of {str: str}
        Input titles mapped to target titles. Titles that are not redirects are
        mapped to themselves, exactly as given.
    """
    normalized = {}
    redirects = {}
    for query in _query_titles(page_list, endpoint):
        normalized.update({n["from"]: n["to"] for n in query.get("normalized", [])})
        redirects.update({r["from"]: r["to"] for r in query.get("redirects", [])})

    page_redirects = {}
    for page in page_list:
        is_redirect = normalized.get(page, page) in redirects
        page_redirects[page] = (
            _resolve_title(page, normalized, redirects) if is_redirect else page
        )
    return page_redirects


def get_page_info(page_list, endpoint="en.wikipedia.org/w/api.php"):
    """Get metadata about a list of pages, including their Wikidata items.

    Parameters
    ----------
    page_list : list of str
        Page titles. Redirects are resolved.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.

    Returns
    -------
    pandas.DataFrame
        One row for each title in `page_list`, in the same order. The columns are
        `title` (as given), `page` (resolved title), `missing`, `pageid`, `ns`,
        `length` (in bytes), `lastrevid`, `touched`, `fullurl`, `protection`
        (list of dictionaries), `wikibase_item` (Wikidata ID), and
        `disambiguation`.
    """
    normalized = {}
    redirects = {}
    pages = {}
    for query in _query_titles(
        page_list,
        endpoint,
        prop="info|pageprops",
        inprop="protection|url",
        ppprop="wikibase_item|disambiguation",
    ):
        normalized.update({n["from"]: n["to"] for n in query.get("normalized", [])})
        redirects.update({r["from"]: r["to"] for r in query.get("redirects", [])})
        for page in query.get("pages", []):
            # A page's properties can be split across several responses
            pages.setdefault(page["title"], {}).update(page)

    rows = []
    for title in page_list:
        final_title = _resolve_title(title, normalized, redirects)
        page = pages.get(final_title, {})
        properties = page.get("pageprops", {})
        rows.append(
            {
                "title": title,
                "page": final_title,
                "missing": "pageid" not in page,
                "pageid": page.get("pageid"),
                "ns": page.get("ns"),
                "length": page.get("length"),
                "lastrevid": page.get("lastrevid"),
                "touched": page.get("touched"),
                "fullurl": page.get("fullurl"),
                "protection": page.get("protection", []),
                "wikibase_item": properties.get("wikibase_item"),
                "disambiguation": "disambiguation" in properties,
            }
        )

    df = pd.DataFrame(rows)
    if rows:
        # Nullable integers allow for missing pages
        integers = ["pageid", "ns", "length", "lastrevid"]
        df[integers] = df[integers].astype("Int64")
        df["touched"] = pd.to_datetime(df["touched"], utc=True)
    return df


def get_page_raw_content(
    page_title, endpoint="en.wikipedia.org/w/api.php", redirects=1
):
    """Get the rendered HTML of the current version of a page.

    Parameters
    ----------
    page_title : str
        Page title.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.
    redirects : bool or int, default 1
        Whether to resolve redirects.

    Returns
    -------
    str
        Page HTML.

    Raises
    ------
    RuntimeError
        If the page does not exist.
    """
    return _parse(endpoint, "text", redirects=redirects, page=page_title)


def get_revision_raw_content(revid, endpoint="en.wikipedia.org/w/api.php", redirects=1):
    """Get the rendered HTML of a revision.

    Parameters
    ----------
    revid : int or str
        Revision ID.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.
    redirects : bool or int, default 1
        Has no effect; kept for backward compatibility.

    Returns
    -------
    str
        Revision HTML.

    Raises
    ------
    RuntimeError
        If the revision does not exist or is not public.
    """
    return _parse(endpoint, "text", oldid=revid)


def get_page_wikitext(page_title, endpoint="en.wikipedia.org/w/api.php", redirects=1):
    """Get the wikitext source of the current version of a page.

    Parameters
    ----------
    page_title : str
        Page title.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.
    redirects : bool or int, default 1
        Whether to resolve redirects.

    Returns
    -------
    str
        Page wikitext.

    Raises
    ------
    RuntimeError
        If the page does not exist.
    """
    return _parse(endpoint, "wikitext", redirects=redirects, page=page_title)


def get_revision_wikitext(revid, endpoint="en.wikipedia.org/w/api.php"):
    """Get the wikitext source of a revision.

    Parameters
    ----------
    revid : int or str
        Revision ID.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.

    Returns
    -------
    str
        Revision wikitext.

    Raises
    ------
    RuntimeError
        If the revision does not exist or is not public.
    """
    return _parse(endpoint, "wikitext", oldid=revid)


def parse_to_links(input, is_json=True):
    """Extract the titles of internal links from page HTML.

    Parameters
    ----------
    input : dict or str
        JSON response from `action=parse` with `formatversion=2`, or an HTML
        string.
    is_json : bool, default True
        Whether `input` is a JSON response instead of an HTML string.

    Returns
    -------
    list of str
        Titles of links in paragraphs and bulleted lists, in document order. A
        title appears once for each time it is linked.

    Notes
    -----
    Links in tables (such as infoboxes), links in end-of-article sections (such
    as "See also" and "References"), interwiki links, links to missing pages, and
    links to non-article namespaces are ignored. The section and namespace names
    are in English, so those two filters are less effective on other language
    editions.
    """
    page_html = input["parse"]["text"] if is_json else input
    soup = BeautifulSoup(page_html, "lxml")
    _remove_end_sections(soup)

    # Tables are usually infoboxes and other templates
    for row in soup.find_all("tr"):
        row.extract()

    outlinks_list = []
    for link in soup.select("p a[title], ul li a[title]"):
        title = link["title"]
        if (
            "extiw" not in link.get("class", [])
            and "redlink=1" not in link.get("href", "")
            and not title.startswith(IGNORED_TITLE_PREFIXES)
            and not title.endswith(IGNORED_TITLE_SUFFIXES)
        ):
            outlinks_list.append(title)
    return outlinks_list


def parse_to_text(input, is_json=True, parse_text=True):
    """Extract the paragraphs from page HTML.

    Parameters
    ----------
    input : dict or str
        JSON response from `action=parse` with `formatversion=2`, or an HTML
        string.
    is_json : bool, default True
        Whether `input` is a JSON response instead of an HTML string.
    parse_text : bool, default True
        Whether to return plain text without numeric citations, such as "[1]",
        instead of the paragraphs' HTML.

    Returns
    -------
    str
        Paragraphs separated by newlines.

    Notes
    -----
    End-of-article sections (such as "See also" and "References") are ignored.
    The section names are in English, so this filter is less effective on other
    language editions.
    """
    page_html = input["parse"]["text"] if is_json else input
    soup = BeautifulSoup(page_html, "lxml")
    _remove_end_sections(soup)

    paragraphs = soup.find_all("p")
    if parse_text:
        return "\n".join(re.sub(r"\[[0-9]+\]", "", p.text) for p in paragraphs)
    return "\n".join(str(p) for p in paragraphs)


def get_page_outlinks(page_title, endpoint="en.wikipedia.org/w/api.php", redirects=1):
    """Get the internal links in the current version of a page.

    Parameters
    ----------
    page_title : str
        Page title.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.
    redirects : bool or int, default 1
        Whether to resolve redirects.

    Returns
    -------
    list of str
        Titles of linked pages. See `parse_to_links` for which links are
        included.

    Raises
    ------
    RuntimeError
        If the page does not exist.
    """
    page_html = get_page_raw_content(page_title, endpoint, redirects)
    return parse_to_links(page_html, is_json=False)


def get_revision_outlinks(revid, endpoint="en.wikipedia.org/w/api.php"):
    """Get the internal links in a revision.

    Parameters
    ----------
    revid : int or str
        Revision ID.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.

    Returns
    -------
    list of str
        Titles of linked pages. See `parse_to_links` for which links are
        included.

    Raises
    ------
    RuntimeError
        If the revision does not exist or is not public.
    """
    return parse_to_links(get_revision_raw_content(revid, endpoint), is_json=False)


def get_page_all_links(
    page_title, endpoint="en.wikipedia.org/w/api.php", namespace=0, redirects=1
):
    """Get every internal link recorded for the current version of a page.

    Parameters
    ----------
    page_title : str
        Page title.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.
    namespace : int or str, default 0
        Namespace of the linked pages to include.
    redirects : bool or int, default 1
        Whether to resolve `page_title` if it is a redirect.

    Returns
    -------
    list of str
        Unique titles of linked pages, including pages that do not exist.

    See Also
    --------
    get_page_outlinks : Get only the links in the text of an article.

    Notes
    -----
    Links in tables, end-of-article sections, and templates such as navigation
    boxes are included. This does not rely on English section names, so it works
    equally well on every language edition.
    """
    links = []
    for json_response in _query(
        endpoint,
        redirects=redirects,
        titles=page_title,
        prop="links",
        plnamespace=namespace,
        pllimit=500,
    ):
        for page in json_response.get("query", {}).get("pages", []):
            links += [link["title"] for link in page.get("links", [])]
    return links


def get_page_backlinks(
    page_title, endpoint="en.wikipedia.org/w/api.php", namespace=0, redirects=1
):
    """Get the pages that link to a page.

    Parameters
    ----------
    page_title : str
        Page title.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.
    namespace : int or str, default 0
        Namespace of the linking pages to include.
    redirects : bool or int, default 1
        Whether to resolve `page_title` if it is a redirect.

    Returns
    -------
    list of str
        Titles of pages that link to the page. Redirects are omitted.

    See Also
    --------
    get_redirects_linking_here : Get the redirects that point to a page.

    Notes
    -----
    Links added by templates are included, and links made through a redirect are
    not. Widely linked pages can have hundreds of thousands of backlinks, which
    take one request for every 500.
    """
    links = []
    for json_response in _query(
        endpoint,
        redirects=redirects,
        titles=page_title,
        prop="linkshere",
        lhprop="title",
        lhnamespace=namespace,
        lhshow="!redirect",
        lhlimit=500,
    ):
        for page in json_response.get("query", {}).get("pages", []):
            links += [link["title"] for link in page.get("linkshere", [])]
    return links


def get_page_externallinks(
    page_title, endpoint="en.wikipedia.org/w/api.php", redirects=1
):
    """Get the external links in the current version of a page.

    Parameters
    ----------
    page_title : str
        Page title.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.
    redirects : bool or int, default 1
        Whether to resolve redirects.

    Returns
    -------
    list of str
        External URLs, including those in references.

    Raises
    ------
    RuntimeError
        If the page does not exist.
    """
    return _parse(endpoint, "externallinks", redirects=redirects, page=page_title)


def get_revision_externallinks(
    revid, endpoint="en.wikipedia.org/w/api.php", redirects=1
):
    """Get the external links in a revision.

    Parameters
    ----------
    revid : int or str
        Revision ID.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.
    redirects : bool or int, default 1
        Has no effect; kept for backward compatibility.

    Returns
    -------
    list of str
        External URLs, including those in references.

    Raises
    ------
    RuntimeError
        If the revision does not exist or is not public.
    """
    return _parse(endpoint, "externallinks", oldid=revid)


def get_page_content(
    page_title, endpoint="en.wikipedia.org/w/api.php", redirects=1, parsed_text=1
):
    """Get the paragraphs in the current version of a page.

    Parameters
    ----------
    page_title : str
        Page title.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.
    redirects : bool or int, default 1
        Whether to resolve redirects.
    parsed_text : bool or int, default 1
        Whether to return plain text instead of the paragraphs' HTML.

    Returns
    -------
    str
        Paragraphs separated by newlines. See `parse_to_text` for what is
        included.

    Raises
    ------
    RuntimeError
        If the page does not exist.
    """
    page_html = get_page_raw_content(page_title, endpoint, redirects)
    return parse_to_text(page_html, is_json=False, parse_text=parsed_text)


def get_revision_content(revid, endpoint="en.wikipedia.org/w/api.php", parsed_text=1):
    """Get the paragraphs in a revision.

    Parameters
    ----------
    revid : int or str
        Revision ID.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.
    parsed_text : bool or int, default 1
        Whether to return plain text instead of the paragraphs' HTML.

    Returns
    -------
    str
        Paragraphs separated by newlines. See `parse_to_text` for what is
        included.

    Raises
    ------
    RuntimeError
        If the revision does not exist or is not public.
    """
    revision_html = get_revision_raw_content(revid, endpoint)
    return parse_to_text(revision_html, is_json=False, parse_text=parsed_text)


def get_revision_diff(
    from_revid, to_revid, endpoint="en.wikipedia.org/w/api.php", parsed_text=1
):
    """Get the changes in wikitext between two revisions.

    Parameters
    ----------
    from_revid : int or str
        Revision ID to compare from. Use the `parentid` of a revision to get the
        changes made in that revision.
    to_revid : int or str
        Revision ID to compare to.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.
    parsed_text : bool or int, default 1
        Whether to return the changed lines instead of the API's HTML table rows.

    Returns
    -------
    dict of {str: list of str} or str
        Wikitext lines that were `removed` and `added`, or HTML. A line that was
        edited appears in both lists, and blank lines are omitted.

    Raises
    ------
    RuntimeError
        If either revision does not exist or is not public. This includes the
        `parentid` of 0 given to the first revision of a page.
    """
    json_response = _get_json(
        f"https://{endpoint}",
        params={
            "action": "compare",
            "fromrev": from_revid,
            "torev": to_revid,
            "prop": "diff",
            "format": "json",
            "formatversion": 2,
        },
    )
    diff_html = json_response["compare"]["body"]
    if not parsed_text:
        return diff_html

    # The rows are only valid HTML inside a table
    soup = BeautifulSoup(f"<table>{diff_html}</table>", "lxml")
    removed = [line.text for line in soup.select("td.diff-deletedline")]
    added = [line.text for line in soup.select("td.diff-addedline")]
    return {
        "removed": [line for line in removed if line.strip()],
        "added": [line for line in added if line.strip()],
    }


def get_interlanguage_links(
    page_title, endpoint="en.wikipedia.org/w/api.php", redirects=1
):
    """Get the titles of a page in other language editions.

    Parameters
    ----------
    page_title : str
        Page title.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.
    redirects : bool or int, default 1
        Whether to resolve redirects.

    Returns
    -------
    dict of {str: str}
        Language codes mapped to page titles. The page itself is included under
        the first part of `endpoint`, for example `en`.
    """
    interlanguage_links = {endpoint.split(".")[0]: page_title}
    for json_response in _query(
        endpoint,
        redirects=redirects,
        titles=page_title,
        prop="langlinks",
        lllimit=500,
    ):
        for page in json_response.get("query", {}).get("pages", []):
            interlanguage_links[endpoint.split(".")[0]] = page["title"]
            for link in page.get("langlinks", []):
                interlanguage_links[link["lang"]] = link["title"]
    return interlanguage_links


def get_pageviews(
    page_title,
    endpoint="en.wikipedia.org",
    start="20150701",
    stop="today",
    useragent=None,
):
    """Get the daily pageviews of a page from the Wikimedia REST API.

    Parameters
    ----------
    page_title : str
        Page title. Redirects are not resolved and have their own pageviews.
    endpoint : str, default "en.wikipedia.org"
        Wikimedia project domain, without the `/w/api.php` path.
    start : str or datetime-like, default "20150701"
        Inclusive start date. Data begins on July 1, 2015.
    stop : str or datetime-like, default "today"
        Inclusive end date.
    useragent : str, optional
        `User-Agent` header to use instead of the default.

    Returns
    -------
    pandas.Series
        Daily views by human users on all platforms, indexed by timestamp. Days
        without data are omitted.

    Raises
    ------
    requests.HTTPError
        If the request fails, including a 404 status when there is no data for
        the page and dates.
    """
    url = "https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/{}".format(
        "/".join(
            [
                endpoint,
                "all-access",
                "user",
                quote(page_title, safe=""),
                "daily",
                _format_date(start, "%Y%m%d"),
                _format_date(stop, "%Y%m%d"),
            ]
        )
    )
    headers = {"User-Agent": useragent} if useragent else None
    df = pd.DataFrame(_get_json(url, headers=headers)["items"])
    df["timestamp"] = pd.to_datetime(df["timestamp"], format="%Y%m%d%H")
    return df.set_index("timestamp")["views"]


def get_category_memberships(page_title, endpoint="en.wikipedia.org/w/api.php"):
    """Get the categories that a page belongs to.

    Parameters
    ----------
    page_title : str
        Page title. Redirects are not resolved.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.

    Returns
    -------
    list of str
        Category titles, including the `Category:` prefix. Hidden categories are
        omitted.
    """
    categories = []
    for json_response in _query(
        endpoint, titles=page_title, prop="categories", clshow="!hidden", cllimit=500
    ):
        for page in json_response.get("query", {}).get("pages", []):
            categories += [c["title"] for c in page.get("categories", [])]
    return categories


def get_category_subcategories(
    category_title, endpoint="en.wikipedia.org/w/api.php", prepend=True
):
    """Get the immediate subcategories of a category.

    Parameters
    ----------
    category_title : str
        Category title with or without the `Category:` prefix.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.
    prepend : bool, default True
        Whether to prepend `Category:` when it is missing. Use False for titles
        with a localized prefix, such as `Catégorie:`.

    Returns
    -------
    list of str
        Subcategory titles, including the `Category:` prefix.
    """
    subcategories = []
    for json_response in _query(
        endpoint,
        list="categorymembers",
        cmtitle=_format_category_title(category_title, prepend),
        cmtype="subcat",
        cmprop="title",
        cmlimit=500,
    ):
        members = json_response.get("query", {}).get("categorymembers", [])
        subcategories += [m["title"] for m in members]
    return subcategories


def get_category_members(
    category_title,
    depth=1,
    endpoint="en.wikipedia.org/w/api.php",
    namespace=0,
    prepend=True,
):
    """Get the pages in a category and its subcategories.

    Parameters
    ----------
    category_title : str
        Category title with or without the `Category:` prefix.
    depth : int, default 1
        Levels of subcategories to include. Use 0 for only the category itself.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.
    namespace : int or str, default 0
        Namespace of the members to include.
    prepend : bool, default True
        Whether to prepend `Category:` when it is missing. Use False for titles
        with a localized prefix, such as `Catégorie:`.

    Returns
    -------
    list of str
        Unique member titles, starting with those in the category itself.

    Notes
    -----
    At least one request is made for every category visited, so large values of
    `depth` can be very slow.
    """
    members = []
    categories = [_format_category_title(category_title, prepend)]
    visited = set(categories)

    # Visit one level of categories at a time, skipping any already visited
    for level in range(depth + 1):
        subcategories = []
        for category in categories:
            for json_response in _query(
                endpoint,
                list="categorymembers",
                cmtitle=category,
                cmprop="title",
                cmnamespace=namespace,
                cmlimit=500,
            ):
                results = json_response.get("query", {}).get("categorymembers", [])
                members += [m["title"] for m in results]

            if level < depth:
                for subcategory in get_category_subcategories(
                    category, endpoint, prepend=False
                ):
                    if subcategory not in visited:
                        visited.add(subcategory)
                        subcategories.append(subcategory)
        categories = subcategories

    # Pages can belong to several of the categories
    return list(dict.fromkeys(members))


def get_user_info(username_list, endpoint="en.wikipedia.org/w/api.php"):
    """Get account information for a list of users.

    Parameters
    ----------
    username_list : list of str
        Usernames.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.

    Returns
    -------
    list of dict
        User ID, name, edit count, registration date, groups, gender, and any
        block information for each user. Users that do not exist have a
        `missing` key instead.
    """
    users_info = []
    for chunk in chunks(username_list, 50):
        for json_response in _query(
            endpoint,
            list="users",
            ususers="|".join(chunk),
            usprop="blockinfo|groups|editcount|registration|gender",
        ):
            users_info += json_response.get("query", {}).get("users", [])
    return users_info


def get_user_contributions(
    username,
    endpoint="en.wikipedia.org/w/api.php",
    redirects=1,
    start="2001-01-01",
    stop="today",
):
    """Get the contributions of a user between two dates.

    Parameters
    ----------
    username : str
        Username.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.
    redirects : bool or int, default 1
        Has no effect; kept for backward compatibility.
    start : str or datetime-like, default "2001-01-01"
        Inclusive start of the window, in UTC.
    stop : str or datetime-like, default "today"
        Inclusive end of the window, in UTC. `"today"` is the current time.

    Returns
    -------
    pandas.DataFrame
        One row per contribution in chronological order, with a computed `date`
        field. A user without contributions returns an empty DataFrame.

    Notes
    -----
    A date without a time means midnight, so `stop="2024-12-31"` excludes
    contributions made during December 31. Use `stop="2025-01-01"` to include
    them.
    """
    contributions = []
    for json_response in _query(
        endpoint,
        list="usercontribs",
        ucuser=username,
        ucprop="ids|title|comment|timestamp|flags|size|sizediff",
        ucstart=_format_date(start),
        ucend=_format_date(stop),
        ucdir="newer",
        uclimit=500,
    ):
        contributions += json_response.get("query", {}).get("usercontribs", [])

    df = pd.DataFrame(contributions)
    _add_common_fields(df)
    return df


def get_log_events(
    title=None,
    user=None,
    event_type=None,
    endpoint="en.wikipedia.org/w/api.php",
    start="2001-01-01",
    stop="today",
):
    """Get log events, such as protections, moves, and blocks, between two dates.

    Parameters
    ----------
    title : str, optional
        Title of the page affected by the events. Use a title such as
        `User:Example` for events that affected a user, such as blocks.
    user : str, optional
        Username of the account that performed the events.
    event_type : str, optional
        Type of event, for example `protect`, `delete`, `move`, `block`, or
        `rights`. All types are included by default.
    endpoint : str, default "en.wikipedia.org/w/api.php"
        MediaWiki `api.php` endpoint host/path.
    start : str or datetime-like, default "2001-01-01"
        Inclusive start of the window, in UTC.
    stop : str or datetime-like, default "today"
        Inclusive end of the window, in UTC. `"today"` is the current time.

    Returns
    -------
    pandas.DataFrame
        One row per event in chronological order, with a computed `date` field.
        `params` contains a dictionary of details that depend on the event type.
        An empty DataFrame is returned when there are no events.

    Raises
    ------
    ValueError
        If neither `title` nor `user` is given.

    Notes
    -----
    Events are recorded under the title a page had at the time. A date without a
    time means midnight, so `stop="2024-12-31"` excludes events during December
    31. Use `stop="2025-01-01"` to include them.
    """
    if title is None and user is None:
        raise ValueError("Provide a title, a user, or both.")

    events = []
    for json_response in _query(
        endpoint,
        list="logevents",
        letitle=title,
        leuser=user,
        letype=event_type,
        leprop="ids|title|type|user|userid|timestamp|comment|details|tags",
        lestart=_format_date(start),
        leend=_format_date(stop),
        ledir="newer",
        lelimit=500,
    ):
        events += json_response.get("query", {}).get("logevents", [])

    df = pd.DataFrame(events)
    _add_common_fields(df)
    return df
