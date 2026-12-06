"""Code that belongs to one shipped workflow, one package per workflow.

The workflow engine (``spec``, ``runner``, ``templating``, ``llm``) stays generic; a workflow whose steps need
logic of their own keeps it here, next to its spec in ``config/workflows/<name>.yaml``: the native tools its
``tool:`` steps call, the fixed vocabularies its prompts use, and how its results are scored. The native tool
loader imports this package, so importing a workflow's ``tool`` module here registers its tools.
"""

from agent_hub.workflows.library.vehicle_service_history import (
    report_tools as vehicle_service_history_report_tools,
)
from agent_hub.workflows.library.vehicle_service_history import tool as vehicle_service_history_tool

__all__ = ["vehicle_service_history_report_tools", "vehicle_service_history_tool"]
