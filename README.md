# wikifunctions

A single-file Python 3 library for retrieving revisions, content, links, redirects, categories, users, and pageviews from the [MediaWiki API](https://www.mediawiki.org/wiki/API:Main_page) and the [Wikimedia pageviews API](https://doc.wikimedia.org/generated-data-platform/aqs/analytics-api/reference/page-views.html). It is primarily used with the English Wikipedia, but every function that makes a request takes an `endpoint` parameter for other wikis.

## Installation

Install the dependencies, then copy [`wikifunctions.py`](wikifunctions.py) into your project folder.

```bash
pip install pandas requests beautifulsoup4 lxml
```

```python
import wikifunctions as wf

revs = wf.get_all_page_revisions("Ada Lovelace")
```

Every function has a docstring with its parameters and return values, for example `help(wf.get_all_page_revisions)`.

## Configuration

Set these environment variables before importing the library:

| Variable | Default | Purpose |
| --- | --- | --- |
| `WIKIFUNCTIONS_USER_AGENT` | `wikifunctions/0.1 (https://github.com/brianckeegan/wikifunctions)` | `User-Agent` header sent with every request |
| `WIKIFUNCTIONS_TIMEOUT_SECONDS` | `30` | Seconds to wait for a response |
| `WIKIFUNCTIONS_MAX_RETRIES` | `5` | Times to retry a rate-limited request |

Wikimedia's [User-Agent policy](https://foundation.wikimedia.org/wiki/Policy:Wikimedia_Foundation_User-Agent_Policy) asks you to identify your tool and provide a way to contact you:

```bash
export WIKIFUNCTIONS_USER_AGENT="my-tool/1.0 (https://example.org/contact)"
```

## Functions

### Search

| Function | Input | Returns |
| --- | --- | --- |
| `search_pages` | Search query | DataFrame of matching pages |

### Revisions

| Function | Input | Returns |
| --- | --- | --- |
| `get_all_page_revisions` | Page title | DataFrame of the full revision history |
| `get_page_revisions_from_date` | Page title | DataFrame of revisions between two dates |

### Page metadata

| Function | Input | Returns |
| --- | --- | --- |
| `get_page_info` | List of page titles | DataFrame of IDs, sizes, protection, and Wikidata items |

### Content

| Function | Input | Returns |
| --- | --- | --- |
| `get_page_raw_content` | Page title | HTML of the current version |
| `get_revision_raw_content` | Revision ID | HTML of the revision |
| `get_page_wikitext` | Page title | Wikitext source of the current version |
| `get_revision_wikitext` | Revision ID | Wikitext source of the revision |
| `get_page_content` | Page title | Paragraphs of the current version, as text or HTML |
| `get_revision_content` | Revision ID | Paragraphs of the revision, as text or HTML |
| `get_revision_diff` | Two revision IDs | Dictionary of removed and added wikitext lines, or HTML |

### Links

| Function | Input | Returns |
| --- | --- | --- |
| `get_page_outlinks` | Page title | List of linked page titles |
| `get_revision_outlinks` | Revision ID | List of linked page titles |
| `get_page_all_links` | Page title | List of every linked page title, including from templates |
| `get_page_backlinks` | Page title | List of pages that link to the page |
| `get_page_externallinks` | Page title | List of external URLs |
| `get_revision_externallinks` | Revision ID | List of external URLs |
| `get_interlanguage_links` | Page title | Dictionary of language codes to page titles |

### Redirects

| Function | Input | Returns |
| --- | --- | --- |
| `get_redirects_linking_here` | Page title | List of redirects to the page |
| `get_page_redirects` | List of page titles | Dictionary of every input title to its final title |
| `get_redirects_map` | List of page titles | Dictionary of only the redirects to their targets |
| `resolve_redirects` | List of page titles | List of final titles, not necessarily in the input order |

### Pageviews

| Function | Input | Returns |
| --- | --- | --- |
| `get_pageviews` | Page title | Series of daily pageviews since July 2015 |

### Categories

| Function | Input | Returns |
| --- | --- | --- |
| `get_category_memberships` | Page title | List of the page's categories |
| `get_category_subcategories` | Category title | List of immediate subcategories |
| `get_category_members` | Category title | List of pages in the category and its subcategories |

### Users

| Function | Input | Returns |
| --- | --- | --- |
| `get_user_info` | List of usernames | List of dictionaries of account information |
| `get_user_contributions` | Username | DataFrame of contributions between two dates |

### Logs

| Function | Input | Returns |
| --- | --- | --- |
| `get_log_events` | Page title, username, or both | DataFrame of events, such as protections and blocks |

### Helpers

| Function | Input | Returns |
| --- | --- | --- |
| `parse_to_links` | Parse response or HTML | List of linked page titles |
| `parse_to_text` | Parse response or HTML | Paragraphs, as text or HTML |
| `response_to_revisions` | Query response | List of revisions |
| `chunks` | List | Generator of smaller lists |

## Usage notes

- **Endpoints:** Most functions use the `api.php` path, such as `fr.wikipedia.org/w/api.php`. `get_pageviews` uses only the project domain, such as `fr.wikipedia.org`.
- **Revisions:** Both revision functions always return the same columns, listed in `REVISION_COLUMNS`. `lag`, `age`, and `diff` are relative to the revisions returned, so filtering by date or user changes them.
- **Dates:** Dates are in UTC. For revisions and contributions, a date without a time means midnight, so use `stop="2025-01-01"` to include all of 2024. For pageviews, the `stop` date is included.
- **Links and text:** `get_page_outlinks`, `get_page_content`, and their revision equivalents skip end-of-article sections like "See also" and "References". Outlinks also skip tables such as infoboxes. These filters use English section and namespace names, so they are less effective on other language editions. `get_page_all_links` applies no filters.
- **Categories:** `Category:` is added to category titles when missing and works on every language edition. If your title already has a localized prefix like `Catégorie:`, use `prepend=False`.
- **Errors:** Requests that are rate limited (429) or made while the service is unavailable (503) are retried after the wait the server asks for, up to 60 seconds each time. Other failed requests, and those that run out of retries, raise `requests.HTTPError`. Errors reported by the MediaWiki API, such as parsing a page that does not exist, raise `RuntimeError`.

## Examples

### Search

```python
results = wf.search_pages("analytical engine", limit=20)
print(results[["title", "wordcount", "snippet"]])
```

### Revision history

```python
revs = wf.get_all_page_revisions("Ada Lovelace")
print(revs[["timestamp", "user", "size", "diff"]].tail())

# Top editors by number of revisions
print(revs["user"].value_counts().head(10))

# Only revisions made in 2024
revs_2024 = wf.get_page_revisions_from_date(
    "Ada Lovelace",
    start="2024-01-01",
    stop="2025-01-01",
)
print(len(revs_2024))

# Only revisions by one user
print(len(wf.get_all_page_revisions("Ada Lovelace", user="Kaldari")))

# Edits tagged as reverted
reverted = revs["tags"].apply(lambda tags: "mw-reverted" in tags)
print(revs[reverted].tail())
```

### Changes between revisions

```python
# What the latest revision changed
latest = wf.get_all_page_revisions("Ada Lovelace").iloc[-1]
diff = wf.get_revision_diff(latest["parentid"], latest["revid"])
print(diff["removed"])
print(diff["added"])
```

### Content and links

```python
html = wf.get_page_raw_content("Ada Lovelace")
wikitext = wf.get_page_wikitext("Ada Lovelace")
text = wf.get_page_content("Ada Lovelace")
print(text[:500])

outlinks = wf.get_page_outlinks("Ada Lovelace")
externals = wf.get_page_externallinks("Ada Lovelace")
print(len(outlinks), len(externals))

# The same data for a specific revision
revid = 1000000000
rev_text = wf.get_revision_content(revid)
rev_outlinks = wf.get_revision_outlinks(revid)
```

### Backlinks

```python
backlinks = wf.get_page_backlinks("Analytical engine")
all_links = wf.get_page_all_links("Analytical engine")

# Pages that link to each other
print(sorted(set(backlinks) & set(all_links)))
```

### Other language editions

```python
langlinks = wf.get_interlanguage_links("Ada Lovelace")
print(langlinks["fr"])

fr_outlinks = wf.get_page_outlinks(
    langlinks["fr"],
    endpoint="fr.wikipedia.org/w/api.php",
)
print(fr_outlinks[:10])
```

### Page metadata

```python
info = wf.get_page_info(["Ada Lovelace", "Charles Babbage", "UK"])
print(info[["title", "page", "length", "wikibase_item"]])
```

### Pageviews across redirects

Pageviews are counted separately for each redirect, so combine them to get a page's total. Redirects without any views in the period return a 404 status.

```python
import pandas as pd
import requests

title = "Ada Lovelace"
views = {}
for t in [title] + wf.get_redirects_linking_here(title):
    try:
        views[t] = wf.get_pageviews(t, start="2024-01-01", stop="2024-12-31")
    except requests.HTTPError as error:
        if error.response.status_code != 404:
            raise

total_views = pd.DataFrame(views).sum(axis=1)
print(total_views.tail())
```

### Categories

```python
print(wf.get_category_memberships("Ada Lovelace"))
print(wf.get_category_subcategories("Programming languages"))

# Pages in the category itself, then including one level of subcategories
print(len(wf.get_category_members("Ada (programming language)", depth=0)))
print(len(wf.get_category_members("Ada (programming language)", depth=1)))
```

### Users

```python
for user in wf.get_user_info(["Example", "Jimbo Wales"]):
    print(user["name"], user.get("editcount"), user.get("registration"))

contribs = wf.get_user_contributions(
    "Jimbo Wales",
    start="2023-01-01",
    stop="2024-01-01",
)
print(contribs[["title", "timestamp", "sizediff"]].head())
```

### Log events

```python
protections = wf.get_log_events(title="Ada Lovelace", event_type="protect")
print(protections[["timestamp", "user", "action", "comment"]])

# Blocks of a user, rather than by a user
blocks = wf.get_log_events(title="User:Example", event_type="block")
print(blocks[["timestamp", "user", "action"]])
```

## License

[MIT](LICENSE)
