from pathlib import Path
import sys

import environ
from celery.schedules import crontab

# ---------------------------------------------------------------------------
# Paths and environment
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent.parent
RUNNING_TESTS = "test" in sys.argv

env = environ.Env(
    DEBUG=(bool, False),
)

environ.Env.read_env(BASE_DIR / ".env")

DEBUG = env.bool("DEBUG", default=False)
SECRET_KEY = env("SECRET_KEY")
FIELD_ENCRYPTION_KEY = env("FIELD_ENCRYPTION_KEY", default="")
if not FIELD_ENCRYPTION_KEY:
    from django.core.exceptions import ImproperlyConfigured
    raise ImproperlyConfigured(
        "FIELD_ENCRYPTION_KEY must be set to a non-empty Fernet key. "
        "Generate one with: python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
    )

# Where themes from before core.theme_store are. Only theme_import reads them.
THEMES_ROOT = env("THEMES_ROOT", default="") or str(BASE_DIR / "themes")
THEME_STORAGE_PREFIX = env("THEME_STORAGE_PREFIX", default="") or "themes"

# ---------------------------------------------------------------------------
# Hosts and security
# ---------------------------------------------------------------------------

ALLOWED_HOSTS: list[str] = []
INTERNAL_IPS = ["127.0.0.1"]
CSRF_TRUSTED_ORIGINS: list[str] = []

if not DEBUG:
    # Example: ALLOWED_HOSTS=example.com,.example.org
    ALLOWED_HOSTS = env.list("ALLOWED_HOSTS", default=[])
    CSRF_TRUSTED_ORIGINS = env.list("CSRF_TRUSTED_ORIGINS", default=[])

WEBMENTION_TRUSTED_DOMAINS = env.list("WEBMENTION_TRUSTED_DOMAINS", default=[])
SITE_BASE_URL = env("SITE_BASE_URL", default="")

# Comments + spam protection
AKISMET_API_KEY = env("AKISMET_API_KEY", default="")
TURNSTILE_SITE_KEY = env("TURNSTILE_SITE_KEY", default="")
TURNSTILE_SECRET_KEY = env("TURNSTILE_SECRET_KEY", default="")

# Strava integration — single global OAuth app, registered once at
# https://www.strava.com/settings/api (per-athlete tokens live in the DB).
STRAVA_CLIENT_ID = env("STRAVA_CLIENT_ID", default="")
STRAVA_CLIENT_SECRET = env("STRAVA_CLIENT_SECRET", default="")

# Forge collector (collectors/forge). Each webhook secret turns that forge's
# webhooks on. The tokens are optional: public repos can be read without one.
GITHUB_WEBHOOK_SECRET = env("GITHUB_WEBHOOK_SECRET", default="")
GITHUB_TOKEN = env("GITHUB_TOKEN", default="")
FORGEJO_WEBHOOK_SECRET = env("FORGEJO_WEBHOOK_SECRET", default="")
FORGEJO_URL = env("FORGEJO_URL", default="").rstrip("/")
FORGEJO_TOKEN = env("FORGEJO_TOKEN", default="")

# vTodo, for the tasks of the project on the bench (collectors/bench.py).
VTODO_API_URL = env("VTODO_API_URL", default="").rstrip("/")
VTODO_API_TOKEN = env("VTODO_API_TOKEN", default="")

# Bluesky account whose public posts are collected (collectors/social). A handle
# or a DID; empty turns it off.
BLUESKY_HANDLE = "" if RUNNING_TESTS else env("BLUESKY_HANDLE", default="")

# MCP server at /mcp (see mcp_server). Off unless enabled per site.
MCP_ENABLED = env.bool("MCP_ENABLED", default=False)
MCP_RATE_LIMIT = env.int("MCP_RATE_LIMIT", default=60)  # tool calls per minute per token
MCP_MAX_UPLOAD_BYTES = env.int("MCP_MAX_UPLOAD_BYTES", default=10 * 1024 * 1024)
# Threads MCP token checks and tool calls run on (mcp_server/threads.py).
MCP_THREADS = env.int("MCP_THREADS", default=4)

SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
USE_X_FORWARDED_HOST = True

if not DEBUG:
    # The app sits behind a TLS-terminating proxy (see SECURE_PROXY_SSL_HEADER
    # above), so it's safe to mark cookies secure-only and enable HSTS here.
    #
    # Kamal-proxy already terminates TLS and redirects http->https at the edge
    # (see proxy.ssl in config/deploy*.yml), so SECURE_SSL_REDIRECT defaults
    # off to avoid a redundant/incorrect redirect if SECURE_PROXY_SSL_HEADER
    # isn't seen (e.g. CI, or requests that reach the app directly). Flip it
    # on via env if the proxy setup ever changes.
    SECURE_SSL_REDIRECT = env.bool("SECURE_SSL_REDIRECT", default=False)
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SESSION_COOKIE_HTTPONLY = True
    CSRF_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    CSRF_COOKIE_SAMESITE = "Lax"
    SECURE_CONTENT_TYPE_NOSNIFF = True
    # "same-origin" strips the Referer header on cross-origin requests
    # entirely, including the browser's tile fetches to
    # tile.openstreetmap.org (see core/static/js/activity_map.js). OSM's
    # tile usage policy requires a Referer, so that setting broke map
    # rendering with a 403 "Referer is required" response. This policy
    # still omits the path/query cross-origin (just sends the origin),
    # which keeps most of the privacy benefit while satisfying OSM.
    SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"
    SECURE_HSTS_SECONDS = env.int("SECURE_HSTS_SECONDS", default=60 * 60 * 24 * 365)
    SECURE_HSTS_INCLUDE_SUBDOMAINS = env.bool("SECURE_HSTS_INCLUDE_SUBDOMAINS", default=True)
    SECURE_HSTS_PRELOAD = env.bool("SECURE_HSTS_PRELOAD", default=True)

# ---------------------------------------------------------------------------
# Applications
# ---------------------------------------------------------------------------

INSTALLED_APPS = [
    # Local apps
    "core.apps.CoreConfig",
    "blog.apps.BlogConfig",
    "projects.apps.ProjectsConfig",
    "collectors.apps.CollectorsConfig",
    "files.apps.FilesConfig",
    "micropub.apps.MicropubConfig",
    "indieauth.apps.IndieauthConfig",
    "mcp_server.apps.McpServerConfig",
    "analytics.apps.AnalyticsConfig",
    "site_admin.apps.SiteAdminConfig",
    "widgets.apps.WidgetsConfig",
    "microsub.apps.MicrosubConfig",
    "mastodon_integration.apps.MastodonIntegrationConfig",
    "strava_integration.apps.StravaIntegrationConfig",
    "goals.apps.GoalsConfig",

    # Django apps
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",

    # Third party apps
    "solo",
    "storages",
    "django_celery_beat",
    "encrypted_model_fields",
]

if DEBUG:
    INSTALLED_APPS.append("debug_toolbar")

# ---------------------------------------------------------------------------
# Middleware
# ---------------------------------------------------------------------------

MIDDLEWARE = [
    "core.middleware.HealthCheckMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "analytics.middleware.AnalyticsMiddleware",
    "core.middleware.ThemeMiddleware",
    "django.middleware.common.CommonMiddleware",
    "core.middleware.RedirectMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "site_admin.middleware.SiteAdminHtmxMessagesMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

if DEBUG:
    MIDDLEWARE.append("debug_toolbar.middleware.DebugToolbarMiddleware")

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"

# ---------------------------------------------------------------------------
# Templates
# ---------------------------------------------------------------------------

# Where a template comes from when the active theme doesn't have it. The
# built-in theme is last: it has the only copy of some pages, such as the
# IndieAuth consent screen, and a theme that leaves one out must not break it.
FALLBACK_TEMPLATE_LOADERS = [
    "django.template.loaders.filesystem.Loader",
    "django.template.loaders.app_directories.Loader",
    (
        "django.template.loaders.filesystem.Loader",
        [BASE_DIR / "themes" / "webstead-default-2026" / "templates"],
    ),
]
_TEMPLATE_LOADERS = ["core.template_loaders.ThemeTemplateLoader", *FALLBACK_TEMPLATE_LOADERS]

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": False,
        "OPTIONS": {
            "loaders": (
                _TEMPLATE_LOADERS
                if DEBUG or RUNNING_TESTS
                else [("core.template_loaders.ThemeAwareCachedLoader", _TEMPLATE_LOADERS)]
            ),
            "builtins": [
                "core.templatetags.theme",
                "site_admin.templatetags.site_admin_tags",
            ],
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "core.context_processors.site_configuration",
                "core.context_processors.interactions_counts",
                "core.context_processors.theme",
            ],
        },
    },
]

# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

# Tests use in-memory SQLite unless TEST_DB_ENGINE names another engine. It is
# separate from DB_ENGINE so that a developer's .env never points the test
# runner at a real server by accident.
if RUNNING_TESTS:
    _DB_ENGINE = env("TEST_DB_ENGINE", default="django.db.backends.sqlite3")
else:
    _DB_ENGINE = env("DB_ENGINE", default="django.db.backends.postgresql")

if RUNNING_TESTS and _DB_ENGINE == "django.db.backends.sqlite3":
    DATABASES = {
        "default": {
            "ENGINE": _DB_ENGINE,
            "NAME": ":memory:",
        }
    }
else:
    if _DB_ENGINE == "django.db.backends.sqlite3":
        DATABASES = {
            "default": {
                "ENGINE": _DB_ENGINE,
                "NAME": env("DB_NAME", default=str(BASE_DIR / "db.sqlite3")),
            }
        }
    else:
        DATABASES = {
            "default": {
                "ENGINE": _DB_ENGINE,
                "NAME": env("DB_NAME"),
                "USER": env("DB_USER"),
                "PASSWORD": env("DB_PASS"),
                "HOST": env("DB_HOST"),
                "PORT": env("DB_PORT"),
                # Production connects through PgBouncer in transaction mode, where a
                # server-side cursor (.iterator()) can outlive its connection.
                "DISABLE_SERVER_SIDE_CURSORS": True,
            }
        }

TEST_RUNNER = "config.test_runner.WebsteadTestRunner"

# ---------------------------------------------------------------------------
# Password validation
# ---------------------------------------------------------------------------

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]

# ---------------------------------------------------------------------------
# Internationalization
# ---------------------------------------------------------------------------

LANGUAGE_CODE = "en-us"
# Decides which day, week or year something falls in, and how dates are shown.
TIME_ZONE = "UTC" if RUNNING_TESTS else env("TIME_ZONE", default="UTC")
USE_I18N = True
USE_TZ = True

# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------

if RUNNING_TESTS:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        }
    }
else:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": env("CACHE_URL", default="redis://localhost:6379/1"),
            "OPTIONS": {
                "socket_connect_timeout": 5,
                "socket_timeout": 5,
            },
        }
    }

# ---------------------------------------------------------------------------
# Celery
# ---------------------------------------------------------------------------

CELERY_BROKER_URL = env("CELERY_BROKER_URL", default="redis://localhost:6379/0")
CELERY_RESULT_BACKEND = env("CELERY_RESULT_BACKEND", default="redis://localhost:6379/2")
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE = TIME_ZONE
CELERY_TASK_DEFAULT_QUEUE = env("CELERY_TASK_DEFAULT_QUEUE", default="webstead")
CELERY_WORKER_POOL = env("CELERY_WORKER_POOL", default="prefork")
CELERY_WORKER_CONCURRENCY = env.int("CELERY_WORKER_CONCURRENCY", default=None)
CELERY_TASK_IGNORE_RESULT = True

if RUNNING_TESTS:
    # These use the CELERY_ namespace prefix, which config/celery.py strips and
    # lowercases via app.config_from_object(namespace="CELERY"), mapping them to
    # the Celery 5 lowercase keys task_always_eager / task_eager_propagates.
    # If that namespace argument is ever removed, rename to the lowercase forms.
    CELERY_TASK_ALWAYS_EAGER = True
    CELERY_TASK_EAGER_PROPAGATES = True

CELERY_BEAT_SCHEDULE = {
    "publish-due-posts": {
        "task": "micropub.tasks.publish_due_posts",
        "schedule": 60,  # every minute, so scheduled posts go out on time
    },
    "prune-mcp-request-logs": {
        "task": "mcp_server.tasks.prune_mcp_request_logs",
        "schedule": 86400,  # daily; keeps the agent activity log to 90 days
    },
    "delete-expired-theme-uploads": {
        "task": "mcp_server.tasks.delete_expired_theme_uploads",
        "schedule": 600,
    },
    "purge-old-visits": {
        "task": "analytics.tasks.purge_old_visits",
        "schedule": 86400,  # daily; honors SiteConfiguration.analytics_retention_days
    },
    "purge-expired-sessions": {
        "task": "core.tasks.purge_expired_sessions",
        "schedule": 86400,  # daily; bounded per run, see core/tasks.py
    },
    "reconcile-strava-activities": {
        "task": "strava_integration.tasks.reconcile_strava_activities",
        "schedule": 3600,  # hourly safety net; the webhook does the real-time work
    },
    "write-weekly-digests": {
        "task": "collectors.tasks.write_weekly_digests",
        "schedule": crontab(hour=7, minute=0),  # daily, so late commits get in; see collectors/forge/digests.py
    },
    "sync-vtodo-bench": {
        "task": "collectors.tasks.sync_vtodo_bench",
        "schedule": 600,  # does nothing unless vTodo is set up and its project is on the bench
    },
    "collect-social": {
        "task": "collectors.social.tasks.collect_social",
        "schedule": 600,  # does nothing unless Mastodon or Bluesky is connected
    },
}

# ---------------------------------------------------------------------------
# Storage and files
# ---------------------------------------------------------------------------

if RUNNING_TESTS:
    MEDIA_URL = "/media/"
    MEDIA_ROOT = BASE_DIR / "test_media"
    STORAGES = {
        "default": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
            "OPTIONS": {"location": MEDIA_ROOT},
        },
        "themes": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
            "OPTIONS": {"location": MEDIA_ROOT},
        },
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
        },
    }
else:
    AWS_ACCESS_KEY_ID = env("AWS_ACCESS_KEY_ID")
    AWS_SECRET_ACCESS_KEY = env("AWS_SECRET_ACCESS_KEY")
    AWS_STORAGE_BUCKET_NAME = env("AWS_STORAGE_BUCKET_NAME")
    AWS_S3_ENDPOINT_URL = env("AWS_S3_ENDPOINT_URL")
    AWS_S3_REGION_NAME = env("AWS_S3_REGION_NAME")

    AWS_QUERYSTRING_AUTH = False
    AWS_DEFAULT_ACL = None
    AWS_S3_USE_SSL = False
    AWS_S3_VERIFY = False
    AWS_S3_ADDRESSING_STYLE = "path"
    AWS_DEFAULT_ACL = "public-read"
    AWS_S3_OBJECT_PARAMETERS = {"CacheControl": "max-age=86400"}
    AWS_S3_CUSTOM_DOMAIN = env("AWS_S3_CUSTOM_DOMAIN", default=None)

    _S3_OPTIONS = {
        "access_key": AWS_ACCESS_KEY_ID,
        "secret_key": AWS_SECRET_ACCESS_KEY,
    }

    STORAGES = {
        "default": {
            "BACKEND": "storages.backends.s3.S3Storage",
            "OPTIONS": _S3_OPTIONS,
        },
        "staticfiles": {
            "BACKEND": "storages.backends.s3.S3Storage",
            "OPTIONS": _S3_OPTIONS,
        },
        # Theme revisions: same bucket, but templates are private.
        "themes": {
            "BACKEND": "core.theme_storage.ThemeS3Storage",
            "OPTIONS": _S3_OPTIONS,
        },
    }

    if not DEBUG:
        AWS_S3_VERIFY = True

    MEDIA_URL = f"{AWS_S3_ENDPOINT_URL}/{AWS_STORAGE_BUCKET_NAME}/"

# ---------------------------------------------------------------------------
# Static and media
# ---------------------------------------------------------------------------

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [
    BASE_DIR / "static",
    # The built-in theme. Other themes' static files are part of their revisions.
    (
        "themes/webstead-default-2026/static",
        BASE_DIR / "themes" / "webstead-default-2026" / "static",
    ),
]

WHITENOISE_MAX_AGE = 31536000

# ---------------------------------------------------------------------------
# Misc
# ---------------------------------------------------------------------------

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {
        "console": {"class": "logging.StreamHandler"},
    },
    "loggers": {
        "django.request": {
            "handlers": ["console"],
            "level": "ERROR",
            "propagate": False,
        },
        "micropub.webmention": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
        "site_admin.views": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
    },
}

if RUNNING_TESTS:
    LOGGING["loggers"].update(
        {
            # Suppress 5xx request logs (e.g. intentional 502 in preview tests)
            "django.request": {"handlers": [], "level": "CRITICAL", "propagate": False},
        }
    )
