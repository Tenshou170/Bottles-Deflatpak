from dataclasses import dataclass, field
import subprocess
from typing import Optional


@dataclass(frozen=True)
class LaunchPlan:
    """Resolved launch inputs shared by wine and UMU launch paths."""

    command: str
    env: dict[str, str] = field(default_factory=dict)
    cwd: Optional[str] = None
    capture_stderr: bool = True

    def spawn(self, sandbox=None) -> subprocess.Popen[bytes]:
        """Start the process, using the dedicated sandbox when supplied."""
        if sandbox is not None:
            return sandbox.run(self.command)
        return subprocess.Popen(
            self.command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE if self.capture_stderr else None,
            shell=True,
            env=self.env,
            cwd=self.cwd,
            start_new_session=True,
        )
