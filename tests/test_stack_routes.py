"""The Traefik labels of stack.yml: every public router stays limited, on the one host."""

import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
HOST = "swi.example.org"
ENV_NAME = "test"

# router: (limit class, has an in-flight cap, asks for the staging password)
ROUTERS = {
    "mapproxy-server": ("tiles", False, True),
    "mapproxy-revalidate": ("tiles", False, True),
    "mapproxy-wms": ("costly", True, True),
    "titiller": ("tiles", True, True),
    "metobs": ("api", True, True),
    "metobs-costly": ("costly", True, True),
    "oeapi": ("api", True, True),
    "frontend": ("app", False, True),
    "frontend-esri": ("esri", False, True),
    "frontend-umami": ("umami", False, False),
}


def expand(value, env):
    """Docker's interpolation of a label: `$$`, `${V}`, `${V:-d}`, `${V-d}` and `${V?msg}`."""

    def replace(match):
        if match.group(0) == "$$":
            return "$"
        name, operator, argument = match.group("name", "operator", "argument")
        if name in env and not (operator == ":-" and env[name] == ""):
            return env[name]
        return argument if operator in (":-", "-") else ""

    pattern = r"\$\$|\$\{(?P<name>\w+)(?:(?P<operator>:-|-|:\?|\?)(?P<argument>[^}]*))?\}"
    return re.sub(pattern, replace, value)


def labels(env):
    """Every Traefik label of the stack, as (kind, name, option, value)."""
    stack = yaml.safe_load((ROOT / "stack.yml").read_text(encoding="utf-8"))
    for service in stack["services"].values():
        for label in (service.get("deploy") or {}).get("labels", []):
            key, value = expand(label, env).split("=", 1)
            parts = key.split(".", 4)
            if parts[:2] == ["traefik", "http"]:
                yield (*parts[2:], value)


def traefik(env=None):
    """Routers and middlewares of the stack, with the variables of `env` filled in, and named
    without the environment's prefix (test_every_name_starts_with_the_environment checks it)."""

    def bare(name):
        return name.removeprefix(f"{ENV_NAME}-")

    routers, middlewares = {}, {}
    for kind, name, option, value in labels(
        {"SWI_FRONTEND_HOST": HOST, "SWI_ENV_NAME": ENV_NAME, **(env or {})}
    ):
        target = {"routers": routers, "middlewares": middlewares}.get(kind)
        if target is not None:
            target.setdefault(bare(name), {})[option] = value
    for router in routers.values():
        router["middlewares"] = [bare(name) for name in router["middlewares"].split(",")]
        if "service" in router:
            router["service"] = bare(router["service"])
    return routers, middlewares


def public_routers(env=None):
    routers, middlewares = traefik(env)
    routers.pop("swi-deny")
    routers.pop("swi-refuse")  # PublicPathsTest
    routers.pop("landing")  # AccessTest
    return routers, middlewares


class EnvironmentsTest(unittest.TestCase):
    """Production and pre-prod share one Traefik and one dokploy-network."""

    def test_every_name_starts_with_the_environment(self):
        env = {"SWI_FRONTEND_HOST": HOST, "SWI_ENV_NAME": ENV_NAME}
        for kind, name, option, value in labels(env):
            with self.subTest(kind=kind, name=name, option=option):
                self.assertIn(kind, ("routers", "middlewares", "services"))
                self.assertTrue(name.startswith(f"{ENV_NAME}-"))
                if kind == "routers" and option in ("service", "middlewares"):
                    for reference in value.split(","):
                        self.assertTrue(reference.startswith(f"{ENV_NAME}-"), reference)

    def test_a_deploy_without_an_environment_name_is_refused(self):
        text = (ROOT / "stack.yml").read_text(encoding="utf-8")
        required = [line for line in text.splitlines() if "${SWI_ENV_NAME:?" in line]
        self.assertEqual(len(required), 1)
        # Docker only reports the last variable of a value, so this one must be alone.
        self.assertEqual(required[0].count("${"), 1)

    def test_the_frontend_calls_its_own_backends(self):
        """A service on dokploy-network answers to its name for the other stack too, so the
        frontend must use an alias of this stack's internal network."""
        services = yaml.safe_load((ROOT / "stack.yml").read_text(encoding="utf-8"))["services"]
        private = {name for name, service in services.items()
                   if "dokploy-network" not in service["networks"]}
        for name, service in services.items():
            networks = service["networks"]
            if name not in private and isinstance(networks, dict):
                private.update((networks.get("internal") or {}).get("aliases", []))
                self.assertFalse((networks["dokploy-network"] or {}).get("aliases"), name)
        backends = [line for line in services["frontend"]["environment"]
                    if line.startswith("NUXT_BACKEND_") and "http://" in line]
        self.assertEqual(len(backends), 5)
        for line in backends:
            with self.subTest(line):
                self.assertIn(re.search(r"http://([\w-]+)", line).group(1), private)


class AccessTest(unittest.TestCase):
    """SWI_ACCESS_RULE: who reaches the app before the launch."""

    def test_everyone_reaches_the_app_until_a_rule_is_set(self):
        routers, _ = public_routers()
        for name, router in routers.items():
            with self.subTest(name):
                self.assertIn(f"Host(`{HOST}`) && (PathPrefix(`/`))", router["rule"])

    def test_the_rule_guards_every_route_of_the_app(self):
        rule = "ClientIP(`198.51.100.7`) || ClientIP(`203.0.113.9`)"
        routers, _ = public_routers({"SWI_ACCESS_RULE": rule})
        self.assertEqual(len(routers), 2 * len(ROUTERS))
        for name, router in routers.items():
            with self.subTest(name):
                self.assertTrue(router["rule"].startswith(f"Host(`{HOST}`) && ({rule})"))

    def test_the_landing_page_takes_only_what_is_left(self):
        for env in ({}, {"SWI_ACCESS_RULE": "ClientIP(`198.51.100.7`)", "SWI_AUTH_MIDDLEWARE": "swi-gate"}):
            routers, _ = traefik(env)
            landing = routers.pop("landing")
            with self.subTest(env=env):
                self.assertEqual(landing["rule"], f"Host(`{HOST}`)")
                self.assertNotIn("swi-gate", landing["middlewares"])
                self.assertIn("swi-sechdrs", landing["middlewares"])
                self.assertIn("swi-ratelimit-app-direct", landing["middlewares"])
                self.assertLess(
                    int(landing["priority"]),
                    min(int(router["priority"]) for router in routers.values()),
                )

    def test_github_learns_nothing_about_the_visitor(self):
        services = yaml.safe_load((ROOT / "stack.yml").read_text(encoding="utf-8"))["services"]
        config = services["landing-proxy"]["command"][-1]
        self.assertIn("proxy_pass_request_headers off;", config)
        self.assertIn("proxy_pass_request_body off;", config)
        self.assertEqual(
            re.findall(r"proxy_set_header (\S+)", config), ["Connection", "Host"]
        )


def takes(rule, method, path):
    """Whether a router's rule matches a request. Reads the rule matchers that stack.yml uses."""
    matchers = {
        "Host": lambda value: value == HOST,
        "ClientIP": lambda value: False,
        "Method": lambda value: value == method,
        "Path": lambda value: value == path,
        "PathPrefix": path.startswith,
        "PathRegexp": lambda value: re.search(value, path) is not None,
    }
    expression = re.sub(
        r"(\w+)\(`([^`]*)`\)", lambda m: str(matchers[m.group(1)](m.group(2))), rule
    )
    expression = expression.replace("&&", " and ").replace("||", " or ").replace("!", " not ")
    if re.sub(r"True|False|and|or|not|[() ]", "", expression):
        raise ValueError(f"unknown matcher in {rule}")
    return eval(expression)  # only True, False, and, or, not and parentheses are left


def router_for(method, path, env=None):
    """The router that Traefik picks: the highest priority of those that match."""
    routers, _ = traefik(env)
    matching = [name for name, router in routers.items() if takes(router["rule"], method, path)]
    return max(matching, key=lambda name: int(routers[name]["priority"]))


class PublicPathsTest(unittest.TestCase):
    """The services only get the paths and methods that the app and GIS clients use."""

    USED = {
        "/mapserver/wmts/1.0.0/WMTSCapabilities.xml": "mapproxy-server",
        "/mapserver/wmts/nve_slope_steepness/webmercator/9/278/52.png": "mapproxy-server",
        "/mapserver/metadata/nve_runout_area/legend.html": "mapproxy-server",
        "/mapserver/wmts/met_icechart/webmercator/3/4/1.png": "mapproxy-revalidate",
        "/mapserver/metadata/avalanche-forecast-0/legend.json": "mapproxy-revalidate",
        "/mapserver/service": "mapproxy-wms",
        "/tiles/tiles/WebMercatorQuad/5/17/4.png": "titiller",
        "/tiles/point/15.6261,78.2232": "titiller",
        "/tiles/point/-10.5,78.2232": "titiller",
        "/tiles/point/15.6261%2C78.2232": "titiller",  # Traefik keeps an encoded comma
        "/tiles/health": "titiller",
        "/tiles/openapi.json": "titiller",
        "/oeapi/v1/svalbard": "oeapi",
        "/oeapi/v1/lookup": "oeapi",
        "/api/v3/station-status/": "metobs",
        "/api/v3/historical/SN99840": "metobs",
        "/api/v3/forecast/list/": "metobs",
        "/api/docs": "metobs",
        "/api/openapi.json": "metobs",
        "/api/health": "metobs",
        "/api/v3/point-forecast/aa/surface/timeseries": "metobs-costly",
        "/api/v3/point-forecast/aa/sounding": "metobs-costly",
        "/api/v3/point-forecast/aa/surface/nc": "metobs-costly",
    }
    UNUSED = (
        "/mapserver/",
        "/mapserver/demo/",
        "/mapserver/wmts/",
        "/mapserver/metadata/nve_runout_area/other.txt",
        "/tiles/",
        "/tiles/info",
        "/tiles/statistics",
        "/tiles/preview.png",
        "/tiles/bbox/10,76,30,81.png",
        "/tiles/feature.png",
        "/tiles/WebMercatorQuad/map.html",
        "/tiles/tiles/WebMercatorQuad/5/17/4.png/more",
        "/oeapi/",
        "/oeapi/health",
        "/oeapi/v1/another",
    )

    def test_the_paths_in_use_reach_their_service(self):
        for path, router in self.USED.items():
            for method in ("GET", "HEAD", "OPTIONS"):
                with self.subTest(path, method=method):
                    self.assertEqual(router_for(method, path), router)

    def test_other_paths_and_methods_are_refused(self):
        for path in self.UNUSED:
            with self.subTest(path):
                self.assertEqual(router_for("GET", path), "swi-refuse")
        for path in self.USED:
            if path.startswith("/api/") and not path.startswith("/api/v3/"):
                continue  # no service path: the frontend answers
            for method in ("POST", "PUT", "PATCH", "DELETE"):
                with self.subTest(path, method=method):
                    self.assertEqual(router_for(method, path), "swi-refuse")

    def test_reading_the_api_is_not_a_404_while_it_is_down(self):
        """Traefik drops the routers of a service without a healthy task. The app takes a 404 from
        the forecast for an older API, so the frontend must answer then (502)."""
        routers, _ = traefik()
        path = "/api/v3/point-forecast/aa/surface/timeseries"
        left = [name for name, router in routers.items()
                if not name.startswith("metobs") and takes(router["rule"], "GET", path)]
        self.assertEqual(set(left), {"frontend", "landing"})

    def test_the_app_keeps_its_own_paths(self):
        for path in ("/", "/live", "/unis/data.csv", "/api/other", "/tilesets", "/_nuxt/a.js"):
            with self.subTest(path):
                self.assertEqual(router_for("GET", path), "frontend")

    def test_the_refusal_is_a_404_behind_the_access_rule(self):
        rule = "ClientIP(`198.51.100.7`)"
        routers, middlewares = traefik({"SWI_ACCESS_RULE": rule})
        refuse = routers["swi-refuse"]
        self.assertTrue(refuse["rule"].startswith(f"Host(`{HOST}`) && ({rule})"))
        self.assertEqual(refuse["middlewares"][-1], "swi-refuse-all")
        options = middlewares["swi-refuse-all"]
        self.assertEqual(options["ipallowlist.sourcerange"], "255.255.255.255/32")
        self.assertEqual(options["ipallowlist.rejectstatuscode"], "404")
        self.assertEqual(router_for("GET", "/tiles/info", {"SWI_ACCESS_RULE": rule}), "landing")

    def test_the_costly_routes_have_lower_limits(self):
        _, middlewares = traefik()
        for costly, normal in (
            ("swi-ratelimit-costly-direct", "swi-ratelimit-api-direct"),
            ("swi-ratelimit-costly-cloudflare", "swi-ratelimit-api-cloudflare"),
            ("swi-ratelimit-inst-costly", "swi-ratelimit-inst-api"),
        ):
            for option in ("ratelimit.average", "ratelimit.burst"):
                with self.subTest(costly, option=option):
                    self.assertLess(
                        int(middlewares[costly][option]), int(middlewares[normal][option])
                    )


class RoutesTest(unittest.TestCase):
    def test_every_public_router_is_known_and_has_an_institution_twin(self):
        routers, _ = public_routers()
        self.assertEqual(set(routers), set(ROUTERS) | {f"{name}-inst" for name in ROUTERS})

    def test_every_router_is_on_the_one_host_with_tls(self):
        routers, _ = public_routers()
        for name, router in routers.items():
            with self.subTest(name):
                self.assertIn(f"Host(`{HOST}`)", router["rule"])
                self.assertEqual(router["rule"].count("Host("), 1)
                self.assertEqual(router["entrypoints"], "websecure")
                self.assertEqual(router["tls"], "true")

    def test_every_tls_router_takes_the_configured_certificate_resolver(self):
        for env, expected in (
            ({}, "letsencrypt"),
            ({"TRAEFIK_CERT_RESOLVER": "letsencrypt-dns"}, "letsencrypt-dns"),
            ({"TRAEFIK_CERT_RESOLVER": ""}, ""),
        ):
            routers, _ = traefik(env)
            for name, router in routers.items():
                with self.subTest(name, env=env):
                    self.assertEqual(router["tls"], "true")
                    self.assertEqual(router.get("tls.certresolver"), expected)

    def test_hsts_lasts_six_months_without_subdomains_or_preload_by_default(self):
        _, middlewares = traefik()
        headers = middlewares["swi-sechdrs"]
        self.assertEqual(headers["headers.stsseconds"], "15552000")
        self.assertEqual(headers["headers.stsincludesubdomains"], "false")
        self.assertEqual(headers["headers.stspreload"], "false")

    def test_hsts_subdomains_and_preload_can_be_turned_on(self):
        _, middlewares = traefik(
            {
                "SWI_HSTS_SECONDS": "31536000",
                "SWI_HSTS_INCLUDE_SUBDOMAINS": "true",
                "SWI_HSTS_PRELOAD": "true",
            }
        )
        headers = middlewares["swi-sechdrs"]
        self.assertEqual(headers["headers.stsseconds"], "31536000")
        self.assertEqual(headers["headers.stsincludesubdomains"], "true")
        self.assertEqual(headers["headers.stspreload"], "true")

    def test_every_middleware_used_is_defined(self):
        for edge in ("direct", "cloudflare"):
            for auth in ("swi-open", "swi-gate"):
                routers, middlewares = traefik({"SWI_EDGE": edge, "SWI_AUTH_MIDDLEWARE": auth})
                for name, router in routers.items():
                    with self.subTest(name, edge=edge, auth=auth):
                        self.assertEqual(set(router["middlewares"]) - set(middlewares), set())

    def test_every_router_has_its_limits_and_security_headers(self):
        for edge in ("direct", "cloudflare"):
            routers, _ = public_routers({"SWI_EDGE": edge})
            for name, (cls, inflight, _) in ROUTERS.items():
                for router, suffix, prefix in (
                    (name, f"{cls}-{edge}", ""),
                    (f"{name}-inst", cls, "inst-"),
                ):
                    with self.subTest(router, edge=edge):
                        chain = routers[router]["middlewares"]
                        self.assertEqual(chain[0], f"swi-source-{edge}")
                        self.assertIn("swi-sechdrs", chain)
                        limits = [m for m in chain if re.match("swi-(ratelimit|inflight)-", m)]
                        expected = [f"swi-ratelimit-{prefix}{suffix}"]
                        if inflight:
                            expected.append(f"swi-inflight-{prefix}{suffix}")
                        self.assertEqual(limits, expected)

    def test_the_staging_password_covers_every_router_but_umami_after_the_limits(self):
        routers, _ = public_routers({"SWI_AUTH_MIDDLEWARE": "swi-gate"})
        for name, (_, _, gated) in ROUTERS.items():
            for router in (name, f"{name}-inst"):
                with self.subTest(router):
                    chain = routers[router]["middlewares"]
                    self.assertEqual("swi-gate" in chain, gated)
                    if gated:
                        limit = next(i for i, m in enumerate(chain) if m.startswith("swi-ratelimit-"))
                        self.assertLess(limit, chain.index("swi-gate"))

    def test_limits_count_the_visitor(self):
        _, middlewares = traefik()
        for name, options in middlewares.items():
            if not re.match("swi-(ratelimit|inflight)-", name):
                continue
            with self.subTest(name):
                kind = "ratelimit" if name.startswith("swi-ratelimit-") else "inflightreq"
                key = f"{kind}.sourcecriterion"
                if name.endswith("-cloudflare"):
                    self.assertEqual(options[f"{key}.requestheadername"], "Cf-Connecting-Ip")
                else:
                    self.assertEqual(options[f"{key}.ipstrategy.ipv6subnet"], "64")

    def test_an_institution_router_only_outranks_its_own_twin(self):
        """Its catch-all twin must not take the service paths, nor a path router the narrower ones."""
        routers, _ = public_routers()
        priority = {name: int(router["priority"]) for name, router in routers.items()}
        for name in ROUTERS:
            with self.subTest(name):
                self.assertEqual(priority[f"{name}-inst"], priority[name] + 1)
                self.assertEqual(priority[name] % 10, 0)
        self.assertLess(priority["frontend-inst"], priority["titiller"])
        self.assertLess(priority["metobs-inst"], priority["frontend-umami"])
        deny, _ = traefik()
        self.assertGreater(int(deny["swi-deny"]["priority"]), max(priority.values()))

    def test_sea_ice_and_avalanche_keep_their_own_cache_headers(self):
        routers, middlewares = public_routers()
        for twin in ("", "-inst"):
            default = routers[f"mapproxy-server{twin}"]["middlewares"]
            revalidate = routers[f"mapproxy-revalidate{twin}"]["middlewares"]
            with self.subTest(twin):
                self.assertEqual(revalidate, [m for m in default if m != "mapproxycache"])
                self.assertIn("mapproxycache", default)
        setting = [name for name, options in middlewares.items()
                   if "headers.customresponseheaders.Cache-Control" in options]
        self.assertEqual(setting, ["mapproxycache"])

    def test_the_map_server_pages_are_sandboxed_and_nothing_else_is(self):
        routers, middlewares = public_routers()
        self.assertEqual(
            middlewares["mapproxysandbox"]["headers.contentsecuritypolicy"],
            "sandbox allow-scripts; frame-ancestors 'self'",
        )
        for name, router in routers.items():
            with self.subTest(name):
                self.assertEqual(
                    "mapproxysandbox" in router["middlewares"], name.startswith("mapproxy-")
                )
        setting = [name for name, options in middlewares.items()
                   if "headers.contentsecuritypolicy" in options]
        self.assertEqual(setting, ["mapproxysandbox"])

    def test_only_the_sea_ice_and_avalanche_paths_revalidate(self):
        routers, _ = public_routers()
        pattern = re.search(r"PathRegexp\(`([^`]+)`\)", routers["mapproxy-revalidate"]["rule"]).group(1)
        for path, expected in (
            ("/mapserver/wmts/met_icechart/webmercator/5/1/2.png", True),
            ("/mapserver/wmts/avalanche-forecast-0/webmercator/5/1/2.png", True),
            ("/mapserver/metadata/avalanche-forecast-1/legend.json", True),
            ("/mapserver/metadata/met_icechart/legend.html", True),
            ("/mapserver/wmts/1.0.0/WMTSCapabilities.xml", False),
            ("/mapserver/wmts/another_layer/webmercator/5/1/2.png", False),
            ("/mapserver/wmts/avalanche-forecast-2/webmercator/5/1/2.png", False),
        ):
            with self.subTest(path):
                self.assertEqual(bool(re.search(pattern, path)), expected)

    def test_the_json_of_the_api_is_compressed_and_images_are_not(self):
        routers, middlewares = public_routers()
        types = middlewares["swi-compress"]["compress.includedcontenttypes"].split(",")
        self.assertIn("application/json", types)
        self.assertFalse([kind for kind in types if kind.startswith("image/")])
        for name, router in routers.items():
            with self.subTest(name):
                self.assertEqual("swi-compress" in router["middlewares"],
                                 name.startswith(("metobs", "oeapi")))

    def test_cors_is_read_only_without_credentials(self):
        routers, middlewares = public_routers({"CORS_ALLOWED_ORIGINS": "https://example.com"})
        cors = {name: options for name, options in middlewares.items()
                if any(key.startswith("headers.accesscontrol") for key in options)}
        self.assertEqual(set(cors), {"mapproxycors", "titillercors", "oeapicors"})
        for name, options in cors.items():
            with self.subTest(name):
                self.assertEqual(options["headers.accesscontrolallowmethods"], "GET,HEAD,OPTIONS")
                self.assertEqual(options["headers.accesscontrolallowcredentials"], "false")
                self.assertEqual(
                    options["headers.accesscontrolalloworiginlist"], "https://example.com"
                )
        # met-public-api does its own CORS (FastAPI); no Traefik CORS on top of it
        for name in ("metobs", "metobs-inst"):
            with self.subTest(name):
                self.assertEqual(set(routers[name]["middlewares"]) & set(cors), set())

    def test_the_example_environment_allows_no_origin_wildcard(self):
        example = (ROOT / ".env.example").read_text(encoding="utf-8")
        value = re.search(r"^CORS_ALLOWED_ORIGINS=(.*)$", example, re.MULTILINE).group(1)
        self.assertNotIn("*", value)

    def test_institution_routes_match_nobody_until_a_rule_is_set(self):
        routers, _ = public_routers()
        self.assertTrue(routers["frontend-inst"]["rule"].endswith("&& (ClientIP(`192.0.2.1`))"))
        rule = "ClientIP(`198.51.100.0/24`) || ClientIP(`203.0.113.0/24`)"
        routers, _ = public_routers({"SWI_INSTITUTION_RULE": rule})
        for name in ROUTERS:
            with self.subTest(name):
                self.assertTrue(routers[f"{name}-inst"]["rule"].endswith(f"&& ({rule})"))
                self.assertNotIn("ClientIP", routers[name]["rule"])


if __name__ == "__main__":
    unittest.main()
