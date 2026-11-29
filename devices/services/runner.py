"""Wrapper sobre subprocess para ejecutar herramientas externas con timeout."""
import shutil
import subprocess
from dataclasses import dataclass, field


@dataclass
class CommandResult:
    args: list
    returncode: int
    stdout: str = ''
    stderr: str = ''
    timed_out: bool = False
    not_found: bool = False
    _meta: dict = field(default_factory=dict, repr=False)

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out and not self.not_found

    @property
    def output(self) -> str:
        """stdout + stderr combinados (algunas herramientas escriben en stderr)."""
        return (self.stdout or '') + (self.stderr or '')


def command_exists(binary: str) -> bool:
    return shutil.which(binary) is not None


def run_command(args: list, timeout: int = 15, cwd: str = None) -> CommandResult:
    """Ejecuta un comando con timeout capturando stdout y stderr.

    Nunca lanza excepción: los fallos se representan en el CommandResult.
    """
    args = [str(a) for a in args]
    if not args or not command_exists(args[0]):
        return CommandResult(args=args, returncode=-1, not_found=True,
                             stderr=f'comando no encontrado: {args[0] if args else "?"}')
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=cwd,
        )
        return CommandResult(
            args=args,
            returncode=proc.returncode,
            stdout=proc.stdout or '',
            stderr=proc.stderr or '',
        )
    except subprocess.TimeoutExpired as exc:
        return CommandResult(
            args=args,
            returncode=-1,
            stdout=(exc.stdout or '') if isinstance(exc.stdout, str) else '',
            stderr=f'timeout tras {timeout}s',
            timed_out=True,
        )
    except OSError as exc:
        return CommandResult(args=args, returncode=-1, stderr=str(exc))
