"""Modular FastAPI sub-routers for PARADOX v2."""

from paradox.server.routers.auth import build_auth_router
from paradox.server.routers.duplex import build_duplex_router
from paradox.server.routers.evals import build_evals_router
from paradox.server.routers.flashcua import build_flashcua_router
from paradox.server.routers.node import build_node_router
from paradox.server.routers.orchestrator import build_orchestrator_router
from paradox.server.routers.pc_gateway import build_pc_gateway_router
from paradox.server.routers.vision_stream import build_vision_stream_router

__all__ = [
    "build_auth_router",
    "build_duplex_router",
    "build_evals_router",
    "build_flashcua_router",
    "build_node_router",
    "build_orchestrator_router",
    "build_pc_gateway_router",
    "build_vision_stream_router",
]
