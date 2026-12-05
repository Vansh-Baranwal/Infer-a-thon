# NetBox configuration used by Migr-Ova. Copied into
# .workspace/target_repo/netbox/netbox/configuration.py by scripts/setup_target_repo.py.
# Database settings come from the same DATABASE_* variables as Migr-Ova's .env.
import os

ALLOWED_HOSTS = ["*"]

DATABASE = {
    "ENGINE": "django.db.backends.postgresql",
    "NAME": os.environ.get("DATABASE_NAME", "migrova"),
    "USER": os.environ.get("DATABASE_USER", "migrova"),
    "PASSWORD": os.environ.get("DATABASE_PASSWORD", "migrova"),
    "HOST": os.environ.get("DATABASE_HOST", "localhost"),
    "PORT": os.environ.get("DATABASE_PORT", "5432"),
    "CONN_MAX_AGE": 300,
}

# Redis is required by NetBox's settings module but is not contacted by
# migrations or by the subset of tests Migr-Ova runs.
REDIS = {
    "tasks": {"HOST": "localhost", "PORT": 6379, "DATABASE": 0, "SSL": False},
    "caching": {"HOST": "localhost", "PORT": 6379, "DATABASE": 1, "SSL": False},
}

SECRET_KEY = os.environ.get("NETBOX_SECRET_KEY", "")
