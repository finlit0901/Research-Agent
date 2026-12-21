"""Keep the Studio graphs independent of the developer's .env and database."""

import pytest


@pytest.fixture(scope="session", autouse=True)
def isolated_settings(tmp_path_factory):
    with pytest.MonkeyPatch.context() as env:
        env.setenv("PYTHON_DOTENV_DISABLED", "1")
        env.setenv("DATABASE_URL", "sqlite://")
        env.setenv("DATA_DIR", str(tmp_path_factory.mktemp("settings")))
        env.setenv("LANGSMITH_TRACING", "false")
        env.setenv("RESEARCH_STUDIO_READ_ONLY", "true")
        env.setenv("RESEARCH_SEMANTIC_SEARCH_ENABLED", "false")
        for key in ("OPENAI_API_KEY", "LANGSMITH_API_KEY", "RESEARCH_SEARCH_API_KEY", "CHROMA_HOST"):
            env.setenv(key, "")
        yield
