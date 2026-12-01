from __future__ import annotations

import html
import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from typing import Any, Callable
from urllib.parse import quote_plus, urljoin, urlparse

import httpx

logger = logging.getLogger(__name__)

DEFAULT_REDDIT_USER_AGENT = "python:pax-fleet-bridge:0.3.1 (by /u/pax_voice_bridge)"
DEFAULT_WEB_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_EMPTY_DDG_MARKERS = (
    "未找到结果",
    "no results found",
    "no search results",
    "rate limit",
    "too many requests",
    "please try rephrasing",
    "try again later",
)

_REDDIT_HOSTS = frozenset(
    {
        "reddit.com",
        "www.reddit.com",
        "old.reddit.com",
        "new.reddit.com",
        "m.reddit.com",
        "np.reddit.com",
        "sh.reddit.com",
        "redd.it",
    }
)

_SUBREDDIT_RE = re.compile(r"^[A-Za-z0-9_]{2,24}$")
_POST_ID_RE = re.compile(r"^(?:t3_)?([A-Za-z0-9]{4,12})$")
_REDDIT_POST_PATH_RE = re.compile(
    r"^/(?:r/(?P<subreddit>[A-Za-z0-9_]+)/)?comments/(?P<post_id>[A-Za-z0-9]{4,12})(?:/|$)",
    re.IGNORECASE,
)
_REDDIT_SUB_PATH_RE = re.compile(
    r"^/r/(?P<subreddit>[A-Za-z0-9_]+)(?:/(?P<sort>hot|new|top|rising))?/?$",
    re.IGNORECASE,
)

_VALID_BROWSE_SORTS = frozenset({"hot", "new", "top", "rising"})
_VALID_SEARCH_SORTS = frozenset({"relevance", "hot", "top", "new", "comments"})
_VALID_TIME_FILTERS = frozenset({"hour", "day", "week", "month", "year", "all"})


def is_empty_ddg_result(text: str | None) -> bool:
    """Detect empty or throttled placeholder responses from ddg-mcp-search."""
    cleaned = (text or "").strip()
    if not cleaned:
        return True
    lowered = cleaned.lower()
    if len(cleaned) < 160 and any(marker in lowered for marker in _EMPTY_DDG_MARKERS):
        return True
    return False


def parse_reddit_target(raw: str) -> dict[str, str] | None:
    """Parse a Reddit URL or post ID into a structured target dict, or None if not Reddit."""
    text = (raw or "").strip()
    if not text:
        return None

    if "://" not in text:
        m_id = _POST_ID_RE.match(text)
        if m_id:
            return {"kind": "post", "post_id": m_id.group(1)}
        return None

    parsed = urlparse(text)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if host not in _REDDIT_HOSTS:
        return None

    path = parsed.path or "/"
    if host == "redd.it":
        seg = path.strip("/").split("/", 1)[0]
        m_id = _POST_ID_RE.match(seg)
        if m_id:
            return {"kind": "post", "post_id": m_id.group(1)}
        return None

    m_post = _REDDIT_POST_PATH_RE.match(path)
    if m_post:
        res: dict[str, str] = {"kind": "post", "post_id": m_post.group("post_id")}
        if m_post.group("subreddit"):
            res["subreddit"] = m_post.group("subreddit")
        return res

    m_sub = _REDDIT_SUB_PATH_RE.match(path)
    if m_sub:
        res = {"kind": "subreddit", "subreddit": m_sub.group("subreddit")}
        if m_sub.group("sort"):
            res["sort"] = m_sub.group("sort").lower()
        return res

    return None


def _clean_subreddit(raw: str) -> str:
    cleaned = (raw or "").strip()
    if cleaned.lower().startswith("/r/"):
        cleaned = cleaned[3:]
    elif cleaned.lower().startswith("r/"):
        cleaned = cleaned[2:]
    cleaned = cleaned.strip("/")
    if not _SUBREDDIT_RE.match(cleaned):
        raise ValueError(f"Invalid subreddit name: {raw!r}")
    return cleaned


class _ReadableHTMLParser(HTMLParser):
    """Lightweight stdlib HTML-to-text extractor suitable for Linux and Termux."""

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "iframe", "template", "canvas"})
    _CHROME_TAGS = frozenset({"nav", "footer", "header", "aside"})
    _BLOCK_TAGS = frozenset(
        {"p", "div", "section", "article", "main", "li", "h1", "h2", "h3", "h4", "h5", "h6", "br", "tr", "blockquote", "pre"}
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self._in_title = False
        self._skip_depth = 0
        self._chrome_depth = 0
        self._main_depth = 0
        self._main_parts: list[str] = []
        self._body_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = True
        elif t in self._SKIP_TAGS:
            self._skip_depth += 1
        elif t in self._CHROME_TAGS:
            self._chrome_depth += 1
        elif t in ("article", "main"):
            self._main_depth += 1

        if t in self._BLOCK_TAGS and self._skip_depth == 0:
            if self._main_depth > 0:
                self._main_parts.append("\n")
            if self._chrome_depth == 0:
                self._body_parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
        elif t in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif t in self._CHROME_TAGS and self._chrome_depth > 0:
            self._chrome_depth -= 1
        elif t in ("article", "main") and self._main_depth > 0:
            self._main_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
            return
        if self._skip_depth > 0:
            return
        if not data or not data.strip():
            return
        if self._main_depth > 0:
            self._main_parts.append(data)
        if self._chrome_depth == 0:
            self._body_parts.append(data)

    def extract(self) -> tuple[str, str]:
        title = " ".join("".join(self.title_parts).split()).strip()
        main_text = "".join(self._main_parts).strip()
        body_text = "".join(self._body_parts).strip()
        text = main_text if len(main_text) >= 140 else (body_text or main_text)
        return title, text


def extract_readable_html(raw_html: str) -> tuple[str, str]:
    parser = _ReadableHTMLParser()
    parser.feed(raw_html or "")
    parser.close()
    return parser.extract()


def _shorten(text: str, limit: int) -> str:
    flat = " ".join((text or "").split())
    if len(flat) <= limit:
        return flat
    return flat[: max(0, limit - 3)].rsplit(" ", 1)[0].rstrip(" ,;:-") + "..."


def _format_posts_for_voice(
    posts: list[dict[str, Any]],
    *,
    header: str,
    normalizer: Callable[[str, int], str],
    max_chars: int = 2800,
) -> str:
    if not posts:
        return ""
    lines = [header]
    for idx, p in enumerate(posts, start=1):
        sub = p.get("subreddit") or ""
        sub_tag = f"r/{sub} - " if sub else ""
        title = _shorten(str(p.get("title") or "(untitled)"), 160)
        score = p.get("score")
        num_comments = p.get("num_comments")
        author = p.get("author") or ""
        post_id = p.get("id") or ""

        meta_bits: list[str] = []
        if score is not None:
            meta_bits.append(f"score {score}")
        if num_comments is not None:
            meta_bits.append(f"{num_comments} comments")
        if author:
            meta_bits.append(f"by u/{author}")
        if post_id:
            meta_bits.append(f"id {post_id}")
        meta = f" ({', '.join(meta_bits)})" if meta_bits else ""
        lines.append(f"{idx}. {sub_tag}{title}{meta}")

        selftext = str(p.get("selftext") or "").strip()
        if selftext and selftext not in ("[removed]", "[deleted]"):
            lines.append(f"   {_shorten(selftext, 200)}")
    return normalizer("\n".join(lines), max_chars)


def _format_thread_for_voice(
    post: dict[str, Any],
    comments: list[dict[str, Any]],
    *,
    normalizer: Callable[[str, int], str],
    max_chars: int = 2800,
) -> str:
    sub = post.get("subreddit") or ""
    title = _shorten(str(post.get("title") or "(untitled)"), 200)
    score = post.get("score")
    num_comments = post.get("num_comments")
    author = post.get("author") or ""

    meta_bits: list[str] = []
    if sub:
        meta_bits.append(f"r/{sub}")
    if author:
        meta_bits.append(f"by u/{author}")
    if score is not None:
        meta_bits.append(f"score {score}")
    if num_comments is not None:
        meta_bits.append(f"{num_comments} comments")

    lines = [f"{title} ({', '.join(meta_bits)})" if meta_bits else title]
    selftext = str(post.get("selftext") or "").strip()
    if selftext and selftext not in ("[removed]", "[deleted]"):
        lines.append("")
        lines.append(_shorten(selftext, 700))

    if comments:
        lines.append("")
        lines.append("Top comments:")
        for idx, c in enumerate(comments, start=1):
            c_author = c.get("author") or "user"
            c_score = c.get("score")
            c_body = _shorten(str(c.get("body") or ""), 280)
            if not c_body:
                continue
            score_str = f" (score {c_score})" if c_score is not None else ""
            lines.append(f"{idx}. u/{c_author}{score_str}: {c_body}")

    return normalizer("\n".join(lines), max_chars)


class DirectWebRetriever:
    """Resilient direct HTTP search fallback and SSRF-safe readable page fetcher."""

    def __init__(
        self,
        *,
        timeout_sec: float = 12.0,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        self._timeout_sec = timeout_sec
        self._client_factory = client_factory

    def _make_client(self) -> httpx.AsyncClient:
        if self._client_factory is not None:
            return self._client_factory()
        return httpx.AsyncClient(
            timeout=self._timeout_sec,
            follow_redirects=False,
            headers={"User-Agent": DEFAULT_WEB_USER_AGENT},
        )

    async def fallback_search(
        self,
        query: str,
        *,
        max_results: int = 5,
        normalizer: Callable[[str, int], str],
        max_chars: int = 2800,
    ) -> tuple[str, list[dict[str, str]]]:
        """Search via Bing RSS XML as a lightweight fallback when DuckDuckGo throttles."""
        q = (query or "").strip()
        if not q:
            return "", []
        limit = max(1, min(10, int(max_results)))
        url = f"https://www.bing.com/search?q={quote_plus(q)}&format=rss"

        async with self._make_client() as client:
            resp = await client.get(url, follow_redirects=True)
            resp.raise_for_status()
            xml_text = resp.text

        root = ET.fromstring(xml_text)
        items: list[dict[str, str]] = []
        lines: list[str] = []
        for idx, item in enumerate(root.findall(".//item")[:limit], start=1):
            title = html.unescape((item.findtext("title") or "").strip())
            link = (item.findtext("link") or "").strip()
            desc = html.unescape((item.findtext("description") or "").strip())
            if not title and not desc:
                continue
            domain = urlparse(link).hostname or ""
            domain = domain.removeprefix("www.")
            items.append({"title": title, "url": link, "snippet": desc, "source": domain})
            src_tag = f" [{domain}]" if domain else ""
            snippet_part = f" — {_shorten(desc, 220)}" if desc else ""
            url_part = f" ({link})" if link else ""
            lines.append(f"{idx}. {title}{src_tag}{snippet_part}{url_part}")

        return normalizer("\n".join(lines), max_chars), items

    async def direct_fetch(
        self,
        url: str,
        *,
        validator: Callable[[str], str],
        normalizer: Callable[[str, int], str],
        max_chars: int = 2800,
        max_redirects: int = 5,
    ) -> dict[str, Any]:
        """SSRF-safe direct HTTP fetch with redirect validation and HTML readability extraction."""
        current_url = validator(url)
        async with self._make_client() as client:
            resp: httpx.Response | None = None
            for _ in range(max_redirects + 1):
                resp = await client.get(
                    current_url,
                    headers={
                        "User-Agent": DEFAULT_WEB_USER_AGENT,
                        "Accept": "text/html,application/xhtml+xml,text/plain,application/json;q=0.9,*/*;q=0.8",
                    },
                )
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location")
                    if not location:
                        break
                    next_url = urljoin(current_url, location)
                    current_url = validator(next_url)
                    continue
                break

            assert resp is not None
            resp.raise_for_status()
            content_type = (resp.headers.get("content-type") or "").lower()
            raw_text = resp.text

        if "html" in content_type or "<html" in raw_text[:512].lower():
            title, body = extract_readable_html(raw_text)
            combined = f"{title}\n\n{body}".strip() if title and not body.startswith(title) else (body or title)
            return {
                "url": current_url,
                "title": title,
                "content": normalizer(combined, max_chars),
            }

        return {
            "url": current_url,
            "title": "",
            "content": normalizer(raw_text, max_chars),
        }


class RedditRetriever:
    """Direct Reddit browsing, search, and thread/comment reading for Linux and Termux.

    Uses Reddit OAuth when credentials are configured, then official Reddit public JSON,
    and falls back gracefully to public Reddit archive/search endpoints (Arctic Shift,
    PullPush, Bing RSS) when Reddit blocks unauthenticated IPs with 403/302-login/429.
    """

    def __init__(
        self,
        *,
        timeout_sec: float = 12.0,
        user_agent: str | None = None,
        client_id: str | None = None,
        client_secret: str | None = None,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
        web_retriever: DirectWebRetriever | None = None,
    ) -> None:
        self._timeout_sec = timeout_sec
        self._user_agent = (
            user_agent
            or os.environ.get("REDDIT_USER_AGENT", "").strip()
            or DEFAULT_REDDIT_USER_AGENT
        )
        self._client_id = (
            client_id if client_id is not None else os.environ.get("REDDIT_CLIENT_ID", "").strip()
        )
        self._client_secret = (
            client_secret
            if client_secret is not None
            else os.environ.get("REDDIT_CLIENT_SECRET", "").strip()
        )
        self._client_factory = client_factory
        self._web_retriever = web_retriever or DirectWebRetriever(
            timeout_sec=timeout_sec,
            client_factory=client_factory,
        )
        self._oauth_token: str | None = None
        self._oauth_expires_at: float = 0.0

    def _make_client(self) -> httpx.AsyncClient:
        if self._client_factory is not None:
            return self._client_factory()
        return httpx.AsyncClient(
            timeout=self._timeout_sec,
            follow_redirects=False,
            headers={"User-Agent": self._user_agent},
        )

    async def _get_oauth_token(self, client: httpx.AsyncClient) -> str | None:
        if not (self._client_id and self._client_secret):
            return None
        now = time.monotonic()
        if self._oauth_token and now < self._oauth_expires_at - 30:
            return self._oauth_token
        try:
            resp = await client.post(
                "https://www.reddit.com/api/v1/access_token",
                auth=(self._client_id, self._client_secret),
                data={"grant_type": "client_credentials"},
                headers={"User-Agent": self._user_agent},
            )
            if resp.status_code != 200:
                return None
            payload = resp.json()
            token = payload.get("access_token")
            expires_in = float(payload.get("expires_in") or 3600)
            if token:
                self._oauth_token = str(token)
                self._oauth_expires_at = now + expires_in
                return self._oauth_token
        except Exception as exc:
            logger.debug("Reddit OAuth token fetch failed: %s", exc)
        return None

    async def _reddit_json_get(
        self,
        client: httpx.AsyncClient,
        path: str,
        params: dict[str, Any] | None = None,
    ) -> Any | None:
        query_params = dict(params or {})
        query_params["raw_json"] = 1

        token = await self._get_oauth_token(client)
        if token:
            url = f"https://oauth.reddit.com{path}"
            headers = {
                "User-Agent": self._user_agent,
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            }
        else:
            url = f"https://www.reddit.com{path}.json" if not path.endswith(".json") else f"https://www.reddit.com{path}"
            headers = {
                "User-Agent": self._user_agent,
                "Accept": "application/json",
            }

        try:
            resp = await client.get(url, params=query_params, headers=headers)
            if resp.status_code != 200:
                return None
            if "json" not in (resp.headers.get("content-type") or "").lower():
                return None
            return resp.json()
        except Exception as exc:
            logger.debug("Reddit JSON GET failed (%s): %s", path, exc)
            return None

    @staticmethod
    def _extract_reddit_listing_posts(data: Any) -> list[dict[str, Any]]:
        if not isinstance(data, dict):
            return []
        children = (data.get("data") or {}).get("children") or []
        posts: list[dict[str, Any]] = []
        for child in children:
            if not isinstance(child, dict):
                continue
            item = child.get("data")
            if isinstance(item, dict) and item.get("title"):
                posts.append(
                    {
                        "id": item.get("id") or "",
                        "subreddit": item.get("subreddit") or "",
                        "title": item.get("title") or "",
                        "author": item.get("author") or "",
                        "score": item.get("score"),
                        "num_comments": item.get("num_comments"),
                        "selftext": item.get("selftext") or "",
                        "permalink": item.get("permalink") or "",
                    }
                )
        return posts

    async def browse_subreddit(
        self,
        *,
        subreddit: str,
        sort: str = "hot",
        time_filter: str = "day",
        limit: int = 5,
        normalizer: Callable[[str, int], str],
        max_chars: int = 2800,
    ) -> tuple[dict[str, Any], bool]:
        try:
            sub = _clean_subreddit(subreddit)
        except ValueError as exc:
            return {"error": str(exc)}, True

        eff_sort = (sort or "hot").strip().lower()
        if eff_sort not in _VALID_BROWSE_SORTS:
            eff_sort = "hot"
        eff_time = (time_filter or "day").strip().lower()
        if eff_time not in _VALID_TIME_FILTERS:
            eff_time = "day"
        eff_limit = max(1, min(10, int(limit)))

        async with self._make_client() as client:
            params: dict[str, Any] = {"limit": eff_limit}
            if eff_sort == "top":
                params["t"] = eff_time
            data = await self._reddit_json_get(client, f"/r/{sub}/{eff_sort}", params=params)
            posts = self._extract_reddit_listing_posts(data)
            provider = "reddit-json"

            if not posts:
                # Fallback to Arctic Shift public Reddit API
                try:
                    as_resp = await client.get(
                        "https://arctic-shift.photon-reddit.com/api/posts/search",
                        params={"subreddit": sub, "limit": eff_limit, "sort": "desc"},
                        headers={"User-Agent": self._user_agent, "Accept": "application/json"},
                    )
                    if as_resp.status_code == 200:
                        raw_posts = (as_resp.json() or {}).get("data") or []
                        posts = [
                            {
                                "id": p.get("id") or "",
                                "subreddit": p.get("subreddit") or sub,
                                "title": p.get("title") or "",
                                "author": p.get("author") or "",
                                "score": p.get("score"),
                                "num_comments": p.get("num_comments"),
                                "selftext": p.get("selftext") or "",
                                "permalink": p.get("permalink") or "",
                            }
                            for p in raw_posts
                            if isinstance(p, dict) and p.get("title")
                        ]
                        provider = "reddit-arctic-shift"
                except Exception as exc:
                    logger.debug("Arctic Shift subreddit browse failed for r/%s: %s", sub, exc)

        if not posts:
            return {
                "subreddit": sub,
                "error": f"Could not retrieve posts from r/{sub}.",
                "spoken_hint": f"Let the user know r/{sub} could not be reached right now.",
            }, True

        formatted = _format_posts_for_voice(
            posts,
            header=f"Posts in r/{sub} ({eff_sort}):",
            normalizer=normalizer,
            max_chars=max_chars,
        )
        return {
            "subreddit": sub,
            "sort": eff_sort,
            "provider": provider,
            "posts": [
                {
                    "id": p["id"],
                    "title": p["title"],
                    "score": p["score"],
                    "num_comments": p["num_comments"],
                }
                for p in posts
            ],
            "results": formatted,
        }, False

    async def search(
        self,
        *,
        query: str,
        subreddit: str | None = None,
        sort: str = "relevance",
        time_filter: str = "all",
        limit: int = 5,
        normalizer: Callable[[str, int], str],
        max_chars: int = 2800,
    ) -> tuple[dict[str, Any], bool]:
        q = (query or "").strip()
        if not q:
            return {"error": "query is required for reddit_search."}, True

        sub: str | None = None
        if subreddit and subreddit.strip():
            try:
                sub = _clean_subreddit(subreddit)
            except ValueError as exc:
                return {"error": str(exc)}, True

        eff_sort = (sort or "relevance").strip().lower()
        if eff_sort not in _VALID_SEARCH_SORTS:
            eff_sort = "relevance"
        eff_time = (time_filter or "all").strip().lower()
        if eff_time not in _VALID_TIME_FILTERS:
            eff_time = "all"
        eff_limit = max(1, min(10, int(limit)))

        async with self._make_client() as client:
            path = f"/r/{sub}/search" if sub else "/search"
            params: dict[str, Any] = {
                "q": q,
                "sort": eff_sort,
                "t": eff_time,
                "limit": eff_limit,
                "type": "link",
            }
            if sub:
                params["restrict_sr"] = "on"
            data = await self._reddit_json_get(client, path, params=params)
            posts = self._extract_reddit_listing_posts(data)
            provider = "reddit-json"

            # Fallback 1: Arctic Shift (when subreddit is specified)
            if not posts and sub:
                try:
                    as_resp = await client.get(
                        "https://arctic-shift.photon-reddit.com/api/posts/search",
                        params={"subreddit": sub, "title": q, "limit": eff_limit, "sort": "desc"},
                        headers={"User-Agent": self._user_agent, "Accept": "application/json"},
                    )
                    if as_resp.status_code == 200:
                        raw_posts = (as_resp.json() or {}).get("data") or []
                        posts = [
                            {
                                "id": p.get("id") or "",
                                "subreddit": p.get("subreddit") or sub,
                                "title": p.get("title") or "",
                                "author": p.get("author") or "",
                                "score": p.get("score"),
                                "num_comments": p.get("num_comments"),
                                "selftext": p.get("selftext") or "",
                                "permalink": p.get("permalink") or "",
                            }
                            for p in raw_posts
                            if isinstance(p, dict) and p.get("title")
                        ]
                        provider = "reddit-arctic-shift"
                except Exception as exc:
                    logger.debug("Arctic Shift search failed: %s", exc)

            # Fallback 2: PullPush global/subreddit search
            if not posts:
                try:
                    pp_params: dict[str, Any] = {"q": q, "size": eff_limit}
                    if sub:
                        pp_params["subreddit"] = sub
                    pp_resp = await client.get(
                        "https://api.pullpush.io/reddit/search/submission/",
                        params=pp_params,
                        headers={"User-Agent": self._user_agent, "Accept": "application/json"},
                    )
                    if pp_resp.status_code == 200:
                        raw_posts = (pp_resp.json() or {}).get("data") or []
                        posts = [
                            {
                                "id": p.get("id") or "",
                                "subreddit": p.get("subreddit") or (sub or ""),
                                "title": p.get("title") or "",
                                "author": p.get("author") or "",
                                "score": p.get("score"),
                                "num_comments": p.get("num_comments"),
                                "selftext": p.get("selftext") or "",
                                "permalink": p.get("permalink") or "",
                            }
                            for p in raw_posts
                            if isinstance(p, dict) and p.get("title")
                        ]
                        provider = "reddit-pullpush"
                except Exception as exc:
                    logger.debug("PullPush search failed: %s", exc)

        # Fallback 3: Bing RSS site:reddit.com
        if not posts:
            try:
                site_prefix = f"site:reddit.com/r/{sub}" if sub else "site:reddit.com"
                text, items = await self._web_retriever.fallback_search(
                    f"{site_prefix} {q}",
                    max_results=eff_limit,
                    normalizer=normalizer,
                    max_chars=max_chars,
                )
                if text:
                    return {
                        "query": q,
                        "subreddit": sub,
                        "provider": "reddit-bing-rss-fallback",
                        "results": text,
                        "items": items,
                    }, False
            except Exception as exc:
                logger.debug("Bing RSS Reddit fallback failed: %s", exc)

        if not posts:
            return {
                "query": q,
                "subreddit": sub,
                "error": "No matching Reddit posts found.",
                "spoken_hint": "Let the user know no Reddit threads matched that query and offer to broaden the keywords.",
            }, True

        scope = f" in r/{sub}" if sub else ""
        formatted = _format_posts_for_voice(
            posts,
            header=f"Reddit results for '{q}'{scope}:",
            normalizer=normalizer,
            max_chars=max_chars,
        )
        return {
            "query": q,
            "subreddit": sub,
            "provider": provider,
            "posts": [
                {
                    "id": p["id"],
                    "subreddit": p["subreddit"],
                    "title": p["title"],
                    "score": p["score"],
                    "num_comments": p["num_comments"],
                }
                for p in posts
            ],
            "results": formatted,
        }, False

    async def fetch_post(
        self,
        *,
        url_or_id: str,
        comment_limit: int = 5,
        validator: Callable[[str], str],
        normalizer: Callable[[str, int], str],
        max_chars: int = 2800,
    ) -> tuple[dict[str, Any], bool]:
        raw = (url_or_id or "").strip()
        if not raw:
            return {"error": "url_or_id is required for reddit_fetch_post."}, True

        if "://" in raw:
            try:
                validator(raw)
            except ValueError as exc:
                return {
                    "url_or_id": raw,
                    "error": f"Blocked URL: {exc}",
                    "spoken_hint": "Explain briefly that fetching local or private network addresses is not permitted.",
                }, True

        target = parse_reddit_target(raw)
        if not target or target.get("kind") != "post":
            return {
                "url_or_id": raw,
                "error": "Provide a valid Reddit post URL or post ID (e.g. '1abc2de').",
            }, True

        post_id = target["post_id"]
        eff_comments = max(1, min(12, int(comment_limit)))
        post_data: dict[str, Any] | None = None
        comments: list[dict[str, Any]] = []
        provider = "reddit-json"

        async with self._make_client() as client:
            raw_thread = await self._reddit_json_get(
                client,
                f"/comments/{post_id}",
                params={"limit": eff_comments + 3, "depth": 2, "sort": "top"},
            )
            if isinstance(raw_thread, list) and len(raw_thread) >= 1:
                posts = self._extract_reddit_listing_posts(raw_thread[0])
                if posts:
                    post_data = posts[0]
                if len(raw_thread) >= 2 and isinstance(raw_thread[1], dict):
                    children = (raw_thread[1].get("data") or {}).get("children") or []
                    for child in children:
                        if not isinstance(child, dict) or child.get("kind") != "t1":
                            continue
                        cdata = child.get("data") or {}
                        body = str(cdata.get("body") or "").strip()
                        if not body or body in ("[removed]", "[deleted]"):
                            continue
                        comments.append(
                            {
                                "author": cdata.get("author") or "user",
                                "score": cdata.get("score"),
                                "body": body,
                            }
                        )

            if post_data is None:
                # Fallback to Arctic Shift post + comments
                try:
                    p_resp = await client.get(
                        "https://arctic-shift.photon-reddit.com/api/posts/ids",
                        params={"ids": post_id},
                        headers={"User-Agent": self._user_agent, "Accept": "application/json"},
                    )
                    if p_resp.status_code == 200:
                        items = (p_resp.json() or {}).get("data") or []
                        if items and isinstance(items[0], dict):
                            p = items[0]
                            post_data = {
                                "id": p.get("id") or post_id,
                                "subreddit": p.get("subreddit") or target.get("subreddit") or "",
                                "title": p.get("title") or "",
                                "author": p.get("author") or "",
                                "score": p.get("score"),
                                "num_comments": p.get("num_comments"),
                                "selftext": p.get("selftext") or "",
                            }
                            provider = "reddit-arctic-shift"

                    c_resp = await client.get(
                        "https://arctic-shift.photon-reddit.com/api/comments/search",
                        params={"link_id": post_id, "limit": eff_comments + 5, "sort": "desc"},
                        headers={"User-Agent": self._user_agent, "Accept": "application/json"},
                    )
                    if c_resp.status_code == 200:
                        raw_comms = (c_resp.json() or {}).get("data") or []
                        for c in raw_comms:
                            if not isinstance(c, dict):
                                continue
                            body = str(c.get("body") or "").strip()
                            if not body or body in ("[removed]", "[deleted]"):
                                continue
                            comments.append(
                                {
                                    "author": c.get("author") or "user",
                                    "score": c.get("score"),
                                    "body": body,
                                }
                            )
                except Exception as exc:
                    logger.debug("Arctic Shift thread fetch failed for %s: %s", post_id, exc)

        if post_data is None:
            return {
                "post_id": post_id,
                "error": f"Could not fetch Reddit thread '{post_id}'.",
                "spoken_hint": "Let the user know that Reddit thread could not be loaded right now.",
            }, True

        # Prefer non-AutoModerator comments when human comments exist
        human_comments = [c for c in comments if str(c.get("author") or "").lower() != "automoderator"]
        selected_comments = (human_comments or comments)[:eff_comments]

        formatted = _format_thread_for_voice(
            post_data,
            selected_comments,
            normalizer=normalizer,
            max_chars=max_chars,
        )
        return {
            "post_id": post_id,
            "subreddit": post_data.get("subreddit") or "",
            "title": post_data.get("title") or "",
            "provider": provider,
            "content": formatted,
        }, False
