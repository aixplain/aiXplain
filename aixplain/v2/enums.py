"""V2 enums module - self-contained to avoid legacy dependencies.

This module provides all enum types used throughout the v2 SDK.
"""

from enum import Enum

from typing_extensions import Literal


class AuthenticationScheme(str, Enum):
    """Authentication schemes supported by integrations."""

    BEARER_TOKEN = "BEARER_TOKEN"
    OAUTH1 = "OAUTH1"
    OAUTH2 = "OAUTH2"
    API_KEY = "API_KEY"
    BASIC = "BASIC"
    NO_AUTH = "NO_AUTH"


class FileType(str, Enum):
    """Structural types for File assets."""

    FILE = "file"
    FOLDER = "folder"


class FileContentType(str, Enum):
    """Legacy content classifications formerly exposed as ``FileType``."""

    CSV = "CSV"
    JSON = "JSON"
    TXT = "TXT"
    PDF = "PDF"
    AUDIO = "AUDIO"
    IMAGE = "IMAGE"
    DATABASE = "DATABASE"
    OTHER = "OTHER"


class Function(str, Enum):
    """AI functions supported by the platform."""

    SEARCH = "SEARCH"
    TRANSLATION = "TRANSLATION"
    SENTIMENT_ANALYSIS = "SENTIMENT_ANALYSIS"
    CLASSIFICATION = "CLASSIFICATION"
    QUESTION_ANSWERING = "QUESTION_ANSWERING"
    TEXT_GENERATION = "TEXT_GENERATION"
    SPEECH_RECOGNITION = "SPEECH_RECOGNITION"
    IMAGE_CLASSIFICATION = "IMAGE_CLASSIFICATION"
    OBJECT_DETECTION = "OBJECT_DETECTION"
    UTILITIES = "utilities"  # Add the missing utilities function
    GUARDRAILS = "guardrails"  # Guardrail / inspector guard models

    # Media-generation functions (backend kebab-case ids, like UTILITIES/GUARDRAILS above)
    TEXT_TO_IMAGE_GENERATION = "text-to-image-generation"
    IMAGE_GENERATION = "image-generation"
    VIDEO_GENERATION = "video-generation"
    TEXT_TO_VIDEO_GENERATION = "text-to-video-generation"
    IMAGE_TO_VIDEO_GENERATION = "image-to-video-generation"
    SPEECH_SYNTHESIS = "speech-synthesis"
    TEXT_TO_SPEECH = "text-to-speech"
    TEXT_TO_AUDIO = "text-to-audio"
    VOICE_CLONING = "voice-cloning"


class Language(str, Enum):
    """Languages supported by the platform."""

    ENGLISH = "ENGLISH"
    SPANISH = "SPANISH"
    FRENCH = "FRENCH"
    GERMAN = "GERMAN"
    ITALIAN = "ITALIAN"
    PORTUGUESE = "PORTUGUESE"
    CHINESE = "CHINESE"
    JAPANESE = "JAPANESE"
    KOREAN = "KOREAN"
    ARABIC = "ARABIC"
    HINDI = "HINDI"
    RUSSIAN = "RUSSIAN"


class License(str, Enum):
    """Licenses supported by the platform."""

    MIT = "MIT"
    APACHE_2_0 = "APACHE_2_0"
    GPL_3_0 = "GPL_3_0"
    BSD_3_CLAUSE = "BSD_3_CLAUSE"
    CC_BY_4_0 = "CC_BY_4_0"
    CC_BY_SA_4_0 = "CC_BY_SA_4_0"
    PROPRIETARY = "PROPRIETARY"


class AssetStatus(str, Enum):
    """Asset status values."""

    DRAFT = "draft"
    HIDDEN = "hidden"
    SCHEDULED = "scheduled"
    ONBOARDING = "onboarding"
    ONBOARDED = "onboarded"
    PENDING = "pending"
    FAILED = "failed"
    TRAINING = "training"
    REJECTED = "rejected"
    ENABLING = "enabling"
    DELETING = "deleting"
    DISABLED = "disabled"
    DELETED = "deleted"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    CANCELING = "canceling"
    CANCELED = "canceled"
    DEPRECATED_DRAFT = "deprecated_draft"


class Privacy(str, Enum):
    """Privacy settings."""

    PUBLIC = "Public"
    PRIVATE = "Private"
    RESTRICTED = "Restricted"


class OnboardStatus(str, Enum):
    """Onboarding status values."""

    ONBOARDING = "onboarding"
    ONBOARDED = "onboarded"
    FAILED = "failed"
    DELETED = "deleted"


class OwnershipType(str, Enum):
    """Ownership types."""

    PRIVATE = "PRIVATE"
    PUBLIC = "PUBLIC"
    TEAM = "TEAM"


class SortBy(str, Enum):
    """Sort options."""

    NAME = "NAME"
    CREATED_AT = "CREATED_AT"
    UPDATED_AT = "UPDATED_AT"


class SortOrder(str, Enum):
    """Sort order options."""

    ASC = "ASC"
    DESC = "DESC"


class ErrorHandler(str, Enum):
    """Error handling strategies."""

    SKIP = "SKIP"
    FAIL = "FAIL"


class ResponseStatus(str, Enum):
    """Response status values."""

    IN_PROGRESS = "IN_PROGRESS"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"


class StorageType(str, Enum):
    """Storage type options."""

    S3 = "S3"
    LOCAL = "LOCAL"
    GCS = "GCS"
    AZURE = "AZURE"


class Supplier(str, Enum):
    """AI model suppliers."""

    OPENAI = "OPENAI"
    ANTHROPIC = "ANTHROPIC"
    GOOGLE = "GOOGLE"
    META = "META"
    HUGGINGFACE = "HUGGINGFACE"
    COHERE = "COHERE"
    AIXPLAIN = "AIXPLAIN"


class FunctionType(str, Enum):
    """Function type categories."""

    CLASSIFICATION = "CLASSIFICATION"
    GENERATION = "GENERATION"
    TRANSLATION = "TRANSLATION"
    ANALYSIS = "ANALYSIS"
    DETECTION = "DETECTION"
    RECOGNITION = "RECOGNITION"


class EvolveType(str, Enum):
    """Evolution types."""

    MAJOR = "MAJOR"
    MINOR = "MINOR"
    PATCH = "PATCH"


class CodeInterpreterModel(str, Enum):
    """Code interpreter models."""

    GPT_4_CODE_INTERPRETER = "GPT_4_CODE_INTERPRETER"
    CLAUDE_3_CODE_INTERPRETER = "CLAUDE_3_CODE_INTERPRETER"


class DataType(str, Enum):
    """Enumeration of supported data types in the aiXplain system.

    Attributes:
        AUDIO: Audio data type.
        FLOAT: Floating-point number data type.
        IMAGE: Image data type.
        INTEGER: Integer number data type.
        LABEL: Label/category data type.
        TENSOR: Tensor/multi-dimensional array data type.
        TEXT: Text data type.
        VIDEO: Video data type.
        EMBEDDING: Vector embedding data type.
        NUMBER: Generic number data type.
        BOOLEAN: Boolean data type.
    """

    AUDIO = "audio"
    FLOAT = "float"
    IMAGE = "image"
    INTEGER = "integer"
    LABEL = "label"
    TENSOR = "tensor"
    TEXT = "text"
    VIDEO = "video"
    EMBEDDING = "embedding"
    NUMBER = "number"
    BOOLEAN = "boolean"

    def __str__(self) -> str:
        """Return the string representation of the data type."""
        return self._value_


class SplittingOptions(str, Enum):
    """Enumeration of possible splitting options for text chunking.

    This enum defines the different ways that text can be split into chunks,
    including by word, sentence, passage, page, and line.
    """

    WORD = "word"
    SENTENCE = "sentence"
    PASSAGE = "passage"
    PAGE = "page"
    LINE = "line"


class EmbeddingModel(str, Enum):
    """Enumeration of available embedding models in the aiXplain system.

    Each member's value is the aiXplain model ID used to generate vector
    representations of data when creating an index.

    Attributes:
        OPENAI_ADA002: OpenAI's Ada-002 text embedding model ID.
        JINA_CLIP_V2_MULTIMODAL: Jina CLIP v2 multimodal embedding model ID.
        MULTILINGUAL_E5_LARGE: Multilingual E5 Large text embedding model ID.
        BGE_M3: BGE-M3 embedding model ID.
    """

    OPENAI_ADA002 = "6734c55df127847059324d9e"
    JINA_CLIP_V2_MULTIMODAL = "67c5f705d8f6a65d6f74d732"
    MULTILINGUAL_E5_LARGE = "67efd0772a0a850afa045af3"
    BGE_M3 = "67efd4f92a0a850afa045af7"

    def __str__(self) -> str:
        """Return the embedding model ID as a string."""
        return self._value_


class IndexStores(Enum):
    """Enumeration of available index store providers in the aiXplain system.

    Each member holds the provider ``name`` and the aiXplain ``id`` of the
    store model used to create collections of that type.

    Attributes:
        AIR: aiXplain Index and Retrieval store.
        VECTARA: Vectara store.
        GRAPHRAG: Graph-based RAG store.
        ZERO_ENTROPY: Zero Entropy store.
    """

    AIR = {"name": "air", "id": "66eae6656eb56311f2595011"}
    VECTARA = {"name": "vectara", "id": "655e20f46eb563062a1aa301"}
    GRAPHRAG = {"name": "graphrag", "id": "67dd6d487cbf0a57cf4b72f3"}
    ZERO_ENTROPY = {"name": "zeroentropy", "id": "6807949168e47e7844c1f0c5"}

    def __str__(self) -> str:
        """Return the index store name."""
        return self.value["name"]

    def get_model_id(self) -> str:
        """Return the aiXplain model ID of the index store."""
        return self.value["id"]


class SessionStatus(str, Enum):
    """Session status values."""

    ACTIVE = "active"
    COMPLETED = "completed"
    FAILED = "failed"
    ARCHIVED = "archived"


class RunStatus(str, Enum):
    """Run status values for sessions."""

    IDLE = "idle"
    RUNNING = "running"
    COMPLETED = "completed"


class MessageRole(str, Enum):
    """Message role in a session conversation."""

    USER = "user"
    ASSISTANT = "assistant"


class Reaction(str, Enum):
    """Reaction types for session messages."""

    LIKE = "LIKE"
    DISLIKE = "DISLIKE"


class AttachmentType(str, Enum):
    """Attachment type for session message attachments."""

    TEXT = "text"
    IMAGE = "image"
    VIDEO = "video"
    AUDIO = "audio"
    DOCUMENT = "document"
    CODE = "code"
    UNKNOWN = "unknown"


class BuiltinToolkit(str, Enum):
    """Built-in worker toolkits that can be enabled on an agent.

    Optional sugar for ``Agent.builtin_tools``, which accepts plain strings too —
    the SDK never validates the values. A toolkit the worker does not know, or one
    gated off for the deployment, is dropped at run time with a warning on the run
    result rather than rejected here.
    """

    FILE = "file"
    PYTHON = "python"
    BASH = "bash"


# ---------------------------------------------------------------------------
# Plain-data forms of the input enums
#
# Every enum below is one a *caller* passes in, so each has a ``Literal`` alias
# naming its accepted strings. They are what makes ``privacy="Private"`` type-
# check without importing ``Privacy``: every enum here subclasses ``str``, so the
# plain string already worked at runtime, and only the annotation was missing.
#
# Output-only enums (``ResponseStatus``, ``OnboardStatus``, ``RunStatus``,
# ``SessionStatus``) deliberately have no alias -- nothing passes one in, so an
# alias would only be another name to keep in sync. The full classification is
# recorded in docs/v2-plain-data.md.
#
# ``tests/unit/v2/test_plain_data_inputs.py`` fails if an alias drifts from the
# members of the enum it describes, so adding a member is caught here rather
# than by a caller whose valid value a type checker rejects.
# ---------------------------------------------------------------------------


AssetStatusValue = Literal[
    "draft",
    "hidden",
    "scheduled",
    "onboarding",
    "onboarded",
    "pending",
    "failed",
    "training",
    "rejected",
    "enabling",
    "deleting",
    "disabled",
    "deleted",
    "in_progress",
    "completed",
    "canceling",
    "canceled",
    "deprecated_draft",
]

AttachmentTypeValue = Literal[
    "text",
    "image",
    "video",
    "audio",
    "document",
    "code",
    "unknown",
]

AuthenticationSchemeValue = Literal[
    "BEARER_TOKEN",
    "OAUTH1",
    "OAUTH2",
    "API_KEY",
    "BASIC",
    "NO_AUTH",
]

DataTypeValue = Literal[
    "audio",
    "float",
    "image",
    "integer",
    "label",
    "tensor",
    "text",
    "video",
    "embedding",
    "number",
    "boolean",
]

FileTypeValue = Literal[
    "file",
    "folder",
]

FunctionValue = Literal[
    "SEARCH",
    "TRANSLATION",
    "SENTIMENT_ANALYSIS",
    "CLASSIFICATION",
    "QUESTION_ANSWERING",
    "TEXT_GENERATION",
    "SPEECH_RECOGNITION",
    "IMAGE_CLASSIFICATION",
    "OBJECT_DETECTION",
    "utilities",
    "guardrails",
    "text-to-image-generation",
    "image-generation",
    "video-generation",
    "text-to-video-generation",
    "image-to-video-generation",
    "speech-synthesis",
    "text-to-speech",
    "text-to-audio",
    "voice-cloning",
]

LanguageValue = Literal[
    "ENGLISH",
    "SPANISH",
    "FRENCH",
    "GERMAN",
    "ITALIAN",
    "PORTUGUESE",
    "CHINESE",
    "JAPANESE",
    "KOREAN",
    "ARABIC",
    "HINDI",
    "RUSSIAN",
]

LicenseValue = Literal[
    "MIT",
    "APACHE_2_0",
    "GPL_3_0",
    "BSD_3_CLAUSE",
    "CC_BY_4_0",
    "CC_BY_SA_4_0",
    "PROPRIETARY",
]

OwnershipTypeValue = Literal[
    "PRIVATE",
    "PUBLIC",
    "TEAM",
]

PrivacyValue = Literal[
    "Public",
    "Private",
    "Restricted",
]

SortByValue = Literal[
    "NAME",
    "CREATED_AT",
    "UPDATED_AT",
]

SortOrderValue = Literal[
    "ASC",
    "DESC",
]

SplittingOptionsValue = Literal[
    "word",
    "sentence",
    "passage",
    "page",
    "line",
]

StorageTypeValue = Literal[
    "S3",
    "LOCAL",
    "GCS",
    "AZURE",
]

SupplierValue = Literal[
    "OPENAI",
    "ANTHROPIC",
    "GOOGLE",
    "META",
    "HUGGINGFACE",
    "COHERE",
    "AIXPLAIN",
]

__all__ = [
    "AuthenticationScheme",
    "FileContentType",
    "FileType",
    "Function",
    "Language",
    "License",
    "AssetStatus",
    "Privacy",
    "OnboardStatus",
    "OwnershipType",
    "SortBy",
    "SortOrder",
    "ErrorHandler",
    "ResponseStatus",
    "StorageType",
    "Supplier",
    "FunctionType",
    "EvolveType",
    "CodeInterpreterModel",
    "DataType",
    "SplittingOptions",
    "EmbeddingModel",
    "IndexStores",
    "SessionStatus",
    "RunStatus",
    "MessageRole",
    "Reaction",
    "AttachmentType",
    "BuiltinToolkit",
    # Plain-data (Literal) forms of the input enums
    "AssetStatusValue",
    "AttachmentTypeValue",
    "AuthenticationSchemeValue",
    "DataTypeValue",
    "FileTypeValue",
    "FunctionValue",
    "LanguageValue",
    "LicenseValue",
    "OwnershipTypeValue",
    "PrivacyValue",
    "SortByValue",
    "SortOrderValue",
    "SplittingOptionsValue",
    "StorageTypeValue",
    "SupplierValue",
]
