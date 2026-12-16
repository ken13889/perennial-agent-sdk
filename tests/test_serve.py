"""``manage serve``: what it opens and what it refuses before listening."""
import pytest

from perennial_agent import serve
from perennial_agent.errors import ConfigurationError


@pytest.fixture
def served(monkeypatch):
    uvicorn = pytest.importorskip("uvicorn")
    apps = []

    async def listen(self, sockets=None):
        apps.append(self.config.app)

    monkeypatch.setattr(uvicorn.Server, "serve", listen)
    for name in ("PERENNIAL_ADMIN_TOKEN_FILE", "PERENNIAL_ADMIN_ALLOWED_HOSTS",
                 "PERENNIAL_WEBHOOK_URL"):
        monkeypatch.delenv(name, raising=False)
    return apps


async def test_accounts_only_opens_no_database(served, monkeypatch):
    pytest.importorskip("claude_agent_sdk")
    monkeypatch.setattr(serve, "Perennial", lambda *_, **__: pytest.fail("opened a database"))
    await serve._serve("127.0.0.1", 8766, claude=True, platform=False)
    assert served[0].platform is None and served[0].accounts is not None


async def test_platform_uses_the_token_file(served, monkeypatch, tmp_path):
    token = tmp_path / "token"
    token.write_text("a-token-of-enough-length\n", encoding="utf-8-sig")
    monkeypatch.setenv("PERENNIAL_ADMIN_TOKEN_FILE", str(token))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{(tmp_path / 'db').as_posix()}")
    monkeypatch.setenv("AUTO_MIGRATE", "true")
    await serve._serve("127.0.0.1", 8766, claude=False, platform=True)
    assert served[0].token == "a-token-of-enough-length"
    assert served[0].platform is not None and served[0].accounts is None


async def test_listening_beyond_this_machine_needs_host_names(served):
    with pytest.raises(ConfigurationError, match="ALLOWED_HOSTS"):
        await serve._serve("0.0.0.0", 8766, claude=False, platform=True)
    assert not served


def test_options():
    assert serve._options([]) == ("127.0.0.1", 8766, False, False)
    assert serve._options(["--host", "0.0.0.0", "--port", "9000", "--no-claude"]) == (
        "0.0.0.0", 9000, True, False)
    for bad in (["--port", "x"], ["--port"], ["--other"], ["--no-claude", "--accounts-only"]):
        assert serve._options(bad) is None
