
"""Alembic environment configuration.

This file is used both when running migrations locally (via the Cloud SQL Auth Proxy)
and when running inside Cloud Run (where the DATABASE_URL is injected from Secret Manager).
"""

from logging.config import fileConfig
import os
import sys

from sqlalchemy import engine_from_config, pool
from alembic import context

# ----------------------------------------------------------------------
# 1. Load environment variables (so we can read DATABASE_URL from .env locally)
# ----------------------------------------------------------------------
try:
    from dotenv import load_dotenv  # python‑dotenv is already in requirements.txt
    load_dotenv()  # pulls values from .env into os.environ
except Exception:  # pragma: no cover – dotenv may be missing in some CI images
    pass

# ----------------------------------------------------------------------
# 2. Determine the SQLAlchemy URL
# ----------------------------------------------------------------------
# Prefer TACTICAL_DATABASE_URL (Cloud Run / .env), falling back to
# .streamlit/secrets.toml for local development with Cloud SQL Auth Proxy.
def _resolve_database_url() -> str | None:
    env_url = os.getenv("TACTICAL_DATABASE_URL")
    if env_url:
        return env_url

    secrets_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        ".streamlit",
        "secrets.toml",
    )
    if os.path.exists(secrets_path):
        import tomllib
        import urllib.parse

        with open(secrets_path, "rb") as f:
            secrets = tomllib.load(f)

        if secrets.get("DATABASE_URL"):
            return str(secrets["DATABASE_URL"])

        required_keys = ["DB_USER", "DB_PASSWORD", "DB_HOST", "DB_PORT", "DB_NAME"]
        if all(key in secrets for key in required_keys):
            user = secrets["DB_USER"]
            password = urllib.parse.quote_plus(str(secrets["DB_PASSWORD"]))
            host = secrets["DB_HOST"]
            port = secrets["DB_PORT"]
            name = secrets["DB_NAME"]
            return f"postgresql://{user}:{password}@{host}:{port}/{name}"

    return None


DATABASE_URL = _resolve_database_url()

if not DATABASE_URL:
    sys.stderr.write(
        "ERROR: Could not resolve database URL from TACTICAL_DATABASE_URL or .streamlit/secrets.toml.\n"
    )
    sys.exit(1)

# ----------------------------------------------------------------------
# 3. Standard Alembic setup
# ----------------------------------------------------------------------
# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# add your model's MetaData object here
# for 'autogenerate' support
# Import your Base from models.py (adjust the import path if needed)
from models import Base  # noqa: E402  (import after env var load)
target_metadata = Base.metadata

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = DATABASE_URL
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode.

    In this scenario we need to create an Engine
    and associate a connection with the context.

    """
    # Use the URL we read from the env var / secret.
    connectable = engine_from_config(
        {"sqlalchemy.url": DATABASE_URL},
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection, target_metadata=target_metadata
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()