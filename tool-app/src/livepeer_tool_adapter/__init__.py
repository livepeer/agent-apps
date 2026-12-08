"""livepeer-tool-adapter — the tool-app: serves tool capabilities as Live Runner apps.

Registers each ``kind: tool`` capability with a go-livepeer orchestrator as a Live Runner app and proxies calls to local
Docker tool containers built on ``livepeer-tool-sdk``. See README.md.
"""

from .config import AdapterConfig, ToolCapability  # noqa: F401
from .proxy import ProxyServer  # noqa: F401

__version__ = "0.2.0"
