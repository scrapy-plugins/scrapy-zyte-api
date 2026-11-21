from collections import OrderedDict, defaultdict
from copy import deepcopy
from typing import Annotated

import pytest

pytest.importorskip("scrapy_poet")

import attrs
import web_poet
from scrapy import Request, Spider
from scrapy.crawler import Crawler
from scrapy.statscollectors import MemoryStatsCollector
from scrapy_poet import DummyResponse
from scrapy_poet.utils.testing import HtmlResource
from scrapy_poet.utils.testing import crawl_single_item_async as _crawl_single_item
from twisted.internet.defer import Deferred
from twisted.internet.protocol import Protocol
from twisted.web.client import Agent
from web_poet import (
    AnyResponse,
    BrowserHtml,
    BrowserResponse,
    HttpResponse,
    ItemPage,
    css_get,
    default_registry,
    field,
    handle_urls,
)
from web_poet.mixins import ResponseShortcutsMixin
from web_poet.pages import get_item_cls
from zyte_common_items import (
    AutoProductPage,
    BasePage,
    BaseProductPage,
    CustomAttributes,
    CustomAttributesValues,
    Product,
    ProductNavigation,
)
from zyte_common_items.fields import auto_field

from scrapy_zyte_api import (
    Actions,
    CapturedResponse,
    ExtractFrom,
    Geolocation,
    NetworkCapture,
    Screenshot,
    ZyteApiParams,
    actions,
    custom_attrs,
    network_capture,
    zyte_api_params,
)
from scrapy_zyte_api._params import _EXTRACT_KEYS
from scrapy_zyte_api.handler import ScrapyZyteAPIDownloadHandler
from scrapy_zyte_api.providers import (
    _AUTO_PAGES,
    _ITEM_KEYWORDS,
    ZyteApiProvider,
    _build_zyte_api_provider_meta,
    _get_zyte_api_provider_params,
    _set_in_provider_meta_cache,
    _warned_dependency_managed_params,
)
from scrapy_zyte_api.utils import maybe_deferred_to_future

from . import _REACTORLESS, _SCRAPY_FROSTWORK, SETTINGS, deferred_f_from_coro_f
from .mockserver import get_ephemeral_port

if not _REACTORLESS:
    # Importing the reactor is forbidden when running without one; these
    # imports are only used by tests that are skipped in that mode.
    from twisted.internet import reactor


# Some tests fetch a URL through a Twisted Agent to inspect the mock server,
# which is not possible without a reactor.
requires_reactor = pytest.mark.skipif(
    _REACTORLESS,
    reason="Uses a Twisted Agent to fetch a URL, which requires a reactor.",
)

PROVIDER_PARAMS = {"geolocation": "IE"}


def read_body_without_abort(response):
    """Read response body using deliverBody to avoid deprecated readBody warning.

    Returns a Twisted Deferred that fires with the body bytes.
    """
    d: Deferred[bytes] = Deferred()

    class BodyCollector(Protocol):
        def __init__(self):
            self._buf = []

        def dataReceived(self, data):
            self._buf.append(data)

        def connectionLost(self, reason):  # type: ignore[override]
            d.callback(b"".join(self._buf))

    response.deliverBody(BodyCollector())
    return maybe_deferred_to_future(d)


@attrs.define
class ProductPage(BasePage):
    html: BrowserHtml
    response: BrowserResponse
    product: Product


@attrs.define
class ProductNavigationPage(BasePage):
    html: BrowserHtml
    response: BrowserResponse
    product_nav: ProductNavigation


class ZyteAPISpider(Spider):
    name: str = "test_spider"
    url: str

    def get_start_request(self):
        return Request(self.url, callback=self.parse_)  # type: ignore[arg-type]

    async def start(self):
        yield self.get_start_request()

    def start_requests(self):
        yield self.get_start_request()

    def parse_(self, response: DummyResponse, page: ProductPage):
        yield {
            "html": page.html,
            "response_html": page.response.html,
            "product": page.product,
        }


class ZyteAPIProviderMetaSpider(ZyteAPISpider):
    url: str

    def get_start_request(self):
        return Request(
            self.url,
            callback=self.parse_,  # type: ignore[arg-type]
            meta={"zyte_api_provider": PROVIDER_PARAMS},
        )

    def parse_(self, response: DummyResponse, page: ProductPage):
        yield {
            "html": page.html,
            "response_html": page.response.html,
            "product": page.product,
        }


@deferred_f_from_coro_f
async def test_provider(mockserver):
    settings = deepcopy(SETTINGS)
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}
    item, url, _ = await _crawl_single_item(ZyteAPISpider, HtmlResource, settings)
    assert item["html"] == "<html><body>Hello<h1>World!</h1></body></html>"
    assert item["response_html"] == "<html><body>Hello<h1>World!</h1></body></html>"
    assert item["product"] == Product.from_dict(
        {
            "url": url,
            "name": "Product name",
            "price": "10",
            "currency": "USD",
        }
    )


@attrs.define
class MyItem:
    url: str


@attrs.define
class MyPage(ItemPage[MyItem]):
    response: BrowserResponse

    @field
    def url(self) -> str:
        return str(self.response.url)


@requires_reactor
@deferred_f_from_coro_f
async def test_itemprovider_requests_direct_dependencies(fresh_mockserver):
    class ItemDepSpider(ZyteAPISpider):
        def parse_(  # type: ignore[override]
            self,
            response: DummyResponse,
            browser_response: BrowserResponse,
            product: Product,
        ):
            yield {
                "product": product,
                "browser_response": browser_response,
            }

    port = get_ephemeral_port()
    handle_urls(f"{fresh_mockserver.host}:{port}")(MyPage)

    settings = deepcopy(SETTINGS)
    settings["ZYTE_API_URL"] = fresh_mockserver.urljoin("/")
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 1100}
    item, *_ = await _crawl_single_item(
        ItemDepSpider, HtmlResource, settings, port=port
    )
    count_resp = await maybe_deferred_to_future(
        Agent(reactor).request(b"GET", fresh_mockserver.urljoin("/count").encode())
    )
    call_count = int((await read_body_without_abort(count_resp)).decode())
    assert call_count == 1
    assert "browser_response" in item
    assert "product" in item


@requires_reactor
@deferred_f_from_coro_f
async def test_itemprovider_requests_indirect_dependencies(fresh_mockserver):
    class ItemDepSpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, product: Product, my_item: MyItem):  # type: ignore[override]
            yield {
                "product": product,
                "my_item": my_item,
            }

    port = get_ephemeral_port()
    handle_urls(f"{fresh_mockserver.host}:{port}")(MyPage)

    settings = deepcopy(SETTINGS)
    settings["ZYTE_API_URL"] = fresh_mockserver.urljoin("/")
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 1100}
    item, *_ = await _crawl_single_item(
        ItemDepSpider, HtmlResource, settings, port=port
    )
    count_resp = await maybe_deferred_to_future(
        Agent(reactor).request(b"GET", fresh_mockserver.urljoin("/count").encode())
    )
    call_count = int((await read_body_without_abort(count_resp)).decode())
    assert call_count == 1
    assert "my_item" in item
    assert "product" in item


@requires_reactor
@deferred_f_from_coro_f
async def test_itemprovider_requests_indirect_dependencies_workaround(fresh_mockserver):
    class ItemDepSpider(ZyteAPISpider):
        def parse_(  # type: ignore[override]
            self,
            response: DummyResponse,
            product: Product,
            browser_response: BrowserResponse,
            my_item: MyItem,
        ):
            yield {
                "product": product,
                "my_item": my_item,
                "browser_response": browser_response,
            }

    port = get_ephemeral_port()
    handle_urls(f"{fresh_mockserver.host}:{port}")(MyPage)

    settings = deepcopy(SETTINGS)
    settings["ZYTE_API_URL"] = fresh_mockserver.urljoin("/")
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 1}
    item, *_ = await _crawl_single_item(
        ItemDepSpider, HtmlResource, settings, port=port
    )
    count_resp = await maybe_deferred_to_future(
        Agent(reactor).request(b"GET", fresh_mockserver.urljoin("/count").encode())
    )
    call_count = int((await read_body_without_abort(count_resp)).decode())
    assert call_count == 1
    assert "my_item" in item
    assert "product" in item
    assert "browser_response" in item


@deferred_f_from_coro_f
async def test_provider_params_setting(mockserver):
    settings = deepcopy(SETTINGS)
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}
    settings["ZYTE_API_PROVIDER_PARAMS"] = PROVIDER_PARAMS
    _, _, crawler = await _crawl_single_item(ZyteAPISpider, HtmlResource, settings)
    assert crawler.stats.get_value("scrapy-zyte-api/request_args/browserHtml") == 1
    assert crawler.stats.get_value("scrapy-zyte-api/request_args/geolocation") == 1


@deferred_f_from_coro_f
async def test_provider_params_meta(mockserver):
    settings = deepcopy(SETTINGS)
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}
    _, _, crawler = await _crawl_single_item(
        ZyteAPIProviderMetaSpider, HtmlResource, settings
    )
    assert crawler.stats.get_value("scrapy-zyte-api/request_args/browserHtml") == 1
    assert crawler.stats.get_value("scrapy-zyte-api/request_args/geolocation") == 1


@deferred_f_from_coro_f
async def test_provider_params_remove_unused_options(mockserver):
    settings = deepcopy(SETTINGS)
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}
    settings["ZYTE_API_PROVIDER_PARAMS"] = {
        "productOptions": {"extractFrom": "httpResponseBody"},
        "productNavigationOptions": {"extractFrom": "httpResponseBody"},
    }
    _, _, crawler = await _crawl_single_item(ZyteAPISpider, HtmlResource, settings)
    assert crawler.stats.get_value("scrapy-zyte-api/request_args/product") == 1
    assert crawler.stats.get_value("scrapy-zyte-api/request_args/productOptions") == 1
    assert (
        crawler.stats.get_value("scrapy-zyte-api/request_args/productNavigationOptions")
        is None
    )


@deferred_f_from_coro_f
async def test_provider_extractfrom(mockserver):
    @attrs.define
    class AnnotatedProductPage(BasePage):
        product: Annotated[Product, ExtractFrom.httpResponseBody]
        product2: Annotated[Product, ExtractFrom.httpResponseBody]

    class AnnotatedZyteAPISpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: AnnotatedProductPage):  # type: ignore[override]
            yield {
                "product": page.product,
                "product2": page.product,
            }

    settings = deepcopy(SETTINGS)
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}

    item, url, _ = await _crawl_single_item(
        AnnotatedZyteAPISpider, HtmlResource, settings
    )
    assert item["product"] == Product.from_dict(
        {
            "url": url,
            "name": "Product name (from httpResponseBody)",
            "price": "10",
            "currency": "USD",
        }
    )


@pytest.mark.usefixtures("twisted_logging")
@deferred_f_from_coro_f
async def test_provider_extractfrom_double(mockserver, caplog):
    @attrs.define
    class AnnotatedProductPage(BasePage):
        product: Annotated[Product, ExtractFrom.httpResponseBody]
        product2: Annotated[Product, ExtractFrom.browserHtml]

    class AnnotatedZyteAPISpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: AnnotatedProductPage):  # type: ignore[override]
            yield {
                "product": page.product,
            }

    settings = deepcopy(SETTINGS)
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}

    item, _, _ = await _crawl_single_item(
        AnnotatedZyteAPISpider, HtmlResource, settings
    )
    assert item is None
    assert "Multiple different extractFrom specified for product" in caplog.text


@deferred_f_from_coro_f
async def test_provider_extractfrom_override(mockserver):
    @attrs.define
    class AnnotatedProductPage(BasePage):
        product: Annotated[Product, ExtractFrom.httpResponseBody]

    class AnnotatedZyteAPISpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: AnnotatedProductPage):  # type: ignore[override]
            yield {
                "product": page.product,
            }

    settings = deepcopy(SETTINGS)
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}
    settings["ZYTE_API_PROVIDER_PARAMS"] = {
        "productOptions": {"extractFrom": "browserHtml"}
    }

    item, url, _ = await _crawl_single_item(
        AnnotatedZyteAPISpider, HtmlResource, settings
    )
    assert item["product"] == Product.from_dict(
        {
            "url": url,
            "name": "Product name",
            "price": "10",
            "currency": "USD",
        }
    )


@deferred_f_from_coro_f
async def test_provider_geolocation(mockserver):
    @attrs.define
    class GeoProductPage(BasePage):
        product: Product
        geolocation: Annotated[Geolocation, "DE"]

    class GeoZyteAPISpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: GeoProductPage):  # type: ignore[override]
            yield {
                "product": page.product,
            }

    settings = deepcopy(SETTINGS)
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}

    item, *_ = await _crawl_single_item(GeoZyteAPISpider, HtmlResource, settings)
    assert item["product"].name == "Product name (country DE)"


@pytest.mark.usefixtures("twisted_logging")
@deferred_f_from_coro_f
async def test_provider_geolocation_unannotated(mockserver, caplog):
    @attrs.define
    class GeoProductPage(BasePage):
        product: Product
        geolocation: Geolocation

    class GeoZyteAPISpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: GeoProductPage):  # type: ignore[override]
            pass

    settings = deepcopy(SETTINGS)
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}

    item, *_ = await _crawl_single_item(GeoZyteAPISpider, HtmlResource, settings)
    assert item is None
    assert "Geolocation dependencies must be annotated" in caplog.text


custom_attrs_input = {
    "attr1": {"type": "string", "description": "descr1"},
    "attr2": {"type": "number", "description": "descr2"},
}


@pytest.mark.parametrize(
    "annotation",
    [
        custom_attrs(custom_attrs_input),
        custom_attrs(custom_attrs_input, None),
        custom_attrs(custom_attrs_input, {}),
        custom_attrs(custom_attrs_input, {"foo": "bar"}),
    ],
)
@deferred_f_from_coro_f
async def test_provider_custom_attrs(mockserver, annotation):
    @attrs.define
    class CustomAttrsPage(BasePage):
        product: Product
        custom_attrs: Annotated[CustomAttributes, annotation]

    class CustomAttrsZyteAPISpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: CustomAttrsPage):  # type: ignore[override]
            yield {
                "product": page.product,
                "custom_attrs": page.custom_attrs,
            }

    settings = deepcopy(SETTINGS)
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}

    item, url, _ = await _crawl_single_item(
        CustomAttrsZyteAPISpider, HtmlResource, settings
    )
    assert item["product"] == Product.from_dict(
        {
            "url": url,
            "name": "Product name",
            "price": "10",
            "currency": "USD",
        }
    )
    assert item["custom_attrs"] == CustomAttributes.from_dict(
        {
            "values": {
                "attr1": "foo",
                "attr2": 42,
            },
            "metadata": {"textInputTokens": 1000},
        }
    )


@deferred_f_from_coro_f
async def test_provider_custom_attrs_values(mockserver):
    @attrs.define
    class CustomAttrsPage(BasePage):
        product: Product
        custom_attrs: Annotated[
            CustomAttributesValues,
            custom_attrs(custom_attrs_input),
        ]

    class CustomAttrsZyteAPISpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: CustomAttrsPage):  # type: ignore[override]
            yield {
                "product": page.product,
                "custom_attrs": page.custom_attrs,
            }

    settings = deepcopy(SETTINGS)
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}

    item, url, _ = await _crawl_single_item(
        CustomAttrsZyteAPISpider, HtmlResource, settings
    )
    assert item["product"] == Product.from_dict(
        {
            "url": url,
            "name": "Product name",
            "price": "10",
            "currency": "USD",
        }
    )
    assert item["custom_attrs"] == {
        "attr1": "foo",
        "attr2": 42,
    }


class RecordingHandler(ScrapyZyteAPIDownloadHandler):
    """Subclasses the original handler in order to record the Zyte API parameters
    used for each downloading request.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.params = []

    def _log_request(self, params):
        self.params.append(params)


def _recorded_params(crawler: Crawler) -> list:
    assert crawler.engine
    handler = crawler.engine.downloader.handlers._handlers["http"]
    assert isinstance(handler, RecordingHandler)
    return handler.params


def provider_settings(server):
    settings = deepcopy(SETTINGS)
    settings["ZYTE_API_URL"] = server.urljoin("/")
    settings["ZYTE_API_TRANSPARENT_MODE"] = True
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 1100}
    settings["DOWNLOAD_HANDLERS"]["http"] = RecordingHandler
    return settings


class _DummySettings(dict):
    def getdict(self, key):
        return dict(self.get(key, {}))


@pytest.mark.parametrize(
    ("http_response_available", "expected_meta"),
    [
        (False, {"httpResponseBody": True, "httpResponseHeaders": True}),
        (True, {}),
    ],
)
def test_provider_meta_any_response_http_response_available(
    http_response_available, expected_meta
):
    class DummyCrawler:
        settings = _DummySettings()

    request = Request("https://example.com")
    actual_meta, html_requested = _build_zyte_api_provider_meta(
        {AnyResponse},
        request,
        DummyCrawler(),  # type: ignore[arg-type]
        http_response_available=http_response_available,
    )

    assert actual_meta == expected_meta
    assert html_requested is False


def test_provider_meta_unknown_setting_param_accepted():
    class DummyCrawler:
        settings = _DummySettings({"ZYTE_API_PROVIDER_PARAMS": {"slot": 1}})

    request = Request("https://example.com")
    assert _get_zyte_api_provider_params(request, DummyCrawler()) == {  # type: ignore[arg-type]
        "slot": 1,
    }


def test_provider_meta_unknown_request_param_accepted():
    class DummyCrawler:
        settings = _DummySettings()

    request = Request("https://example.com", meta={"zyte_api_provider": {"slot": 1}})
    assert _get_zyte_api_provider_params(request, DummyCrawler()) == {  # type: ignore[arg-type]
        "slot": 1,
    }


def test_provider_meta_none_request_param():
    class DummyCrawler:
        settings = _DummySettings()

    request = Request("https://example.com", meta={"zyte_api_provider": None})
    assert _get_zyte_api_provider_params(request, DummyCrawler()) == {}  # type: ignore[arg-type]


def test_provider_meta_invalid_request_param():
    class DummyCrawler:
        settings = _DummySettings()

    request = Request(
        "https://example.com", meta={"zyte_api_provider": ["not", "a", "dict"]}
    )
    with pytest.raises(ValueError, match="only dictionaries are supported"):
        _get_zyte_api_provider_params(request, DummyCrawler())  # type: ignore[arg-type]


def test_provider_meta_annotated_item_without_extract_from():
    class DummyCrawler:
        settings = _DummySettings()

    request = Request("https://example.com")
    meta, html_requested = _build_zyte_api_provider_meta(
        {Annotated[Product, "unrelated-metadata"]},  # type: ignore[arg-type]
        request,
        DummyCrawler(),  # type: ignore[arg-type]
    )

    assert meta == {"product": True}
    assert html_requested is False


def _build_meta_with_dependency_params(
    params, *, setting_params=None, meta_params=None, to_provide=None, **kwargs
):
    class DummyCrawler:
        settings = _DummySettings(
            {"ZYTE_API_PROVIDER_PARAMS": setting_params} if setting_params else {}
        )

    request = Request(
        "https://example.com",
        meta={"zyte_api_provider": meta_params} if meta_params else {},
    )
    to_provide = to_provide if to_provide is not None else {Product}
    return _build_zyte_api_provider_meta(
        {*to_provide, Annotated[ZyteApiParams, zyte_api_params(params)]},  # type: ignore[arg-type]
        request,
        DummyCrawler(),  # type: ignore[arg-type]
        **kwargs,
    )


def test_provider_meta_dependency_params():
    meta, html_requested = _build_meta_with_dependency_params(
        {"ipType": "residential", "followRedirect": False}
    )

    assert meta == {
        "product": True,
        "ipType": "residential",
        "followRedirect": False,
    }
    assert html_requested is False


def test_provider_meta_dependency_params_override_setting_params():
    meta, _ = _build_meta_with_dependency_params(
        {"ipType": "residential"},
        setting_params={"ipType": "datacenter", "device": "mobile"},
    )

    assert meta == {"product": True, "ipType": "residential", "device": "mobile"}


def test_provider_meta_request_params_override_dependency_params():
    meta, _ = _build_meta_with_dependency_params(
        {"ipType": "residential", "device": "mobile"},
        meta_params={"ipType": "datacenter"},
    )

    assert meta == {"product": True, "ipType": "datacenter", "device": "mobile"}


def test_provider_meta_dependency_params_repeated():
    """The same parameter can be set by multiple dependencies as long as the
    value is the same."""

    class DummyCrawler:
        settings = _DummySettings()

    request = Request("https://example.com")
    meta, _ = _build_zyte_api_provider_meta(
        {
            Product,
            Annotated[ZyteApiParams, zyte_api_params({"ipType": "residential"})],  # type: ignore[arg-type]
            Annotated[  # type: ignore[arg-type]
                ZyteApiParams,
                zyte_api_params({"ipType": "residential", "device": "mobile"}),
            ],
        },
        request,
        DummyCrawler(),  # type: ignore[arg-type]
    )

    assert meta == {"product": True, "ipType": "residential", "device": "mobile"}


def test_provider_meta_dependency_params_conflict():
    class DummyCrawler:
        settings = _DummySettings()

    request = Request("https://example.com")
    with pytest.raises(ValueError, match="Multiple different values requested"):
        _build_zyte_api_provider_meta(
            {
                Product,
                Annotated[ZyteApiParams, zyte_api_params({"ipType": "residential"})],  # type: ignore[arg-type]
                Annotated[ZyteApiParams, zyte_api_params({"ipType": "datacenter"})],  # type: ignore[arg-type]
            },
            request,
            DummyCrawler(),  # type: ignore[arg-type]
        )


def test_provider_meta_dependency_params_url():
    with pytest.raises(ValueError, match="cannot set the url Zyte API parameter"):
        _build_meta_with_dependency_params({"url": "https://example.org"})


def test_provider_meta_dependency_params_unannotated():
    class DummyCrawler:
        settings = _DummySettings()

    request = Request("https://example.com")
    with pytest.raises(
        ValueError, match="ZyteApiParams dependencies must be annotated"
    ):
        _build_zyte_api_provider_meta(
            {Product, ZyteApiParams},
            request,
            DummyCrawler(),  # type: ignore[arg-type]
        )


def test_provider_meta_dependency_params_bad_annotation():
    class DummyCrawler:
        settings = _DummySettings()

    request = Request("https://example.com")
    with pytest.raises(ValueError, match="must be annotated with a dictionary"):
        _build_zyte_api_provider_meta(
            {Product, Annotated[ZyteApiParams, "not-a-dict"]},  # type: ignore[arg-type]
            request,
            DummyCrawler(),  # type: ignore[arg-type]
        )


def test_provider_meta_dependency_params_dependency_managed(caplog):
    _warned_dependency_managed_params.discard("geolocation")
    caplog.clear()
    meta, _ = _build_meta_with_dependency_params({"geolocation": "IE"})

    assert meta == {"product": True, "geolocation": "IE"}
    assert "sets the geolocation Zyte API parameter" in caplog.text

    # The warning is only logged once per parameter.
    caplog.clear()
    _build_meta_with_dependency_params({"geolocation": "IE"})

    assert "sets the geolocation Zyte API parameter" not in caplog.text


def test_provider_meta_dependency_params_unused_options_removed():
    """Unused extraction options are removed from dependency parameters, as
    they are from setting and request metadata parameters."""
    meta, _ = _build_meta_with_dependency_params(
        {"productNavigationOptions": {"extractFrom": "httpResponseBody"}}
    )

    assert meta == {"product": True}


def test_provider_meta_dependency_params_for_fingerprint():
    """Dependency parameters that do not change the request fingerprint are
    excluded when building parameters for request fingerprinting."""
    params = {"ipType": "residential", "device": "mobile", "unknown": "a"}

    meta, _ = _build_meta_with_dependency_params(params)
    assert meta == {"product": True, **params}

    meta, _ = _build_meta_with_dependency_params(params, for_fingerprint=True)
    assert meta == {"product": True, "device": "mobile"}


def test_set_in_provider_meta_cache_disabled():
    cache: OrderedDict = OrderedDict()
    _set_in_provider_meta_cache(cache, ("key",), {"a": 1}, False, max_size=0)
    assert len(cache) == 0


def test_set_in_provider_meta_cache_eviction():
    cache: OrderedDict = OrderedDict()
    _set_in_provider_meta_cache(cache, ("a",), {"n": 1}, False, max_size=2)
    _set_in_provider_meta_cache(cache, ("b",), {"n": 2}, False, max_size=2)
    _set_in_provider_meta_cache(cache, ("c",), {"n": 3}, False, max_size=2)

    # The oldest entry is evicted once the cache exceeds its maximum size.
    assert list(cache.keys()) == [("b",), ("c",)]


@deferred_f_from_coro_f
async def test_provider_reuses_cached_provider_meta_from_fingerprinter(
    mockserver, monkeypatch
):
    settings = provider_settings(mockserver)
    settings["RETRY_TIMES"] = 0

    build_meta_calls = 0
    original_build_meta = _build_zyte_api_provider_meta

    def _tracked_build_meta(*args, **kwargs):
        nonlocal build_meta_calls
        build_meta_calls += 1
        return original_build_meta(*args, **kwargs)

    monkeypatch.setattr(
        "scrapy_zyte_api.providers._build_zyte_api_provider_meta",
        _tracked_build_meta,
    )

    await _crawl_single_item(ZyteAPISpider, HtmlResource, settings)

    assert build_meta_calls == 1


@deferred_f_from_coro_f
async def test_provider_rebuilds_meta_for_non_fingerprint_params(
    mockserver, monkeypatch
):
    settings = provider_settings(mockserver)
    settings["RETRY_TIMES"] = 0
    settings["ZYTE_API_PROVIDER_PARAMS"] = {
        "requestHeaders": {"Referer": "example.com"}
    }

    build_meta_calls = 0
    original_build_meta = _build_zyte_api_provider_meta

    def _tracked_build_meta(*args, **kwargs):
        nonlocal build_meta_calls
        build_meta_calls += 1
        return original_build_meta(*args, **kwargs)

    monkeypatch.setattr(
        "scrapy_zyte_api.providers._build_zyte_api_provider_meta",
        _tracked_build_meta,
    )

    await _crawl_single_item(ZyteAPISpider, HtmlResource, settings)

    # Called twice: once during fingerprinting (with requestHeaders filtered out)
    # and once during actual provider execution (with requestHeaders included).
    assert build_meta_calls == 2


@deferred_f_from_coro_f
async def test_provider_non_fingerprint_params_passed_to_api(mockserver):
    class TestSpider(Spider):
        async def start(self):
            for request in self.start_requests():
                yield request

        def start_requests(self):
            for suffix, referer in (("a", "a"), ("b", "b")):
                yield Request(
                    mockserver.urljoin(f"/{suffix}"),
                    callback=self.parse_,  # type: ignore[arg-type]
                    dont_filter=True,
                    meta={
                        "zyte_api_provider": {
                            "requestHeaders": {"referer": referer},
                        },
                    },
                )

        def parse_(self, response: DummyResponse, product: Product):
            pass

    settings = provider_settings(mockserver)
    settings["RETRY_TIMES"] = 0

    _, _, crawler = await _crawl_single_item(TestSpider, HtmlResource, settings)
    params = _recorded_params(crawler)

    assert len(params) == 2
    assert {param["requestHeaders"]["referer"] for param in params} == {"a", "b"}


@deferred_f_from_coro_f
async def test_provider_any_response_only(mockserver):
    @attrs.define
    class SomePage(BasePage):
        response: AnyResponse

    class TestSpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: SomePage):  # type: ignore[override]
            yield {"page": page}

    settings = provider_settings(mockserver)
    item, url, crawler = await _crawl_single_item(TestSpider, HtmlResource, settings)
    params = _recorded_params(crawler)

    assert len(params) == 1
    assert params[0] == {
        "url": url,
        "httpResponseBody": True,
        "httpResponseHeaders": True,
    }
    assert type(item["page"].response) is AnyResponse
    assert type(item["page"].response.response) is HttpResponse


@deferred_f_from_coro_f
async def test_provider_any_response_http_response_param(mockserver):
    @attrs.define
    class SomePage(BasePage):
        response: AnyResponse

    class TestSpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: SomePage):  # type: ignore[override]
            yield {"page": page}

    settings = provider_settings(mockserver)
    settings["ZYTE_API_PROVIDER_PARAMS"] = {"httpResponseBody": True}
    item, url, crawler = await _crawl_single_item(TestSpider, HtmlResource, settings)
    params = _recorded_params(crawler)

    assert len(params) == 1
    assert params[0] == {
        "url": url,
        "httpResponseBody": True,
        "httpResponseHeaders": True,
    }
    assert type(item["page"].response) is AnyResponse
    assert type(item["page"].response.response) is HttpResponse


@deferred_f_from_coro_f
async def test_provider_any_response_binary(mockserver):
    @attrs.define
    class SomePage(BasePage):
        response: AnyResponse

    class TestSpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: SomePage):  # type: ignore[override]
            yield {"page": page}

    settings = provider_settings(mockserver)
    settings["ZYTE_API_PROVIDER_PARAMS"] = {
        "httpResponseBody": True,
        "customHttpRequestHeaders": [{"name": "Accept", "value": "image/png"}],
    }
    item, _, _ = await _crawl_single_item(TestSpider, HtmlResource, settings)

    response = item["page"].response.response
    assert type(response) is HttpResponse
    assert response.body == b"\x89PNG\r\n\x1a\n"
    assert response._encoding is None


@deferred_f_from_coro_f
async def test_provider_any_response_browser_html_param(mockserver):
    @attrs.define
    class SomePage(BasePage):
        response: AnyResponse

    class TestSpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: SomePage):  # type: ignore[override]
            yield {"page": page}

    settings = provider_settings(mockserver)
    settings["ZYTE_API_PROVIDER_PARAMS"] = {"browserHtml": True}
    item, url, crawler = await _crawl_single_item(TestSpider, HtmlResource, settings)
    params = _recorded_params(crawler)

    assert len(params) == 1
    assert params[0] == {
        "url": url,
        "browserHtml": True,
    }
    assert type(item["page"].response) is AnyResponse
    assert type(item["page"].response.response) is BrowserResponse


@deferred_f_from_coro_f
async def test_provider_any_response_product(mockserver):
    @attrs.define
    class SomePage(BasePage):
        response: AnyResponse
        product: Product

    class TestSpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: SomePage):  # type: ignore[override]
            yield {"page": page}

    settings = provider_settings(mockserver)
    item, url, crawler = await _crawl_single_item(TestSpider, HtmlResource, settings)
    params = _recorded_params(crawler)

    assert len(params) == 1
    assert params[0] == {
        "url": url,
        "product": True,
        "browserHtml": True,
    }
    assert type(item["page"].response) is AnyResponse
    assert type(item["page"].response.response) is BrowserResponse
    assert type(item["page"].product) is Product


@deferred_f_from_coro_f
async def test_provider_any_response_product_extract_from_browser_html(mockserver):
    @attrs.define
    class SomePage(BasePage):
        response: AnyResponse
        product: Product

    class TestSpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: SomePage):  # type: ignore[override]
            yield {"page": page}

    product_options = {"extractFrom": "browserHtml"}
    settings = provider_settings(mockserver)
    settings["ZYTE_API_PROVIDER_PARAMS"] = {"productOptions": product_options}
    item, url, crawler = await _crawl_single_item(TestSpider, HtmlResource, settings)
    params = _recorded_params(crawler)

    assert len(params) == 1
    assert params[0] == {
        "url": url,
        "product": True,
        "browserHtml": True,
        "productOptions": product_options,
    }

    assert type(item["page"].response) is AnyResponse
    assert type(item["page"].response.response) is BrowserResponse
    assert type(item["page"].product) is Product


@deferred_f_from_coro_f
async def test_provider_any_response_product_item_extract_from_browser_html(mockserver):
    @attrs.define
    class SomePage(ItemPage[Product]):
        response: AnyResponse

    class TestSpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: SomePage, product: Product):  # type: ignore[override]
            yield {"page": page, "product": product}

    product_options = {"extractFrom": "browserHtml"}
    settings = provider_settings(mockserver)
    settings["ZYTE_API_PROVIDER_PARAMS"] = {"productOptions": product_options}
    item, url, crawler = await _crawl_single_item(TestSpider, HtmlResource, settings)
    params = _recorded_params(crawler)

    assert len(params) == 1
    assert params[0] == {
        "url": url,
        "product": True,
        "browserHtml": True,
        "productOptions": product_options,
    }

    assert type(item["page"].response) is AnyResponse
    assert type(item["page"].response.response) is BrowserResponse
    assert type(item["product"]) is Product


@deferred_f_from_coro_f
async def test_provider_any_response_product_extract_from_browser_html_2(mockserver):
    @attrs.define
    class SomePage(BasePage):
        response: AnyResponse
        browser_response: BrowserResponse
        product: Product

    class TestSpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: SomePage):  # type: ignore[override]
            yield {"page": page}

    product_options = {"extractFrom": "browserHtml"}
    settings = provider_settings(mockserver)
    settings["ZYTE_API_PROVIDER_PARAMS"] = {"productOptions": product_options}
    item, url, crawler = await _crawl_single_item(TestSpider, HtmlResource, settings)
    params = _recorded_params(crawler)

    assert len(params) == 1
    assert params[0] == {
        "url": url,
        "product": True,
        "browserHtml": True,
        "productOptions": product_options,
    }

    assert type(item["page"].response) is AnyResponse
    assert type(item["page"].response.response) is BrowserResponse
    assert type(item["page"].browser_response) is BrowserResponse
    assert type(item["page"].product) is Product

    assert id(item["page"].browser_response) == id(item["page"].response.response)


@deferred_f_from_coro_f
async def test_provider_any_response_product_extract_from_http_response(mockserver):
    @attrs.define
    class SomePage(BasePage):
        response: AnyResponse
        product: Product

    class TestSpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: SomePage):  # type: ignore[override]
            yield {"page": page}

    product_options = {"extractFrom": "httpResponseBody"}
    settings = provider_settings(mockserver)
    settings["ZYTE_API_PROVIDER_PARAMS"] = {"productOptions": product_options}
    item, url, crawler = await _crawl_single_item(TestSpider, HtmlResource, settings)
    params = _recorded_params(crawler)

    assert len(params) == 1
    assert params[0] == {
        "url": url,
        "product": True,
        "httpResponseBody": True,
        "productOptions": product_options,
        "httpResponseHeaders": True,
    }

    assert type(item["page"].response) is AnyResponse
    assert type(item["page"].response.response) is HttpResponse
    assert type(item["page"].product) is Product


@deferred_f_from_coro_f
async def test_provider_any_response_product_options_empty(mockserver):
    @attrs.define
    class SomePage(BasePage):
        response: AnyResponse
        product: Product

    class TestSpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: SomePage):  # type: ignore[override]
            yield {"page": page}

    settings = provider_settings(mockserver)
    settings["ZYTE_API_PROVIDER_PARAMS"] = {"productOptions": {}}
    item, url, crawler = await _crawl_single_item(TestSpider, HtmlResource, settings)
    params = _recorded_params(crawler)

    assert len(params) == 1
    assert params[0] == {
        "url": url,
        "product": True,
        "browserHtml": True,
    }

    assert type(item["page"].response) is AnyResponse
    assert type(item["page"].response.response) is BrowserResponse
    assert type(item["page"].product) is Product


# The issue here is that HttpResponseProvider runs earlier than ScrapyZyteAPI.
# HttpResponseProvider doesn't know that it should not run since ScrapyZyteAPI
# could provide HttpResponse in anycase.
@pytest.mark.xfail(reason="Not supported yet", raises=AssertionError, strict=True)
@deferred_f_from_coro_f
async def test_provider_any_response_product_extract_from_http_response_2(mockserver):
    @attrs.define
    class SomePage(BasePage):
        response: AnyResponse
        http_response: HttpResponse
        product: Product

    class TestSpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: SomePage):  # type: ignore[override]
            yield {"page": page}

    product_options = {"extractFrom": "httpResponseBody"}
    settings = provider_settings(mockserver)
    settings["ZYTE_API_PROVIDER_PARAMS"] = {"productOptions": product_options}
    item, url, crawler = await _crawl_single_item(TestSpider, HtmlResource, settings)
    params = _recorded_params(crawler)

    assert len(params) == 1
    assert params[0] == {
        "url": url,
        "product": True,
        "httpResponseBody": True,
        "httpResponseHeaders": True,
        "productOptions": product_options,
    }

    assert type(item["page"].response) is AnyResponse
    assert type(item["page"].response.response) is HttpResponse
    assert type(item["page"].product) is Product
    assert type(item["page"].http_response) is HttpResponse


@deferred_f_from_coro_f
async def test_provider_any_response_browser_html(mockserver):
    @attrs.define
    class SomePage(BasePage):
        response: AnyResponse
        html: BrowserHtml

    class TestSpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: SomePage):  # type: ignore[override]
            yield {"page": page}

    settings = provider_settings(mockserver)
    item, url, crawler = await _crawl_single_item(TestSpider, HtmlResource, settings)
    params = _recorded_params(crawler)

    assert len(params) == 1
    assert params[0] == {"url": url, "browserHtml": True}

    assert type(item["page"].response) is AnyResponse
    assert type(item["page"].response.response) is BrowserResponse
    assert type(item["page"].html) is BrowserHtml


@deferred_f_from_coro_f
async def test_provider_any_response_browser_response(mockserver):
    @attrs.define
    class SomePage(BasePage):
        response: AnyResponse
        browser_response: BrowserResponse

    class TestSpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: SomePage):  # type: ignore[override]
            yield {"page": page}

    settings = provider_settings(mockserver)
    item, url, crawler = await _crawl_single_item(TestSpider, HtmlResource, settings)
    params = _recorded_params(crawler)

    assert len(params) == 1
    assert params[0] == {"url": url, "browserHtml": True}

    assert type(item["page"].response) is AnyResponse
    assert type(item["page"].response.response) is BrowserResponse
    assert type(item["page"].browser_response) is BrowserResponse


@deferred_f_from_coro_f
async def test_provider_any_response_browser_html_response(mockserver):
    @attrs.define
    class SomePage(BasePage):
        response: AnyResponse
        browser_response: BrowserResponse
        html: BrowserHtml

    class TestSpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: SomePage):  # type: ignore[override]
            yield {"page": page}

    settings = provider_settings(mockserver)
    item, url, crawler = await _crawl_single_item(TestSpider, HtmlResource, settings)
    params = _recorded_params(crawler)

    assert len(params) == 1
    assert params[0] == {"url": url, "browserHtml": True}

    assert type(item["page"].response) is AnyResponse
    assert type(item["page"].response.response) is BrowserResponse
    assert type(item["page"].browser_response) is BrowserResponse
    assert type(item["page"].html) is BrowserHtml


@deferred_f_from_coro_f
async def test_provider_any_response_http_response(mockserver):
    @attrs.define
    class SomePage(BasePage):
        response: AnyResponse
        http_response: HttpResponse

    class TestSpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: SomePage):  # type: ignore[override]
            yield {"page": page}

    settings = provider_settings(mockserver)
    item, url, crawler = await _crawl_single_item(TestSpider, HtmlResource, settings)
    params = _recorded_params(crawler)

    assert len(params) == 1
    assert params[0] == {
        "url": url,
        "httpResponseBody": True,
        "httpResponseHeaders": True,
    }

    assert type(item["page"].response) is AnyResponse
    assert type(item["page"].response.response) is HttpResponse
    assert type(item["page"].http_response) is HttpResponse


@deferred_f_from_coro_f
async def test_provider_any_response_preextract_selectors(mockserver, monkeypatch):
    calls = []

    def preextract_selectors(response, classes):
        classes = list(classes)
        html_metadata = web_poet.preextract_selectors(response, classes)
        calls.append((response, classes, html_metadata))
        return html_metadata

    monkeypatch.setattr(
        "scrapy_zyte_api.providers.preextract_selectors", preextract_selectors
    )

    @attrs.define
    class SomePage(ItemPage, ResponseShortcutsMixin):
        response: AnyResponse
        heading = field(css_get("h1::text"))

    class TestSpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: SomePage):  # type: ignore[override]
            yield {"heading": page.heading, "page": page}

    settings = provider_settings(mockserver)
    item, _, _ = await _crawl_single_item(TestSpider, HtmlResource, settings)

    assert item["heading"] == "World!"
    assert len(calls) == 1
    response, classes, html_metadata = calls[0]
    assert response is item["page"].response.response
    assert response._encoding == ("utf-8" if _SCRAPY_FROSTWORK else "cp1252")
    assert SomePage in classes
    assert html_metadata is not None


@deferred_f_from_coro_f
async def test_provider_any_response_browser_http_response(mockserver):
    @attrs.define
    class SomePage(BasePage):
        response: AnyResponse
        browser_response: BrowserResponse
        http_response: HttpResponse

    class TestSpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: SomePage):  # type: ignore[override]
            yield {"page": page}

    settings = provider_settings(mockserver)
    item, url, crawler = await _crawl_single_item(TestSpider, HtmlResource, settings)
    params = _recorded_params(crawler)

    assert len(params) == 2
    assert params[0] == {
        "url": url,
        "httpResponseBody": True,
        "httpResponseHeaders": True,
    }
    assert params[1] == {"url": url, "browserHtml": True}

    assert type(item["page"].response) is AnyResponse
    assert type(item["page"].response.response) is BrowserResponse
    assert type(item["page"].browser_response) is BrowserResponse
    assert type(item["page"].http_response) is HttpResponse

    assert id(item["page"].browser_response) == id(item["page"].response.response)


@deferred_f_from_coro_f
async def test_provider_any_response_http_response_multiple_pages(mockserver):
    @attrs.define
    class FirstPage(BasePage):
        http_response: HttpResponse

    @attrs.define
    class SecondPage(BasePage):
        http_response: HttpResponse
        response: AnyResponse

    class TestSpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page1: FirstPage, page2: SecondPage):  # type: ignore[override]
            yield {"page1": page1, "page2": page2}

    settings = provider_settings(mockserver)
    item, url, crawler = await _crawl_single_item(TestSpider, HtmlResource, settings)
    params = _recorded_params(crawler)

    assert len(params) == 1
    assert params[0] == {
        "url": url,
        "httpResponseBody": True,
        "httpResponseHeaders": True,
    }
    assert type(item["page1"].http_response) is HttpResponse
    assert type(item["page2"].http_response) is HttpResponse
    assert type(item["page2"].response) is AnyResponse
    assert type(item["page2"].response.response) is HttpResponse


@deferred_f_from_coro_f
async def test_provider_any_response_http_browser_response_multiple_pages(mockserver):
    @attrs.define
    class FirstPage(BasePage):
        browser_response: BrowserResponse

    @attrs.define
    class SecondPage(BasePage):
        http_response: HttpResponse
        response: AnyResponse

    class TestSpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page1: FirstPage, page2: SecondPage):  # type: ignore[override]
            yield {"page1": page1, "page2": page2}

    settings = provider_settings(mockserver)
    item, url, crawler = await _crawl_single_item(TestSpider, HtmlResource, settings)
    params = _recorded_params(crawler)

    assert len(params) == 2
    assert params[0] == {
        "url": url,
        "httpResponseBody": True,
        "httpResponseHeaders": True,
    }
    assert params[1] == {"url": url, "browserHtml": True}

    assert type(item["page1"].browser_response) is BrowserResponse
    assert type(item["page2"].http_response) is HttpResponse
    assert type(item["page2"].response) is AnyResponse
    assert type(item["page2"].response.response) is BrowserResponse


@deferred_f_from_coro_f
async def test_screenshot(mockserver):
    class TestSpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, screenshot: Screenshot):  # type: ignore[override]
            yield {"screenshot": screenshot}

    settings = provider_settings(mockserver)
    item, url, crawler = await _crawl_single_item(TestSpider, HtmlResource, settings)
    params = _recorded_params(crawler)

    assert len(params) == 1
    assert params[0] == {"url": url, "screenshot": True}

    assert type(item["screenshot"]) is Screenshot
    assert item["screenshot"].body == b"screenshot-body-contents"


@deferred_f_from_coro_f
async def test_screenshot_any_response(mockserver):
    @attrs.define
    class SomePage(BasePage):
        response: AnyResponse
        screenshot: Screenshot

    class TestSpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: SomePage):  # type: ignore[override]
            yield {"screenshot": page.screenshot, "response": page.response}

    settings = provider_settings(mockserver)
    item, url, crawler = await _crawl_single_item(TestSpider, HtmlResource, settings)
    params = _recorded_params(crawler)

    assert len(params) == 1
    assert params[0] == {"url": url, "browserHtml": True, "screenshot": True}

    assert type(item["screenshot"]) is Screenshot
    assert item["screenshot"].body == b"screenshot-body-contents"
    assert type(item["response"]) is AnyResponse
    assert type(item["response"].response) is BrowserResponse


@deferred_f_from_coro_f
async def test_provider_actions(mockserver, caplog):
    @attrs.define
    class ActionProductPage(BasePage):
        product: Product
        actions: Annotated[
            Actions,
            actions(
                [
                    {
                        "action": "foo",
                        "selector": {"type": "css", "value": "button#openDescription"},
                    },
                    {"action": "bar"},
                ]
            ),
        ]

    class ActionZyteAPISpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: ActionProductPage):  # type: ignore[override]
            yield {
                "product": page.product,
                "action_results": page.actions,
            }

    settings = deepcopy(SETTINGS)
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}

    item, *_ = await _crawl_single_item(ActionZyteAPISpider, HtmlResource, settings)
    assert isinstance(item["product"], Product)
    assert item["action_results"] == Actions(
        [
            {
                "action": "foo",
                "elapsedTime": 1.0,
                "status": "success",
            },
            {
                "action": "bar",
                "elapsedTime": 1.0,
                "status": "success",
            },
        ]
    )


@deferred_f_from_coro_f
async def test_provider_actions_missing(mockserver):
    """Actions are None when the response reports no action results."""

    @attrs.define
    class ActionProductPage(BasePage):
        product: Product
        actions: Annotated[Actions, actions([])]

    class ActionZyteAPISpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: ActionProductPage):  # type: ignore[override]
            yield {"action_results": page.actions}

    settings = deepcopy(SETTINGS)
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}

    item, *_ = await _crawl_single_item(ActionZyteAPISpider, HtmlResource, settings)
    assert item["action_results"] == Actions(None)


@pytest.mark.usefixtures("twisted_logging")
@deferred_f_from_coro_f
async def test_provider_actions_unannotated(mockserver, caplog):
    @attrs.define
    class ActionProductPage(BasePage):
        product: Product
        actions: Actions

    class ActionZyteAPISpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: ActionProductPage):  # type: ignore[override]
            pass

    settings = deepcopy(SETTINGS)
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}

    item, *_ = await _crawl_single_item(ActionZyteAPISpider, HtmlResource, settings)
    assert item is None
    assert "Actions dependencies must be annotated" in caplog.text


@deferred_f_from_coro_f
async def test_provider_network_capture(mockserver):
    @attrs.define
    class NetworkCapturePage(BasePage):
        product: Product
        captured: Annotated[
            NetworkCapture,
            network_capture(
                [
                    {
                        "filterType": "url",
                        "value": "/api/",
                        "matchType": "contains",
                        "httpResponseBody": True,
                    },
                    {"filterType": "resourceType", "value": "xhr"},
                ]
            ),
        ]

    class NetworkCaptureSpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: NetworkCapturePage):  # type: ignore[override]
            yield {"captured": page.captured}

    settings = deepcopy(SETTINGS)
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}

    item, *_ = await _crawl_single_item(NetworkCaptureSpider, HtmlResource, settings)
    nc: NetworkCapture = item["captured"]
    assert isinstance(nc, NetworkCapture)
    assert len(nc.results) == 2

    first = nc.results[0]
    assert isinstance(first, CapturedResponse)
    assert first.url == "https://api.example.com/data?filter=/api/"
    assert first.status == 200
    assert first.headers == {"content-type": "application/json"}
    assert first.body == b'{"captured": true}'

    second = nc.results[1]
    assert isinstance(second, CapturedResponse)
    assert second.url == "https://api.example.com/data?filter=xhr"
    assert second.status == 200
    assert second.body is None


@deferred_f_from_coro_f
async def test_provider_zyte_api_params(mockserver):
    @attrs.define
    class ParamsPage(BasePage):
        product: Product
        params: Annotated[ZyteApiParams, zyte_api_params({"ipType": "residential"})]

    class ParamsSpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: ParamsPage):  # type: ignore[override]
            yield {"params": page.params}

    settings = provider_settings(mockserver)
    item, _, crawler = await _crawl_single_item(ParamsSpider, HtmlResource, settings)

    params = crawler.engine.downloader.handlers._handlers["http"].params
    assert len(params) == 1
    assert params[0]["ipType"] == "residential"
    assert params[0]["product"] is True

    result: ZyteApiParams = item["params"]
    assert isinstance(result, ZyteApiParams)
    assert result.params["ipType"] == "residential"
    assert result.params["product"] is True


@deferred_f_from_coro_f
async def test_provider_zyte_api_params_precedence(mockserver):
    """Parameters from page objects override the ZYTE_API_PROVIDER_PARAMS
    setting, but not the zyte_api_provider request metadata key."""

    @attrs.define
    class ParamsPage(BasePage):
        product: Product
        params: Annotated[
            ZyteApiParams,
            zyte_api_params({"ipType": "residential", "device": "mobile"}),
        ]

    class ParamsSpider(ZyteAPISpider):
        def get_start_request(self):
            return Request(
                self.url,
                callback=self.parse_,  # type: ignore[arg-type]
                meta={"zyte_api_provider": {"device": "desktop"}},
            )

        def parse_(self, response: DummyResponse, page: ParamsPage):  # type: ignore[override]
            yield {"params": page.params}

    settings = provider_settings(mockserver)
    settings["ZYTE_API_PROVIDER_PARAMS"] = {
        "ipType": "datacenter",
        "followRedirect": False,
    }
    _, _, crawler = await _crawl_single_item(ParamsSpider, HtmlResource, settings)

    params = crawler.engine.downloader.handlers._handlers["http"].params
    assert len(params) == 1
    assert params[0]["ipType"] == "residential"  # page object > setting
    assert params[0]["device"] == "desktop"  # request metadata > page object
    assert params[0]["followRedirect"] is False  # setting only


@pytest.mark.usefixtures("twisted_logging")
@deferred_f_from_coro_f
async def test_provider_zyte_api_params_unannotated(mockserver, caplog):
    @attrs.define
    class ParamsPage(BasePage):
        product: Product
        params: ZyteApiParams

    class ParamsSpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: ParamsPage):  # type: ignore[override]
            pass

    settings = deepcopy(SETTINGS)
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}

    item, *_ = await _crawl_single_item(ParamsSpider, HtmlResource, settings)
    assert item is None
    assert "ZyteApiParams dependencies must be annotated" in caplog.text


@pytest.mark.usefixtures("twisted_logging")
@deferred_f_from_coro_f
async def test_provider_network_capture_unannotated(mockserver, caplog):
    @attrs.define
    class NetworkCapturePage(BasePage):
        product: Product
        captured: NetworkCapture

    class NetworkCaptureSpider(ZyteAPISpider):
        def parse_(self, response: DummyResponse, page: NetworkCapturePage):  # type: ignore[override]
            pass

    settings = deepcopy(SETTINGS)
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}

    item, *_ = await _crawl_single_item(NetworkCaptureSpider, HtmlResource, settings)
    assert item is None
    assert "NetworkCapture dependencies must be annotated" in caplog.text


def test_item_keywords():
    assert set(_EXTRACT_KEYS) == set(_ITEM_KEYWORDS.values())


def test_auto_pages_set():
    assert set(_ITEM_KEYWORDS) == {get_item_cls(cls) for cls in _AUTO_PAGES}  # type: ignore[call-overload]


@deferred_f_from_coro_f
async def test_auto_field_stats_not_enabled(mockserver):
    class TestSpider(ZyteAPISpider):
        def _parse(self, response: DummyResponse, product: Product):  # type: ignore[override]
            pass

    settings = deepcopy(SETTINGS)
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    _, _, crawler = await _crawl_single_item(TestSpider, HtmlResource, settings)

    auto_field_stats = {
        k: v
        for k, v in crawler.stats.get_stats().items()
        if k.startswith("scrapy-zyte-api/auto_fields")
    }
    assert auto_field_stats == {}


@deferred_f_from_coro_f
async def test_auto_field_stats_no_override(mockserver):
    """When requesting an item directly from Zyte API, without an override to
    change fields, stats reflect the entire list of item fields."""

    duplicate_stat_calls: defaultdict[str, int] = defaultdict(int)

    class OnlyOnceStatsCollector(MemoryStatsCollector):
        def track_duplicate_stat_calls(self, key):
            if key.startswith("scrapy-zyte-api/auto_fields/") and key in self._stats:
                duplicate_stat_calls[key] += 1

        def set_value(self, key, value, spider=None):
            self.track_duplicate_stat_calls(key)
            super().set_value(key, value, spider)

        def inc_value(self, key, count=1, start=1, spider=None):
            self.track_duplicate_stat_calls(key)
            super().inc_value(key, count, start, spider)

        def max_value(self, key, value, spider=None):
            self.track_duplicate_stat_calls(key)
            super().max_value(key, value, spider)

        def min_value(self, key, value, spider=None):
            self.track_duplicate_stat_calls(key)
            super().min_value(key, value, spider)

    class TestSpider(Spider):
        async def start(self):
            for request in self.start_requests():
                yield request

        def start_requests(self):
            for url in ("data:,a", "data:,b"):
                yield Request(url, callback=self._parse)  # type: ignore[arg-type]

        def _parse(self, response: DummyResponse, product: Product):  # type: ignore[override]
            pass

    settings = deepcopy(SETTINGS)
    settings["STATS_CLASS"] = OnlyOnceStatsCollector
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}
    settings["ZYTE_API_AUTO_FIELD_STATS"] = True
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    _, _, crawler = await _crawl_single_item(TestSpider, HtmlResource, settings)

    auto_field_stats = {
        k: v
        for k, v in crawler.stats.get_stats().items()
        if k.startswith("scrapy-zyte-api/auto_fields")
    }
    assert auto_field_stats == {
        "scrapy-zyte-api/auto_fields/zyte_common_items.items.product.Product": (
            "(all fields)"
        ),
    }
    assert all(value == 0 for value in duplicate_stat_calls.values())


@deferred_f_from_coro_f
async def test_auto_field_stats_partial_override(mockserver):
    """When requesting an item and having an Auto…Page subclass to change
    fields, stats reflect the list of item fields not defined in the
    subclass. Defined field methods are not listed, even if they return the
    original item field, directly or as a fallback."""

    class MyProductPage(AutoProductPage):
        @field
        def brand(self):
            return "foo"

        @field
        def name(self):
            return self.product.name

    handle_urls(f"{mockserver.host}:{mockserver.port}")(MyProductPage)

    class TestSpider(ZyteAPISpider):
        def _parse(self, response: DummyResponse, product: Product):  # type: ignore[override]
            pass

    settings = deepcopy(SETTINGS)
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}
    settings["ZYTE_API_AUTO_FIELD_STATS"] = True
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    _, _, crawler = await _crawl_single_item(
        TestSpider, HtmlResource, settings, port=mockserver.port
    )

    auto_field_stats = {
        k: v
        for k, v in crawler.stats.get_stats().items()
        if k.startswith("scrapy-zyte-api/auto_fields")
    }
    assert auto_field_stats == {
        "scrapy-zyte-api/auto_fields/tests.test_providers.test_auto_field_stats_partial_override.<locals>.MyProductPage": (
            "additionalProperties aggregateRating availability breadcrumbs "
            "canonicalUrl color currency currencyRaw description descriptionHtml "
            "features gtin images mainImage metadata mpn price productId "
            "regularPrice size sku style url variants"
        ),
    }

    # Reset rules
    default_registry.__init__()  # type: ignore[misc]


@deferred_f_from_coro_f
async def test_auto_field_stats_full_override(mockserver):
    """When requesting an item and having an Auto…Page subclass to change
    all fields, stats reflect the list of non-overriden item fields as an empty
    string."""

    # Copy-paste of fields from the AutoProductPage implementation, with type
    # hints removed.
    class MyProductPage(AutoProductPage):
        @field
        def additionalProperties(self):
            return self.product.additionalProperties

        @field
        def aggregateRating(self):
            return self.product.aggregateRating

        @field
        def availability(self):
            return self.product.availability

        @field
        def brand(self):
            return self.product.brand

        @field
        def breadcrumbs(self):
            return self.product.breadcrumbs

        @field
        def canonicalUrl(self):
            return self.product.canonicalUrl

        @field
        def color(self):
            return self.product.color

        @field
        def currency(self):
            return self.product.currency

        @field
        def currencyRaw(self):
            return self.product.currencyRaw

        @field
        def description(self):
            return self.product.description

        @field
        def descriptionHtml(self):
            return self.product.descriptionHtml

        @field
        def features(self):
            return self.product.features

        @field
        def gtin(self):
            return self.product.gtin

        @field
        def images(self):
            return self.product.images

        @field
        def mainImage(self):
            return self.product.mainImage

        @field
        def metadata(self):
            return self.product.metadata

        @field
        def mpn(self):
            return self.product.mpn

        @field
        def name(self):
            return self.product.name

        @field
        def price(self):
            return self.product.price

        @field
        def productId(self):
            return self.product.productId

        @field
        def regularPrice(self):
            return self.product.regularPrice

        @field
        def size(self):
            return self.product.size

        @field
        def sku(self):
            return self.product.sku

        @field
        def style(self):
            return self.product.style

        @field
        def url(self):
            return self.product.url

        @field
        def variants(self):
            return self.product.variants

    handle_urls(f"{mockserver.host}:{mockserver.port}")(MyProductPage)

    class TestSpider(ZyteAPISpider):
        def _parse(self, response: DummyResponse, product: Product):  # type: ignore[override]
            pass

    settings = deepcopy(SETTINGS)
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}
    settings["ZYTE_API_AUTO_FIELD_STATS"] = True
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    _, _, crawler = await _crawl_single_item(
        TestSpider, HtmlResource, settings, port=mockserver.port
    )

    auto_field_stats = {
        k: v
        for k, v in crawler.stats.get_stats().items()
        if k.startswith("scrapy-zyte-api/auto_fields")
    }
    assert auto_field_stats == {
        "scrapy-zyte-api/auto_fields/tests.test_providers.test_auto_field_stats_full_override.<locals>.MyProductPage": "",
    }

    # Reset rules
    default_registry.__init__()  # type: ignore[misc]


@deferred_f_from_coro_f
async def test_auto_field_stats_callback_override(mockserver):
    """Fields overridden in callbacks, instead of using a page object, are not
    taken into account."""

    class TestSpider(ZyteAPISpider):
        def _parse(self, response: DummyResponse, product: Product):  # type: ignore[override]
            product.name = "foo"
            yield product

    settings = deepcopy(SETTINGS)
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}
    settings["ZYTE_API_AUTO_FIELD_STATS"] = True
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    _, _, crawler = await _crawl_single_item(
        TestSpider, HtmlResource, settings, port=mockserver.port
    )

    auto_field_stats = {
        k: v
        for k, v in crawler.stats.get_stats().items()
        if k.startswith("scrapy-zyte-api/auto_fields")
    }
    assert auto_field_stats == {
        "scrapy-zyte-api/auto_fields/zyte_common_items.items.product.Product": (
            "(all fields)"
        ),
    }

    # Reset rules
    default_registry.__init__()  # type: ignore[misc]


@deferred_f_from_coro_f
async def test_auto_field_stats_item_page_override(mockserver):
    """The stat accounts for the configured page for a given item, so if you
    request that page directly, things work the same as if you request the item
    itself."""

    class MyProductPage(AutoProductPage):
        @field
        def brand(self):
            return "foo"

        @field
        def name(self):
            return self.product.name

    handle_urls(f"{mockserver.host}:{mockserver.port}")(MyProductPage)

    class TestSpider(ZyteAPISpider):
        def _parse(self, response: DummyResponse, page: MyProductPage):  # type: ignore[override]
            pass

    settings = deepcopy(SETTINGS)
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}
    settings["ZYTE_API_AUTO_FIELD_STATS"] = True
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    _, _, crawler = await _crawl_single_item(
        TestSpider, HtmlResource, settings, port=mockserver.port
    )

    auto_field_stats = {
        k: v
        for k, v in crawler.stats.get_stats().items()
        if k.startswith("scrapy-zyte-api/auto_fields")
    }
    assert auto_field_stats == {
        "scrapy-zyte-api/auto_fields/tests.test_providers.test_auto_field_stats_item_page_override.<locals>.MyProductPage": (
            "additionalProperties aggregateRating availability breadcrumbs "
            "canonicalUrl color currency currencyRaw description descriptionHtml "
            "features gtin images mainImage metadata mpn price productId "
            "regularPrice size sku style url variants"
        ),
    }

    # Reset rules
    default_registry.__init__()  # type: ignore[misc]


@deferred_f_from_coro_f
async def test_auto_field_stats_alt_page_override(mockserver):
    """The stat does not account for alternatives pages, so if you request a
    page that provides an item, the page that counts for stats is the
    configured page for that item, not the actual page requested."""

    class MyProductPage(AutoProductPage):
        @field
        def brand(self):
            return "foo"

        @field
        def name(self):
            return self.product.name

    handle_urls(f"{mockserver.host}:{mockserver.port}")(MyProductPage)

    class AltProductPage(AutoProductPage):
        @field
        def sku(self):
            return "foo"

        @field
        def currencyRaw(self):
            return self.product.currencyRaw

    handle_urls(f"{mockserver.host}:{mockserver.port}", priority=0)(AltProductPage)

    class TestSpider(ZyteAPISpider):
        def _parse(self, response: DummyResponse, page: AltProductPage):  # type: ignore[override]
            pass

    settings = deepcopy(SETTINGS)
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}
    settings["ZYTE_API_AUTO_FIELD_STATS"] = True
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    _, _, crawler = await _crawl_single_item(
        TestSpider, HtmlResource, settings, port=mockserver.port
    )

    auto_field_stats = {
        k: v
        for k, v in crawler.stats.get_stats().items()
        if k.startswith("scrapy-zyte-api/auto_fields")
    }
    assert auto_field_stats == {
        "scrapy-zyte-api/auto_fields/tests.test_providers.test_auto_field_stats_alt_page_override.<locals>.MyProductPage": (
            "additionalProperties aggregateRating availability breadcrumbs "
            "canonicalUrl color currency currencyRaw description descriptionHtml "
            "features gtin images mainImage metadata mpn price productId "
            "regularPrice size sku style url variants"
        ),
    }

    # Reset rules
    default_registry.__init__()  # type: ignore[misc]


@deferred_f_from_coro_f
async def test_auto_field_stats_non_auto_override(mockserver):
    """If instead of using an Auto…Page class you use a custom class, all
    fields are assumed to be overridden."""

    @attrs.define
    class MyProductPage(BaseProductPage):
        product: Product

        @field
        def additionalProperties(self):
            return self.product.additionalProperties

    handle_urls(f"{mockserver.host}:{mockserver.port}")(MyProductPage)

    class TestSpider(ZyteAPISpider):
        def _parse(self, response: DummyResponse, product: Product):  # type: ignore[override]
            pass

    settings = deepcopy(SETTINGS)
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}
    settings["ZYTE_API_AUTO_FIELD_STATS"] = True
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    _, _, crawler = await _crawl_single_item(
        TestSpider, HtmlResource, settings, port=mockserver.port
    )

    auto_field_stats = {
        k: v
        for k, v in crawler.stats.get_stats().items()
        if k.startswith("scrapy-zyte-api/auto_fields")
    }
    assert auto_field_stats == {
        "scrapy-zyte-api/auto_fields/tests.test_providers.test_auto_field_stats_non_auto_override.<locals>.MyProductPage": "",
    }

    # Reset rules
    default_registry.__init__()  # type: ignore[misc]


@deferred_f_from_coro_f
async def test_auto_field_stats_auto_field_decorator(mockserver):
    """Using @auto_field forces a field to not be considered overridden."""

    @attrs.define
    class MyProductPage(BaseProductPage):
        product: Product

        @auto_field
        def additionalProperties(self):
            return self.product.additionalProperties

    handle_urls(f"{mockserver.host}:{mockserver.port}")(MyProductPage)

    class TestSpider(ZyteAPISpider):
        def _parse(self, response: DummyResponse, product: Product):  # type: ignore[override]
            pass

    settings = deepcopy(SETTINGS)
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}
    settings["ZYTE_API_AUTO_FIELD_STATS"] = True
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    _, _, crawler = await _crawl_single_item(
        TestSpider, HtmlResource, settings, port=mockserver.port
    )

    auto_field_stats = {
        k: v
        for k, v in crawler.stats.get_stats().items()
        if k.startswith("scrapy-zyte-api/auto_fields")
    }
    assert auto_field_stats == {
        "scrapy-zyte-api/auto_fields/tests.test_providers.test_auto_field_stats_auto_field_decorator.<locals>.MyProductPage": "additionalProperties",
    }

    # Reset rules
    default_registry.__init__()  # type: ignore[misc]


@deferred_f_from_coro_f
async def test_auto_field_stats_auto_field_meta(mockserver):
    """Using @field(meta={"auto_field": True}) has the same effect as using
    @auto_field."""

    @attrs.define
    class MyProductPage(BaseProductPage):
        product: Product

        @field(meta={"auto_field": True})
        def additionalProperties(self):
            return self.product.additionalProperties

    handle_urls(f"{mockserver.host}:{mockserver.port}")(MyProductPage)

    class TestSpider(ZyteAPISpider):
        def _parse(self, response: DummyResponse, product: Product):  # type: ignore[override]
            pass

    settings = deepcopy(SETTINGS)
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}
    settings["ZYTE_API_AUTO_FIELD_STATS"] = True
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    _, _, crawler = await _crawl_single_item(
        TestSpider, HtmlResource, settings, port=mockserver.port
    )

    auto_field_stats = {
        k: v
        for k, v in crawler.stats.get_stats().items()
        if k.startswith("scrapy-zyte-api/auto_fields")
    }
    assert auto_field_stats == {
        "scrapy-zyte-api/auto_fields/tests.test_providers.test_auto_field_stats_auto_field_meta.<locals>.MyProductPage": "additionalProperties",
    }

    # Reset rules
    default_registry.__init__()  # type: ignore[misc]


class ZyteAPIMultipleSpider(ZyteAPISpider):
    url: str

    def get_start_request(self):
        return Request(self.url, callback=self.parse_)  # type: ignore[arg-type]

    def parse_(  # type: ignore[override]
        self,
        response: DummyResponse,
        page: ProductPage,
        nav_page: ProductNavigationPage,
    ):
        yield {
            "html": page.html,
            "response_html": page.response.html,
            "product": page.product,
            "productNavigation": nav_page.product_nav,
        }


@deferred_f_from_coro_f
async def test_multiple_types(mockserver):
    settings = deepcopy(SETTINGS)
    settings["ZYTE_API_URL"] = mockserver.urljoin("/")
    settings["SCRAPY_POET_PROVIDERS"] = {ZyteApiProvider: 0}
    item, url, _ = await _crawl_single_item(
        ZyteAPIMultipleSpider, HtmlResource, settings
    )
    assert item["html"] == "<html><body>Hello<h1>World!</h1></body></html>"
    assert item["response_html"] == "<html><body>Hello<h1>World!</h1></body></html>"
    assert item["product"] == Product.from_dict(
        {
            "url": url,
            "name": "Product name",
            "price": "10",
            "currency": "USD",
        }
    )
    assert item["productNavigation"] == ProductNavigation.from_dict(
        {
            "url": url,
            "name": "Product navigation",
            "pageNumber": 0,
        }
    )
