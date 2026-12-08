"""Site adapters: for sites whose pages are hard to read but whose content has a clean public source (an API, a raw
file, a JSON view), read that source instead. Each adapter returns {"url", "title", "text"} or None when the URL isn't
one it handles. read.py tries them before fetching the page itself.

Every request still goes through fetch.py, so the same address checks, size caps and timeouts apply.
"""

import html
import json
import re
from datetime import datetime, timezone
from urllib.parse import parse_qs, quote, urlsplit

import fetch


def get_json(url, headers=None):
    page = fetch.fetch(url)
    try:
        return json.loads(page["text"])
    except ValueError:
        raise fetch.Unreadable("the site's API did not answer with JSON")


def html_text(fragment, base):
    if not fragment:
        return ""
    _, text = fetch.page_text(f"<html><body>{fragment}</body></html>".encode("utf-8"), base, "utf-8")
    return text


def day(value):
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d")
        return str(value)[:10]
    except Exception:
        return ""


# MARK: GitHub: a file's raw text instead of the page around it.


# Release notes, issues and pull requests come from GitHub's REST API: their pages load the notes and comments with
# scripts, so a plain fetch of github.com/openai/codex/releases on 2026-12-08 had the version list but not the notes.
# Without a token the API allows 60 requests an hour per address; past that the adapter fails and the page is fetched.
GITHUB_API = "https://api.github.com/repos"


def github(url):
    parts = urlsplit(url)
    if parts.hostname not in ("github.com", "www.github.com"):
        return None
    match = re.match(r"^/([^/]+)/([^/]+)/blob/(.+)$", parts.path)
    if match:
        owner, repo, rest = match.groups()
        page = fetch.fetch(f"https://raw.githubusercontent.com/{owner}/{repo}/{rest}")
        return {"url": url, "title": f"{owner}/{repo}: {rest.split('/', 1)[-1]}", "text": page["text"]}
    match = re.match(r"^/([^/]+)/([^/]+)/releases(?:/(tag|latest)(?:/(.+))?)?/?$", parts.path)
    if match:
        return github_releases(url, *match.groups())
    match = re.match(r"^/([^/]+)/([^/]+)/(issues|pull)/(\d+)/?$", parts.path)
    if match:
        return github_issue(url, *match.groups())
    return None


def _release(item):
    flags = [word for word, on in (("pre-release", item.get("prerelease")), ("draft", item.get("draft"))) if on]
    head = f"## {item.get('name') or item.get('tag_name')} ({item.get('tag_name')}), published {day(item.get('published_at'))}"
    return head + (f" [{', '.join(flags)}]" if flags else "") + "\n\n" + (item.get("body") or "").strip()


def github_releases(url, owner, repo, kind, tag):
    if kind == "tag" and tag:
        items = [get_json(f"{GITHUB_API}/{owner}/{repo}/releases/tags/{quote(tag, safe='')}")]
    elif kind == "latest":
        items = [get_json(f"{GITHUB_API}/{owner}/{repo}/releases/latest")]
    else:
        # The newest few (pre-releases included), after the latest full release, which the page shows first. Five,
        # because each release in the API's list carries its assets and a long list runs past fetch.py's size cap.
        items = get_json(f"{GITHUB_API}/{owner}/{repo}/releases?per_page=5")
        try:
            latest = get_json(f"{GITHUB_API}/{owner}/{repo}/releases/latest")
        except fetch.Unreadable:
            latest = None
        if isinstance(latest, dict) and "tag_name" in latest and isinstance(items, list):
            items = [dict(latest, name=f"Latest release: {latest.get('name') or latest['tag_name']}")] + [
                item for item in items if isinstance(item, dict) and item.get("tag_name") != latest["tag_name"]]
    if not isinstance(items, list) or not all(isinstance(item, dict) and "tag_name" in item for item in items):
        raise fetch.Unreadable("GitHub did not list releases")
    title = f"{owner}/{repo} releases" if len(items) != 1 else f"{owner}/{repo} {items[0].get('name') or items[0].get('tag_name')}"
    return {"url": url, "title": title, "text": "\n\n".join(_release(item) for item in items)}


def github_issue(url, owner, repo, kind, number):
    issue = get_json(f"{GITHUB_API}/{owner}/{repo}/issues/{number}")
    if not isinstance(issue, dict) or "number" not in issue:
        raise fetch.Unreadable("GitHub did not return the issue")
    state = issue.get("state") or ""
    if issue.get("pull_request"):
        state = "merged" if (issue["pull_request"] or {}).get("merged_at") else state
    labels = ", ".join(label.get("name", "") for label in issue.get("labels") or [] if isinstance(label, dict))
    out = [f"{'Pull request' if issue.get('pull_request') else 'Issue'} #{number} by {(issue.get('user') or {}).get('login')}, "
           f"{day(issue.get('created_at'))}, {state}" + (f", labels: {labels}" if labels else ""),
           (issue.get("body") or "").strip()]
    if issue.get("comments"):
        comments = get_json(f"{GITHUB_API}/{owner}/{repo}/issues/{number}/comments?per_page=100")
        for comment in comments if isinstance(comments, list) else []:
            out.append(f"### {(comment.get('user') or {}).get('login')}, {day(comment.get('created_at'))}\n\n"
                       + (comment.get("body") or "").strip())
    return {"url": url, "title": f"{issue.get('title')} · {owner}/{repo}#{number}", "text": "\n\n".join(out)}


# MARK: Discourse forums: the topic's JSON, every post, instead of a JavaScript app.

DISCOURSE_MAX = 200
DISCOURSE_TOPIC = re.compile(r"^/t/(?:[^/]+/)?(\d+)(?:/(\d+))?/?$")


def discourse(url):
    parts = urlsplit(url)
    match = DISCOURSE_TOPIC.match(parts.path)
    if not match:
        return None
    topic = match.group(1)
    base = f"{parts.scheme}://{parts.netloc}/t/{topic}"
    # The topic's JSON holds its first 20 posts and the ids of the rest, fetched 20 at a time. (The print view, which
    # has every post at once, is limited to a few requests an hour per address: HTTP 422 after that.)
    data = get_json(base + ".json")
    stream = data.get("post_stream") or {}
    posts = stream.get("posts")
    if not isinstance(posts, list):
        raise fetch.Unreadable("not a Discourse topic")
    have = {post.get("id") for post in posts}
    rest = [i for i in stream.get("stream") or [] if i not in have][:DISCOURSE_MAX - len(posts)]
    for start in range(0, len(rest), 20):
        ids = "&".join(f"post_ids[]={i}" for i in rest[start:start + 20])
        try:
            more = (get_json(f"{base}/posts.json?{ids}").get("post_stream") or {}).get("posts") or []
        except fetch.Unreadable:
            break
        posts += [post for post in more if isinstance(post, dict)]
    posts.sort(key=lambda post: post.get("post_number") or 0)
    out = []
    for post in posts:
        who = post.get("username") or post.get("name") or "?"
        header = f"### #{post.get('post_number')} {who}, {day(post.get('created_at'))}"
        if post.get("accepted_answer"):
            header += " (accepted answer)"
        out.append(header + "\n\n" + html_text(post.get("cooked"), url))
    count = data.get("posts_count") or len(posts)
    if count > len(posts):
        out.append(f"[{len(posts)} of {count} posts shown]")
    return {"url": url, "title": data.get("title") or "", "text": "\n\n".join(out)}


# MARK: Stack Exchange: the question and its answers from the public API.

SE_SITES = {"stackoverflow.com": "stackoverflow", "superuser.com": "superuser", "serverfault.com": "serverfault",
            "askubuntu.com": "askubuntu", "mathoverflow.net": "mathoverflow", "stackapps.com": "stackapps"}


def stackexchange(url):
    parts = urlsplit(url)
    host = (parts.hostname or "").removeprefix("www.")
    site = SE_SITES.get(host) or (host.removesuffix(".stackexchange.com") if host.endswith(".stackexchange.com") else None)
    match = re.match(r"^/(?:questions|q)/(\d+)", parts.path)
    if not site or not match:
        return None
    question = match.group(1)
    api = "https://api.stackexchange.com/2.3"
    q = get_json(f"{api}/questions/{question}?site={site}&filter=withbody")
    items = q.get("items") or []
    if not items:
        raise fetch.Unreadable(q.get("error_message") or "no such question")
    item = items[0]
    out = [f"Asked {day(item.get('creation_date'))}, score {item.get('score')}, tags: {', '.join(item.get('tags') or [])}",
           html_text(item.get("body"), url)]
    answers = get_json(f"{api}/questions/{question}/answers?site={site}&filter=withbody&sort=votes&order=desc&pagesize=15")
    for answer in answers.get("items") or []:
        mark = " (accepted)" if answer.get("is_accepted") else ""
        out.append(f"## Answer{mark}, score {answer.get('score')}, {day(answer.get('creation_date'))}\n\n" + html_text(answer.get("body"), url))
    return {"url": url, "title": html.unescape(item.get("title") or ""), "text": "\n\n".join(out)}


# MARK: Hacker News: the item and its comment tree from the Algolia API.


def hackernews(url):
    parts = urlsplit(url)
    if parts.hostname != "news.ycombinator.com" or parts.path != "/item":
        return None
    item = (parse_qs(parts.query).get("id") or [""])[0]
    if not item.isdigit():
        return None
    data = get_json(f"https://hn.algolia.com/api/v1/items/{item}")
    out = [f"{data.get('type') or 'item'} by {data.get('author') or '?'}, {day(data.get('created_at'))}"
           + (f", {data.get('points')} points" if data.get("points") is not None else "")]
    if data.get("story_id") and data.get("story_id") != data.get("id"):
        try:
            story = get_json(f"https://hn.algolia.com/api/v1/items/{data['story_id']}")
            out[0] += f", on: {story.get('title')} (https://news.ycombinator.com/item?id={data['story_id']})"
        except fetch.Unreadable:
            pass
    if data.get("url"):
        out.append(f"Link: {data['url']}")
    if data.get("text"):
        out.append(html_text(data["text"], url))

    def walk(node, depth):
        for child in node.get("children") or []:
            if child.get("text"):
                body = html_text(child["text"], url).replace("\n", "\n" + "  " * depth)
                out.append("  " * depth + f"- {child.get('author') or '?'}: {body}")
            if len(out) < 400:
                walk(child, depth + 1)

    walk(data, 0)
    title = data.get("title") or (f"Comment by {data.get('author')}" if data.get("author") else "")
    return {"url": url, "title": title, "text": "\n\n".join(out)}


# MARK: X (Twitter): the post from FxTwitter's public API, since x.com shows nothing without JavaScript and a login.


def twitter(url):
    parts = urlsplit(url)
    host = (parts.hostname or "").removeprefix("www.").removeprefix("mobile.")
    # Nitter and xcancel mirrors use the same paths; many mirrors are gone, so read the post from the API instead.
    if host not in ("x.com", "twitter.com", "xcancel.com") and not host.startswith("nitter."):
        return None
    match = re.match(r"^/([^/]+)/status(?:es)?/(\d+)", parts.path)
    if not match:
        return None
    user, status = match.groups()
    data = get_json(f"https://api.fxtwitter.com/{user}/status/{status}")
    tweet = data.get("tweet")
    if not tweet:
        raise fetch.Unreadable(data.get("message") or "no such post")
    author = tweet.get("author") or {}
    out = [f"{author.get('name')} (@{author.get('screen_name')}), {day(tweet.get('created_timestamp'))}",
           tweet.get("text") or ""]
    article = tweet.get("article")
    if isinstance(article, dict):
        out.append(f"# {article.get('title') or ''}")
        for block in (article.get("content") or {}).get("blocks") or []:
            if block.get("text"):
                out.append(block["text"])
    quote_ = tweet.get("quote")
    if isinstance(quote_, dict):
        out.append(f"Quoting @{(quote_.get('author') or {}).get('screen_name')}: {quote_.get('text') or ''}")
    for kind in ("photos", "videos"):
        for media in ((tweet.get("media") or {}).get(kind) or []):
            if media.get("altText"):
                out.append(f"[{kind[:-1]}: {media['altText']}]")
    out.append(f"Replies {tweet.get('replies')}, reposts {tweet.get('retweets')}, likes {tweet.get('likes')}, views {tweet.get('views')}")
    return {"url": url, "title": f"Post by @{author.get('screen_name')}", "text": "\n\n".join(x for x in out if x)}


# MARK: Apple developer documentation: the DocC JSON behind the JavaScript page.


def _docc_inline(nodes, refs):
    out = []
    for node in nodes or []:
        kind = node.get("type")
        if kind == "text":
            out.append(node.get("text", ""))
        elif kind == "codeVoice":
            out.append(f"`{node.get('code', '')}`")
        elif kind in ("emphasis", "strong", "newTerm", "inlineHead"):
            out.append(_docc_inline(node.get("inlineContent"), refs))
        elif kind == "reference":
            ref = refs.get(node.get("identifier"), {})
            out.append(ref.get("title") or node.get("identifier", "").rsplit("/", 1)[-1])
        elif kind == "link":
            out.append(node.get("title") or node.get("destination", ""))
        elif "inlineContent" in node:
            out.append(_docc_inline(node["inlineContent"], refs))
    return "".join(out)


def _docc_blocks(nodes, refs, out):
    for node in nodes or []:
        kind = node.get("type")
        if kind == "heading":
            out.append("#" * min(6, (node.get("level") or 2) + 1) + " " + (node.get("text") or ""))
        elif kind == "paragraph":
            out.append(_docc_inline(node.get("inlineContent"), refs))
        elif kind == "codeListing":
            out.append("```\n" + "\n".join(node.get("code") or []) + "\n```")
        elif kind in ("unorderedList", "orderedList"):
            for item in node.get("items") or []:
                inner = []
                _docc_blocks(item.get("content"), refs, inner)
                out.append("- " + " ".join(inner))
        elif kind == "aside":
            inner = []
            _docc_blocks(node.get("content"), refs, inner)
            out.append(f"> {node.get('name') or node.get('style') or 'Note'}: " + " ".join(inner))
        elif kind == "table":
            for row in node.get("rows") or []:
                cells = []
                for cell in row:
                    inner = []
                    _docc_blocks(cell, refs, inner)
                    cells.append(" ".join(inner))
                out.append(" | ".join(cells))
        elif kind == "termList":
            for item in node.get("items") or []:
                inner = []
                _docc_blocks((item.get("definition") or {}).get("content"), refs, inner)
                out.append(f"- {_docc_inline((item.get('term') or {}).get('inlineContent'), refs)}: " + " ".join(inner))
        elif "content" in node and isinstance(node["content"], list):
            _docc_blocks(node["content"], refs, out)


def apple(url):
    parts = urlsplit(url)
    if parts.hostname != "developer.apple.com":
        return None
    match = re.match(r"^/(documentation|tutorials)/(.+?)/?$", parts.path)
    if not match or match.group(1) == "tutorials" and match.group(2).startswith("data/"):
        return None
    data = get_json(f"https://developer.apple.com/tutorials/data/{match.group(1)}/{match.group(2).lower()}.json")
    refs = data.get("references") or {}
    meta = data.get("metadata") or {}
    out = []
    if meta.get("platforms"):
        out.append("Platforms: " + ", ".join(f"{p.get('name')} {p.get('introducedAt', '')}{' (beta)' if p.get('beta') else ''}{' deprecated' if p.get('deprecated') else ''}".strip() for p in meta["platforms"]))
    if data.get("abstract"):
        out.append(_docc_inline(data["abstract"], refs))
    for section in data.get("primaryContentSections") or []:
        if section.get("kind") == "declarations":
            for declaration in section.get("declarations") or []:
                out.append("```\n" + "".join(t.get("text", "") for t in declaration.get("tokens") or []) + "\n```")
        elif section.get("kind") == "parameters":
            out.append("## Parameters")
            for parameter in section.get("parameters") or []:
                inner = []
                _docc_blocks(parameter.get("content"), refs, inner)
                out.append(f"- {parameter.get('name')}: " + " ".join(inner))
        else:
            _docc_blocks(section.get("content"), refs, out)
    for group_key in ("topicSections", "relationshipsSections", "seeAlsoSections"):
        for section in data.get(group_key) or []:
            names = [refs.get(i, {}).get("title") or i.rsplit("/", 1)[-1] for i in section.get("identifiers") or []]
            if names:
                out.append(f"## {section.get('title') or group_key}\n" + "\n".join(f"- {n}: {_docc_inline(refs.get(i, {}).get('abstract'), refs)}" for n, i in zip(names, section.get("identifiers") or [])))
    title = meta.get("title") or ""
    return {"url": url, "title": title, "text": "\n\n".join(x for x in out if x)}


# MARK: Reddit: the thread from the Arctic Shift archive, then Reddit's own JSON view.
#
# Reddit refuses logged-out machine reads: its .json views answered 403 or a JavaScript check from a home address and
# from every VPN exit tried on 2026-12-08. Arctic Shift (arctic-shift.photon-reddit.com) archives posts and comments
# shortly after they are written, so a thread's text comes from there, labelled; scores and counts may lag the live
# thread.

ARCTIC = "https://arctic-shift.photon-reddit.com/api"


def reddit(url):
    parts = urlsplit(url)
    host = parts.hostname or ""
    if not (host == "reddit.com" or host.endswith(".reddit.com")):
        return None
    match = re.search(r"/comments/([a-z0-9]+)", parts.path)
    if not match:
        return None
    post_id = match.group(1)
    errors = []
    for source in ("arctic", "reddit"):
        try:
            if source == "arctic":
                posts = (get_json(f"{ARCTIC}/posts/ids?ids={post_id}") or {}).get("data") or []
                if not posts:
                    raise fetch.Unreadable("the archive has no such post")
                tree = (get_json(f"{ARCTIC}/comments/tree?link_id={post_id}&limit=300") or {}).get("data") or []
                post = posts[0]
            else:
                data = get_json(f"https://old.reddit.com{parts.path.rstrip('/')}/.json?limit=200&raw_json=1")
                if not isinstance(data, list) or len(data) < 2:
                    raise fetch.Unreadable("reddit did not return the thread")
                post, tree = data[0]["data"]["children"][0]["data"], data[1]["data"]["children"]
        except (fetch.Unreadable, KeyError, IndexError, TypeError, AttributeError) as error:
            errors.append(f"{source}: {error}")
            continue
        wanted = re.match(r"^/r/([^/]+)/", parts.path)
        if wanted and (post.get("subreddit") or "").lower() != wanted.group(1).lower():
            errors.append(f"{source}: post {post_id} is in r/{post.get('subreddit')}, not r/{wanted.group(1)}")
            continue
        page = reddit_page(url, post, tree)
        if source == "arctic":
            page["text"] = "[From the Arctic Shift archive of Reddit; scores and late comments may differ from the live thread.]\n\n" + page["text"]
        return page
    raise fetch.Unreadable("; ".join(errors))


def reddit_page(url, post, tree):
    out = [f"r/{post.get('subreddit')} · u/{post.get('author')} · {day(post.get('created_utc'))} · score {post.get('score')} · {post.get('num_comments')} comments"]
    if post.get("selftext"):
        out.append(html.unescape(post["selftext"]))
    elif post.get("url") and post.get("url") != url:
        out.append(f"Link: {post['url']}")

    def walk(children, depth):
        for child in children:
            body = child.get("data") or {}
            if child.get("kind") != "t1" or not body.get("body"):
                continue
            text = html.unescape(body["body"]).replace("\n", "\n" + "  " * depth)
            out.append("  " * depth + f"- u/{body.get('author')} ({body.get('score')}): {text}")
            replies = body.get("replies")
            if isinstance(replies, dict):
                walk((replies.get("data") or {}).get("children") or [], depth + 1)

    walk(tree, 0)
    return {"url": url, "title": html.unescape(post.get("title") or ""), "text": "\n\n".join(out)}


# MARK: PubMed: the abstract from NCBI's E-utilities, since the page answers scripts with an empty shell.


def pubmed(url):
    parts = urlsplit(url)
    if parts.hostname not in ("pubmed.ncbi.nlm.nih.gov", "www.ncbi.nlm.nih.gov"):
        return None
    match = re.match(r"^/(?:pubmed/)?(\d+)/?$", parts.path)
    if not match:
        return None
    pmid = match.group(1)
    page = fetch.fetch(f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?db=pubmed&id={pmid}&rettype=abstract&retmode=text")
    text = page["text"].strip()
    if len(text) < 80:
        raise fetch.Unreadable("PubMed returned no abstract")
    title = next((block.replace("\n", " ").strip() for block in text.split("\n\n")[1:2]), "")
    return {"url": url, "title": title, "text": text}


# MARK: YouTube: the video's title, channel, date and description from the watch page's player data.

YOUTUBE_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")


def youtube(url):
    parts = urlsplit(url)
    host = (parts.hostname or "").removeprefix("www.").removeprefix("m.")
    if host == "youtu.be":
        video = parts.path.strip("/").split("/")[0]
    elif host == "youtube.com" and parts.path == "/watch":
        video = (parse_qs(parts.query).get("v") or [""])[0]
    elif host == "youtube.com" and re.match(r"^/(shorts|live|embed)/", parts.path):
        video = parts.path.split("/")[2]
    else:
        return None
    if not YOUTUBE_ID.match(video or ""):
        return None
    # SOCS skips the cookie-consent page YouTube shows to European addresses.
    with fetch.session_for(impersonate="chrome", headers={"cookie": "SOCS=CAI"}) as session:
        body = session.get(f"https://www.youtube.com/watch?v={video}&hl=en", timeout=20, allow_redirects=True).text
    match = re.search(r"ytInitialPlayerResponse\s*=\s*(\{.+?\})\s*;\s*(?:var |</script>)", body, re.S)
    if not match:
        raise fetch.Unreadable("the watch page had no player data")
    details = json.loads(match.group(1)).get("videoDetails") or {}
    micro = re.search(r'"uploadDate":"([^"]+)"', body) or re.search(r'"publishDate":"([^"]+)"', body)
    minutes, seconds = divmod(int(details.get("lengthSeconds") or 0), 60)
    head = (f"{details.get('author')} · {micro.group(1)[:10] if micro else '?'} · {minutes}:{seconds:02d} · "
            f"{int(details.get('viewCount') or 0):,} views")
    text = head + "\n\n" + (details.get("shortDescription") or "(no description)")
    return {"url": url, "title": details.get("title") or "", "text": text}


# MARK: Shopify stores: the product or collection from the store's own JSON, when the page needs scripts.


def shopify(url):
    parts = urlsplit(url)
    product = re.match(r"^(?:/[a-z]{2}(?:-[a-z]{2})?)?(?:/collections/[^/]+)?/products/([^/?#.]+)/?$", parts.path)
    collection = re.match(r"^(?:/[a-z]{2}(?:-[a-z]{2})?)?/collections/([^/?#.]+)/?$", parts.path)
    origin = f"{parts.scheme}://{parts.netloc}"
    if product:
        data = get_json(f"{origin}/products/{product.group(1)}.js")
        if not isinstance(data, dict) or "variants" not in data:
            raise fetch.Unreadable("not a Shopify product")
        return {"url": url, "title": data.get("title") or "", "text": shopify_product(data, origin)}
    if collection:
        data = get_json(f"{origin}/collections/{collection.group(1)}/products.json?limit=50")
        items = data.get("products") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise fetch.Unreadable("not a Shopify collection")
        out = []
        for item in items:
            prices = sorted({v.get("price") for v in item.get("variants") or [] if v.get("price")}, key=float)
            price = prices[0] if len(prices) == 1 else (f"{prices[0]}–{prices[-1]}" if prices else "?")
            out.append(f"- {item.get('title')} · {price} · {origin}/products/{item.get('handle')}")
        return {"url": url, "title": collection.group(1).replace("-", " "), "text": f"{len(items)} products\n\n" + "\n".join(out)}
    return None


def shopify_product(data, origin):
    cents = lambda value: f"{value / 100:.2f}" if isinstance(value, (int, float)) else str(value)
    out = [f"Vendor: {data.get('vendor')} · Type: {data.get('type')}" + (f" · Tags: {', '.join(data.get('tags') or [])}" if data.get("tags") else "")]
    for variant in data.get("variants") or []:
        stock = "in stock" if variant.get("available") else "sold out"
        compare = f" (was {cents(variant['compare_at_price'])})" if variant.get("compare_at_price") else ""
        out.append(f"- {variant.get('title')}: {cents(variant.get('price'))}{compare}, {stock}" + (f", SKU {variant['sku']}" if variant.get("sku") else ""))
    out.append(html_text(data.get("description"), origin))
    return "\n".join(out[:1]) + "\n\n" + "\n".join(out[1:-1]) + "\n\n" + out[-1]


# Adapters tried before the page itself, and after it (none at the moment: an adapter goes after when the page usually
# reads fine and the adapter is a fallback).
FIRST = [("github", github), ("stackexchange", stackexchange), ("hackernews", hackernews), ("x", twitter),
         ("apple", apple), ("discourse", discourse), ("reddit", reddit), ("pubmed", pubmed), ("youtube", youtube)]
AFTER = [("shopify", shopify)]


def routes(url, after=False):
    """(name, callable) for each adapter that handles `url`; each callable returns a page or raises."""
    found = []
    for name, adapter in (AFTER if after else FIRST):
        found.append((name, (lambda adapter=adapter: adapter(url))))
    return found
