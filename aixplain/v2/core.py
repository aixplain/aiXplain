"""Core module for aiXplain v2 API."""

import os
import warnings
from typing import Optional, Type

from aixplain.utils.url_safety import validate_config_url

from .client import AixplainClient
from .model import Model
from .agent import Agent
from .tool import Tool
from .builtin_tool import BuiltinTool as BuiltinToolClass
from .skill import Skill
from .agent_evaluator import Eval as EvalClass, Metric as MetricBase
from .integration import Integration
from .index import Index
from .trigger import Trigger
from .file import File
from .inspector import Inspector
from .meta_agents import Debugger
from .api_key import APIKey
from .session import Session
from .rlm import RLM, RLMResult
from .issue import IssueReporter
from . import enums


# Each bound resource is a class (``aix.Agent(...)``), so the attributes are typed as ``Type[...]``.
ModelType = Type[Model]
AgentType = Type[Agent]
ToolType = Type[Tool]
SkillType = Type[Skill]
MetricType = Type[MetricBase]
IntegrationType = Type[Integration]
IndexType = Type[Index]
TriggerType = Type[Trigger]
FileResourceType = Type[File]
InspectorType = Type[Inspector]
DebuggerType = Type[Debugger]
APIKeyType = Type[APIKey]
SessionType = Type[Session]
RLMType = Type[RLM]
IssueReporterType = IssueReporter


class Aixplain:
    """Main class for the Aixplain API.

    This class can be instantiated multiple times with different API keys,
    allowing for multi-instance usage with different authentication contexts.
    """

    # Here below we're defining both resources and enums as class level
    # attributes manually instead of populating them dynamically
    # This has two benefits:
    # 1. We can benefit from the type checking and autocompletion of the IDE.
    # 2. We can access enums and resources without having to import them.

    Model: ModelType = None
    Agent: AgentType = None
    Tool: ToolType = None
    # A context-free value object (no id, no save, no network), so it is bound
    # as a plain class attribute rather than re-typed with a ``context``.
    BuiltinTool = BuiltinToolClass
    Skill: SkillType = None
    Metric: MetricType = None
    Eval: type = None
    Integration: IntegrationType = None
    Index: IndexType = None
    Trigger: TriggerType = None
    File: FileResourceType = None
    Inspector: InspectorType = None
    Debugger: DebuggerType = None
    APIKey: APIKeyType = None
    Session: SessionType = None
    RLM: RLMType = None
    issue: IssueReporterType = None

    Function = enums.Function
    Supplier = enums.Supplier
    Language = enums.Language
    License = enums.License

    AssetStatus = enums.AssetStatus
    ErrorHandler = enums.ErrorHandler
    FileType = enums.FileType
    OnboardStatus = enums.OnboardStatus
    OwnershipType = enums.OwnershipType
    Privacy = enums.Privacy
    ResponseStatus = enums.ResponseStatus
    SortBy = enums.SortBy
    SortOrder = enums.SortOrder
    StorageType = enums.StorageType

    SessionStatus = enums.SessionStatus
    RunStatus = enums.RunStatus
    MessageRole = enums.MessageRole
    Reaction = enums.Reaction
    AttachmentType = enums.AttachmentType

    # The rest of the enum surface, so every enum is reachable off a client and
    # not only from the package root (PROD-2921).
    AuthenticationScheme = enums.AuthenticationScheme
    CodeInterpreterModel = enums.CodeInterpreterModel
    DataType = enums.DataType
    EmbeddingModel = enums.EmbeddingModel
    EvolveType = enums.EvolveType
    FileContentType = enums.FileContentType
    FunctionType = enums.FunctionType
    IndexStores = enums.IndexStores
    SplittingOptions = enums.SplittingOptions

    BACKEND_URL = "https://platform-api.aixplain.com"
    BENCHMARKS_BACKEND_URL = "https://platform-api.aixplain.com"
    MODELS_RUN_URL = "https://models.aixplain.com/api/v2/execute"
    PIPELINES_RUN_URL = "https://platform-api.aixplain.com/assets/pipeline/execution/run"

    def __init__(
        self,
        api_key: Optional[str] = None,
        backend_url: Optional[str] = None,
        pipeline_url: Optional[str] = None,
        model_url: Optional[str] = None,
    ) -> None:
        """Initialize the Aixplain class.

        Args:
            api_key (str, optional): The API key. Falls back to TEAM_API_KEY or AIXPLAIN_API_KEY env var.
            backend_url (str, optional): The backend URL. Falls back to BACKEND_URL env var.
            pipeline_url (str, optional): The pipeline execution URL. Falls back to PIPELINES_RUN_URL env var.
            model_url (str, optional): The model execution URL. Falls back to MODELS_RUN_URL env var.
        """
        env_team_key = os.getenv("TEAM_API_KEY")
        env_aixplain_key = os.getenv("AIXPLAIN_API_KEY")
        if not api_key and env_team_key and env_aixplain_key and env_team_key != env_aixplain_key:
            # Never include either value in the message: warnings end up in logs.
            warnings.warn(
                "Both TEAM_API_KEY and AIXPLAIN_API_KEY are set but differ; using TEAM_API_KEY. "
                "Set only one of them, or give both the same value.",
                UserWarning,
                stacklevel=2,
            )
        resolved = api_key or env_team_key or env_aixplain_key or ""
        self.api_key = resolved
        # BUG-948: never promote an explicit key into ``os.environ``. It would be
        # inherited by every child process the host spawns, and a later keyless
        # ``Aixplain()`` would silently reuse it. The key travels explicitly via
        # ``AixplainClient(team_api_key=...)`` and ``FileUploader(api_key=...)``.
        assert self.api_key, (
            "API key is required. Pass api_key=... to Aixplain() or set TEAM_API_KEY or AIXPLAIN_API_KEY."
        )

        self.backend_url = backend_url or os.getenv("BACKEND_URL") or self.BACKEND_URL
        self.pipeline_url = pipeline_url or os.getenv("PIPELINES_RUN_URL") or self.PIPELINES_RUN_URL
        self.model_url = model_url or os.getenv("MODELS_RUN_URL") or self.MODELS_RUN_URL

        # All three become trusted origins for the API key below, and all three
        # default to an environment variable, so each has to satisfy the config
        # URL policy first (BUG-939). ``PIPELINES_RUN_URL`` in particular is read
        # nowhere else, so this is its only check.
        validate_config_url(self.backend_url, "BACKEND_URL")
        validate_config_url(self.pipeline_url, "PIPELINES_RUN_URL")
        validate_config_url(self.model_url, "MODELS_RUN_URL")

        self.init_client()
        self.init_resources()

    def init_client(self) -> None:
        """Initialize the client."""
        # Runs POST to ``model_url``/``pipeline_url`` while ``base_url`` is the
        # platform API, and poll URLs legitimately come back on any of them, so
        # all three are trusted with the API key.
        self.client = AixplainClient(
            base_url=self.backend_url,
            team_api_key=self.api_key,
            trusted_urls=[self.pipeline_url, self.model_url],
        )

    def init_resources(self) -> None:
        """Initialize the resources.

        We're dynamically creating the classes here to avoid potential race
        conditions when using class level attributes
        """
        self.Model = type("Model", (Model,), {"context": self})
        self.Agent = type("Agent", (Agent,), {"context": self})
        self.Tool = type("Tool", (Tool,), {"context": self})
        self.Skill = type("Skill", (Skill,), {"context": self})
        self.Metric = type("Metric", (MetricBase,), {"context": self})
        self.Eval = EvalClass
        self.Integration = type("Integration", (Integration,), {"context": self})
        self.Index = type("Index", (Index,), {"context": self})
        self.Trigger = type("Trigger", (Trigger,), {"context": self})
        self.File = type("File", (File,), {"context": self})
        # ``Resource`` is a deprecated alias for ``File``, not a separate
        # dynamic subclass, so ``aix.Resource is aix.File`` and instances
        # built through either name are interchangeable. It is implemented as
        # a property (see below) rather than an instance attribute here, so
        # the deprecation warning fires only on use, not on every
        # ``Aixplain()`` construction.
        self.Inspector = type("Inspector", (Inspector,), {"context": self})
        self.Debugger = type("Debugger", (Debugger,), {"context": self})
        self.APIKey = type("APIKey", (APIKey,), {"context": self})
        self.Session = type("Session", (Session,), {"context": self})
        self.RLM = type("RLM", (RLM,), {"context": self})
        self.issue = IssueReporter(context=self)

    @property
    def Resource(self) -> FileResourceType:
        """Deprecated alias for :attr:`File`.

        Returns the exact same class as ``self.File`` (not a separate dynamic
        subclass), so ``aix.Resource is aix.File``.
        """
        warnings.warn(
            "`Aixplain().Resource` is deprecated; use `Aixplain().File` instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.File
