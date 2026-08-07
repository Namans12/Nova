from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv


@dataclass(frozen=True)
class Settings:
    worker_ws_url: str
    pc_token: str
    google_home_name: str
    lan_ip: str
    media_port: int
    workspace: Path
    enable_pi_agent: bool

    @classmethod
    def from_environment(cls) -> "Settings":
        load_dotenv()
        worker_ws_url = os.environ.get("WORKER_WS_URL", "")
        pc_token = os.environ.get("PC_TOKEN", "")
        if urlparse(worker_ws_url).scheme != "wss":
            raise ValueError("WORKER_WS_URL must be a wss:// URL")
        if len(pc_token) < 24:
            raise ValueError("PC_TOKEN is missing or too short")

        workspace = Path(os.environ.get("VOICE_WORKSPACE", "")).expanduser().resolve()
        if not workspace.is_dir():
            raise ValueError("VOICE_WORKSPACE must name an existing directory")

        media_port = int(os.environ.get("MEDIA_PORT", "8765"))
        if not 1024 <= media_port <= 65535:
            raise ValueError("MEDIA_PORT must be between 1024 and 65535")

        return cls(
            worker_ws_url=worker_ws_url,
            pc_token=pc_token,
            google_home_name=os.environ.get("GOOGLE_HOME_NAME", "").strip(),
            lan_ip=os.environ.get("LAN_IP", "").strip(),
            media_port=media_port,
            workspace=workspace,
            enable_pi_agent=os.environ.get("ENABLE_PI_AGENT", "false").lower() == "true",
        )
