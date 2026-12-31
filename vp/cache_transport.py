"""Restricted HTTP transport for generation-pinned worker downloads."""

import json
import urllib.request
from urllib.parse import quote, urlencode
from urllib.request import Request

_STORAGE = "https://storage.googleapis.com"
_TOKEN = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _opener(context=None):
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirect(),
        urllib.request.HTTPSHandler(context=context),
    )


def _url(bucket, name):
    return f"{_STORAGE}/storage/v1/b/{bucket}/o/{quote(name, safe='')}"


def download(desc):
    client = _opener()
    metadata = Request(_TOKEN, headers={"Metadata-Flavor": "Google"})
    with client.open(metadata, timeout=5) as response:
        token = json.load(response)["access_token"]
    url = _url(desc["bucket"], desc["object"])
    query = urlencode({"alt": "media", "generation": desc["generation"]})
    request = Request(url + "?" + query, headers={"Authorization": "Bearer " + token})
    response = client.open(request, timeout=300)
    if (
        response.status != 200
        or response.headers.get("x-goog-generation") != desc["generation"]
    ):
        response.close()
        raise ValueError("Unexpected object generation")
    return response
