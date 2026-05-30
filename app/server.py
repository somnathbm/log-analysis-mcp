"""
Log Analysis MCP Server
========================
FastMCP server that reads microservice logs via SSH (production)
or from local files (dev/testing).

Mode is determined by the presence of services.yaml:
  - If services.yaml exists → SSH mode (connects to remote hosts)
  - Fallback → reads from sample_logs/ directory locally

Run:
    fastmcp dev app/server.py
    OR
    python -m app
"""

import asyncio
import os
import re
import logging
from pathlib import Path

import yaml
import asyncssh
from fastmcp import FastMCP

# --- Configuration ---
PROJECT_ROOT = Path(__file__).parent.parent
SERVICES_CONFIG = PROJECT_ROOT / "services.yaml"
LOCAL_LOG_DIR = PROJECT_ROOT / "sample_logs"

# Load service config if available
_config: dict = {}
_ssh_defaults: dict = {}
_dependencies: dict = {}

if SERVICES_CONFIG.exists():
    with open(SERVICES_CONFIG) as f:
        _raw = yaml.safe_load(f) or {}
    _config = _raw.get("services", {})
    _ssh_defaults = _raw.get("ssh_defaults", {})
    _dependencies = _raw.get("dependencies", {})

# --- MCP Server ---
mcp = FastMCP("Log Analysis Server")
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def _is_ssh_mode() -> bool:
    """Check if we have SSH config for remote log access.
    Set LOG_MCP_LOCAL=1 to force local mode even when services.yaml exists.
    """
    if os.environ.get("LOG_MCP_LOCAL"):
        return False
    return bool(_config)


# =============================================================================
# SSH helpers
# =============================================================================

async def _ssh_exec(service_name: str, command: str) -> str:
    """Execute a command on the remote host for a given service via SSH."""
    svc = _config.get(service_name)
    if not svc:
        raise ValueError(f"Service '{service_name}' not found in services.yaml")

    host = svc["host"]
    user = svc["user"]
    port = svc.get("port", _ssh_defaults.get("port", 22))
    key_file = svc.get("key_file", _ssh_defaults.get("key_file"))
    timeout = _ssh_defaults.get("connect_timeout", 10)

    # Expand ~ in key_file path
    client_keys = []
    if key_file:
        key_path = Path(key_file).expanduser()
        if key_path.exists():
            client_keys = [str(key_path)]

    try:
        async with asyncssh.connect(
            host,
            port=port,
            username=user,
            client_keys=client_keys or None,
            known_hosts=None,  # For POC; in production, use known_hosts
            connect_timeout=timeout,
        ) as conn:
            cmd = f"hom && {command}"
            result = await conn.run(cmd, check=False)
            return result.stdout or ""
    except Exception as e:
        logger.error(f"SSH to {service_name} ({host}) failed: {e}")
        raise


async def _ssh_tail(service_name: str, lines: int) -> list[str]:
    """Tail a remote log file via SSH."""
    svc = _config[service_name]
    log_path = svc["log_path"]
    output = await _ssh_exec(service_name, f"tail -n {lines} {log_path}")
    return [line for line in output.splitlines() if line.strip()]


async def _ssh_grep(service_name: str, pattern: str, lines: int) -> list[str]:
    """Grep a remote log file via SSH (searches last N lines)."""
    svc = _config[service_name]
    log_path = svc["log_path"]
    # tail then grep — avoids scanning entire huge log files
    command = f"tail -n {lines} {log_path} | grep -iE '{pattern}'"
    output = await _ssh_exec(service_name, command)
    return [line for line in output.splitlines() if line.strip()]


# =============================================================================
# Local file helpers (fallback for dev/testing)
# =============================================================================

def _find_local_log(service_name: str) -> Path | None:
    """Find the log file for a service in local sample_logs."""
    candidate = LOCAL_LOG_DIR / service_name / f"{service_name}.log"
    if candidate.exists():
        return candidate
    folder = LOCAL_LOG_DIR / service_name
    if folder.exists():
        for f in folder.glob("*.log"):
            return f
    return None


def _tail_local(path: Path, n: int) -> list[str]:
    """Read the last n lines of a local file."""
    with open(path, encoding="utf-8", errors="replace") as f:
        all_lines = f.readlines()
    return [line.rstrip() for line in all_lines[-n:]]


# =============================================================================
# MCP Tools
# =============================================================================

@mcp.tool
def list_services() -> dict:
    """List all microservices available for log analysis."""
    if _is_ssh_mode():
        services = list(_config.keys())
        mode = "ssh"
    else:
        services = []
        if LOCAL_LOG_DIR.exists():
            for log_file in sorted(LOCAL_LOG_DIR.glob("*/*.log")):
                services.append(log_file.parent.name)
        mode = "local"

    return {"services": services, "mode": mode}


@mcp.tool
async def tail_log(service_name: str, lines: int = 50) -> dict:
    """Get the last N lines from a service's log file.

    Args:
        service_name: Name of the microservice (e.g. 'api-gateway')
        lines: Number of lines to return from the end
    """
    if _is_ssh_mode():
        if service_name not in _config:
            return {"error": f"Service '{service_name}' not in services.yaml"}
        try:
            tail = await _ssh_tail(service_name, lines)
            return {"service": service_name, "lines": len(tail), "mode": "ssh", "log": tail}
        except Exception as e:
            return {"error": f"SSH failed for '{service_name}': {str(e)}"}
    else:
        log_file = _find_local_log(service_name)
        if not log_file:
            return {"error": f"No log file found for '{service_name}'"}
        tail = _tail_local(log_file, lines)
        return {"service": service_name, "lines": len(tail), "mode": "local", "log": tail}


@mcp.tool
async def search_logs(service_name: str, query: str, lines: int = 100) -> dict:
    """Search a service's log for a keyword or regex pattern.

    Args:
        service_name: Name of the microservice
        query: Search string or regex pattern
        lines: How many recent lines to search through
    """
    if _is_ssh_mode():
        if service_name not in _config:
            return {"error": f"Service '{service_name}' not in services.yaml"}
        try:
            # Escape single quotes in the query for shell safety
            safe_query = query.replace("'", "'\\''")
            matches = await _ssh_grep(service_name, safe_query, lines)
            return {"service": service_name, "query": query, "mode": "ssh", "matches": matches}
        except Exception as e:
            return {"error": f"SSH failed for '{service_name}': {str(e)}"}
    else:
        log_file = _find_local_log(service_name)
        if not log_file:
            return {"error": f"No log file found for '{service_name}'"}
        try:
            pattern = re.compile(query, re.IGNORECASE)
        except re.error:
            pattern = re.compile(re.escape(query), re.IGNORECASE)
        tail = _tail_local(log_file, lines)
        matches = [line for line in tail if pattern.search(line)]
        return {"service": service_name, "query": query, "mode": "local", "matches": matches}


@mcp.tool
async def get_errors(service_name: str, lines: int = 200) -> dict:
    """Get recent ERROR and FATAL lines from a service's log.

    Args:
        service_name: Name of the microservice
        lines: How many recent lines to scan for errors
    """
    if _is_ssh_mode():
        if service_name not in _config:
            return {"error": f"Service '{service_name}' not in services.yaml"}
        try:
            matches = await _ssh_grep(service_name, r"ERROR|FATAL|CRITICAL", lines)
            return {"service": service_name, "error_count": len(matches), "mode": "ssh", "errors": matches}
        except Exception as e:
            return {"error": f"SSH failed for '{service_name}': {str(e)}"}
    else:
        log_file = _find_local_log(service_name)
        if not log_file:
            return {"error": f"No log file found for '{service_name}'"}
        tail = _tail_local(log_file, lines)
        errors = [line for line in tail if re.search(r"\b(ERROR|FATAL|CRITICAL)\b", line)]
        return {"service": service_name, "error_count": len(errors), "mode": "local", "errors": errors}


@mcp.tool
async def correlate_error(
    service_name: str,
    time_window_seconds: int = 60,
    lines: int = 200,
) -> dict:
    """Correlate an error in one service with events in its dependent services.

    Finds recent errors in the given service, then checks all dependent
    services for errors/warnings within the same time window to identify
    the root cause.

    Args:
        service_name: The service experiencing the error
        time_window_seconds: How many seconds before/after to look in related services
        lines: How many recent lines to scan in each service
    """
    # Step 1: Get errors from the primary service
    primary_errors = await _get_log_lines(service_name, lines, level="ERROR|FATAL|CRITICAL")
    if not primary_errors:
        return {"service": service_name, "message": "No recent errors found"}

    # Step 2: Find which services to check
    related = _get_related_services(service_name)
    if not related:
        return {
            "service": service_name,
            "primary_errors": primary_errors[:10],
            "message": f"No dependencies defined for '{service_name}' in services.yaml",
        }

    # Step 3: Extract timestamps from primary errors to define the time window
    timestamps = _extract_timestamps(primary_errors)
    latest_error = primary_errors[0] if primary_errors else ""

    # Step 4: Check each related service for errors in the same window
    correlated: dict[str, list[str]] = {}
    for related_svc in related:
        related_errors = await _get_log_lines(related_svc, lines, level="ERROR|FATAL|CRITICAL|WARN")
        if related_errors:
            # If we have timestamps, filter to the time window
            if timestamps:
                matching = _filter_by_time_window(related_errors, timestamps, time_window_seconds)
            else:
                # No timestamps parseable — just return all errors (best effort)
                matching = related_errors[:20]

            if matching:
                correlated[related_svc] = matching

    # Step 5: Build the correlation result
    return {
        "service": service_name,
        "primary_errors": primary_errors[:10],
        "time_window_seconds": time_window_seconds,
        "related_services_checked": related,
        "correlated_events": correlated,
        "summary": _build_summary(service_name, primary_errors, correlated),
    }


# =============================================================================
# Correlation helpers
# =============================================================================

def _get_related_services(service_name: str) -> list[str]:
    """Get services related to the given one (dependencies + reverse dependencies)."""
    related: set[str] = set()

    # Direct dependencies (services this one calls)
    if service_name in _dependencies:
        related.update(_dependencies[service_name])

    # Reverse dependencies (services that call this one)
    for svc, deps in _dependencies.items():
        if service_name in deps:
            related.add(svc)

    # Remove self
    related.discard(service_name)
    return list(related)


async def _get_log_lines(service_name: str, lines: int, level: str = "") -> list[str]:
    """Get log lines from a service (SSH or local), optionally filtered by level."""
    if _is_ssh_mode():
        if service_name not in _config:
            return []
        try:
            if level:
                return await _ssh_grep(service_name, level, lines)
            else:
                return await _ssh_tail(service_name, lines)
        except Exception as e:
            logger.warning(f"Could not reach {service_name}: {e}")
            return []
    else:
        log_file = _find_local_log(service_name)
        if not log_file:
            return []
        tail = _tail_local(log_file, lines)
        if level:
            pattern = re.compile(rf"\b({level})\b", re.IGNORECASE)
            return [line for line in tail if pattern.search(line)]
        return tail


def _extract_timestamps(log_lines: list[str]) -> list[str]:
    """Extract timestamp strings from log lines.

    Supports common formats:
      2025-05-17 08:02:45.222
      2025-05-17T08:02:45.222
    """
    timestamps = []
    ts_pattern = re.compile(r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})")
    for line in log_lines:
        match = ts_pattern.search(line)
        if match:
            timestamps.append(match.group(1))
    return timestamps


def _filter_by_time_window(
    log_lines: list[str],
    reference_timestamps: list[str],
    window_seconds: int,
) -> list[str]:
    """Filter log lines to those within window_seconds of any reference timestamp."""
    from datetime import datetime, timedelta

    # Parse reference timestamps
    ref_times: list[datetime] = []
    for ts_str in reference_timestamps:
        try:
            # Handle both "2025-05-17 08:02:45" and "2025-05-17T08:02:45"
            normalized = ts_str.replace("T", " ")
            ref_times.append(datetime.strptime(normalized, "%Y-%m-%d %H:%M:%S"))
        except ValueError:
            continue

    if not ref_times:
        # Can't parse timestamps — return all lines as best effort
        return log_lines[:20]

    window = timedelta(seconds=window_seconds)
    ts_pattern = re.compile(r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})")
    matching: list[str] = []

    for line in log_lines:
        match = ts_pattern.search(line)
        if match:
            try:
                line_time = datetime.strptime(match.group(1).replace("T", " "), "%Y-%m-%d %H:%M:%S")
                # Check if this line is within the window of any reference timestamp
                for ref_time in ref_times:
                    if abs((line_time - ref_time).total_seconds()) <= window_seconds:
                        matching.append(line)
                        break
            except ValueError:
                continue

    return matching


def _build_summary(
    service_name: str,
    primary_errors: list[str],
    correlated: dict[str, list[str]],
) -> str:
    """Build a human-readable summary for the chatops agent."""
    lines = [f"🔴 Errors in {service_name} ({len(primary_errors)} found):"]
    for err in primary_errors[:3]:
        lines.append(f"   • {err[:150]}")

    if correlated:
        lines.append("")
        lines.append("🔗 Correlated events in related services:")
        for svc, events in correlated.items():
            lines.append(f"   [{svc}] ({len(events)} events):")
            for event in events[:3]:
                lines.append(f"      • {event[:150]}")
    else:
        lines.append("")
        lines.append("✅ No correlated errors found in related services.")

    return "\n".join(lines)


# --- Entry point ---
if __name__ == "__main__":
    mcp.run(transport="sse", host="127.0.0.1", port=8000)
