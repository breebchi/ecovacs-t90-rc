"""Semantic MCP arguments translated into the shared service contracts."""
from __future__ import annotations
from uuid import uuid4
from pydantic import TypeAdapter
from ..contracts import ActionRequest, Caller
from ..service import RobotService
from .config import McpSettings

class RobotTools:
    def __init__(self, client: RobotService, settings: McpSettings):
        self.client = client
        self.settings = settings
        self.caller = Caller(id='mcp:' + uuid4().hex)

    async def action(self, operation, arguments):
        observation = await self.client.observe()
        request = TypeAdapter(ActionRequest).validate_python({
            'request_id': uuid4().hex,
            'expected_instance_id': observation.instance_id,
            'expected_connection_generation': observation.connection_generation,
            'expected_map_revision': observation.map if operation in {'clean_rooms', 'clean_at_point', 'navigate_to'} else None,
            'operation': operation, 'arguments': arguments,
        })
        if self.settings.dry_run:
            return await self.client.preview(self.caller, request)
        return await self.client.submit(self.caller, request)
