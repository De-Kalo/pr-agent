import asyncio
import json
import os
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from pr_agent.algo.ai_handlers.litellm_ai_handler import LiteLLMAIHandler
from pr_agent.algo.run_details import record_ai_call, record_model_source
from pr_agent.algo.token_budget import FallbackEligibleError
from pr_agent.config_loader import get_settings
from pr_agent.log import get_logger

# Some plans get a new model only once their admin turns it on. If the plan refuses the model, try this one once.
REFUSED_MODEL_FALLBACKS = {"claude-opus-5-6": "claude-opus-5-5"}
# Not found, not permitted, or invalid for this account (such as data retention). Never 401, 429, 5xx or a timeout.
MODEL_REFUSED_STATUSES = (400, 403, 404)


class ClaudeCodeAPIError(RuntimeError):
    def __init__(self, message: str, status: int | None):
        super().__init__(message)
        self.status = status


class ClaudeCodeAIHandler(LiteLLMAIHandler):
    def __init__(self, *, token: str, credential_owner: str = ""):
        super().__init__()
        self._token = token
        # Prefix for the footer label, e.g. "requester's " when the PR's requester paid, not its author.
        self._credential_owner = credential_owner

    async def chat_completion(self, model: str, system: str, user: str, temperature: float = 0.2, img_path: str = None):
        claude_model = model.removeprefix("anthropic/")
        if not self._token or not claude_model.startswith("claude-") or "/" in claude_model:
            return await super().chat_completion(model, system, user, temperature, img_path)
        if img_path:
            raise FallbackEligibleError("The Claude Code setup-token backend supports text prompts only.")
        try:
            result, finish_reason, used_model = await self._complete(claude_model, system, user)
        except (RuntimeError, OSError) as error:
            raise FallbackEligibleError(f"Claude Code could not complete the request: {error}") from error
        if finish_reason == "length":
            raise FallbackEligibleError("Claude Code output was truncated.")
        record_ai_call()
        record_model_source(model, used_model, f"{self._credential_owner}Claude Code setup token")
        return result, finish_reason

    async def _complete(self, model: str, system: str, user: str) -> tuple[str, str, str]:
        timeout = get_settings().config.ai_timeout
        try:
            return await _claude_code_completion(model, system, user, token=self._token, timeout=timeout)
        except ClaudeCodeAPIError as error:
            fallback = REFUSED_MODEL_FALLBACKS.get(model)
            if not fallback or error.status not in MODEL_REFUSED_STATUSES:
                raise
            get_logger().warning(f"Claude Code refused {model}; trying {fallback} once: {error}")
        return await _claude_code_completion(fallback, system, user, token=self._token, timeout=timeout)


async def _claude_code_completion(
    model: str, system: str, user: str, *, token: str, timeout: float
) -> tuple[str, str, str]:
    """Return the completion, its finish reason, and the model that answered."""
    # Give the CLI its own working directory and only the environment needed to run.
    env = {key: os.environ[key] for key in ("PATH", "HOME", "LANG", "LC_ALL") if key in os.environ}
    env["CLAUDE_CODE_OAUTH_TOKEN"] = token
    # Turn thinking off where the model allows it, to stay within ai_timeout. Opus 5.5 and later always think,
    # at Claude Code's default effort for the model (medium).
    env["MAX_THINKING_TOKENS"] = "0"
    # Report a refused model as an error instead of answering with a model that Claude Code picks.
    env["CLAUDE_CODE_DISABLE_MODEL_ACCESS_FALLBACK"] = "1"

    with TemporaryDirectory(prefix="pr-agent-claude-") as directory:
        env["CLAUDE_CONFIG_DIR"] = str(Path(directory) / "config")
        system_prompt = Path(directory) / "system.txt"
        system_prompt.write_text(system, encoding="utf-8")
        try:
            process = await asyncio.create_subprocess_exec(
                "claude",
                "--print",
                "--safe-mode",
                "--no-session-persistence",
                "--strict-mcp-config",
                "--tools", "",
                "--max-turns", "1",
                "--output-format", "json",
                "--system-prompt-file", str(system_prompt),
                f"--model={model}",
                cwd=directory,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except FileNotFoundError:
            raise RuntimeError("Install Claude Code and make 'claude' available on PATH.") from None

        try:
            stdout, _ = await asyncio.wait_for(process.communicate(user.encode("utf-8")), timeout)
        except (TimeoutError, asyncio.CancelledError):
            with suppress(ProcessLookupError):
                process.kill()
            await process.communicate()
            raise

    try:
        response = json.loads(stdout)
    except ValueError:
        response = None
    if isinstance(response, dict) and response.get("is_error"):
        # The CLI reports API failures (usage limits, revoked tokens) in its JSON result, even on a non-zero exit.
        details = [str(response.get(key) or "") for key in ("api_error_status", "api_error", "result")]
        message = " ".join(detail for detail in details if detail)[:500] or "Claude Code reported an error."
        raise ClaudeCodeAPIError(message, response.get("api_error_status"))
    if process.returncode:
        raise RuntimeError(f"Claude Code exited with status {process.returncode}. Check the setup token and CLI.")
    if not isinstance(response, dict):
        raise RuntimeError("Claude Code returned invalid JSON.")
    if response.get("subtype") != "success":
        raise RuntimeError("Claude Code did not complete the request successfully.")
    result = response.get("result")
    if not isinstance(result, str) or not result.strip():
        raise RuntimeError("Claude Code returned an empty completion.")
    # Claude Code can still switch models itself, for example after a safety classifier stops the first one.
    # The model with the most output wrote the review; a small helper call must not name it.
    usage = response.get("modelUsage") or {}
    used_model = max(usage, key=lambda name: usage[name].get("outputTokens") or 0, default=model)
    if used_model != model:
        get_logger().warning(f"Claude Code was asked for {model} but used {used_model}")
    return result, "length" if response.get("stop_reason") == "max_tokens" else "stop", used_model
