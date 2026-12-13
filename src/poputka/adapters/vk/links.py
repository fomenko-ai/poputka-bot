from urllib.parse import urlsplit


def document_link(url: str, title: str) -> str:
    # Match the entire hostname, not a string prefix or a domain in the query.
    if urlsplit(url).hostname == "vk.ru":
        return f"[{url}|{title}]"
    return f"{title}: {url}"
