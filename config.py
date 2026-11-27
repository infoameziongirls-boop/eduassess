import os


def normalize_database_url(url):
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql+psycopg2://", 1)
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+psycopg2://", 1)
    return url


# Optional redis import – do NOT crash if the package is absent
try:
    import redis as redis_lib
    _redis_available = True
except ImportError:
    redis_lib = None
    _redis_available = False


class Config:
    """Base configuration – shared by all environments."""

    # ------------------------------------------------------------------ #
    # Security
    # ------------------------------------------------------------------ #
    SECRET_KEY = os.environ.get("SECRET_KEY", "dev-secret-key-CHANGE-IN-PRODUCTION")

    # CSRF
    WTF_CSRF_TIME_LIMIT = None
    WTF_CSRF_SSL_STRICT = False
    SESSION_COOKIE_SECURE = False
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"

    # ------------------------------------------------------------------ #
    # Database
    # ------------------------------------------------------------------ #
    _DATABASE_URL = normalize_database_url(os.environ.get("DATABASE_URL", ""))

    SQLALCHEMY_DATABASE_URI = _DATABASE_URL or "sqlite:///assessment.db"
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {
        "pool_pre_ping": True,
        "pool_recycle": 300,
        "pool_size": 10,
        "max_overflow": 20,
    }

    # ------------------------------------------------------------------ #
    # File / Upload paths
    # ------------------------------------------------------------------ #
    TEMPLATE_FOLDER = "templates_excel"
    ASSESSMENT_TEMPLATE_FILE = "student_template.xlsx"
    MAX_CONTENT_LENGTH = 16 * 1024 * 1024

    # ------------------------------------------------------------------ #
    # Pagination
    # ------------------------------------------------------------------ #
    ASSESSMENTS_PER_PAGE = 20

    # ------------------------------------------------------------------ #
    # Auth / Roles
    # ------------------------------------------------------------------ #
    USER_ROLES = [
        ("admin",   "Administrator"),
        ("teacher", "Teacher"),
        ("parent",  "Parent"),
    ]

    DEFAULT_ADMIN_USERNAME  = os.environ.get("DEFAULT_ADMIN_USERNAME",  "admin")
    DEFAULT_ADMIN_PASSWORD  = os.environ.get("DEFAULT_ADMIN_PASSWORD",  "Admin@123")
    DEFAULT_STUDENT_PASSWORD = os.environ.get("DEFAULT_STUDENT_PASSWORD", "Student@123")

    # ------------------------------------------------------------------ #
    # Assessment categories
    # ------------------------------------------------------------------ #
    ASSESSMENT_CATEGORIES = [
        ("ica1",      "Individual Class Assessment 1 (max 50)"),
        ("ica2",      "Individual Class Assessment 2 (max 50)"),
        ("icp1",      "Individual Class Project 1 (max 50)"),
        ("icp2",      "Individual Class Project 2 (max 50)"),
        ("gp1",       "Group Project/Research 1 (max 50)"),
        ("gp2",       "Group Project/Research 2 (max 50)"),
        ("practical", "Practical Portfolio (max 100)"),
        ("mid_term",  "Mid-Semester Exam (max 100)"),
        ("end_term",  "End of Semester Exam (max 100)"),
    ]

    ASSESSMENT_WEIGHTS = {
        "ica1":      0.05,
        "ica2":      0.05,
        "icp1":      0.05,
        "icp2":      0.05,
        "gp1":       0.05,
        "gp2":       0.05,
        "practical": 0.10,
        "mid_term":  0.10,
        "end_term":  0.50,
    }

    CATEGORY_MAX_SCORES = {
        "ica1": 50, "ica2": 50,
        "icp1": 50, "icp2": 50,
        "gp1":  50, "gp2":  50,
        "practical": 100,
        "mid_term":  100,
        "end_term":  100,
    }

    CATEGORY_LABELS = {
        "ica1":      "Individual Class Assessment 1",
        "ica2":      "Individual Class Assessment 2",
        "icp1":      "Individual Class Project 1",
        "icp2":      "Individual Class Project 2",
        "gp1":       "Group Project/Research 1",
        "gp2":       "Group Project/Research 2",
        "practical": "Practical Portfolio",
        "mid_term":  "Mid-Semester Exam",
        "end_term":  "End of Semester Exam",
    }

    # ------------------------------------------------------------------ #
    # Semesters
    # ------------------------------------------------------------------ #
    TERMS = [
        ("term1", "Semester 1"),
        ("term2", "Semester 2"),
        ("term3", "Semester 3"),
    ]

    # ------------------------------------------------------------------ #
    # CLASS_LEVELS
    # ------------------------------------------------------------------ #
    CLASS_LEVELS = [
        ("Form 1", "Form 1"),
        ("Form 2", "Form 2"),
        ("Form 3", "Form 3"),
    ]

    # ------------------------------------------------------------------ #
    # Study / Learning Areas
    # ------------------------------------------------------------------ #
    STUDY_AREAS = [
        ("visual_performing_arts_a", "Visual and Performing Arts A"),
        ("visual_performing_arts_b", "Visual and Performing Arts B"),
        ("home_economics_a",       "Home Economics A"),
        ("home_economics_b",       "Home Economics B"),
        ("home_economics_c",       "Home Economics C"),
        ("home_economics_d",       "Home Economics D"),
        ("home_economics_e",       "Home Economics E"),
        ("home_economics_f",       "Home Economics F"),
        ("business_a",             "Business A"),
        ("business_b",             "Business B"),
        ("science_a",              "Science A"),
        ("science_b",              "Science B"),
        ("general_arts_a",         "General Arts A"),
        ("general_arts_b",         "General Arts B"),
        ("general_arts_c",         "General Arts C"),
        ("general_arts_d",         "General Arts D"),
        ("general_arts_e",         "General Arts E"),
        ("general_arts_f",         "General Arts F"),
        ("general_arts_g",         "General Arts G"),
        ("general_arts_h",         "General Arts H"),
        ("general_arts_i",         "General Arts I"),
        ("general_arts_j",         "General Arts J"),
        ("general_arts_k",         "General Arts K"),
    ]

    STUDY_AREA_SUBJECTS: dict = {}

    # ------------------------------------------------------------------ #
    # Learning Areas / Subjects
    # ------------------------------------------------------------------ #
    LEARNING_AREAS = [
        ("mathematics",                   "Mathematics"),
        ("social_studies",                "Social Studies"),
        ("general_science",               "General Science"),
        ("english_language",              "English Language"),
        ("ict",                           "ICT"),
        ("physical_education_health",     "Physical Education and Health"),
        ("music",                         "Music"),
        ("additional_mathematics",        "Additional Mathematics"),
        ("biology",                       "Biology"),
        ("chemistry",                     "Chemistry"),
        ("physics",                       "Physics"),
        ("geography",                     "Geography"),
        ("economics",                     "Economics"),
        ("french",                        "French"),
        ("arts_design_studio",            "Arts and Design Studio"),
        ("arts_design_foundation",        "Arts and Design Foundation"),
        ("design_communication_technology", "Design and Communication Technology"),
        ("clothing_textile",              "Clothing and Textile"),
        ("management_in_living",          "Management in Living"),
        ("food_nutrition",                "Food and Nutrition"),
        ("lit_in_english",                "Lit in English"),
        ("christian_religious_studies",   "Christian Religious Studies"),
        ("history",                       "History"),
        ("ghanaian_language",             "Ghanaian Language"),
        ("religious_moral_education",     "Religious and Moral Education"),
        ("government",                    "Government"),
        ("business_management",           "Business Management"),
        ("accounting",                    "Accounting"),
        ("computing_in_business",         "Computing in Business"),
    ]

    TEMPLATE_CATEGORY_MAPPING = {
        "individual_assignment": "ica",
        "quiz":                  "ica",
        "homework":              "ica",
        "project":               "icp",
        "research_paper":        "icp",
        "group_assignment":      "gp",
        "presentation":          "gp",
        "lab_report":            "practical",
        "midterm_exam":          "mid_term",
        "final_exam":            "end_term",
    }


class DevelopmentConfig(Config):
    DEBUG = True
    # In development, inherit Config.SQLALCHEMY_DATABASE_URI so a real
    # DATABASE_URL is respected when present. Only fall back to local
    # sqlite when DATABASE_URL is unset.
    SQLALCHEMY_ENGINE_OPTIONS = {
        "pool_pre_ping": True,
        "connect_args": {"check_same_thread": False} if Config.SQLALCHEMY_DATABASE_URI.startswith("sqlite") else {},
    }
    SESSION_TYPE = "filesystem"
    SESSION_PERMANENT = False
    SESSION_USE_SIGNER = True
    SESSION_COOKIE_SECURE = False


class TestingConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = "sqlite:///assessment_test.db"
    SQLALCHEMY_ENGINE_OPTIONS = {
        "pool_pre_ping": True,
        "connect_args": {"check_same_thread": False},
    }
    WTF_CSRF_ENABLED = False
    SESSION_COOKIE_SECURE = False
    SESSION_TYPE = "filesystem"


class ProductionConfig(Config):
    DEBUG = False

    _db_url = normalize_database_url(os.environ.get("DATABASE_URL", ""))

    SQLALCHEMY_DATABASE_URI = _db_url or "sqlite:///assessment.db"
    SESSION_COOKIE_SECURE = True

    _redis_url = os.environ.get("REDIS_URL", "")
    if _redis_available and _redis_url and _redis_url != "memory://":
        SESSION_TYPE  = "redis"
        SESSION_REDIS = redis_lib.from_url(_redis_url)
    else:
        # Keep browser sessions, including CSRF tokens, off the remote
        # PostgreSQL connection. A stale Neon connection can otherwise lose
        # the session between the login GET and POST, causing "CSRF session
        # token is missing". Render runs this service as one web instance;
        # filesystem sessions are a safer fallback until Redis is configured.
        SESSION_TYPE     = "filesystem"
        # Cachelib's 500-entry default can evict still-valid login/CSRF
        # sessions as anonymous and authenticated sessions accumulate.
        SESSION_FILE_THRESHOLD = 10000
        SESSION_FILE_DIR = os.path.join(
            os.environ.get("PERSISTENT_DIR", "instance"), "flask_sessions"
        )
        SESSION_REDIS    = None

    SESSION_PERMANENT = False
    SESSION_USE_SIGNER = True

    # -------------------------------------------------------------------
    # Neon + PgBouncer (transaction-mode) pool configuration.
    #
    # IMPORTANT: Use the POOLED connection string from the Neon dashboard.
    # Neon pooled hosts still use the standard Postgres port 5432. Do NOT
    # append :6432 to a Neon pooled hostname, because the Neon pooler is
    # addressed by host string, not by that generic port convention.
    #
    # pool_size=5 / max_overflow=5 gives the application enough pooled
    # connections while allowing Neon PgBouncer to manage server-side
    # multiplexing. Do not pass prepare_threshold via connect_args here,
    # since psycopg2 rejects that connection parameter.
    # -------------------------------------------------------------------
    SQLALCHEMY_ENGINE_OPTIONS = {
        "pool_pre_ping": True,
        "pool_recycle": 60,
        "pool_size": 5,
        "max_overflow": 5,
        "pool_timeout": 20,
        "connect_args": {
            "connect_timeout": 10,
            "keepalives": 1,
            "keepalives_idle": 30,
            "keepalives_interval": 5,
            "keepalives_count": 3,
        },
    }

    @classmethod
    def validate_production_settings(cls):
        if not os.environ.get("DATABASE_URL"):
            raise RuntimeError(
                "DATABASE_URL is not set in a production environment. "
                "Refusing to start with a fallback SQLite database, because "
                "on multi-instance/ephemeral-disk hosting this causes silent, "
                "instance-dependent data divergence (e.g. password resets "
                "that 'disappear'). Set DATABASE_URL to the Neon pooled "
                "connection string (host contains '-pooler', standard port 5432) "
                "in the environment before starting this service."
            )

        _insecure_default_secret_key = "dev-secret-key-CHANGE-IN-PRODUCTION"
        if (not os.environ.get("SECRET_KEY")) or cls.SECRET_KEY == _insecure_default_secret_key:
            raise RuntimeError(
                "SECRET_KEY is not set (or is still the checked-in development "
                "default) in a production environment. This key signs session "
                "cookies and CSRF tokens, so leaving it as the default lets "
                "anyone forge both. Set a long, random SECRET_KEY in the "
                "environment before starting this service, e.g.: "
                "python -c \"import secrets; print(secrets.token_hex(32))\""
            )


config = {
    "development": DevelopmentConfig,
    "testing":     TestingConfig,
    "production":  ProductionConfig,
    "default":     DevelopmentConfig,
}
