"""Original clean-room unit tests for Milestone 1 core modules."""

from __future__ import annotations

import dataclasses
import importlib.util
import io
import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import ai_mode_mcp  # noqa: E402
from ai_mode_mcp import config, cookie_manager, models  # noqa: E402


def _load_build_cookies_module() -> Any:
    script_path = REPO_ROOT / "scripts" / "build_cookies.py"
    spec = importlib.util.spec_from_file_location("build_cookies_cleanroom", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_CONFIG_ENV_VARS = (
    "AI_MODE_CONFIG",
    "AI_MODE_COOKIE_FILE",
    "AI_MODE_PROXY",
    "AI_MODE_HOST",
    "AI_MODE_THREAD_STORE",
    "AI_MODE_VERBOSE",
    "AI_MODE_HL",
    "HOST",
    "PORT",
    "AI_MODE_WORKERS",
    "AI_MODE_API_KEYS",
    "HTTP_PROXY",
    "http_proxy",
    "HTTPS_PROXY",
    "https_proxy",
)


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _CONFIG_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


# ---------------------------------------------------------------------------
# Package & models tests
# ---------------------------------------------------------------------------


def test_package_version() -> None:
    assert ai_mode_mcp.__version__ == "0.1.0"


def test_models_fields_defaults_and_to_dict_roundtrip() -> None:
    field_names = [f.name for f in dataclasses.fields(models.SearchResult)]
    assert field_names == [
        "query",
        "content",
        "citations",
        "images",
        "follow_up_questions",
        "thread_id",
        "mstk",
        "ei",
        "messages",
    ]

    msg_a = models.ChatMessage(role="user", content="hello")
    msg_b = models.ChatMessage(role="assistant", content="world")
    msg_a.images.append("https://img.example/a.png")
    assert msg_b.images == []

    citation = models.Citation(index=1, url="https://example.com", title="Example")
    citation_no_title = models.Citation(index=2, url="https://example.org")
    assert citation_no_title.title is None

    result = models.SearchResult(
        query="what is python",
        content="A programming language.",
        citations=[citation, citation_no_title],
        images=["https://img.example/1.png"],
        follow_up_questions=["How to install it?"],
        thread_id="t-1",
        mstk="m-1",
        ei="e-1",
        messages=[
            models.ChatMessage(
                role="assistant",
                content="A programming language.",
                citations=[citation],
                images=["https://img.example/1.png"],
            )
        ],
    )

    payload = result.to_dict()
    assert set(payload.keys()) == {
        "query",
        "content",
        "citations",
        "images",
        "follow_up_questions",
        "thread_id",
        "mstk",
        "ei",
        "messages",
    }
    encoded = json.dumps(payload)
    decoded = json.loads(encoded)
    assert decoded == {
        "query": "what is python",
        "content": "A programming language.",
        "citations": [
            {"index": 1, "url": "https://example.com", "title": "Example"},
            {"index": 2, "url": "https://example.org", "title": None},
        ],
        "images": ["https://img.example/1.png"],
        "follow_up_questions": ["How to install it?"],
        "thread_id": "t-1",
        "mstk": "m-1",
        "ei": "e-1",
        "messages": [
            {
                "role": "assistant",
                "content": "A programming language.",
                "citations": [
                    {"index": 1, "url": "https://example.com", "title": "Example"}
                ],
                "images": ["https://img.example/1.png"],
            }
        ],
    }

    # Mutating returned dict lists must not affect the dataclass instance.
    payload["images"].append("mutated")
    assert result.images == ["https://img.example/1.png"]

    state = models.ThreadState(
        thread_id="t-1",
        mstk="m-1",
        ei="e-1",
        stkp="s-1",
        elrc="el-1",
        xsrf_folif="x-1",
        query="hi",
    )
    assert state.messages == []
    assert state.updated_at == 0.0


def test_exception_hierarchy() -> None:
    assert issubclass(models.AIError, Exception)
    assert issubclass(models.CookieExpiredError, models.AIError)
    assert issubclass(models.RateLimitError, models.AIError)
    assert issubclass(models.IncompleteAnswerError, models.RateLimitError)
    assert issubclass(models.IncompleteAnswerError, models.AIError)


# ---------------------------------------------------------------------------
# Config tests
# ---------------------------------------------------------------------------


def test_config_defaults_without_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    isolated = tmp_path / "empty_dir"
    isolated.mkdir()
    monkeypatch.chdir(isolated)
    monkeypatch.setattr(config, "find_project_root", lambda start=None: None)

    cfg = config.load_config()
    assert cfg == {
        "cookie_file": "cookies.json",
        "proxy": None,
        "host": "www.google.com",
        "thread_store": None,
        "verbose": False,
        "hl": None,
        "bind_host": "127.0.0.1",
        "port": 8080,
        "workers": 1,
        "api_keys": [],
    }
    assert "_config_path" not in cfg
    assert "_project_root" not in cfg


def test_config_file_merge_aliases_and_bom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg_file = tmp_path / "ai-mode.config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "cookie_file": "data/my_cookies.json",
                "thread_store": "data/threads.json",
                "proxy": "  http://127.0.0.1:7890  ",
                "host": "www.google.co.jp",
                "verbose": "YES",
                "hl": "  ja  ",
                "listen": "0.0.0.0",
                "port": "9090",
                "workers": 3,
                "api_keys": [" k1 ", "", "k2"],
                "ignored_unknown_key": "nope",
            }
        ),
        encoding="utf-8-sig",
    )

    cfg = config.load_config()
    assert cfg["_config_path"] == str(cfg_file.resolve())
    assert cfg["_project_root"] == str(tmp_path.resolve())
    assert cfg["cookie_file"] == str((tmp_path / "data" / "my_cookies.json").resolve())
    assert cfg["thread_store"] == str((tmp_path / "data" / "threads.json").resolve())
    assert cfg["proxy"] == "http://127.0.0.1:7890"
    assert cfg["host"] == "www.google.co.jp"
    assert cfg["verbose"] is True
    assert cfg["hl"] == "ja"
    assert cfg["bind_host"] == "0.0.0.0"
    assert cfg["port"] == 9090
    assert cfg["workers"] == 3
    assert cfg["api_keys"] == ["k1", "k2"]
    assert "ignored_unknown_key" not in cfg


def test_config_bind_alias_and_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    monkeypatch.chdir(tmp_path)

    only_bind = tmp_path / "only_bind.json"
    only_bind.write_text(json.dumps({"bind": "203.0.113.5"}), encoding="utf-8")
    assert config.load_config(only_bind)["bind_host"] == "203.0.113.5"

    both = tmp_path / "both.json"
    both.write_text(
        json.dumps({"listen": "0.0.0.0", "bind": "198.51.100.1", "bind_host": "127.0.0.2"}),
        encoding="utf-8",
    )
    assert config.load_config(both)["bind_host"] == "127.0.0.2"


def test_config_env_precedence_and_coercion_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "host": "from.file.google.com",
                "port": 7000,
                "workers": 4,
                "verbose": True,
                "api_keys": ["file-key"],
                "proxy": None,
                "hl": "   ",
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("AI_MODE_HOST", "  env.google.com  ")
    monkeypatch.setenv("PORT", "not-an-int")
    monkeypatch.setenv("AI_MODE_WORKERS", "-2")
    monkeypatch.setenv("AI_MODE_VERBOSE", "off")
    monkeypatch.setenv("AI_MODE_API_KEYS", " a , , b , c ")
    monkeypatch.setenv("HOST", "0.0.0.0")
    monkeypatch.setenv("AI_MODE_PROXY", "   ")  # blank env must be ignored
    abs_cookie = str((tmp_path / "abs_cookies.json").resolve())
    monkeypatch.setenv("AI_MODE_COOKIE_FILE", abs_cookie)

    cfg = config.load_config()
    assert cfg["host"] == "env.google.com"
    assert cfg["port"] == 8080
    assert cfg["workers"] == 1
    assert cfg["verbose"] is False
    assert cfg["api_keys"] == ["a", "b", "c"]
    assert cfg["bind_host"] == "0.0.0.0"
    assert cfg["proxy"] is None
    assert cfg["hl"] is None
    assert cfg["cookie_file"] == abs_cookie


def test_config_invalid_json_records_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    monkeypatch.chdir(tmp_path)
    bad = tmp_path / "ai-mode.config.json"
    bad.write_text("{not valid json", encoding="utf-8")

    cfg = config.load_config()
    assert "_config_error" in cfg
    assert "_config_path" not in cfg
    assert cfg["port"] == 8080


def test_find_project_root_markers_and_depth_limit(tmp_path: Path) -> None:
    # Marker: pyproject.toml + src/ai_mode_mcp/
    proj = tmp_path / "proj"
    (proj / "src" / "ai_mode_mcp").mkdir(parents=True)
    (proj / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    nested_file = proj / "a" / "b" / "c" / "note.txt"
    nested_file.parent.mkdir(parents=True)
    nested_file.write_text("hi", encoding="utf-8")

    assert config.find_project_root(nested_file) == proj.resolve()

    # Marker: cookies.json
    cookie_proj = tmp_path / "cookie_proj"
    cookie_proj.mkdir()
    (cookie_proj / "cookies.json").write_text("[]", encoding="utf-8")
    sub = cookie_proj / "sub1" / "sub2"
    sub.mkdir(parents=True)
    assert config.find_project_root(sub) == cookie_proj.resolve()

    # Depth limit: walking up at most 8 directories does not reach 9 levels above
    deep_root = tmp_path / "deep_root"
    deep_root.mkdir()
    (deep_root / ".ai-mode.json").write_text("{}", encoding="utf-8")
    deep = deep_root
    for i in range(9):
        deep = deep / f"d{i}"
    deep.mkdir(parents=True)
    assert config.find_project_root(deep) is None


def test_config_relative_resolution_via_project_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    proj = tmp_path / "workspace"
    (proj / "nested").mkdir(parents=True)
    (proj / "cookies.json").write_text("[]", encoding="utf-8")
    monkeypatch.chdir(proj / "nested")

    cfg = config.load_config()
    assert "_config_path" not in cfg
    assert cfg["_project_root"] == str(proj.resolve())
    assert cfg["cookie_file"] == str((proj / "cookies.json").resolve())


# ---------------------------------------------------------------------------
# CookieManager tests
# ---------------------------------------------------------------------------


def test_cookie_constants_and_default_proxies(
    monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    assert cookie_manager.MIN_COOKIES == {"__Secure-1PSID", "__Secure-1PSIDTS"}
    assert cookie_manager.RECOMMENDED_COOKIES == {
        "SID",
        "HSID",
        "SSID",
        "APISID",
        "SAPISID",
        "NID",
        "__Secure-3PSID",
        "__Secure-3PSIDTS",
    }

    assert cookie_manager.default_proxies() is None

    monkeypatch.setenv("HTTP_PROXY", "  http://127.0.0.1:8001  ")
    assert cookie_manager.default_proxies() == {
        "http": "http://127.0.0.1:8001",
        "https": "http://127.0.0.1:8001",
    }

    monkeypatch.setenv("https_proxy", "http://127.0.0.1:8443")
    assert cookie_manager.default_proxies() == {
        "http": "http://127.0.0.1:8001",
        "https": "http://127.0.0.1:8443",
    }

    monkeypatch.setenv("AI_MODE_PROXY", "  socks5://127.0.0.1:1080  ")
    assert cookie_manager.default_proxies() == {
        "http": "socks5://127.0.0.1:1080",
        "https": "socks5://127.0.0.1:1080",
    }


def test_cookie_manager_load_missing_dict_and_list(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing_mgr = cookie_manager.CookieManager(tmp_path / "absent.json", verbose=True)
    assert missing_mgr.load() == {}
    assert "anonymous" in capsys.readouterr().err.lower()

    dict_file = tmp_path / "dict_cookies.json"
    dict_file.write_text(
        json.dumps(
            {
                "__Secure-1PSID": "psid-val",
                "SID": "sid-val",
                "bad_int": 123,
                "bad_none": None,
            }
        ),
        encoding="utf-8-sig",
    )
    mgr = cookie_manager.CookieManager(dict_file, verbose=True)
    loaded = mgr.load()
    assert loaded == {"__Secure-1PSID": "psid-val", "SID": "sid-val"}
    err = capsys.readouterr().err
    assert "__Secure-1PSIDTS" in err
    assert "APISID" in err

    list_file = tmp_path / "list_cookies.json"
    list_file.write_text(
        json.dumps(
            [
                {"name": "__Secure-1PSID", "value": "p1"},
                {"name": "__Secure-1PSIDTS", "value": 999},
                {"name": "skip_missing_value"},
            ]
        ),
        encoding="utf-8",
    )
    mgr_list = cookie_manager.CookieManager(list_file, verbose=False)
    assert mgr_list.load() == {"__Secure-1PSID": "p1", "__Secure-1PSIDTS": "999"}


def test_cookie_manager_save_dict_filtering_and_expiry(tmp_path: Path) -> None:
    target = tmp_path / "cookies.json"
    mgr = cookie_manager.CookieManager(target, verbose=False)

    before = time.time()
    mgr.save_dict(
        {
            "__Secure-1PSID": "valid-1",
            "EMPTY": "",
            "GONE": "EXPIRED",
            "SID": "valid-2",
        }
    )
    after = time.time()

    assert target.is_file()
    assert not target.with_suffix(".json.tmp").exists()

    saved = json.loads(target.read_text(encoding="utf-8"))
    assert len(saved) == 2
    by_name = {entry["name"]: entry for entry in saved}
    assert set(by_name.keys()) == {"__Secure-1PSID", "SID"}
    for entry in saved:
        assert entry["domain"] == ".google.com"
        assert entry["path"] == "/"
        assert before + 30 * 86400 - 2 <= entry["expires"] <= after + 30 * 86400 + 2


def test_cookie_manager_merge_set_cookie_immutable_and_operations(
    tmp_path: Path,
) -> None:
    class HeaderBag:
        def __init__(self, values: list[str]) -> None:
            self._values = values

        def get_list(self, key: str) -> list[str]:
            return list(self._values) if key.lower() == "set-cookie" else []

    class FakeResp:
        def __init__(self, headers: Any) -> None:
            self.headers = headers

    mgr = cookie_manager.CookieManager(tmp_path / "cookies.json")
    original = {
        "KEEP": "1",
        "UPDATE": "old",
        "DEL_EMPTY": "x",
        "DEL_EXPIRED": "y",
        "DEL_MAXAGE": "z",
    }
    snapshot = dict(original)

    resp = FakeResp(
        HeaderBag(
            [
                "ADDED=val==1; Path=/; Secure",
                "UPDATE=new; HttpOnly",
                "DEL_EMPTY=; Path=/",
                "DEL_EXPIRED=EXPIRED; Path=/",
                "DEL_MAXAGE=stillhere; Path=/; Max-Age=0; Secure",
                "malformed_without_equals",
            ]
        )
    )
    merged = mgr.merge_set_cookie(original, resp)

    assert original == snapshot
    assert merged == {
        "KEEP": "1",
        "UPDATE": "new",
        "ADDED": "val==1",
    }

    # Plain dict headers with single string value
    merged2 = mgr.merge_set_cookie(merged, FakeResp({"set-cookie": "SINGLE=abc; Path=/"}))
    assert merged2["SINGLE"] == "abc"

    # Malformed response object must not raise
    assert mgr.merge_set_cookie(merged, object()) == merged


def test_cookie_manager_rotate_success_throttle_401_429(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_env: None
) -> None:
    calls: list[dict[str, Any]] = []
    next_status: dict[str, Any] = {"code": 200, "headers": {}, "get_raises": False}

    class FakeResponse:
        def __init__(self, status_code: int, headers: dict[str, Any]) -> None:
            self.status_code = status_code
            self.headers = headers

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    class FakeSession:
        def __init__(self, impersonate: str = "") -> None:
            self.impersonate = impersonate
            self.proxies: Any = None
            calls.append({"event": "init", "impersonate": impersonate, "session": self})

        def get(self, url: str, **kwargs: Any) -> FakeResponse:
            calls.append({"event": "get", "url": url, "kwargs": kwargs})
            if next_status["get_raises"]:
                raise ConnectionError("best effort failure")
            return FakeResponse(200, {})

        def post(self, url: str, **kwargs: Any) -> FakeResponse:
            calls.append({"event": "post", "url": url, "kwargs": kwargs})
            return FakeResponse(next_status["code"], next_status["headers"])

    monkeypatch.setattr(cookie_manager.requests, "Session", FakeSession)
    monkeypatch.setenv("AI_MODE_PROXY", "http://127.0.0.1:9999")

    clock = {"now": 1000.0}
    monkeypatch.setattr(cookie_manager.time, "time", lambda: clock["now"])

    cookie_path = tmp_path / "cookies.json"
    mgr = cookie_manager.CookieManager(cookie_path, verbose=True)
    initial = {
        "__Secure-1PSID": "psid-1",
        "__Secure-1PSIDTS": "old-ts-value-123456",
    }

    # 1. HTTP 401 raises CookieExpiredError and does NOT trigger cooldown
    next_status["code"] = 401
    with pytest.raises(models.CookieExpiredError, match="__Secure-1PSID expired"):
        mgr.rotate(initial)

    # 2. HTTP 429 returns input unchanged and does NOT trigger cooldown
    next_status["code"] = 429
    assert mgr.rotate(initial) == initial

    # 3. Success (even when best-effort GET fails)
    calls.clear()
    next_status["code"] = 200
    next_status["get_raises"] = True
    next_status["headers"] = {
        "set-cookie": [
            "__Secure-1PSIDTS=new-ts-value-999999; Path=/; Secure",
        ]
    }
    rotated = mgr.rotate(initial)
    assert rotated["__Secure-1PSIDTS"] == "new-ts-value-999999"
    assert cookie_path.is_file()
    init_call = calls[0]
    assert init_call["impersonate"] == "chrome131"
    assert init_call["session"].proxies == {
        "http": "http://127.0.0.1:9999",
        "https": "http://127.0.0.1:9999",
    }
    post_call = [c for c in calls if c["event"] == "post"][0]
    assert post_call["url"] == "https://accounts.google.com/RotateCookies"
    assert post_call["kwargs"]["data"] == '[000,"-0000000000000000000"]'
    assert post_call["kwargs"]["timeout"] == 15

    # 4. Throttled within 60 seconds: no session created
    calls.clear()
    clock["now"] = 1059.0
    assert mgr.rotate(rotated) is rotated
    assert calls == []

    # 5. Allowed again at >= 60 seconds
    clock["now"] = 1060.0
    next_status["headers"] = {}
    mgr.rotate(rotated)
    assert any(c["event"] == "post" for c in calls)


# ---------------------------------------------------------------------------
# scripts/build_cookies.py tests
# ---------------------------------------------------------------------------


def test_build_cookies_from_obj_and_from_lines() -> None:
    bc = _load_build_cookies_module()

    assert bc._from_obj({"SID": "a", "NID": "b", "skip_num": 42}) == {
        "SID": "a",
        "NID": "b",
    }
    assert bc._from_obj({"name": "SID", "value": "single", "domain": ".google.com"}) == {
        "SID": "single"
    }
    assert bc._from_obj(
        [
            {"name": "__Secure-1PSID", "value": "p1"},
            {"name": "__Secure-1PSIDTS", "value": 12345},
            {"name": "ignored"},
        ]
    ) == {"__Secure-1PSID": "p1", "__Secure-1PSIDTS": "12345"}

    lines = """
    # comment line
    __Secure-1PSID = abc==def

    SID=xyz
    no_equals_here
    =missing_name
    EMPTY_VAL=
    """
    assert bc._from_lines(lines) == {
        "__Secure-1PSID": "abc==def",
        "SID": "xyz",
        "EMPTY_VAL": "",
    }


def test_build_cookies_main_json_lines_stdin_and_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bc = _load_build_cookies_module()

    # JSON file input (with BOM) + missing required cookie warning
    src_json = tmp_path / "in.json"
    src_json.write_text(
        json.dumps({"__Secure-1PSID": "psid-ok", "EMPTY": ""}),
        encoding="utf-8-sig",
    )
    out_json = tmp_path / "out.json"
    rc = bc.main([str(src_json), "-o", str(out_json)])
    assert rc == 0
    captured = capsys.readouterr()
    assert f"wrote 1 cookies -> {out_json}" in captured.out
    assert "__Secure-1PSIDTS" in captured.err
    assert "__Secure-1PSID," not in captured.err
    written = json.loads(out_json.read_text(encoding="utf-8"))
    assert written == [
        {
            "name": "__Secure-1PSID",
            "value": "psid-ok",
            "domain": ".google.com",
            "path": "/",
        }
    ]

    # Line-mode file input with both required cookies present -> no warning
    src_txt = tmp_path / "in.txt"
    src_txt.write_text(
        "# exported\n__Secure-1PSID=p1\n__Secure-1PSIDTS=p2=tail\n",
        encoding="utf-8",
    )
    out_txt = tmp_path / "out_txt.json"
    rc = bc.main([str(src_txt), "-o", str(out_txt)])
    assert rc == 0
    captured = capsys.readouterr()
    assert f"wrote 2 cookies -> {out_txt}" in captured.out
    assert captured.err == ""
    assert json.loads(out_txt.read_text(encoding="utf-8")) == [
        {
            "name": "__Secure-1PSID",
            "value": "p1",
            "domain": ".google.com",
            "path": "/",
        },
        {
            "name": "__Secure-1PSIDTS",
            "value": "p2=tail",
            "domain": ".google.com",
            "path": "/",
        },
    ]

    # Stdin interactive mode stops on blank line
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO("SID=abc\nNID=def\n\nIGNORED=after_blank\n"),
    )
    out_stdin = tmp_path / "stdin_out.json"
    rc = bc.main(["-o", str(out_stdin)])
    assert rc == 0
    captured = capsys.readouterr()
    assert f"wrote 2 cookies -> {out_stdin}" in captured.out
    assert "__Secure-1PSID, __Secure-1PSIDTS" in captured.err
    names = [item["name"] for item in json.loads(out_stdin.read_text(encoding="utf-8"))]
    assert names == ["SID", "NID"]

    # Nothing parsed -> exit 1 with exact error on stderr
    empty_src = tmp_path / "empty.txt"
    empty_src.write_text("# only a comment\n\n", encoding="utf-8")
    rc = bc.main([str(empty_src), "-o", str(tmp_path / "never.json")])
    assert rc == 1
    captured = capsys.readouterr()
    assert "error: no cookies parsed" in captured.err
